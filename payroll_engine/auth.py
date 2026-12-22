import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from . import db, limiter
from .i18n import get_string
from .models import Company, User, validate_ethiopian_phone
from .schema_health import HEALTH_ENDPOINTS
from .security import safe_redirect_target

auth = Blueprint('auth', __name__)


def _login_phone(value):
    """Accept legacy sign-in formats without relaxing new-registration rules."""
    cleaned = value.replace(' ', '')
    if re.fullmatch(r'0[79][0-9]{8}', cleaned):
        cleaned = cleaned[1:]
    valid, normalized, _ = validate_ethiopian_phone(cleaned)
    return normalized if valid else None


def _phone_user(phone):
    matches = User.query.filter(User.phone.in_((phone, '0' + phone))).limit(2).all()
    return matches[0] if len(matches) == 1 else None


def _get_google_oauth():
    """Get the Google OAuth client, or None if not configured."""
    oauth = getattr(current_app, 'oauth', None)
    if oauth:
        return oauth.create_client('google')
    return None


_PENDING_MFA_KEY = '_pending_mfa'
_SKIP_CURRENT_PASSWORD_KEY = '_skip_current_password_setup'


def _establish_session(user, *, remember=False):
    """Log in a user and bind the session to the current password version."""
    login_user(user, remember=remember)
    session['_session_version'] = user.session_version or 0
    session['_login_time'] = datetime.now(UTC).timestamp()
    session['_last_active'] = session['_login_time']
    session.permanent = True


def _record_login_success(user, method):
    """Record the successful login audit event (skip tenantless accounts)."""
    if user.company_id:
        from payroll_engine.shared import create_audit_log

        create_audit_log(
            company_id=user.company_id,
            user_id=user.id,
            action='login_success',
            details={'method': method},
        )
    db.session.commit()


def _queue_login_mfa(user, *, remember=False, next_page='', audit_method=None):
    """Hold login in a pending state until the user proves possession of TOTP."""
    session[_PENDING_MFA_KEY] = {
        'user_id': user.id,
        'session_version': user.session_version or 0,
        'remember': bool(remember),
        'next': next_page,
        'audit_method': audit_method,
    }


def _totp_qr_data_uri(uri):
    """Render a TOTP provisioning URI as a local SVG data URI (no external calls)."""
    import base64
    import io

    import qrcode
    import qrcode.image.svg

    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(uri)
    qr.make(fit=True)
    image = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    image.save(buf)
    encoded = base64.b64encode(buf.getvalue()).decode('ascii')
    return f'data:image/svg+xml;base64,{encoded}'


# Endpoints allowed while must_change_password is True
_PASSWORD_CHANGE_ALLOWED = frozenset(
    {
        'auth.change_password',
        'auth.logout',
        'auth.set_language',
        'help.account_help',
        'static',
        'health',
    }
)


@auth.before_app_request
def enforce_password_change():
    """Invited users must set their own password before using the app."""
    if request.endpoint in HEALTH_ENDPOINTS:
        return None
    if not current_user.is_authenticated:
        return None
    if not getattr(current_user, 'must_change_password', False):
        return None
    endpoint = request.endpoint or ''
    if endpoint in _PASSWORD_CHANGE_ALLOWED:
        return None
    return redirect(url_for('auth.change_password'))


