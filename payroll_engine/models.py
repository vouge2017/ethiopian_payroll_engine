import os
import re
import secrets
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
# Encryption key for sensitive fields (bank_account, tin, fayda_fin)
# In production: set DB_ENCRYPTION_KEY env var (32-byte hex or base64).
# Losing this key makes all encrypted fields unrecoverable — store it in a
# secret manager and keep an offline escrow copy.
# In dev/test: falls back to a deterministic key (NOT secure).
import logging as _logging

from payroll_engine import constants as _constants
from payroll_engine import db

_ENCRYPTION_KEY = os.environ.get('DB_ENCRYPTION_KEY')
_IS_PRODUCTION = os.environ.get('FLASK_ENV') == 'production'

# Hard-fail ONLY in production; warn loudly everywhere else so CI, tests,
# and local development are never blocked by missing local env vars.
if not _ENCRYPTION_KEY:
    raise RuntimeError(
        'DB_ENCRYPTION_KEY environment variable is required in all environments. '
        'Set it to a 32-byte hex or base64 string.'
    )

try:
    from sqlalchemy_utils import EncryptedType
    from sqlalchemy_utils.types.encrypted.encrypted_type import AesEngine

    _HAS_ENCRYPTION = True
except ImportError as exc:
    if _IS_PRODUCTION:
        raise RuntimeError(
            'sqlalchemy-utils is required for database encryption in production. '
            'Install it with: pip install sqlalchemy-utils'
        ) from exc
    _HAS_ENCRYPTION = False
    _logging.getLogger('payroll_engine').warning(
        'sqlalchemy-utils not installed — sensitive columns will be PLAINTEXT. Install it before storing real data.'
    )


def validate_ethiopian_phone(phone: str) -> tuple:
    """
    Validate an Ethiopian phone number.

    Strict rules (2026-09 hardening):
    - National format is EXACTLY 9 digits, starting with 7 or 9.
      Examples: 911234567, 711234567
    - International format is +251 followed by 9 digits (no leading 0).
      Examples: +251911234567, +251711234567
    - Leading 0 (e.g., 0911234567) is NOT accepted — type the 9-digit
      form. The frontend's phone-input.js strips the leading 0.
    - Reject anything with more or fewer than 9 national digits.
    - Reject any prefix other than +251.
    - Spaces and dashes are stripped before validation.

    Returns:
        (is_valid, normalized, error_message)
        normalized is the 9-digit national form (e.g. '911234567'),
        or None if invalid.
    """
    if not phone:
        return False, None, 'Phone number is required.'

    # Strip whitespace, dashes, parentheses
    cleaned = re.sub(r'[\s\-\(\)]', '', phone)

    # International format: +251 followed by exactly 9 digits, first 7 or 9
    m = re.match(r'^\+251(7\d{8}|9\d{8})$', cleaned)
    if m:
        return True, m.group(1), None

    # National format: exactly 9 digits, first must be 7 or 9
    m = re.match(r'^(7\d{8}|9\d{8})$', cleaned)
    if m:
        return True, m.group(1), None

    # Helpful errors by failure mode
    if cleaned.startswith('+251'):
        return False, None, ('After +251 the number must be exactly 9 digits starting with 7 or 9.')
    if cleaned.startswith('0'):
        return (
            False,
            None,
            (
                'Do not include the leading 0. Type the 9 digits that follow the '
                'country code, e.g. 911234567 (not 0911234567).'
            ),
        )
    if cleaned.startswith('+'):
        return (
            False,
            None,
            (
                'Only +251 is supported in Ethiopia. Select Ethiopia in the flag '
                'dropdown or enter the 9-digit national number.'
            ),
        )
    if re.match(r'^\d+$', cleaned):
        if len(cleaned) > 9:
            return False, None, (f'Too many digits: {len(cleaned)}. Enter exactly 9 digits starting with 7 or 9.')
        if len(cleaned) < 9:
            return False, None, (f'Too few digits: {len(cleaned)}. Enter exactly 9 digits starting with 7 or 9.')
        return False, None, ('Ethiopian mobile numbers must start with 7 or 9.')
    return False, None, ('Invalid phone format. Enter 9 digits starting with 7 or 9, or +251 followed by 9 digits.')


def validate_fayda_fin(fin: str) -> tuple:
    """Validate a Fayda Digital Identification Number (FIN).

    Fayda FIN is a 12-digit number issued by Ethiopia's National ID Program (NIDP).
    Format: exactly 12 numeric digits.

    Args:
        fin: The FIN string to validate

    Returns:
        (is_valid, normalized_fin, error_message)
        - is_valid: True if valid
        - normalized_fin: Cleaned 12-digit string (or None if invalid)
        - error_message: Human-readable error (or None if valid)
    """
    if not fin:
        return False, None, 'Fayda FIN cannot be empty.'

    cleaned = re.sub(r'[\s\-]', '', fin.strip())

    if not cleaned.isdigit():
        return False, None, 'Fayda FIN must contain only digits.'

    if len(cleaned) != 12:
        return False, None, f'Fayda FIN must be exactly 12 digits. Got {len(cleaned)}.'

    return True, cleaned, None


# ---------------------------------------------------------------------------
# Structural tenant isolation
# ---------------------------------------------------------------------------


