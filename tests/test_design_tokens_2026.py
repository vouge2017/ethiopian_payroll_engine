"""The 2026 design tokens (docs/design/stitch-v3) load after the legacy CSS
on every layout, carry a cache-bust query, and keep dark mode intact."""

import os
import re

import pytest

from payroll_engine import create_app


@pytest.fixture
def app():
    os.environ.setdefault('DB_ENCRYPTION_KEY', 'a-real-encryption-key-32-chars-minimum-here')
    app = create_app()
    app.config['TESTING'] = True
    with app.app_context():
        yield app


def test_login_loads_tokens_after_legacy_css(app):
    html = app.test_client().get('/auth/login', follow_redirects=True).get_data(as_text=True)
    tok = re.search(r'<link[^>]+tokens-2026\.css\?v=[^>]*>', html)
    assert tok, 'login must link tokens-2026.css with a ?v= cache-bust'
    assert html.index('design-system.css') < html.index('tokens-2026.css'), (
        'tokens must load after design-system.css so they win'
    )
    assert '<meta name="theme-color" content="#11282B">' in html


@pytest.mark.parametrize('tpl', ['base.html', 'auth/auth-base.html', 'auth/onboarding-base.html'])
def test_every_layout_links_tokens(tpl):
    path = os.path.join(os.path.dirname(__file__), '..', 'payroll_engine', 'templates', tpl)
    src = open(path, encoding='utf-8').read()
    assert 'css/tokens-2026.css' in src
    assert src.index('product-polish.css') < src.index('tokens-2026.css')


def test_tokens_css_served_with_brand_and_dark_mode_scope(app):
    r = app.test_client().get('/static/css/tokens-2026.css')
    assert r.status_code == 200
    css = r.get_data(as_text=True)
    assert '--brand-primary: #0B5F66' in css
    assert '--bg-sidebar: #11282B' in css
    # Light overrides must not leak into dark mode
    assert ':root:not([data-theme="dark"])' in css
    assert ':root[data-theme="dark"]' in css