@auth.route('/login', methods=['GET', 'POST'])
@limiter.limit('5 per minute')
def login():
    if current_user.is_authenticated:
        if current_user.must_change_password:
            return redirect(url_for('auth.change_password'))
        return redirect(url_for('main.index'))
    if request.method == 'POST':
        login_id = request.form.get('login_id', '').strip()
        password = request.form.get('password', '')
        remember = bool(request.form.get('remember'))

        # Normalize identifier for lockout tracking
        # Must match the format used in DB lookup to prevent bypass via format variation
        phone = _login_phone(login_id)
        looks_like_phone = phone is not None
        identifier = phone or login_id.lower()

        # Check brute-force lockout BEFORE processing
        from payroll_engine.models import LoginAttempt

        is_locked, remaining = LoginAttempt.is_locked_out(identifier)
        if is_locked:
            minutes = max(1, remaining // 60)
            flash(
                f'Account temporarily locked due to too many failed attempts. Try again in {minutes} minute(s).',
                'danger',
            )
            return redirect(url_for('auth.login'))

        # Try to find user by phone or email
        user = None
        if login_id:
            if phone:
                # Legacy and new spellings must not identify different accounts.
                user = _phone_user(phone)
            else:
                # Try email
                user = User.query.filter_by(email=login_id.lower()).first()

        if not user or not user.check_password(password):
            # Record failed attempt and check lockout
            is_locked, remaining = LoginAttempt.record_failure(identifier, request.remote_addr)

            # Audit: failed login attempt (tenant-scoped table requires a
            # company; skip for unknown identifiers — logged instead).
            if user and user.company_id:
                from payroll_engine.shared import create_audit_log

                create_audit_log(
                    company_id=user.company_id,
                    user_id=user.id,
                    action='login_failed',
                    details={'attempted_id': login_id[:120], 'locked': is_locked},
                )
            else:
                current_app.logger.warning('Login failed for unknown identifier (%s)', identifier)
            db.session.commit()

            if is_locked:
                minutes = max(1, remaining // 60)
                flash(f'Too many failed attempts. Account locked for {minutes} minute(s).', 'danger')
            else:
                flash('Invalid credentials.', 'danger')
            return redirect(url_for('auth.login'))

        # Successful password check — clear lockout counter
        LoginAttempt.record_success(identifier)
        method = 'phone' if looks_like_phone else 'email'
        next_page = safe_redirect_target(request.args.get('next'))
        if user.mfa_enabled:
            _queue_login_mfa(user, remember=remember, next_page=next_page, audit_method=method)
            db.session.commit()
            flash('Enter the 6-digit code from your authenticator app to finish signing in.', 'info')
            return redirect(url_for('auth.mfa_verify'))

        _establish_session(user, remember=remember)
        _record_login_success(user, method)
        if user.must_change_password:
            flash('Please set a new password to continue. Your temporary password needs to be changed.', 'warning')
            return redirect(url_for('auth.change_password'))
        flash(f'Welcome back! Logged in as {user.phone or user.email}.', 'success')
        return redirect(next_page)
    return render_template(
        'auth/login.html',
        demo_enabled=bool(current_app.config.get('ENABLE_DEMO_MODE', False)),
        google_enabled=bool(current_app.config.get('GOOGLE_CLIENT_ID', '')),
    )


@auth.route('/logout')
@login_required
def logout():
    # Audit: logout (skip if user has no company yet — e.g., just registered
    # but hasn't completed progressive profiling)
    if current_user.company_id is not None:
        from payroll_engine.shared import create_audit_log

        create_audit_log(company_id=current_user.company_id, user_id=current_user.id, action='logout')
        db.session.commit()
    logout_user()
    session.pop(_SKIP_CURRENT_PASSWORD_KEY, None)
    flash('You have been logged out.', 'info')
    return redirect(url_for('auth.login'))


@auth.route('/change-password', methods=['GET', 'POST'])
@login_required
@limiter.limit('10 per minute')
def change_password():
    """Allow a logged-in user to change password after re-verifying the
    current password. Forced Google setup and the unauthenticated recovery
    flow are the only exceptions."""
    forced = bool(current_user.must_change_password)
    skip_current = forced and bool(session.get(_SKIP_CURRENT_PASSWORD_KEY))

    if request.method == 'POST':
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        new_password2 = request.form.get('new_password2', '')

        if not skip_current:
            if not current_password:
                flash('Please enter your current password.', 'danger')
                return redirect(url_for('auth.change_password'))
            if not current_user.check_password(current_password):
                flash('Current password is incorrect.', 'danger')
                return redirect(url_for('auth.change_password'))

        if not new_password:
            flash('Please enter a new password.', 'danger')
            return redirect(url_for('auth.change_password'))
        if new_password != new_password2:
            flash('New passwords do not match.', 'danger')
            return redirect(url_for('auth.change_password'))

        from payroll_engine.password_policy import check_password_strength

        is_strong, pw_error = check_password_strength(new_password)
        if not is_strong:
            flash(pw_error, 'danger')
            return redirect(url_for('auth.change_password'))

        if current_user.check_password(new_password):
            flash('New password must be different from the current password.', 'danger')
            return redirect(url_for('auth.change_password'))

        try:
            current_user.set_password(new_password)
            current_user.must_change_password = False
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception('Failed to change password: %s', e)
            flash('Password change failed. Please try again.', 'danger')
            return redirect(url_for('auth.change_password'))

        # Invalidate current session and log out, forcing re-authentication
        session.pop(_SKIP_CURRENT_PASSWORD_KEY, None)
        logout_user()
        session.clear()

        flash('Password updated successfully. Please log in again with your new password.', 'success')
        return redirect(url_for('auth.login'))

    return render_template(
        'auth/change_password.html',
        forced=forced,
        require_current_password=not skip_current,
    )


@auth.route('/language/<lang>')
def set_language(lang):
    """Set UI language (en=English, am=Amharic, om=Afaan Oromoo)."""
    if lang not in ('en', 'am', 'om'):
        lang = 'en'
    from flask import session

    session['language'] = lang
    # referrer can be attacker-controlled; only follow safe same-host targets
    target = request.args.get('next') or request.referrer
    if target and urlparse(target).path == request.path:
        target = None
    target = safe_redirect_target(target)
    return redirect(target)


@auth.route('/register', methods=['GET', 'POST'])
@limiter.limit('3 per minute')
def register():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    phone = ''
    email = None
    password = ''
    password2 = ''

    def message(key):
        return get_string(key, session.get('language', 'en'))

    if request.method == 'POST':
        phone = request.form.get('phone', '').strip()
        email = request.form.get('email', '').strip().lower() or None
        password = request.form.get('password', '')
        password2 = request.form.get('password2', '')

        # Validate required fields (progressive: only phone + password)
        if not phone or not password:
            flash(message('invite_required'), 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Validate phone format
        is_valid, normalized_phone, phone_error = validate_ethiopian_phone(phone)
        if not is_valid:
            flash(message('reg_invalid_phone') if session.get('language') == 'am' else phone_error, 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Validate password
        if password != password2:
            flash(message('invite_match_bad'), 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': normalized_phone or phone,
                    'email': request.form.get('email', ''),
                },
            ), 400
        from payroll_engine.password_policy import check_password_strength

        is_strong, pw_error = check_password_strength(password)
        if not is_strong:
            basic_errors = {
                'Password must be at least 8 characters.': 'invite_password_short',
                'Password is too long (max 128 characters).': 'invite_password_long',
                'Password must contain at least one uppercase letter.': 'invite_password_upper',
                'Password must contain at least one lowercase letter.': 'invite_password_lower',
                'Password must contain at least one digit.': 'invite_password_digit',
                'Password must contain at least one symbol (e.g. @#$%!&*).': 'invite_password_symbol',
            }
            localized = message(basic_errors.get(pw_error, 'invite_password_predictable'))
            flash(localized if session.get('language') == 'am' else pw_error, 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': normalized_phone or phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Check duplicate phone
        if User.query.filter(User.phone.in_((normalized_phone, '0' + normalized_phone))).first():
            flash(message('reg_duplicate_phone'), 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': normalized_phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Check duplicate email (if provided)
        if email and User.query.filter_by(email=email).first():
            flash(message('reg_duplicate_email'), 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': normalized_phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Create user with progressive profiling flag
        # (must_complete_profile=True until name + company are set)
        user = User(
            email=email,
            phone=normalized_phone,
            company_id=None,
            role='owner',
            must_complete_profile=True,
        )
        user.set_password(password)

        # Apply referral code if present
        referral_code = session.pop('referral_code', None)
        if referral_code:
            referrer = User.query.filter_by(referral_code=referral_code).first()
            if referrer:
                user.referred_by = referrer.id

        try:
            db.session.add(user)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception('Failed to create user: %s', e)
            # Log the user object state for debugging
            current_app.logger.error(
                'Register failed: phone=%s email=%s role=%s company_id=%s must_complete_profile=%s '
                'pw_set=%s created_at=%s first_name=%s',
                normalized_phone,
                email,
                user.role,
                user.company_id,
                user.must_complete_profile,
                bool(user.password_hash),
                user.created_at,
                user.first_name,
            )
            err_msg = str(e).lower()
            if 'unique' in err_msg or 'duplicate' in err_msg:
                if 'phone' in err_msg:
                    flash('This phone number is already registered. Try logging in instead.', 'danger')
                elif 'email' in err_msg:
                    flash('This email is already registered. Try logging in instead.', 'danger')
                else:
                    flash('This account already exists. Try logging in instead.', 'danger')
            elif 'null' in err_msg or 'not-null' in err_msg:
                # Try to extract the column name from the error
                column_match = re.search(r'column "([^"]+)"', str(e))
                column_name = column_match.group(1) if column_match else 'unknown'
                current_app.logger.error('NOT NULL violation on column: %s', column_name)
                flash(f'Account creation failed. Please contact support. (ref: notnull-{column_name})', 'danger')
            else:
                err_type = type(e).__name__
                flash(f'Account creation failed ({err_type}). Please try again or contact support.', 'danger')
            return render_template(
                'auth/register.html',
                form_data={
                    'phone': normalized_phone,
                    'email': request.form.get('email', ''),
                },
            ), 400

        # Auto-login the new user and route to profile setup
        _establish_session(user)

        flash('Account created! Let&apos;s set up your profile.', 'success')
        return redirect(url_for('auth.setup_profile'))
    return render_template('auth/register.html', form_data=None)


@auth.route('/setup-profile', methods=['GET', 'POST'])
@login_required
def setup_profile():
    """Step 2 of progressive profiling: collect name + company name.

    The user has just registered (or hasn't completed their profile yet)
    and is signed in but `must_complete_profile=True`. This route
    collects the remaining fields and clears the flag.
    """
    if not current_user.must_complete_profile:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        first_name = request.form.get('first_name', '').strip()
        middle_name = request.form.get('middle_name', '').strip()
        last_name = request.form.get('last_name', '').strip()
        company_name = request.form.get('company_name', '').strip()

        # Validate required fields
        if not first_name or not middle_name:
            flash(get_string('profile_names_required', session.get('language', 'en')), 'danger')
            return render_template(
                'auth/setup_profile.html',
                form_data={
                    'first_name': first_name,
                    'middle_name': middle_name,
                    'last_name': last_name,
                    'company_name': company_name,
                },
            ), 400

        if not company_name:
            flash('Company name is required.', 'danger')
            return render_template(
                'auth/setup_profile.html',
                form_data={
                    'first_name': first_name,
                    'middle_name': middle_name,
                    'last_name': last_name,
                    'company_name': company_name,
                },
            ), 400

        # Check for duplicate company name
        existing_company = Company.query.filter_by(name=company_name).first()
        if existing_company:
            flash('A company with that name already exists. Please choose a different name.', 'danger')
            return render_template(
                'auth/setup_profile.html',
                form_data={
                    'first_name': first_name,
                    'middle_name': middle_name,
                    'last_name': last_name,
                    'company_name': company_name,
                },
            ), 400

        # Create company and link to user
        company = Company(name=company_name)
        from payroll_engine.billing import TRIAL_DAYS

        company.trial_ends_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=TRIAL_DAYS)
        db.session.add(company)
        db.session.flush()
        from payroll_engine.catalog import seed_company_catalog

        seed_company_catalog(company.id, commit=False)

        current_user.first_name = first_name
        current_user.middle_name = middle_name
        current_user.last_name = last_name
        current_user.company_id = company.id
        current_user.must_complete_profile = False
        from payroll_engine.shared import get_or_create_company_membership

        get_or_create_company_membership(current_user, company.id)

        try:
            db.session.commit()
            db.session.refresh(current_user)
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception('Failed to setup profile: %s', e)
            # Capture in Sentry with onboarding context
            try:
                import sentry_sdk

                sentry_sdk.capture_exception(e)
                sentry_sdk.set_tag('onboarding_step', 'setup_profile')
                sentry_sdk.set_tag('company_name_attempt', company_name)
            except Exception:
                pass
            flash('Profile setup failed. Please try again.', 'danger')
            return render_template(
                'auth/setup_profile.html',
                form_data={
                    'first_name': first_name,
                    'middle_name': middle_name,
                    'last_name': last_name,
                    'company_name': company_name,
                },
            ), 400

        flash('Profile complete! Welcome to EthioPayroll.', 'success')
        return redirect(url_for('main.index'))

    return render_template('auth/setup_profile.html', form_data=None)


@auth.route('/setup-profile/skip', methods=['GET', 'POST'])
@login_required
def setup_profile_skip():
    """Skip profile setup for now — user can fill it in later from settings.

    The `must_complete_profile` flag stays True so a banner can prompt
    them later, but we don't force-redirect to this page anymore.
    """
    current_user.must_complete_profile = False
    db.session.commit()
    flash('You can complete your profile anytime from your account settings.', 'info')
    return redirect(url_for('main.index'))


@auth.before_request
def setup_profile_required():
    """Redirect users with `must_complete_profile=True` to /auth/setup-profile
    unless they're already on that page or the skip endpoint.
    """
    if not current_user.is_authenticated:
        return None
    if not getattr(current_user, 'must_complete_profile', False):
        return None
    # Allow access to setup-profile, logout, and static assets
    allowed = (
        '/auth/setup-profile',
        '/auth/logout',
        '/static/',
    )
    from flask import request as _req

    path = _req.path
    if any(path.startswith(p) for p in allowed):
        return None
    return redirect(url_for('auth.setup_profile'))


@auth.route('/google/login')
def google_login():
    """Initiate Google OAuth login."""
    google = _get_google_oauth()
    if not google:
        flash('Google sign-in is not configured.', 'danger')
        return redirect(url_for('auth.login'))
    redirect_uri = url_for('auth.google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)


@auth.route('/google/callback')
def google_callback():
    """Handle Google OAuth callback."""
    google = _get_google_oauth()
    if not google:
        flash('Google sign-in is not configured.', 'danger')
        return redirect(url_for('auth.login'))

    try:
        google.authorize_access_token()
    except Exception as e:
        current_app.logger.error('Google OAuth error: %s', e)
        flash('Google sign-in failed. Please try again.', 'danger')
        return redirect(url_for('auth.login'))

    resp = google.get('userinfo')
    if resp.status_code != 200:
        flash('Could not get user info from Google.', 'danger')
        return redirect(url_for('auth.login'))

    user_info = resp.json()
    email = user_info.get('email', '').lower()
    google_name = user_info.get('name', '')

    if not email:
        flash('Google account has no email. Please use phone login.', 'danger')
        return redirect(url_for('auth.login'))

    # Find existing user by email
    user = User.query.filter_by(email=email).first()

    if user:
        next_page = safe_redirect_target(request.args.get('next'))
        if user.mfa_enabled:
            _queue_login_mfa(user, next_page=next_page)
            db.session.commit()
            flash('Enter the 6-digit code from your authenticator app to finish signing in.', 'info')
            return redirect(url_for('auth.mfa_verify'))
        # Existing user — log them in
        _establish_session(user)
        flash('Welcome back!', 'success')
        return redirect(next_page)

    # New user — store Google info in session and redirect to complete registration
    session['google_email'] = email
    session['google_name'] = google_name
    return redirect(url_for('auth.google_register'))


@auth.route('/google/register', methods=['GET', 'POST'])
def google_register():
    """Complete registration for Google OAuth users."""
    email = session.get('google_email')
    google_name = session.get('google_name')

    if not email:
        flash('Session expired. Please try Google sign-in again.', 'danger')
        return redirect(url_for('auth.login'))

    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        phone = request.form.get('phone', '').strip()
        company_name = request.form.get('company_name', '').strip()

        if not phone or not company_name:
            flash('Phone and company name are required.', 'danger')
            return redirect(url_for('auth.google_register'))

        is_valid, normalized_phone, phone_error = validate_ethiopian_phone(phone)
        if not is_valid:
            flash(phone_error, 'danger')
            return redirect(url_for('auth.google_register'))

        if User.query.filter(User.phone.in_((normalized_phone, '0' + normalized_phone))).first():
            flash('Phone number already registered.', 'danger')
            return redirect(url_for('auth.google_register'))

        existing_company = Company.query.filter_by(name=company_name).first()
        if existing_company:
            flash('A company with that name already exists.', 'danger')
            return redirect(url_for('auth.google_register'))

        company = Company(name=company_name)
        db.session.add(company)
        db.session.flush()
        from payroll_engine.catalog import seed_company_catalog

        seed_company_catalog(company.id, commit=False)
        db.session.commit()

        user = User(
            email=email,
            phone=normalized_phone,
            company_id=company.id,
            role='owner',
            must_change_password=True,  # Force password change on first login
        )
        user.set_password(User._generate_temp_password())
        db.session.add(user)
        db.session.flush()
        from payroll_engine.shared import get_or_create_company_membership

        get_or_create_company_membership(user, company.id)
        db.session.commit()

        # Clear session
        session.pop('google_email', None)
        session.pop('google_name', None)

        _establish_session(user)
        session[_SKIP_CURRENT_PASSWORD_KEY] = True
        flash('Account created with Google! Please set your password.', 'success')
        return redirect(url_for('auth.change_password'))

    return render_template(
        'auth/google_register.html',
        email=email,
        google_name=google_name,
    )


# --- Password Reset (3-step flow: forgot → verify → new) ---


@auth.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit('3 per minute')
def forgot_password():
    """Show the support path until secure reset-code delivery is configured."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        session.pop('reset_identity', None)
        return render_template('auth/forgot_password.html', recovery_unavailable=True)

    return render_template('auth/forgot_password.html', recovery_unavailable=False)


@auth.route('/reset-password/verify', methods=['GET', 'POST'])
@limiter.limit('5 per minute')
def reset_password_verify():
    """Step 2 of password recovery: enter the 6-digit code.
    Identity is preserved in session — no re-typing needed."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    identity = session.get('reset_identity')
    if not identity:
        flash('Please start the password reset from the beginning.', 'danger')
        return redirect(url_for('auth.forgot_password'))

    if request.method == 'POST':
        token = request.form.get('token', '').strip()
        if not token:
            flash('Please enter the 6-digit code we sent.', 'danger')
            return redirect(url_for('auth.reset_password_verify'))

        # Brute-force protection
        if identity.get('code_attempts', 0) >= 5:
            session.pop('reset_identity', None)
            flash('Too many attempts. Please start over.', 'danger')
            return redirect(url_for('auth.forgot_password'))

        if identity['type'] == 'phone':
            user = _phone_user(identity['value'])
        else:
            user = User.query.filter_by(email=identity['value']).first()

        if not user or not user.verify_reset_token(token):
            identity['code_attempts'] = identity.get('code_attempts', 0) + 1
            session['reset_identity'] = identity
            flash('Invalid or expired code. Please try again.', 'danger')
            return redirect(url_for('auth.reset_password_verify'))

        # Code accepted — mark verified, proceed to password step
        identity['verified'] = True
        session['reset_identity'] = identity
        flash('Code verified. Now set your new password.', 'success')
        return redirect(url_for('auth.reset_password_new'))

    return render_template(
        'auth/reset_password_verify.html',
        identity_type=identity['type'],
        masked_value=_mask_identity(identity['type'], identity['value']),
    )


@auth.route('/reset-password/new', methods=['GET', 'POST'])
@limiter.limit('5 per minute')
def reset_password_new():
    """Step 3 of password recovery: set the new password.
    Identity is already in session — only password fields are shown."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    identity = session.get('reset_identity')
    if not identity or not identity.get('verified'):
        flash('Please verify your identity first.', 'danger')
        return redirect(url_for('auth.forgot_password'))

    if request.method == 'POST':
        password = request.form.get('password', '')
        password2 = request.form.get('password2', '')

        if not password:
            flash('Please enter a new password.', 'danger')
            return redirect(url_for('auth.reset_password_new'))

        if password != password2:
            flash('Passwords do not match.', 'danger')
            return redirect(url_for('auth.reset_password_new'))

        from payroll_engine.password_policy import check_password_strength

        is_strong, pw_error = check_password_strength(password)
        if not is_strong:
            flash(pw_error, 'danger')
            return redirect(url_for('auth.reset_password_new'))

        # Look up user by the preserved identity
        if identity['type'] == 'phone':
            user = _phone_user(identity['value'])
        else:
            user = User.query.filter_by(email=identity['value']).first()

        if not user:
            session.pop('reset_identity', None)
            flash('Account not found. Please start over.', 'danger')
            return redirect(url_for('auth.forgot_password'))

        try:
            user.set_password(password)
            user.clear_reset_token()
            user.must_change_password = False
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception('Failed to reset password: %s', e)
            flash('Password reset failed. Please try again.', 'danger')
            return redirect(url_for('auth.reset_password_new'))

        # Auto-login the user with the new password
        session.pop('reset_identity', None)
        if user.mfa_enabled:
            _queue_login_mfa(user)
            flash(
                'Password reset successfully. Enter the 6-digit code from your authenticator app to sign in.',
                'success',
            )
            return redirect(url_for('auth.mfa_verify'))
        _establish_session(user)

        flash('Password reset successfully. You are now signed in.', 'success')
        return redirect(url_for('main.index'))

    return render_template(
        'auth/reset_password_new.html',
        identity_type=identity['type'],
        masked_value=_mask_identity(identity['type'], identity['value']),
    )


def _mask_identity(identity_type: str, value: str) -> str:
    """Mask an identity value for display (e.g., +251 91***567)."""
    if identity_type == 'phone':
        if len(value) >= 9:
            return '+251 ' + value[:2] + '***' + value[-3:]
        return '+251 ' + value
    # email
    if '@' in value:
        local, domain = value.split('@', 1)
        if len(local) <= 2:
            masked_local = local[0] + '***'
        else:
            masked_local = local[:2] + '***' + local[-1:]
        return f'{masked_local}@{domain}'
    return value


# Backward-compat: old /reset-password URL redirects to the new flow
@auth.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    """Legacy single-step reset — redirects users to the new 3-step flow."""
    return redirect(url_for('auth.forgot_password'))


# --- MFA / TOTP Setup ---


@auth.route('/mfa/setup', methods=['GET', 'POST'])
@login_required
def mfa_setup():
    """Set up TOTP-based MFA."""
    if current_user.mfa_enabled:
        flash('MFA is already enabled.', 'info')
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        code = request.form.get('code', '').strip()
        if not code:
            flash('Please enter the 6-digit code from your authenticator app.', 'danger')
            return redirect(url_for('auth.mfa_setup'))

        # During setup, verify directly against the secret (not via verify_totp which bypasses when mfa_enabled=False)
        import pyotp

        totp = pyotp.TOTP(current_user.totp_secret)
        if totp.verify(code, valid_window=1):
            current_user.enable_mfa()
            db.session.commit()
            flash('MFA enabled successfully!', 'success')
            return redirect(url_for('main.index'))
        else:
            flash('Invalid code. Please try again.', 'danger')
            return redirect(url_for('auth.mfa_setup'))

    # Generate secret if not already set
    if not current_user.totp_secret:
        current_user.generate_totp_secret()
        db.session.commit()

    uri = current_user.get_totp_uri()
    return render_template(
        'auth/mfa_setup.html',
        uri=uri,
        secret=current_user.totp_secret,
        qr_data_uri=_totp_qr_data_uri(uri),
    )


def _verify_pending_login_mfa(pending):
    """Complete a password login that is waiting on a second factor."""
    try:
        user_id = int(pending.get('user_id'))
        version = int(pending.get('session_version', 0))
    except (TypeError, ValueError):
        session.pop(_PENDING_MFA_KEY, None)
        flash('Sign-in session expired. Please log in again.', 'danger')
        return redirect(url_for('auth.login'))

    user = db.session.get(User, user_id)
    if not user or not user.mfa_enabled or (user.session_version or 0) != version:
        session.pop(_PENDING_MFA_KEY, None)
        flash('Sign-in session expired. Please log in again.', 'danger')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        code = request.form.get('code', '').strip()
        if code and user.verify_totp(code):
            session.pop(_PENDING_MFA_KEY, None)
            _establish_session(user, remember=bool(pending.get('remember')))
            audit_method = pending.get('audit_method')
            if audit_method:
                _record_login_success(user, audit_method)
            if user.must_change_password:
                flash('Please set a new password to continue. Your temporary password needs to be changed.', 'warning')
                return redirect(url_for('auth.change_password'))
            next_page = safe_redirect_target(pending.get('next'))
            flash(f'Welcome back! Logged in as {user.phone or user.email}.', 'success')
            return redirect(next_page)
        flash('Invalid authentication code. Please check your authenticator app and try again.', 'danger')

    return render_template('auth/mfa_verify.html', next_url=pending.get('next', ''))


@auth.route('/mfa/verify', methods=['GET', 'POST'])
def mfa_verify():
    """Verify TOTP code for a pending login or before a sensitive action."""
    pending = session.get(_PENDING_MFA_KEY)
    if pending and not current_user.is_authenticated:
        return _verify_pending_login_mfa(pending)
    if not current_user.is_authenticated:
        flash('Please log in to continue.', 'danger')
        return redirect(url_for('auth.login'))

    next_url = request.args.get('next', '') or request.form.get('next', '')

    if request.method == 'POST':
        code = request.form.get('code', '').strip()
        if current_user.verify_totp(code):
            # Mark MFA as verified for this session
            session['mfa_verified'] = True
            if next_url:
                return redirect(safe_redirect_target(next_url))
            return redirect(url_for('main.index'))
        else:
            flash('Invalid authentication code. Please check your authenticator app and try again.', 'danger')

    return render_template('auth/mfa_verify.html', next_url=next_url)


@auth.route('/mfa/disable', methods=['POST'])
@login_required
def mfa_disable():
    """Disable MFA (requires current TOTP code)."""
    code = request.form.get('code', '').strip()
    if not current_user.verify_totp(code):
        flash('Invalid code. MFA was not disabled.', 'danger')
        return redirect(url_for('main.index'))
    current_user.disable_mfa()
    db.session.commit()
    flash('MFA disabled.', 'info')
    return redirect(url_for('main.index'))