class TenantQuery(db.Query):
    """
    Custom query class that enforces company_id filtering.

    Any terminal operation (.all, .first, .count, .one, etc.) on a
    tenant-scoped model will raise RuntimeError if company_id has not
    been filtered — making it structurally impossible to leak
    cross-tenant data through a forgotten .filter_by().
    """

    _tenant_scoped_models = set()
    _thread_local = threading.local()

    # ---- terminal operations that actually fetch data ----

    def all(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().all(*args, **kwargs)

    def first(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().first(*args, **kwargs)

    def one(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().one(*args, **kwargs)

    def one_or_none(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().one_or_none(*args, **kwargs)

    def count(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().count(*args, **kwargs)

    def exists(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().exists(*args, **kwargs)

    def scalar(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().scalar(*args, **kwargs)

    def get(self, ident, *args, **kwargs):
        """PK fetch — same structural guard as terminal operations.

        Bugfix 2026-08: .get() previously bypassed the company_id check,
        letting Model.query.get(pk) return another tenant's row.
        """
        self._check_tenant_scope()
        return super().get(ident, *args, **kwargs)

    def get_or_404(self, ident, *args, **kwargs):
        self._check_tenant_scope()
        return super().get_or_404(ident, *args, **kwargs)

    def paginate(self, *args, **kwargs):
        self._check_tenant_scope()
        return super().paginate(*args, **kwargs)

    def _check_tenant_scope(self):
        """Raise if this is a tenant-scoped model and company_id is not filtered."""
        # Determine which model this query targets
        model = None
        try:
            descs = self.column_descriptions
            if descs:
                model = descs[0].get('entity') or descs[0].get('type')
        except Exception:
            pass

        if model is None or model not in self._tenant_scoped_models:
            return

        # Check if there's an active tenant context (for background tasks)
        ctx = getattr(self._thread_local, 'tenant_company_id', None)
        if ctx is not None:
            # Background task has set context — allow the query
            return

        # Walk the query's where clause looking for company_id
        has_company_filter = False
        if self.whereclause is not None:
            has_company_filter = self._clause_has_column(self.whereclause, 'company_id')

        if not has_company_filter:
            raise RuntimeError(
                f'TENANT ISOLATION VIOLATION: Query on {model.__name__} '
                f'has no company_id filter. '
                f'Use .filter_by(company_id=...) or '
                f'TenantQuery.set_tenant_context(company_id) '
                f'for background tasks.'
            )

    @staticmethod
    def _clause_has_column(clause, column_name):
        """Recursively check if a SQL clause references a column name."""
        if hasattr(clause, 'left') and hasattr(clause.left, 'name') and clause.left.name == column_name:
            return True
        if hasattr(clause, 'clauses'):
            for sub in clause.clauses:
                if TenantQuery._clause_has_column(sub, column_name):
                    return True
        return bool(hasattr(clause, 'element') and TenantQuery._clause_has_column(clause.element, column_name))

    @classmethod
    def register_model(cls, model_class):
        """Register a model as tenant-scoped."""
        cls._tenant_scoped_models.add(model_class)

    @classmethod
    def set_tenant_context(cls, company_id):
        """Set tenant context for background tasks (Celery workers)."""
        cls._thread_local.tenant_company_id = company_id

    @classmethod
    def clear_tenant_context(cls):
        """Clear tenant context after background task completes."""
        cls._thread_local.tenant_company_id = None

    @classmethod
    def tenant_context(cls, company_id):
        """Context manager: sets tenant for background tasks."""

        class _Ctx:
            def __enter__(self):
                cls.set_tenant_context(company_id)
                return self

            def __exit__(self, *args):
                cls.clear_tenant_context()

        return _Ctx()


class SoftDeleteQuery(TenantQuery):
    """Query class that auto-filters soft-deleted records.

    Inherits TenantQuery for company_id isolation.
    Deleted records are excluded unless explicitly requested via
    with_deleted() or only_deleted().

    Usage:
        class MyModel(db.Model):
            query_class = SoftDeleteQuery
            is_deleted = db.Column(db.Boolean, default=False)

        MyModel.query.all()                    # excludes deleted
        MyModel.with_deleted().all()           # includes deleted
        MyModel.only_deleted().all()           # only deleted
        MyModel.with_deleted().get(42)         # by ID including deleted
    """

    _with_deleted = False
    _soft_delete_applied = False

    def _apply_soft_delete_filter(self):
        """Apply is_deleted=False filter if the model has the column."""
        if self._with_deleted or self._soft_delete_applied:
            return self
        try:
            ent = self._entity_from_pre_ent_zero()
            if ent is not None and hasattr(ent, 'mapper'):
                mapper = ent.mapper
                if hasattr(mapper.c, 'is_deleted'):
                    filtered = self.filter(mapper.c.is_deleted == False)
                    filtered._soft_delete_applied = True
                    return filtered
        except (AttributeError, IndexError):
            pass
        return self

    # Filters must be attached BEFORE limit/offset (SQLAlchemy forbids
    # filter() afterwards), so eager-apply them when slicing is requested.
    def limit(self, n):
        filtered = self._apply_soft_delete_filter()
        return super(SoftDeleteQuery, filtered).limit(n)

    def offset(self, n):
        filtered = self._apply_soft_delete_filter()
        return super(SoftDeleteQuery, filtered).offset(n)

    def all(self):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).all()

    def first(self):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).first()

    def one(self):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).one()

    def one_or_none(self):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).one_or_none()

    def count(self):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).count()

    def delete(self, *args, **kwargs):
        """Bulk delete bypasses soft-delete filter.

        Bulk deletes are intentional (cleanup, migration). The auto-filter
        should not silently scope them to non-deleted records only.
        """
        # Skip _apply_soft_delete_filter — go straight to TenantQuery.delete
        return TenantQuery.delete(self, *args, **kwargs)

    def paginate(self, **kwargs):
        return super(SoftDeleteQuery, self._apply_soft_delete_filter()).paginate(**kwargs)

    def with_deleted(self):
        """Return query that includes soft-deleted records."""
        q = self._clone()
        q._with_deleted = True
        return q

    def only_deleted(self):
        """Return query that only includes soft-deleted records."""
        try:
            ent = self._entity_from_pre_ent_zero()
            if ent is not None and hasattr(ent, 'mapper'):
                mapper = ent.mapper
                if hasattr(mapper.c, 'is_deleted'):
                    q = self._clone()
                    q._with_deleted = True
                    return q.filter(mapper.c.is_deleted)
        except (AttributeError, IndexError):
            pass
        return self

    def _clone(self):
        """Clone preserves _with_deleted flag."""
        q = super()._clone()
        q._with_deleted = self._with_deleted
        return q


class Company(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    address = db.Column(db.String(300), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    tin = db.Column(db.String(20), nullable=True)  # Tax Identification Number
    # Multi-country schema (2026-08): Ethiopia-only logic today, but the
    # dimension lives in the schema now so regional expansion never needs a
    # painful backfill. ISO 3166-1 alpha-2, default Ethiopia.
    country = db.Column(db.String(2), nullable=False, server_default='ET', default='ET')
    currency = db.Column(db.String(8), nullable=False, server_default='ETB', default='ETB')
    # Billing spine (2026-08): see payroll_engine/billing.py for semantics.
    plan_code = db.Column(db.String(20), nullable=False, server_default='free', default='free')
    billing_status = db.Column(db.String(20), nullable=False, server_default='trialing', default='trialing')
    trial_ends_at = db.Column(db.DateTime, nullable=True)  # NULL = grandfathered unlimited trial
    paid_until = db.Column(db.Date, nullable=True)  # active while >= today
    logo_path = db.Column(db.String(500), nullable=True)  # Path to uploaded logo
    is_demo = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    # Webhook for external integrations
    webhook_url = db.Column(db.String(500), nullable=True)
    if _HAS_ENCRYPTION:
        webhook_secret = db.Column(EncryptedType(db.String, _ENCRYPTION_KEY, AesEngine, 'pkcs5'), nullable=True)
    else:
        webhook_secret = db.Column(db.String(64), nullable=True)  # PLAINTEXT fallback — not for production

    # Report templates (JSON) — per-company column configuration
    # Structure: {"erca": {"columns": [{"key": "tin", "label": "TIN", "enabled": true, "order": 1}, ...]}}
    report_templates = db.Column(db.JSON, nullable=True)

    # Compliance deadlines (JSON) — per-company configurable deadlines
    # Structure: {
    #   "erca_filing_day": 25,         # day of month
    #   "pension_deadline_day": 10,    # day of month
    #   "disbursement_days": 5,       # days after month end
    #   "reminder_days_before": 3,    # send reminder N days before deadline
    #   "etax_region": "addis_ababa", # eTax regional template
    #   "custom_deadlines": [         # additional filing types
    #     {"name": "PSSA", "day": 10, "enabled": true}
    #   ]
    # }
    compliance_deadlines = db.Column(db.JSON, nullable=True)

    # Salary notification setting for employees (pilot: default OFF).
    # When enabled, employees receive WhatsApp/push notification on payroll approval.
    # This is opt-in during the pilot; companies can turn it on in settings.
    salary_notifications_enabled = db.Column(db.Boolean, nullable=False, server_default='0', default=False)

    # Final-settlement leave encashment daily rate (see constants.py):
    # basis 'basic_plus_regular_allowances' (default) or 'basic_only';
    # daily rate = monthly base / leave_rate_divisor (default 30).
    leave_rate_basis = db.Column(
        db.String(40),
        nullable=False,
        server_default=_constants.DEFAULT_LEAVE_RATE_BASIS,
        default=_constants.DEFAULT_LEAVE_RATE_BASIS,
    )
    leave_rate_divisor = db.Column(
        db.Integer,
        nullable=False,
        server_default=str(_constants.DEFAULT_LEAVE_RATE_DIVISOR),
        default=_constants.DEFAULT_LEAVE_RATE_DIVISOR,
    )
    # When (UTC) and by which user the company confirmed its leave-pay basis
    # and divisor. NULL = not confirmed: settlements with leave encashment > 0
    # cannot be finalized (Labour Proc. 1156/2019 Arts 53, 77). Cleared when
    # the basis or divisor changes without a fresh confirmation. The user id
    # is a plain integer (no FK) to avoid a company <-> user FK cycle; the
    # audit log records the same user.
    leave_rate_confirmed_at = db.Column(db.DateTime, nullable=True)
    leave_rate_confirmed_by = db.Column(db.Integer, nullable=True)

    __table_args__ = (
        db.CheckConstraint(
            "leave_rate_basis IN ('basic_plus_regular_allowances', 'basic_only')",
            name='ck_company_leave_rate_basis',
        ),
        db.CheckConstraint(
            'leave_rate_divisor BETWEEN 1 AND 31',
            name='ck_company_leave_rate_divisor',
        ),
    )

    # Relationships
    users = db.relationship('User', backref='company', lazy=True)
    employees = db.relationship('Employee', backref='company', lazy=True)
    payroll_runs = db.relationship('PayrollRun', backref='company', lazy=True)

    def __repr__(self):
        return f'<Company {self.name}>'


class UserCompany(db.Model):
    """Association between users and companies with role.

    Enables multi-company for accountants:
    - One user can belong to multiple companies
    - Each membership has a role (owner, accountant, employee)
    - Membership discovery must filter by user_id before company selection
    - Company administration must filter by company_id and verify membership
    """

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='employee')  # owner, accountant, employee
    can_edit_salary = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    user = db.relationship('User', backref=db.backref('user_companies', lazy=True))
    company = db.relationship('Company', backref=db.backref('user_companies', lazy=True))

    __table_args__ = (db.UniqueConstraint('user_id', 'company_id', name='uq_user_company'),)

    def __repr__(self):
        return f'<UserCompany user={self.user_id} company={self.company_id} role={self.role}>'


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=True)  # Optional — phone is primary
    phone = db.Column(db.String(20), unique=True, nullable=True)  # 9XXXXXXXX format
    password_hash = db.Column(db.String(255), nullable=False)
    # Bumped whenever the password changes so load_user can reject sessions
    # (and remember-me cookies) issued before the change.
    session_version = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    role = db.Column(db.String(20), nullable=False, default='owner')  # owner, accountant, employee
    # Platform operator flag (2026-08): grants access to /platform/* routes
    # (payment reconciliation across tenants). Never set from public signup.
    is_platform_admin = db.Column(db.Boolean, nullable=False, server_default='0', default=False)
    company_id = db.Column(
        db.Integer, db.ForeignKey('company.id', ondelete='SET NULL'), nullable=True
    )  # Null until user creates/joins a company
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    # Progressive profiling (2026-09): True after register until name/company
    # are filled in on /auth/setup-profile. The setup_profile_required hook
    # redirects to that page when True.
    must_complete_profile = db.Column(db.Boolean, default=False, nullable=False)
    # User's display name (collected in step 2 of progressive profiling)
    first_name = db.Column(db.String(50), nullable=True)
    middle_name = db.Column(db.String(50), nullable=True)
    last_name = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    # Password reset tokens
    reset_token_hash = db.Column(db.String(64), nullable=True)
    reset_token_expires = db.Column(db.DateTime, nullable=True)
    # MFA / TOTP
    totp_secret = db.Column(db.String(32), nullable=True)
    mfa_enabled = db.Column(db.Boolean, default=False, nullable=False)
    # Referral program
    referral_code = db.Column(db.String(20), unique=True, nullable=True)
    referred_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        self.session_version = (self.session_version or 0) + 1

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @staticmethod
    def _generate_temp_password():
        """Generate a cryptographically random temporary password."""
        import secrets
        import string

        alphabet = string.ascii_letters + string.digits
        return ''.join(secrets.choice(alphabet) for _ in range(16))

    def generate_reset_token(self) -> str:
        """Generate a password reset token. Returns the raw token (show to user).
        Stores only the SHA-256 hash in the database.
        """
        import hashlib
        import secrets

        token = secrets.token_urlsafe(32)
        self.reset_token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.reset_token_expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
        return token

    def verify_reset_token(self, token: str) -> bool:
        """Verify a reset token against the stored hash. Returns True if valid."""
        import hashlib

        if not self.reset_token_hash or not self.reset_token_expires:
            return False
        if datetime.now(UTC).replace(tzinfo=None) > self.reset_token_expires:
            return False
        expected = hashlib.sha256(token.encode()).hexdigest()
        return secrets.compare_digest(expected, self.reset_token_hash)

    def clear_reset_token(self):
        """Invalidate the reset token after use."""
        self.reset_token_hash = None
        self.reset_token_expires = None

    def generate_totp_secret(self) -> str:
        """Generate a new TOTP secret and store it. Returns the secret."""
        import pyotp

        secret = pyotp.random_base32()
        self.totp_secret = secret
        return secret

    def get_totp_uri(self, issuer: str = 'EthioPayroll') -> str:
        """Get the TOTP provisioning URI for QR code generation."""
        import pyotp

        if not self.totp_secret:
            return ''
        totp = pyotp.TOTP(self.totp_secret)
        identifier = self.phone or self.email or f'user-{self.id}'
        return totp.provisioning_uri(name=identifier, issuer_name=issuer)

    def verify_totp(self, code: str) -> bool:
        """Verify a TOTP code. Returns True if valid."""
        import pyotp

        if not self.totp_secret or not self.mfa_enabled:
            return True  # MFA not enabled — always pass
        totp = pyotp.TOTP(self.totp_secret)
        return totp.verify(code, valid_window=1)

    def enable_mfa(self):
        """Enable MFA after verifying the first code."""
        self.mfa_enabled = True

    def disable_mfa(self):
        """Disable MFA and clear the secret."""
        self.mfa_enabled = False
        self.totp_secret = None

    def get_role_for_company(self, company_id):
        """Get user's role for a specific company."""
        if company_id is None:
            return None
        uc = UserCompany.query.filter_by(user_id=self.id, company_id=company_id).first()
        if uc is not None:
            return uc.role
        # The legacy role belongs only to the user's default company. A stale
        # active-company session must not retain access after membership removal.
        return self.role if self.company_id == company_id else None

    def can_access_company(self, company_id):
        """Check if user can access a specific company."""
        if company_id is None:
            return False
        if self.company_id == company_id:
            return True
        return UserCompany.query.filter_by(user_id=self.id, company_id=company_id).first() is not None

    @property
    def companies(self):
        """List of companies this user can access."""
        own = [self.company] if self.company is not None else []
        # Set tenant context so TenantQuery allows the cross-company
        # UserCompany relationship load (user_companies spans companies)
        TenantQuery.set_tenant_context(self.company_id)
        try:
            extra = [uc.company for uc in self.user_companies]
        finally:
            TenantQuery.clear_tenant_context()
        # Deduplicate
        seen = set()
        result = []
        for c in own + extra:
            if c is not None and c.id not in seen:
                seen.add(c.id)
                result.append(c)
        return result

    def __repr__(self):
        return f'<User {self.phone or self.email}>'


class ApiKey(db.Model):
    """API key for programmatic access. Token shown once at creation."""

    __tablename__ = 'api_key'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    name = db.Column(db.String(100), nullable=True)  # e.g. 'CI pipeline', 'Mobile app'
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    last_used_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship('User', backref=db.backref('api_keys', lazy='dynamic'))
    company = db.relationship('Company', backref=db.backref('api_keys', lazy='dynamic'))

    @staticmethod
    def generate_token():
        """Generate a random API token. Returns the raw token (show once)."""
        import secrets

        return f'ep_{secrets.token_urlsafe(32)}'

    @staticmethod
    def hash_token(token: str) -> str:
        """SHA-256 hash of the token for storage."""
        import hashlib

        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def create_for_user(cls, user, company_id, name=None):
        """Create an API key for a user. Returns (api_key, raw_token)."""
        raw_token = cls.generate_token()
        key = cls(
            user_id=user.id,
            company_id=company_id,
            token_hash=cls.hash_token(raw_token),
            name=name,
        )
        db.session.add(key)
        db.session.commit()
        return key, raw_token

    @classmethod
    def lookup(cls, raw_token):
        """Find an active API key by raw token. Returns (ApiKey, User) or (None, None)."""
        token_hash = cls.hash_token(raw_token)
        key = cls.query.filter_by(token_hash=token_hash, is_active=True).first()
        if key:
            key.last_used_at = datetime.now(UTC).replace(tzinfo=None)
            db.session.flush()  # flush, don't commit — let the request own the transaction
            return key, key.user
        return None, None

    def revoke(self):
        """Deactivate this API key."""
        self.is_active = False
        db.session.commit()

    def __repr__(self):
        return f'<ApiKey {self.name or "unnamed"} user={self.user_id}>'


class Employee(db.Model):
    query_class = SoftDeleteQuery

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.String(20), nullable=False)  # e.g., EMP001
    name = db.Column(db.String(100), nullable=False)  # Full name (backward compat)
    # Ethiopian name structure: First Name + Father's Name + Grandfather's Name
    first_name = db.Column(db.String(50), nullable=True)
    father_name = db.Column(db.String(50), nullable=True)
    grandfather_name = db.Column(db.String(50), nullable=True)
    phone = db.Column(db.String(20), nullable=True)  # Employee phone: 09XXXXXXXX
    department = db.Column(db.String(100), nullable=True)
    position = db.Column(db.String(100), nullable=True)
    start_date = db.Column(db.Date, nullable=True)  # Employment start date
    basic_salary = db.Column(db.Numeric(12, 2), nullable=False)
    allowances = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0.00'))
    employee_type = db.Column(db.String(20), nullable=False, default='monthly')  # 'monthly' or 'daily'
    daily_rate = db.Column(db.Numeric(12, 2), nullable=True)  # For daily workers
    if _HAS_ENCRYPTION:
        bank_account = db.Column(EncryptedType(db.String, _ENCRYPTION_KEY, AesEngine, 'pkcs5'), nullable=True)
        tin = db.Column(EncryptedType(db.String, _ENCRYPTION_KEY, AesEngine, 'pkcs5'), nullable=True)
        fayda_fin = db.Column(EncryptedType(db.String, _ENCRYPTION_KEY, AesEngine, 'pkcs5'), nullable=True)
    else:
        bank_account = db.Column(db.String(100), nullable=True)
        tin = db.Column(db.String(20), nullable=True)
        fayda_fin = db.Column(db.String(20), nullable=True)  # Fayda Digital ID — 12 digits
    bank_or_telebirr = db.Column(db.String(100))  # Legacy: 'telebirr:0912345678' or 'bank:cbe'
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    user_id = db.Column(
        db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True
    )  # Link to User account
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    # Soft delete — employee is deactivated, not removed
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    invite_token = db.Column(db.String(64), nullable=True, unique=True)
    invite_expires = db.Column(db.DateTime, nullable=True)
    # Employee-editable personal info
    address = db.Column(db.String(300), nullable=True)
    emergency_contact = db.Column(db.String(100), nullable=True)
    emergency_phone = db.Column(db.String(20), nullable=True)

    # employee_id is unique PER TENANT, not globally
    __table_args__ = (
        db.UniqueConstraint('company_id', 'employee_id', name='uq_employee_company_empid'),
        db.UniqueConstraint('id', 'company_id', name='uq_employee_id_company'),
        db.Index('ix_employee_company_deleted', 'company_id', 'is_deleted'),
    )

    # Relationships
    payroll_entries = db.relationship('Payslip', backref='employee', lazy=True)
    attendance_records = db.relationship('Attendance', backref='employee', lazy=True)

    @property
    def display_name(self):
        """Best available name: structured Ethiopian name or legacy full name."""
        if self.first_name:
            parts = [self.first_name]
            if self.father_name:
                parts.append(self.father_name)
            if self.grandfather_name:
                parts.append(self.grandfather_name)
            return ' '.join(parts)
        return self.name

    def set_name(self, first_name, father_name='', grandfather_name=''):
        """Set structured name and auto-populate legacy name field."""
        self.first_name = first_name.strip() or None
        self.father_name = father_name.strip() or None
        self.grandfather_name = grandfather_name.strip() or None
        self.name = self.display_name

    @property
    def gross_salary(self):
        return self.basic_salary + self.allowances

    @property
    def total_allowances(self):
        """Sum of all individual allowances (if EmployeeAllowance records exist)."""
        if self.allowance_records:
            return sum(a.amount for a in self.allowance_records if a.is_active)
        return self.allowances

    @property
    def transport_allowance(self):
        """Get transport allowance amount."""
        for a in self.allowance_records:
            if a.allowance_type == 'transport' and a.is_active:
                return a.amount
        return Decimal('0')

    @property
    def hardship_allowance(self):
        """Get hardship allowance amount."""
        for a in self.allowance_records:
            if a.allowance_type == 'hardship' and a.is_active:
                return a.amount
        return Decimal('0')

    @classmethod
    def with_deleted(cls):
        """Query that includes soft-deleted employees."""
        return cls.query.with_deleted()

    @classmethod
    def only_deleted(cls):
        """Query that only includes soft-deleted employees."""
        return cls.query.only_deleted()

    def __repr__(self):
        return f'<Employee {self.employee_id}: {self.name}>'


class EmployeeAllowance(db.Model):
    """Individual allowance records per employee.

    Enables:
    - Allowance type breakdown (transport, hardship, housing, etc.)
    - Per-type tax exemption calculation
    - Regulatory compliance (transport cap, hardship zones)
    - What-if scenario previews

    The Employee.allowances field is kept for backward compatibility.
    If EmployeeAllowance records exist, they take precedence.
    """

    query_class = TenantQuery

    # Allowance type choices
    TYPE_TRANSPORT = 'transport'
    TYPE_HARDSHIP = 'hardship'
    TYPE_HOUSING = 'housing'
    TYPE_COMMUNICATION = 'communication'
    TYPE_PER_DIEM = 'per_diem'
    TYPE_MEDICAL = 'medical'
    TYPE_FOOD = 'food'
    TYPE_EDUCATION = 'education'
    TYPE_UNIFORM = 'uniform'
    TYPE_OTHER = 'other'

    ALLOWANCE_TYPES = [
        (TYPE_TRANSPORT, 'Transport Allowance'),
        (TYPE_HARDSHIP, 'Hardship/Weather Allowance'),
        (TYPE_HOUSING, 'Housing Allowance'),
        (TYPE_COMMUNICATION, 'Communication Allowance'),
        (TYPE_PER_DIEM, 'Per Diem'),
        (TYPE_MEDICAL, 'Medical Allowance'),
        (TYPE_FOOD, 'Food & Beverage'),
        (TYPE_EDUCATION, 'Education Allowance'),
        (TYPE_UNIFORM, 'Uniform Allowance'),
        (TYPE_OTHER, 'Other Allowance'),
    ]

    # Tax treatment
    TAX_TAXABLE = 'taxable'
    TAX_EXEMPT = 'exempt'
    TAX_PARTIAL = 'partial'

    TAX_TREATMENTS = [
        (TAX_TAXABLE, 'Fully Taxable'),
        (TAX_EXEMPT, 'Fully Exempt'),
        (TAX_PARTIAL, 'Partially Exempt (with cap)'),
    ]

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)

    # What type
    allowance_type = db.Column(db.String(30), nullable=False)  # One of ALLOWANCE_TYPES keys
    custom_type_name = db.Column(db.String(100), nullable=True)  # For 'other' type

    # How much
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    calculation_basis = db.Column(db.String(20), nullable=False, default='fixed')  # fixed, percentage
    percentage_of = db.Column(db.String(20), nullable=True)  # basic_salary, gross_salary

    # Tax treatment
    tax_treatment = db.Column(db.String(20), nullable=False, default=TAX_TAXABLE)
    exempt_cap_amount = db.Column(db.Numeric(12, 2), nullable=True)  # Max exempt amount (ETB)
    exempt_cap_percent = db.Column(db.Numeric(5, 2), nullable=True)  # Max exempt as % of salary
    exempt_cap_basis = db.Column(db.String(20), nullable=True)  # basic_salary, gross_salary

    # Status
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    effective_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)

    # Regulatory reference
    regulation_reference = db.Column(db.String(200), nullable=True)  # e.g., "Directive No. 21/2001"

    # Audit
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('allowance_records', lazy=True))

    __table_args__ = (
        db.CheckConstraint("tax_treatment IN ('taxable', 'exempt', 'partial')", name='ck_allowance_tax_treatment'),
        db.CheckConstraint("calculation_basis IN ('fixed', 'percentage')", name='ck_allowance_calc_basis'),
    )

    @property
    def type_label(self):
        """Human-readable allowance type."""
        labels = dict(self.ALLOWANCE_TYPES)
        return labels.get(self.allowance_type, self.allowance_type)

    @property
    def calculated_exempt_amount(self):
        """Calculate the tax-exempt portion of this allowance."""
        from decimal import Decimal

        if self.tax_treatment == self.TAX_TAXABLE:
            return Decimal('0')
        if self.tax_treatment == self.TAX_EXEMPT:
            return self.amount
        # Partial exemption - apply cap(s). When both a flat ETB cap and a
        # percent-of-salary cap are set, the exempt part is capped by the
        # LOWER of the two (e.g. transport: lower of ETB 2,200 or 25% of basic).
        # The arithmetic is shared with the elements engine
        # (exemption_caps.lower_of_caps). A partial allowance with no cap set
        # is NOT exempt on this legacy path (the elements engine differs; see
        # PLAN.md catalog PR 3 audit).
        from payroll_engine.exemption_caps import lower_of_caps

        cap_amount = self.exempt_cap_amount
        cap_percent = self.exempt_cap_percent
        if cap_amount is None and cap_percent is None:
            return Decimal('0')
        return lower_of_caps(
            Decimal(self.amount),
            Decimal(cap_amount) if cap_amount is not None else None,
            Decimal(cap_percent) if cap_percent is not None else None,
            self._percent_cap_salary() if cap_percent is not None else Decimal('0'),
        )

    def _percent_cap_salary(self):
        """Salary the exempt_cap_percent applies to (basic_salary by default)."""
        employee = self.employee
        if employee is None:
            return Decimal('0')
        if (self.exempt_cap_basis or 'basic_salary') == 'gross_salary':
            return Decimal(employee.gross_salary or 0)
        return Decimal(employee.basic_salary or 0)

    @property
    def taxable_amount(self):
        """Calculate the taxable portion of this allowance."""
        return self.amount - self.calculated_exempt_amount

    def __repr__(self):
        return f'<EmployeeAllowance {self.allowance_type} {self.amount} for employee {self.employee_id}>'


class ApprovalIdempotency(db.Model):
    """A successful approval key, committed with the payroll effects."""

    query_class = TenantQuery
    __tablename__ = 'approval_idempotency'
    __table_args__ = (db.UniqueConstraint('company_id', 'key_digest', name='uq_approval_idempotency_company_key'),)

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey('payroll_run.id', ondelete='CASCADE'), nullable=False)
    reviewed_version = db.Column(db.Integer, nullable=True)
    key_digest = db.Column(db.String(64), nullable=False)
    payload_digest = db.Column(db.String(64), nullable=False)


class PayrollRun(db.Model):
    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    reference = db.Column(db.String(20), nullable=True)  # e.g., PR-2026-07-001
    period = db.Column(db.String(7), nullable=True)  # Ethiopian period e.g. '2018-10' (Sene 2018)
    run_date = db.Column(db.Date, nullable=False, default=lambda: datetime.now(UTC))
    # Lifecycle: draft → review → pending_approval → processing → completed → locked / failed
    status = db.Column(db.String(20), nullable=False, default='draft')
    source = db.Column(db.String(20), nullable=False, default='upload')  # 'upload', 'spreadsheet', 'import', 'api'
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    approval_ip = db.Column(db.String(45), nullable=True)
    locked_at = db.Column(db.DateTime, nullable=True)
    locked_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    disbursement_status = db.Column(
        db.String(20), nullable=False, default='pending'
    )  # pending, file_downloaded, disbursed, confirmed, failed
    disbursed_at = db.Column(db.DateTime, nullable=True)
    disbursed_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    disbursement_notes = db.Column(db.Text, nullable=True)
    # PDF batch tracking (issue #161): exactly one active batch per run.
    # `pdf_batch_id` is set before the RQ job is enqueued (so it is recoverable
    # if the process dies), and `pdf_pending` stays true until every payslip
    # in the batch has actually been generated.
    pdf_batch_id = db.Column(db.String(64), nullable=True)
    pdf_pending = db.Column(db.Boolean, nullable=False, server_default='0', default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    version_id = db.Column(db.Integer, nullable=False, default=1)  # Optimistic concurrency lock

    __table_args__ = (
        db.Index('ix_payrollrun_company_status', 'company_id', 'status'),
        # One active run per company+period. Failed/rejected are excluded so a
        # period can legitimately be re-run after a failure.
        db.Index(
            'ix_payrollrun_company_period_unique',
            'company_id',
            'period',
            unique=True,
            sqlite_where=db.text("status NOT IN ('failed', 'rejected')"),
            postgresql_where=db.text("status NOT IN ('failed', 'rejected')"),
        ),
    )
    __mapper_args__ = {'version_id_col': version_id}

    # Relationships
    payslips = db.relationship('Payslip', backref='payroll_run', lazy=True, cascade='all, delete-orphan')
    validation_results = db.relationship(
        'PayrollValidationResult', backref='payroll_run', lazy=True, cascade='all, delete-orphan'
    )

    def generate_period(self):
        """Set period from run_date using Ethiopian calendar.

        Format: 'YYYY-MM' where YYYY is Ethiopian year, MM is Ethiopian month.
        Example: Gregorian Jul 2026 → Ethiopian Sene 2018 → '2018-10'
        """
        from payroll_engine.ethiopian_calendar import gregorian_to_ethiopian

        ref_date = self.run_date or date.today()
        eth_year, eth_month, _ = gregorian_to_ethiopian(ref_date)
        self.period = f'{eth_year}-{eth_month:02d}'

    def generate_reference(self):
        """Generate a human-readable reference number."""
        if self.period:
            self.reference = f'PR-{self.period}-{self.id:03d}'
        elif self.run_date:
            month_str = self.run_date.strftime('%Y-%m')
            self.reference = f'PR-{month_str}-{self.id:03d}'
        else:
            month_str = datetime.now(UTC).replace(tzinfo=None).strftime('%Y-%m')
            self.reference = f'PR-{month_str}-{self.id:03d}'

    def __repr__(self):
        return f'<PayrollRun {self.reference or self.id} for {self.company_id} on {self.run_date}>'


class Payslip(db.Model):
    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey('payroll_run.id'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    pdf_file_path = db.Column(db.String(255))  # Path to the generated PDF
    # Lazy PDF generation: not_generated → generating → generated / failed
    pdf_status = db.Column(db.String(20), nullable=False, default='not_generated')
    gross_salary = db.Column(db.Numeric(12, 2), nullable=False)
    tax = db.Column(db.Numeric(12, 2), nullable=False)
    employee_pension = db.Column(db.Numeric(12, 2), nullable=False)
    employer_pension = db.Column(db.Numeric(12, 2), nullable=False)
    net_pay = db.Column(db.Numeric(12, 2), nullable=False)
    # Payment status for bank file error re-uploader workflow
    # pending_bank_clearance → bank_rejected → corrected → paid
    payment_status = db.Column(db.String(30), nullable=False, default='pending_bank_clearance')
    payment_rejection_reason = db.Column(db.Text, nullable=True)
    generated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    # Adjustment payslip support
    payslip_type = db.Column(db.String(20), nullable=False, default='regular')  # regular, adjustment
    reason = db.Column(db.String(255), nullable=True)  # Reason for adjustment
    original_payslip_id = db.Column(db.Integer, db.ForeignKey('payslip.id'), nullable=True)

    # Absence and deduction breakdown (stored for payslip transparency)
    sick_leave_reduction = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    unpaid_leave_reduction = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    deduction_details = db.Column(db.JSON, nullable=True)  # List of {type, label, amount}
    # Tax transparency. Without these the payslip shows gross 23,500 and tax
    # 4,915, which does not reconcile: the missing 2,200 of transport exemption
    # is invisible. taxable_income = gross - pension - pre-tax deductions -
    # exempt_allowances, and tax = brackets(taxable_income).
    exempt_allowances = db.Column(db.Numeric(12, 2), nullable=True)
    taxable_income = db.Column(db.Numeric(12, 2), nullable=True)
    # Earnings/deduction lines exactly as the engine computed them at approval.
    # The payslip PDF is generated LAZILY, well after the run is approved, so
    # it cannot recompute -- it must render what was actually paid. JSON (not
    # relational) because line_items is a read-only snapshot, never queried.
    line_items = db.Column(db.JSON, nullable=True)
    calculation_context = db.Column(db.JSON, nullable=True)

    __table_args__ = (
        db.Index('ix_payslip_run_employee', 'payroll_run_id', 'employee_id'),
        db.UniqueConstraint('id', 'company_id', name='uq_payslip_id_company'),
        db.Index(
            'uq_payslip_regular_run_employee',
            'payroll_run_id',
            'employee_id',
            unique=True,
            sqlite_where=db.text("payslip_type = 'regular'"),
            postgresql_where=db.text("payslip_type = 'regular'"),
        ),
    )

    def __repr__(self):
        return f'<Payslip {self.id} for employee {self.employee_id}>'


class PayrollCorrection(db.Model):
    """An evidenced draft becomes payable only through explicit owner approval."""

    query_class = TenantQuery
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey('payroll_run.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    original_payslip_id = db.Column(db.Integer, nullable=False)
    approved_payslip_id = db.Column(db.Integer, unique=True, nullable=True)
    source = db.Column(db.String(32), nullable=False)
    source_reference = db.Column(db.String(128), nullable=False)
    effective_date = db.Column(db.Date, nullable=False)
    reason = db.Column(db.String(255), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    tax_delta = db.Column(db.Numeric(12, 2), nullable=False)
    net_delta = db.Column(db.Numeric(12, 2), nullable=False)
    snapshot = db.Column(db.JSON, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='draft')
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    __table_args__ = (
        db.ForeignKeyConstraint(
            ['original_payslip_id', 'company_id'],
            ['payslip.id', 'payslip.company_id'],
            name='fk_correction_original_company',
            ondelete='RESTRICT',
        ),
        db.ForeignKeyConstraint(
            ['approved_payslip_id', 'company_id'],
            ['payslip.id', 'payslip.company_id'],
            name='fk_correction_approved_company',
            ondelete='RESTRICT',
        ),
        db.UniqueConstraint('company_id', 'original_payslip_id', 'source_reference', name='uq_correction_source'),
        db.Index(
            'uq_correction_pending_original',
            'original_payslip_id',
            unique=True,
            sqlite_where=db.text("status = 'draft'"),
            postgresql_where=db.text("status = 'draft'"),
        ),
        db.CheckConstraint("status IN ('draft', 'approved', 'rejected')", name='ck_correction_status'),
        db.CheckConstraint('amount > 0 AND amount <= 9999999999.99', name='ck_correction_amount'),
        db.CheckConstraint(
            "(status = 'approved' AND approved_payslip_id IS NOT NULL AND approved_by IS NOT NULL AND approved_at IS NOT NULL) OR (status <> 'approved' AND approved_payslip_id IS NULL AND approved_by IS NULL AND approved_at IS NULL)",
            name='ck_correction_approval',
        ),
    )


class FinalSettlement(db.Model):
    """Final settlement record for terminated employees.

    Stores all earnings and deductions for the final payment:
    - Outstanding salary (prorated to last working day)
    - Severance pay
    - Unused leave encashment
    - Pending deductions (loans, cost-sharing, etc.)
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)

    # Termination details
    termination_reason = db.Column(db.String(30), nullable=False)
    start_date = db.Column(db.Date, nullable=False)  # Employment start
    end_date = db.Column(db.Date, nullable=False)  # Last working day
    years_of_service = db.Column(db.Numeric(6, 2), nullable=False)

    # Earnings
    outstanding_salary = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    severance_pay = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    notice_pay = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))  # Pay in lieu of notice
    leave_encashment = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    total_earnings = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))

    # Deductions
    pension_deduction = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    # Final-month taxable employment income: salary + severance + notice pay
    # + leave encashment (less pension when PENSION_DEDUCTED_BEFORE_TAX).
    taxable_income = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    # Column name kept for compatibility: holds the TOTAL income tax on the
    # final month, including tax on severance, notice pay and leave encashment.
    tax_on_salary = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    pending_deductions = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    deduction_details = db.Column(db.JSON, nullable=True)  # Breakdown of deductions
    # Frozen calculation facts: taxable lines, tax split, method, leave-day
    # source and warnings (money as strings).
    calculation_details = db.Column(db.JSON, nullable=True)
    total_deductions = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))

    # Net payment
    net_final_payment = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))

    # Payment
    payment_method = db.Column(db.String(50), nullable=True)  # bank_transfer, cash, telebirr
    payment_reference = db.Column(db.String(100), nullable=True)  # Bank ref, confirmation #
    paid_at = db.Column(db.DateTime, nullable=True)
    paid_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    # Documents
    pdf_file_path = db.Column(db.String(255), nullable=True)  # Settlement PDF

    # Audit
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('settlements', lazy=True))
    creator = db.relationship('User', foreign_keys=[created_by], backref=db.backref('created_settlements', lazy=True))
    payer = db.relationship('User', foreign_keys=[paid_by], backref=db.backref('paid_settlements', lazy=True))

    def __repr__(self):
        return f'<FinalSettlement {self.id} for employee {self.employee_id}>'


class PayrollDraft(db.Model):
    """Stores computed payroll data between upload and approval.

    Replaces Flask session storage which caused data loss on expiry.
    Data is stored as JSONB (Postgres) or JSON (SQLite) for flexibility.
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey('payroll_run.id'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_data = db.Column(db.JSON, nullable=False)  # JSONB on Postgres
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    # Relationship
    payroll_run = db.relationship('PayrollRun', backref=db.backref('draft', uselist=False))

    def __repr__(self):
        return f'<PayrollDraft for run {self.payroll_run_id}>'


class PayrollPreview(db.Model):
    """Temporary storage for payroll preview data between upload and confirmation.

    Replaces Flask session storage which caused sensitive payroll data
    (salaries, TIN, bank accounts) to be stored in client-side cookies.
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False)
    employee_data = db.Column(db.JSON, nullable=False)  # JSONB on Postgres
    filename = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    expires_at = db.Column(db.DateTime, nullable=False)

    def __repr__(self):
        return f'<PayrollPreview {self.token} for company {self.company_id}>'


class Attendance(db.Model):
    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    hours_worked = db.Column(db.Numeric(8, 2), nullable=False, default=Decimal('0.00'))

    def __repr__(self):
        return f'<Attendance {self.employee_id} on {self.date}>'


class Leave(db.Model):
    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    leave_type = db.Column(db.String(50), nullable=False)  # annual, sick, maternity, paternity, special, unpaid, custom
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    days_requested = db.Column(db.Integer, nullable=False)  # Calculated from dates
    status = db.Column(db.String(20), nullable=False, default='pending')  # pending, approved, rejected, cancelled
    reason = db.Column(db.Text, nullable=True)
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    medical_certificate = db.Column(db.String(255), nullable=True)  # Path to uploaded document
    applied_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (db.Index('ix_leave_emp_status_date', 'employee_id', 'status', 'start_date'),)

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('leave_requests', lazy=True))
    approver = db.relationship('User', backref=db.backref('approved_leaves', lazy=True))

    def __repr__(self):
        return f'<Leave {self.leave_type} for {self.employee_id} from {self.start_date} to {self.end_date}>'


class LeaveBalance(db.Model):
    """Tracks leave balances per employee per year.

    Auto-accrues annual leave based on years of service.
    Tracks sick leave within 12-month periods.
    Enforces statutory minimums.
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    leave_type = db.Column(db.String(50), nullable=False)
    year = db.Column(db.Integer, nullable=False)  # Calendar year for annual; employment year for sick

    # Balance
    entitled = db.Column(db.Integer, nullable=False, default=0)  # Total days entitled
    taken = db.Column(db.Integer, nullable=False, default=0)  # Days taken
    carried_forward = db.Column(db.Integer, nullable=False, default=0)  # From previous year

    # For sick leave: tier tracking
    sick_tier1_days = db.Column(db.Integer, nullable=False, default=0)  # Days at 100% pay
    sick_tier2_days = db.Column(db.Integer, nullable=False, default=0)  # Days at 50% pay
    sick_tier3_days = db.Column(db.Integer, nullable=False, default=0)  # Days at 0% pay

    # Company policy override
    company_policy_days = db.Column(db.Integer, nullable=True)  # If set, uses this instead of statutory min

    # Audit
    last_accrual_date = db.Column(db.Date, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('leave_balances', lazy=True))

    @property
    def remaining(self):
        """Days remaining."""
        return max(0, self.entitled + self.carried_forward - self.taken)

    @property
    def is_exhausted(self):
        """Whether all leave has been used."""
        return self.remaining <= 0

    __table_args__ = (db.UniqueConstraint('company_id', 'employee_id', 'leave_type', 'year', name='uq_leave_balance'),)

    def __repr__(self):
        return f'<LeaveBalance {self.leave_type} {self.year} for employee {self.employee_id}>'


class OvertimeEntry(db.Model):
    """Stores individual overtime records for employees."""

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    hours = db.Column(db.Numeric(8, 2), nullable=False)
    overtime_type = db.Column(db.String(20), nullable=False, default='day')  # day, night, holiday, rest_day_holiday
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    __table_args__ = (db.Index('ix_overtime_company_date', 'company_id', 'date'),)

    # Relationship
    employee = db.relationship('Employee', backref=db.backref('overtime_entries', lazy=True))

    def __repr__(self):
        return f'<OvertimeEntry {self.employee_id} {self.hours}h {self.overtime_type} on {self.date}>'


class EmployeeDeduction(db.Model):
    """Flexible deduction attached to an employee.

    Handles cost-sharing, court orders, penalties, loans, and arbitrary deductions.
    Supports both fixed ETB amounts and percentage-of-net-pay calculations.
    Supports both declining-balance (ledger-tracked) and date-bounded (open-ended) modes.
    """

    query_class = TenantQuery

    # Deduction type choices
    TYPE_COST_SHARING = 'cost_sharing'
    TYPE_COURT_ORDER = 'court_order'
    TYPE_PENALTY = 'penalty'
    TYPE_LOAN = 'loan'
    TYPE_ADVANCE = 'advance'
    TYPE_OTHER = 'other'
    DEDUCTION_TYPES = [
        (TYPE_COST_SHARING, 'Graduate Cost-Sharing'),
        (TYPE_COURT_ORDER, 'Court Order / Garnishment'),
        (TYPE_PENALTY, 'Regulatory Penalty'),
        (TYPE_LOAN, 'Company Loan'),
        (TYPE_ADVANCE, 'Salary Advance'),
        (TYPE_OTHER, 'Other'),
    ]

    # Amount mode choices
    MODE_FIXED = 'fixed'
    MODE_PERCENTAGE = 'percentage'
    AMOUNT_MODES = [MODE_FIXED, MODE_PERCENTAGE]

    # Balance tracking mode choices
    TRACK_DECLINING = 'declining'  # Ledger-tracked, auto-stop at zero
    TRACK_DATE_BOUNDED = 'date_bounded'  # Open-ended between start/end dates
    TRACKING_MODES = [TRACK_DECLINING, TRACK_DATE_BOUNDED]

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)

    # What
    deduction_type = db.Column(db.String(30), nullable=False)  # One of DEDUCTION_TYPES keys
    label = db.Column(db.String(200), nullable=False)  # Human-readable, e.g. "MoE Batch 2024-07"

    # How much
    amount_mode = db.Column(db.String(15), nullable=False, default=MODE_FIXED)  # fixed or percentage
    amount = db.Column(db.Numeric(12, 2), nullable=False)  # ETB amount or percentage (e.g. 33.33 for 1/3)

    # Balance tracking
    tracking_mode = db.Column(db.String(15), nullable=False, default=TRACK_DECLINING)
    total_to_recover = db.Column(db.Numeric(12, 2), nullable=True)  # Only for declining mode
    remaining_balance = db.Column(db.Numeric(12, 2), nullable=True)  # Auto-decremented

    # Date bounds
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=True)  # Null = open-ended (manual stop)

    # Document trail
    reference_number = db.Column(db.String(100), nullable=True)  # Court case #, MoE batch code, etc.
    document_path = db.Column(db.String(255), nullable=True)  # Path to uploaded PDF/image

    # Status
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    stopped_reason = db.Column(db.String(200), nullable=True)  # Why was it stopped?

    # Written consent for settlement recovery above the statutory cap
    written_consent_recorded = db.Column(db.Boolean, default=False, server_default=db.false(), nullable=False)
    written_consent_date = db.Column(db.Date, nullable=True)
    written_consent_reference = db.Column(db.String(200), nullable=True)
    written_consent_amount = db.Column(db.Numeric(12, 2), nullable=True)
    written_consent_recorded_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    # Audit
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('deductions', lazy=True))
    creator = db.relationship('User', foreign_keys=[created_by], backref=db.backref('created_deductions', lazy=True))

    @property
    def type_label(self):
        """Human-readable deduction type."""
        return dict(self.DEDUCTION_TYPES).get(self.deduction_type, self.deduction_type)

    @property
    def is_declining(self):
        return self.tracking_mode == self.TRACK_DECLINING

    @property
    def is_date_bounded(self):
        return self.tracking_mode == self.TRACK_DATE_BOUNDED

    @property
    def is_expired(self):
        """Check if a date-bounded deduction has passed its end date."""
        return bool(self.end_date and date.today() > self.end_date)

    @property
    def is_exhausted(self):
        """Check if a declining-balance deduction has reached zero."""
        if self.is_declining and self.remaining_balance is not None:
            return self.remaining_balance <= Decimal('0')
        return False

    def calculate_deduction(self, net_pay: Decimal) -> Decimal:
        """Calculate the deduction amount for this pay period.

        Args:
            net_pay: The employee's net pay after tax and pension.

        Returns:
            Deduction amount (capped at remaining balance for declining mode).
        """
        if not self.is_active:
            return Decimal('0')
        if self.is_expired:
            return Decimal('0')
        if self.is_exhausted:
            return Decimal('0')

        if self.amount_mode == self.MODE_PERCENTAGE:
            raw = (net_pay * self.amount / Decimal('100')).quantize(Decimal('0.01'))
        else:
            raw = self.amount

        # Cap at remaining balance for declining mode
        if self.is_declining and self.remaining_balance is not None:
            raw = min(raw, self.remaining_balance)

        return max(Decimal('0'), raw)

    def apply_deduction(self, amount: Decimal):
        """Decrement the remaining balance (declining mode only)."""
        if self.is_declining and self.remaining_balance is not None:
            self.remaining_balance = max(Decimal('0'), self.remaining_balance - amount)
            if self.remaining_balance <= Decimal('0'):
                self.is_active = False
                self.stopped_reason = 'Balance exhausted'

    @property
    def warning_message(self):
        """Generate a warning message for the validation engine."""
        if not self.is_active:
            return None
        if (
            self.is_declining
            and self.remaining_balance is not None
            and self.remaining_balance <= self.amount
            and self.remaining_balance > Decimal('0')
        ):
            return f'{self.type_label} balance ({self.remaining_balance}) is less than one monthly deduction ({self.amount}). Will stop after this payment.'
        if self.is_expired:
            return f'{self.type_label} end date ({self.end_date}) has passed. Deduction should be stopped.'
        return None

    __table_args__ = (
        db.CheckConstraint("amount_mode IN ('fixed', 'percentage')", name='ck_deduction_amount_mode'),
        db.CheckConstraint("tracking_mode IN ('declining', 'date_bounded')", name='ck_deduction_tracking_mode'),
        db.CheckConstraint(
            "deduction_type IN ('cost_sharing', 'court_order', 'penalty', 'loan', 'advance', 'other')",
            name='ck_deduction_type',
        ),
    )

    def __repr__(self):
        return f'<EmployeeDeduction {self.deduction_type} {self.amount} for employee {self.employee_id}>'


class AuditLog(db.Model):
    query_class = TenantQuery

    # Insert each audit row before resolving the next row's predecessor.
    __mapper_args__ = {'batch': False}

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    user_id = db.Column(
        db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True
    )  # Null if system action
    action = db.Column(db.String(255), nullable=False)
    timestamp = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    details = db.Column(db.JSON)
    previous_hash = db.Column(db.String(64), nullable=True)
    hash = db.Column(db.String(64), nullable=True)

    # Relationship to User
    user = db.relationship('User', backref=db.backref('audit_logs', lazy=True))

    def compute_hash(self, *, version=None):
        """Verify historical v1 hashes and timestamp-bound v2 hashes."""
        import base64
        import hashlib
        import json

        if version is None:
            version = 2 if (self.hash or '').startswith('v2:') else 1
        if version == 2:
            timestamp = self.timestamp
            if timestamp is not None and timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(UTC).replace(tzinfo=None)
            raw = json.dumps(
                [
                    'v2',
                    self.previous_hash,
                    self.company_id,
                    self.user_id,
                    self.action,
                    self.details,
                    timestamp.isoformat(timespec='microseconds') if timestamp else None,
                ],
                sort_keys=True,
                separators=(',', ':'),
            )
            digest = hashlib.sha256(raw.encode('utf-8')).digest()
            # Store the marker with the full digest so it survives schema
            # rollbacks and fits the existing 64-character hash columns.
            return 'v2:' + base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')
        if version == 1:
            raw = (
                str(self.previous_hash or '')
                + str(self.company_id)
                + str(self.user_id or '')
                + str(self.action)
                + json.dumps(self.details or {}, sort_keys=True, default=str)
            )
            return hashlib.sha256(raw.encode('utf-8')).hexdigest()
        raise ValueError('Unsupported audit hash version.')

    @classmethod
    def verify_chain(cls, company_id: int) -> list:
        """Verify the hash chain for a company's audit log.

        Returns a list of (entry_id, ok, message) tuples.
        """
        entries = cls.query.filter_by(company_id=company_id).order_by(cls.id).all()
        results = []
        for i, entry in enumerate(entries):
            expected_hash = entry.compute_hash()
            ok = entry.hash == expected_hash
            if i == 0:
                chain_ok = entry.previous_hash is None
                if not chain_ok:
                    results.append((entry.id, False, 'first entry has non-null previous_hash'))
                    continue
            else:
                chain_ok = entry.previous_hash == entries[i - 1].hash
                if not chain_ok:
                    results.append((entry.id, False, f'previous_hash mismatch with entry {entries[i - 1].id}'))
                    continue
            if not ok:
                results.append((entry.id, False, 'hash does not match computed value'))
            else:
                results.append((entry.id, True, 'ok'))
        return results

    def __repr__(self):
        return f'<AuditLog {self.action} at {self.timestamp}>'


@db.event.listens_for(db.Session, 'before_flush')
def _lock_audit_chains(session, flush_context, instances):
    """Serialize appends to the same company through commit or rollback."""
    from sqlalchemy import text, update

    company_ids = {row.company_id for row in session.new if isinstance(row, AuditLog)}
    if not company_ids:
        return
    connection = session.connection()
    if connection.dialect.name == 'postgresql':
        # Use a dedicated advisory-lock namespace so FK checks are unaffected.
        for company_id in sorted(company_ids):
            connection.execute(text('SELECT pg_advisory_xact_lock(58458, :cid)'), {'cid': company_id})
    elif connection.dialect.name == 'sqlite':
        # Acquire SQLite's writer lock before reading the chain tail.
        connection.execute(update(Company).where(db.false()).values(id=Company.id))


@db.event.listens_for(AuditLog, 'before_insert')
def _audit_log_before_insert(mapper, connection, target):
    import json

    from sqlalchemy import select

    from payroll_engine import _json_serializer

    # Hash the JSON values that will actually be stored, including decimals
    # in older audit payloads that use the shared database serializer.
    target.details = json.loads(json.dumps(target.details, default=_json_serializer))
    stmt = select(AuditLog.hash).where(AuditLog.company_id == target.company_id).order_by(AuditLog.id.desc()).limit(1)
    target.previous_hash = connection.execute(stmt).scalar()
    timestamp = target.timestamp or datetime.now(UTC)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(UTC).replace(tzinfo=None)
    target.timestamp = timestamp
    target.hash = target.compute_hash(version=2)


def _protect_salary_audit(mapper, connection, target):
    if _is_protected_salary_audit(target.action, target.hash):
        raise ValueError('Salary audit records cannot be modified or deleted.')


def _is_protected_salary_audit(action, row_hash):
    return (row_hash or '').startswith('v2:') and action in (
        'salary_changed',
        'employee_salary_changed',
        'salary_permission_changed',
    )


@db.event.listens_for(AuditLog, 'before_update')
def _protect_salary_audit_update(mapper, connection, target):
    old_action = db.inspect(target).attrs.action.history.deleted
    old_hash = db.inspect(target).attrs.hash.history.deleted
    if _is_protected_salary_audit(
        old_action[0] if old_action else target.action, old_hash[0] if old_hash else target.hash
    ):
        raise ValueError('Salary audit records cannot be modified.')


db.event.listen(AuditLog, 'before_delete', _protect_salary_audit)


@db.event.listens_for(db.Session, 'before_flush')
def _sync_employee_name(session, flush_context, instances):
    """Auto-sync Employee.name from structured fields before flush.

    When first_name/father_name/grandfather_name change, rebuild the
    legacy name field so they never drift apart.
    """
    for obj in session.dirty:
        if not isinstance(obj, Employee):
            continue
        if not obj.first_name:
            continue
        # Check if any structured field is dirty
        history = db.inspect(obj).attrs.first_name.history
        father_history = db.inspect(obj).attrs.father_name.history
        grand_history = db.inspect(obj).attrs.grandfather_name.history
        if history.has_changes() or father_history.has_changes() or grand_history.has_changes():
            parts = [obj.first_name]
            if obj.father_name:
                parts.append(obj.father_name)
            if obj.grandfather_name:
                parts.append(obj.grandfather_name)
            obj.name = ' '.join(parts)


class TaxRule(db.Model):
    """Versioned tax rules — brackets, pension rates, personal relief.

    Rules are fetched by effective_date so old payrolls always use
    the rules from their period, not the current rules.
    """

    id = db.Column(db.Integer, primary_key=True)
    version_name = db.Column(db.String(50), nullable=False)  # e.g., '2025-v1'
    effective_date = db.Column(db.Date, nullable=False)
    # Country dimension (2026-08): rule resolution is (country, effective_date).
    # Default 'ET' keeps every existing query and seed row valid.
    country = db.Column(db.String(2), nullable=False, server_default='ET', default='ET')
    rules_json = db.Column(db.JSON, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='draft')  # draft / active / archived
    created_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    notes = db.Column(db.Text, nullable=True)

    def __repr__(self):
        return f'<TaxRule {self.version_name} ({self.status})>'

    @staticmethod
    def get_active_rule(for_date=None, country='ET'):
        """Get the active tax rule for a given date (and country).

        Args:
            for_date: date string (YYYY-MM-DD) or date object. Defaults to today.
            country: ISO 3166-1 alpha-2 code. Defaults to 'ET' (Ethiopia).

        Returns:
            TaxRule instance or None
        """
        if for_date is None:
            target = date.today()
        elif isinstance(for_date, str):
            target = datetime.strptime(for_date, '%Y-%m-%d').date()
        else:
            target = for_date

        return (
            TaxRule.query.filter(
                TaxRule.status == 'active',
                TaxRule.effective_date <= target,
                TaxRule.country == country,
            )
            .order_by(TaxRule.effective_date.desc())
            .first()
        )

    @property
    def brackets(self):
        """List of bracket dicts: [{min, max, rate}, ...]"""
        return self.rules_json.get('brackets', [])

    @property
    def personal_relief(self):
        """Personal relief amount in ETB."""
        return self.rules_json.get('personal_relief', 0)

    @property
    def pension_employee_rate(self):
        from payroll_engine.rule_errors import MissingPayrollRuleError

        try:
            return self.rules_json['pension']['employee_rate']
        except (KeyError, TypeError) as exc:
            raise MissingPayrollRuleError('The pension rule is incomplete. Fix it before continuing.') from exc

    @property
    def pension_employer_rate(self):
        from payroll_engine.rule_errors import MissingPayrollRuleError

        try:
            return self.rules_json['pension']['employer_rate']
        except (KeyError, TypeError) as exc:
            raise MissingPayrollRuleError('The pension rule is incomplete. Fix it before continuing.') from exc

    @property
    def pension_deduction_order(self):
        """'before_tax' or 'after_tax'. Ethiopian law: before_tax."""
        return self.rules_json.get('pension', {}).get('deduction_order', 'before_tax')

    @property
    def pension_ceiling(self):
        """Optional pensionable salary ceiling (ETB/month).

        Returns None when there is no ceiling (the default — Ethiopian law
        does not currently impose one).  Set to a positive number if a
        ceiling is introduced in the future.
        """
        return self.rules_json.get('pension', {}).get('ceiling', None)

    @property
    def expat_pension_exempt(self):
        return self.rules_json.get('pension', {}).get('expat_exemption', False)

    # ---- Overtime rules ----
    @property
    def overtime_rates(self):
        """Dict of overtime type -> multiplier."""
        return self.rules_json.get('overtime', {}).get('rates', {})

    @property
    def overtime_max_monthly(self):
        """Max overtime hours per month."""
        return self.rules_json.get('overtime', {}).get('max_hours_month', 20)

    # ---- Leave rules ----
    @property
    def leave_rules(self):
        """Dict of leave constants (annual_base, sick_max_days, maternity_days, etc.)."""
        return self.rules_json.get('leave', {})

    # ---- Severance rules ----
    @property
    def severance_max_months(self):
        """Max severance pay in months."""
        return self.rules_json.get('severance', {}).get('max_months', 12)


class ValidationRule(db.Model):
    """Configurable validation rules for payroll pre-processing."""

    id = db.Column(db.Integer, primary_key=True)
    rule_code = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    severity = db.Column(db.String(10), nullable=False)  # BLOCK / FLAG / WARN
    enabled = db.Column(db.Boolean, default=True)
    config_json = db.Column(db.JSON, nullable=True)  # rule-specific parameters

    def __repr__(self):
        return f'<ValidationRule {self.rule_code} ({self.severity})>'


class PayrollValidationResult(db.Model):
    """Results of validation checks for a payroll run."""

    id = db.Column(db.Integer, primary_key=True)
    payroll_run_id = db.Column(db.Integer, db.ForeignKey('payroll_run.id'), nullable=False)
    rule_code = db.Column(db.String(50), nullable=False)
    severity = db.Column(db.String(10), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='SET NULL'), nullable=True)
    message = db.Column(db.Text, nullable=False)
    details_json = db.Column(db.JSON, nullable=True)
    overridden = db.Column(db.Boolean, default=False)
    override_reason = db.Column(db.Text, nullable=True)
    overridden_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    def __repr__(self):
        return f'<PayrollValidationResult {self.rule_code} for run {self.payroll_run_id}>'


class ProfileChangeRequest(db.Model):
    """Employee-initiated profile change that requires admin approval.

    Employees can request changes to sensitive fields (bank account, TIN,
    phone, name). An admin/owner/accountant must approve before changes apply.
    """

    query_class = TenantQuery

    # Status
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUSES = [STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED]

    # Fields employees may request to change
    EDITABLE_FIELDS = [
        'phone',
        'bank_account',
        'tin',
        'fayda_fin',
        'name',
        'address',
        'emergency_contact',
        'emergency_phone',
    ]

    # Fields that are SAFE (no approval needed) — shown but not stored here
    SAFE_FIELDS = ['address', 'emergency_contact', 'emergency_phone']

    # Fields that REQUIRE approval
    SENSITIVE_FIELDS = ['phone', 'bank_account', 'tin', 'fayda_fin', 'name']

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)

    field_name = db.Column(db.String(50), nullable=False)
    old_value = db.Column(db.Text, nullable=True)
    new_value = db.Column(db.Text, nullable=False)

    status = db.Column(db.String(20), nullable=False, default=STATUS_PENDING)
    rejection_reason = db.Column(db.Text, nullable=True)

    # Who requested / who decided
    requested_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    # Relationships
    employee = db.relationship('Employee', backref=db.backref('profile_change_requests', lazy=True))
    requester = db.relationship(
        'User', foreign_keys=[requested_by], backref=db.backref('profile_change_requests', lazy=True)
    )
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])

    @property
    def field_label(self):
        """Human-readable field name."""
        labels = {
            'phone': 'Phone Number',
            'bank_account': 'Bank Account',
            'tin': 'TIN',
            'fayda_fin': 'Fayda Digital ID (FIN)',
            'name': 'Full Name',
            'address': 'Address',
            'emergency_contact': 'Emergency Contact',
            'emergency_phone': 'Emergency Phone',
        }
        return labels.get(self.field_name, self.field_name)

    def __repr__(self):
        return f'<ProfileChangeRequest {self.field_name} for employee {self.employee_id}>'


class PayslipAcknowledgment(db.Model):
    """Track when employees acknowledge receipt of their payslip."""

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    payslip_id = db.Column(db.Integer, db.ForeignKey('payslip.id'), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id', ondelete='RESTRICT'), nullable=False)
    acknowledged_at = db.Column(db.DateTime, nullable=False)
    ip_address = db.Column(db.String(45), nullable=True)

    payslip = db.relationship('Payslip', backref=db.backref('acknowledgments', lazy=True))
    employee = db.relationship('Employee', backref=db.backref('payslip_acknowledgments', lazy=True))

    __table_args__ = (db.UniqueConstraint('payslip_id', 'employee_id', name='uq_payslip_ack'),)

    def __repr__(self):
        return f'<PayslipAcknowledgment payslip={self.payslip_id} employee={self.employee_id}>'


class Notification(db.Model):
    """In-app notification for users."""

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False)
    message = db.Column(db.Text, nullable=False)
    type = db.Column(db.String(20), nullable=False, default='info')  # info, success, warning, danger
    link = db.Column(db.String(500), nullable=True)  # Optional URL to navigate to
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    user = db.relationship('User', backref=db.backref('notifications', lazy=True))

    def __repr__(self):
        return f'<Notification {self.id} for user {self.user_id}>'


class SystemSetting(db.Model):
    """Key-value store for system-wide settings.

    Used for things like last purge date that need to survive
    app restarts and work across multiple workers.
    """

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    @classmethod
    def get(cls, key, default=None):
        """Get a setting value by key."""
        setting = cls.query.filter_by(key=key).first()
        return setting.value if setting else default

    @classmethod
    def set(cls, key, value):
        """Set a setting value by key. Creates or updates."""
        setting = cls.query.filter_by(key=key).first()
        if setting:
            setting.value = str(value)
            setting.updated_at = datetime.now(UTC)
        else:
            setting = cls(key=key, value=str(value))
            db.session.add(setting)
        db.session.commit()
        return setting

    def __repr__(self):
        return f'<SystemSetting {self.key}={self.value}>'


class PayslipGenerationJob(db.Model):
    """Tracks per-payslip PDF generation within a batch.

    One row per payslip-in-batch, grouped by batch_id (UUID).
    RQ job id == this row's id (set after enqueue).
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='SET NULL'), nullable=True, index=True)
    payslip_id = db.Column(db.Integer, db.ForeignKey('payslip.id'), nullable=False, index=True)
    batch_id = db.Column(db.String(36), nullable=False, index=True)  # UUID
    status = db.Column(db.String(20), nullable=False, default='queued')  # queued/running/generated/failed
    error_message = db.Column(db.Text, nullable=True)
    rq_job_id = db.Column(db.String(64), nullable=True, index=True)  # RQ job id for status tracking
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    payslip = db.relationship('Payslip', backref=db.backref('generation_jobs', lazy=True))

    __table_args__ = (db.Index('ix_genjob_batch_status', 'batch_id', 'status'),)

    def __repr__(self):
        return f'<PayslipGenerationJob {self.id} payslip={self.payslip_id} batch={self.batch_id} status={self.status}>'


class LoginAttempt(db.Model):
    """Track login attempts for brute-force lockout.

    Records every failed login by identifier (phone/email).
    Lockout: 5 failures in 15 minutes → account locked for 30 minutes.
    """

    id = db.Column(db.Integer, primary_key=True)
    identifier = db.Column(db.String(120), nullable=False, index=True)  # phone or email
    success = db.Column(db.Boolean, nullable=False, default=False)
    ip_address = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    # Lockout constants
    MAX_ATTEMPTS = 5
    LOCKOUT_WINDOW_MINUTES = 15
    LOCKOUT_DURATION_MINUTES = 30

    __table_args__ = (db.Index('ix_login_attempt_identifier_time', 'identifier', 'created_at'),)

    def __repr__(self):
        return f'<LoginAttempt {self.identifier} success={self.success} at {self.created_at}>'

    @classmethod
    def is_locked_out(cls, identifier):
        """Check if the identifier is currently locked out.

        Stateless sliding-window lockout derived from attempt history:
        MAX_ATTEMPTS failures within LOCKOUT_WINDOW_MINUTES locks the
        identifier until (last failure in window + LOCKOUT_DURATION_MINUTES).

        Returns (is_locked, remaining_seconds) tuple.
        """
        from datetime import datetime, timedelta

        # DB stores naive UTC datetimes (DateTime without timezone); compare in
        # the same space. (Bugfix 2026-08: previously referenced an undefined
        # ``locked_until`` local -> NameError on EVERY login; filters used
        # ``not cls.success`` which Python evaluates to a constant False,
        # compiling the whole query to ``WHERE 0 = 1``.)
        now = datetime.now(UTC).replace(tzinfo=None)
        window_start = now - timedelta(minutes=cls.LOCKOUT_WINDOW_MINUTES)

        # Count recent failed attempts
        recent_failures = cls.query.filter(
            cls.identifier == identifier,
            cls.success.is_(False),
            cls.created_at >= window_start,
        ).count()

        if recent_failures < cls.MAX_ATTEMPTS:
            return False, 0

        # Find the most recent failure to calculate lockout end
        last_failure = (
            cls.query.filter(
                cls.identifier == identifier,
                cls.success.is_(False),
                cls.created_at >= window_start,
            )
            .order_by(cls.created_at.desc())
            .first()
        )

        if not last_failure:
            return False, 0

        last_failure_time = last_failure.created_at
        if last_failure_time.tzinfo is not None:
            last_failure_time = last_failure_time.replace(tzinfo=None)

        lockout_end = last_failure_time + timedelta(minutes=cls.LOCKOUT_DURATION_MINUTES)
        if now < lockout_end:
            return True, int((lockout_end - now).total_seconds())

        return False, 0

    @classmethod
    def record_failure(cls, identifier, ip_address=None):
        """Record a failed login attempt.

        Returns (is_locked, remaining_seconds) after recording.
        """
        attempt = cls(identifier=identifier, success=False, ip_address=ip_address)
        db.session.add(attempt)
        db.session.flush()
        return cls.is_locked_out(identifier)

    @classmethod
    def record_success(cls, identifier):
        """Record a successful login and clear recent failures for this identifier."""
        from datetime import datetime, timedelta

        now = datetime.now(UTC).replace(tzinfo=None)
        window_start = now - timedelta(minutes=cls.LOCKOUT_WINDOW_MINUTES)
        cls.query.filter(
            cls.identifier == identifier,
            cls.success.is_(False),
            cls.created_at >= window_start,
        ).delete(synchronize_session=False)

        # Record the success
        attempt = cls(identifier=identifier, success=True)
        db.session.add(attempt)

    @classmethod
    def cleanup_old(cls, days=7):
        """Delete attempts older than N days (for periodic cleanup)."""
        from datetime import datetime, timedelta

        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
        cls.query.filter(cls.created_at < cutoff).delete()


class FilingRecord(db.Model):
    """Track compliance filings (ERCA, pension, PSSA).

    Stores when a filing was made, who did it, and the confirmation number.
    Used to show filing history and prevent duplicate filings.
    """

    query_class = TenantQuery

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    filing_type = db.Column(db.String(30), nullable=False)  # 'erca', 'pension', 'pssa'
    period = db.Column(db.String(20), nullable=False)  # '2026-07' format
    filed_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))
    filed_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    confirmation_number = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))

    company = db.relationship('Company', backref=db.backref('filing_records', lazy=True))
    user = db.relationship('User', backref=db.backref('filings_made', lazy=True))

    __table_args__ = (db.UniqueConstraint('company_id', 'filing_type', 'period', name='uq_filing_per_period'),)

    def __repr__(self):
        return f'<FilingRecord {self.filing_type} {self.period}>'


# Holiday model (moved from holidays.py for migration support)
class Holiday(db.Model):
    """Ethiopian public/company holidays."""

    __tablename__ = 'holiday'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(
        db.Integer, db.ForeignKey('company.id', ondelete='SET NULL'), nullable=True
    )  # None = national
    name = db.Column(db.String(100), nullable=False)
    name_am = db.Column(db.String(200), nullable=True)  # Amharic name
    holiday_date = db.Column(db.Date, nullable=False)
    is_national = db.Column(db.Boolean, default=True)  # National vs company-specific
    is_recurring = db.Column(db.Boolean, default=False)  # Same date every year
    description = db.Column(db.String(255), nullable=True)

    __table_args__ = (
        db.Index('ix_holiday_date', 'holiday_date'),
        db.Index('ix_holiday_company', 'company_id'),
    )

    def __repr__(self):
        return f'<Holiday {self.name} on {self.holiday_date}>'


class PushSubscription(db.Model):
    """PWA Push Subscription storage for Web Push / VAPID persistence."""

    __tablename__ = 'push_subscription'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='RESTRICT'), nullable=False, index=True)
    # The unique endpoint prevents duplicate subscriptions for the same browser session
    endpoint = db.Column(db.String(500), nullable=False, unique=True, index=True)
    subscription_json = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    user = db.relationship(
        'User', backref=db.backref('push_subscriptions', lazy='dynamic', cascade='all, delete-orphan')
    )

    def __repr__(self):
        return f'<PushSubscription user={self.user_id} endpoint={self.endpoint[:50]}>'


class BillingPayment(db.Model):
    """Manual bank-transfer payment submitted by a tenant, confirmed by the
    platform operator (see payroll_engine/billing.py).

    Flow: tenant submits reference -> status 'pending' -> operator confirms
    -> company.billing_status='active', paid_until=end of period_month,
    plan_code applied if the payment carries an upgrade request.
    """

    __tablename__ = 'billing_payment'
    __table_args__ = (db.Index('ix_billing_payment_company_status', 'company_id', 'status'),)

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), nullable=False)
    # Optional upgrade request: plan the tenant wants activated on confirmation.
    plan_code = db.Column(db.String(20), nullable=True)  # free / standard / pro
    amount_etb = db.Column(db.Numeric(12, 2), nullable=False)
    period_month = db.Column(db.String(7), nullable=False)  # 'YYYY-MM' being paid for
    method = db.Column(db.String(20), nullable=False, default='bank_transfer')
    reference = db.Column(db.String(100), nullable=False)  # transfer ref / Telebirr txn id
    note = db.Column(db.Text, nullable=True)

    status = db.Column(db.String(20), nullable=False, default='pending')  # pending/confirmed/rejected
    submitted_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    submitted_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC))
    reviewed_by = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    review_note = db.Column(db.Text, nullable=True)

    def __repr__(self):
        return f'<BillingPayment {self.company_id} {self.period_month} {self.status}>'


# ===========================================================================
# Elements architecture — per-company pay item type registry
# Phase 1 models defined in models_payroll_elements.py; re-exported here so
# that `from payroll_engine.models import PayItemType` resolves to the canonical
# Phase 1 definition (the one with lock-in compliance fields).
# ===========================================================================

from payroll_engine.models_payroll_elements import (
    PayItemCalcMethod as PayItemCalcMethod,
)
from payroll_engine.models_payroll_elements import (
    PayItemClassification as PayItemClassification,
)
from payroll_engine.models_payroll_elements import (
    PayItemTaxTreatment as PayItemTaxTreatment,
)
from payroll_engine.models_payroll_elements import (
    PayItemType as PayItemType,
)
from payroll_engine.models_payroll_elements import (
    PayItemTypeVersion as PayItemTypeVersion,
)
from payroll_engine.models_payroll_elements import (
    PayrollItemAssignment as PayrollItemAssignment,
)
from payroll_engine.models_payroll_elements import (
    PayrollRunItemSnapshot as PayrollRunItemSnapshot,
)

# Structural tenant isolation for the elements tables. Assigned here rather
# than in the class bodies because models_payroll_elements cannot import
# TenantQuery without a circular import. Every terminal query must reference
# company_id: `company_id == X` for a company's rows, `company_id IS NULL` for
# the shared system catalog (PayItemType only). An unscoped query raises.
PayItemType.query_class = TenantQuery
PayrollItemAssignment.query_class = TenantQuery
PayrollRunItemSnapshot.query_class = TenantQuery
PayItemTypeVersion.query_class = TenantQuery


class SpreadsheetInput(db.Model):
    """One saved monthly worksheet input per tenant and employee; no approval effect."""

    query_class = TenantQuery
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='RESTRICT'), primary_key=True)
    employee_id = db.Column(db.Integer, primary_key=True)
    period_start = db.Column(db.Date, primary_key=True)
    bonus = db.Column(db.Numeric(12, 2), nullable=False, default=0, server_default='0')
    absence_days = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    __table_args__ = (
        db.ForeignKeyConstraint(
            ['employee_id', 'company_id'],
            ['employee.id', 'employee.company_id'],
            name='fk_spreadsheet_employee_company',
            ondelete='RESTRICT',
        ),
        db.CheckConstraint('bonus >= 0 AND bonus <= 9999999999.99', name='ck_spreadsheet_bonus'),
        db.CheckConstraint('absence_days >= 0 AND absence_days <= 30', name='ck_spreadsheet_absence_days'),
        db.CheckConstraint('EXTRACT(DAY FROM period_start) = 1', name='ck_spreadsheet_period_start').ddl_if(
            dialect='postgresql'
        ),
    )


# =============================================================================
# PLATFORM ADMIN CONTROL PLANE & SUPPORT TICKET MODELS
# =============================================================================


class SupportTicket(db.Model):
    """Support ticket raised by a tenant or created by platform admin for support tracking."""

    query_class = TenantQuery
    __tablename__ = 'support_ticket'
    __table_args__ = (
        db.Index('ix_support_ticket_company_status', 'company_id', 'status'),
        db.Index('ix_support_ticket_code', 'ticket_code'),
    )

    id = db.Column(db.Integer, primary_key=True)
    ticket_code = db.Column(db.String(32), unique=True, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    subject = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(64), nullable=False, default='general')  # payroll, tax, banking, access, bug
    priority = db.Column(db.String(32), nullable=False, default='medium')  # low, medium, high, critical
    status = db.Column(
        db.String(32), nullable=False, default='open'
    )  # open, in_progress, waiting_on_customer, resolved, closed

    context_data = db.Column(db.JSON, nullable=True)  # route, payroll_run_id, error_trace, browser info
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    updated_at = db.Column(
        db.DateTime, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC), nullable=False
    )

    messages = db.relationship('SupportTicketMessage', backref='ticket', cascade='all, delete-orphan', lazy='dynamic')

    def __repr__(self):
        return f'<SupportTicket {self.ticket_code} - {self.status}>'


class SupportTicketMessage(db.Model):
    """Messages and updates within a support ticket thread."""

    query_class = TenantQuery
    __tablename__ = 'support_ticket_message'

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('support_ticket.id', ondelete='CASCADE'), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='CASCADE'), nullable=False)
    sender_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    is_admin_reply = db.Column(db.Boolean, nullable=False, default=False)
    is_internal_note = db.Column(db.Boolean, nullable=False, default=False)
    message_text = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    def __repr__(self):
        return f'<SupportTicketMessage {self.id} for Ticket {self.ticket_id}>'


class PlatformAuditLog(db.Model):
    """Platform-wide audit log capturing operations performed by Super Admins."""

    __tablename__ = 'platform_audit_log'

    id = db.Column(db.Integer, primary_key=True)
    admin_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    action = db.Column(
        db.String(64), nullable=False
    )  # impersonate_start, impersonate_end, tenant_suspend, ticket_resolve, plan_override
    target_company_id = db.Column(db.Integer, db.ForeignKey('company.id', ondelete='SET NULL'), nullable=True)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)

    ip_address = db.Column(db.String(45), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)
    details = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)

    def __repr__(self):
        return f'<PlatformAuditLog {self.action} by Admin {self.admin_user_id}>'


class ImpersonationSession(db.Model):
    """Tracks active and past support assist (impersonation) sessions."""

    __tablename__ = 'impersonation_session'

    id = db.Column(db.Integer, primary_key=True)
    session_token = db.Column(db.String(64), unique=True, nullable=False)
    admin_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    target_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    target_company_id = db.Column(db.Integer, db.ForeignKey('company.id'), nullable=False)

    reason = db.Column(db.Text, nullable=False)
    started_at = db.Column(db.DateTime, default=lambda: datetime.now(UTC), nullable=False)
    ended_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    def __repr__(self):
        return f'<ImpersonationSession Admin {self.admin_user_id} -> User {self.target_user_id}>'
