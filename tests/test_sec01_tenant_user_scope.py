"""SEC-01: tenant/user scoping for settings team link and removal routes.

All data in this module is disposable fake data.
"""

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')

import pytest
from flask import template_rendered
from werkzeug.security import generate_password_hash

from payroll_engine import create_app, db
from payroll_engine.models import AuditLog, Company, Employee, User, UserCompany

PASSWORD = 'FakeSec01Pass!'
PASSWORD_HASH = generate_password_hash(PASSWORD)


@pytest.fixture
def app():
    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def _make_company(name):
    company = Company(name=name)
    db.session.add(company)
    db.session.flush()
    return company


def _make_user(company_id, phone, role='employee'):
    user = User(phone=phone, company_id=company_id, role=role, password_hash=PASSWORD_HASH)
    db.session.add(user)
    db.session.flush()
    return user


def _make_employee(company_id, code, user_id=None, is_deleted=False):
    employee = Employee(
        company_id=company_id,
        employee_id=code,
        name=f'Fake Worker {code}',
        basic_salary=5000,
        allowances=0,
        user_id=user_id,
        is_deleted=is_deleted,
    )
    db.session.add(employee)
    db.session.flush()
    return employee


def _make_membership(user_id, company_id, role='employee', can_edit_salary=False):
    membership = UserCompany(
        user_id=user_id,
        company_id=company_id,
        role=role,
        can_edit_salary=can_edit_salary,
    )
    db.session.add(membership)
    db.session.flush()
    return membership


def _login(client, phone):
    response = client.post(
        '/auth/login',
        data={'login_id': phone, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert response.status_code == 200


def _audit_count(company_id, action=None):
    query = AuditLog.query.filter_by(company_id=company_id)
    if action is not None:
        query = query.filter_by(action=action)
    return query.count()


def test_link_rejects_foreign_deleted_and_missing_records_without_changes(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Link Alpha')
        company_b = _make_company('SEC01 Link Beta')
        owner_a = _make_user(company_a.id, '911900001', 'owner')
        user_a = _make_user(company_a.id, '911900002', 'employee')
        user_b = _make_user(company_b.id, '911900003', 'employee')
        # Explicit member of A whose default company is B: not selectable in A's picker.
        user_member_b = _make_user(company_b.id, '911900004', 'employee')
        _make_membership(user_member_b.id, company_a.id, 'employee')
        emp_a = _make_employee(company_a.id, 'SEC01-A1')
        emp_a_deleted = _make_employee(company_a.id, 'SEC01-A2', is_deleted=True)
        emp_b = _make_employee(company_b.id, 'SEC01-B1')
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'owner_phone': owner_a.phone,
            'emp_a': emp_a.id,
            'emp_a_deleted': emp_a_deleted.id,
            'emp_b': emp_b.id,
            'user_a': user_a.id,
            'user_b': user_b.id,
            'user_member_b': user_member_b.id,
        }
    _login(client, ids['owner_phone'])
    with app.app_context():
        audits_before = _audit_count(ids['a']) + _audit_count(ids['b'])
    attempts = [
        {'employee_id': ids['emp_b'], 'user_id': ids['user_a']},
        {'employee_id': ids['emp_a'], 'user_id': ids['user_b']},
        {'employee_id': ids['emp_a'], 'user_id': ids['user_member_b']},
        {'employee_id': ids['emp_a_deleted'], 'user_id': ids['user_a']},
        {'employee_id': 999999, 'user_id': ids['user_a']},
        {'employee_id': ids['emp_a'], 'user_id': 999999},
        {},
    ]
    for data in attempts:
        response = client.post('/settings/link-employee', data=data)
        assert response.status_code == 404

    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['a'], id=ids['emp_a']).one().user_id is None
        assert Employee.with_deleted().filter_by(company_id=ids['a'], id=ids['emp_a_deleted']).one().user_id is None
        assert Employee.query.filter_by(company_id=ids['b'], id=ids['emp_b']).one().user_id is None
        assert User.query.filter_by(company_id=ids['a'], id=ids['user_a']).one().role == 'employee'
        assert User.query.filter_by(company_id=ids['b'], id=ids['user_b']).one().role == 'employee'
        assert User.query.filter_by(company_id=ids['b'], id=ids['user_member_b']).one().company_id == ids['b']
        assert UserCompany.query.filter_by(user_id=ids['user_member_b'], company_id=ids['a']).count() == 1
        assert UserCompany.query.filter_by(company_id=ids['a']).count() == 1
        assert _audit_count(ids['a']) + _audit_count(ids['b']) == audits_before
        assert _audit_count(ids['a'], 'employee_user_linked') == 0
        assert _audit_count(ids['b'], 'employee_user_linked') == 0


def test_link_rejects_owner_and_accountant_accounts_without_downgrade(app, client):
    with app.app_context():
        company = _make_company('SEC01 Link Roles Co')
        actor = _make_user(company.id, '911900010', 'owner')
        target_owner = _make_user(company.id, '911900011', 'owner')
        target_accountant = _make_user(company.id, '911900012', 'accountant')
        target_effective_accountant = _make_user(company.id, '911900013', 'employee')
        _make_membership(target_effective_accountant.id, company.id, 'accountant')
        target_legacy_accountant = _make_user(company.id, '911900014', 'accountant')
        _make_membership(target_legacy_accountant.id, company.id, 'employee')
        emp = _make_employee(company.id, 'SEC01-R1')
        db.session.commit()
        ids = {
            'company': company.id,
            'actor_phone': actor.phone,
            'emp': emp.id,
            'target_owner': target_owner.id,
            'target_accountant': target_accountant.id,
            'target_effective_accountant': target_effective_accountant.id,
            'target_legacy_accountant': target_legacy_accountant.id,
        }
    _login(client, ids['actor_phone'])

    for target_id in (
        ids['target_owner'],
        ids['target_accountant'],
        ids['target_effective_accountant'],
        ids['target_legacy_accountant'],
    ):
        response = client.post(
            '/settings/link-employee',
            data={'employee_id': ids['emp'], 'user_id': target_id},
            follow_redirects=True,
        )
        assert response.status_code == 200
        body = response.get_data(as_text=True).lower()
        assert 'owner or accountant' in body
        assert 'cannot be linked as an employee' in body

    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id is None
        assert User.query.filter_by(company_id=ids['company'], id=ids['target_owner']).one().role == 'owner'
        assert User.query.filter_by(company_id=ids['company'], id=ids['target_accountant']).one().role == 'accountant'
        assert (
            User.query.filter_by(company_id=ids['company'], id=ids['target_effective_accountant']).one().role
            == 'employee'
        )
        assert (
            UserCompany.query.filter_by(user_id=ids['target_effective_accountant'], company_id=ids['company'])
            .one()
            .role
            == 'accountant'
        )
        assert (
            User.query.filter_by(company_id=ids['company'], id=ids['target_legacy_accountant']).one().role
            == 'accountant'
        )
        assert (
            UserCompany.query.filter_by(user_id=ids['target_legacy_accountant'], company_id=ids['company']).one().role
            == 'employee'
        )
        assert _audit_count(ids['company'], 'employee_user_linked') == 0


def test_valid_same_company_link_links_employee_and_preserves_account_scope(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Valid Link Alpha')
        company_b = _make_company('SEC01 Valid Link Beta')
        actor = _make_user(company_a.id, '911900020', 'owner')
        account = _make_user(company_a.id, '911900021', 'employee')
        _make_membership(account.id, company_b.id, 'accountant', can_edit_salary=True)
        emp = _make_employee(company_a.id, 'SEC01-V1')
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'actor_phone': actor.phone,
            'account': account.id,
            'emp': emp.id,
        }
    _login(client, ids['actor_phone'])

    response = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp'], 'user_id': ids['account']},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert 'Linked' in response.get_data(as_text=True)

    with app.app_context():
        db.session.expire_all()
        linked_emp = Employee.query.filter_by(company_id=ids['a'], id=ids['emp']).one()
        linked_user = User.query.filter_by(company_id=ids['a'], id=ids['account']).one()
        assert linked_emp.user_id == ids['account']
        assert linked_user.company_id == ids['a']
        assert linked_user.role == 'employee'
        memberships = UserCompany.query.filter_by(user_id=ids['account']).all()
        assert len(memberships) == 1
        assert memberships[0].company_id == ids['b']
        assert memberships[0].role == 'accountant'
        assert memberships[0].can_edit_salary is True
        audit = AuditLog.query.filter_by(company_id=ids['a'], action='employee_user_linked').one()
        assert audit.details['employee_id'] == 'SEC01-V1'
        assert audit.details['user_id'] == ids['account']
        assert _audit_count(ids['b'], 'employee_user_linked') == 0


def test_accountant_can_still_link_in_active_company(app, client):
    with app.app_context():
        company = _make_company('SEC01 Accountant Link Co')
        accountant = _make_user(company.id, '911900030', 'accountant')
        account = _make_user(company.id, '911900031', 'employee')
        emp = _make_employee(company.id, 'SEC01-AC1')
        db.session.commit()
        ids = {
            'company': company.id,
            'actor_phone': accountant.phone,
            'account': account.id,
            'emp': emp.id,
        }
    _login(client, ids['actor_phone'])

    response = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp'], 'user_id': ids['account']},
    )
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/settings/team')
    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id == ids['account']
        assert _audit_count(ids['company'], 'employee_user_linked') == 1


def test_remove_rejects_out_of_scope_and_missing_targets_without_changes(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Remove Alpha')
        company_b = _make_company('SEC01 Remove Beta')
        company_c = _make_company('SEC01 Remove Gamma')
        actor = _make_user(company_a.id, '911900040', 'owner')
        target_b = _make_user(company_b.id, '911900041', 'employee')
        target_no_company = _make_user(None, '911900042', 'employee')
        target_b_c = _make_user(company_b.id, '911900043', 'employee')
        _make_membership(target_b_c.id, company_c.id, 'accountant', can_edit_salary=True)
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'c': company_c.id,
            'actor_phone': actor.phone,
            'target_b': target_b.id,
            'target_no_company': target_no_company.id,
            'target_b_c': target_b_c.id,
        }
    _login(client, ids['actor_phone'])
    with app.app_context():
        audits_before = _audit_count(ids['a']) + _audit_count(ids['b']) + _audit_count(ids['c'])

    for target_id in (ids['target_b'], ids['target_no_company'], ids['target_b_c'], 999999):
        response = client.post(f'/settings/team/remove/{target_id}')
        assert response.status_code == 404

    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['target_b']).company_id == ids['b']
        assert db.session.get(User, ids['target_no_company']).company_id is None
        assert db.session.get(User, ids['target_b_c']).company_id == ids['b']
        membership = UserCompany.query.filter_by(user_id=ids['target_b_c'], company_id=ids['c']).one()
        assert membership.role == 'accountant'
        assert membership.can_edit_salary is True
        assert UserCompany.query.filter_by(company_id=ids['a']).count() == 0
        assert _audit_count(ids['a']) + _audit_count(ids['b']) + _audit_count(ids['c']) == audits_before
        assert _audit_count(ids['a'], 'team_member_removed') == 0
        assert _audit_count(ids['b'], 'team_member_removed') == 0
        assert _audit_count(ids['c'], 'team_member_removed') == 0


def test_remove_default_only_member_clears_only_active_company_access(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Default Remove Alpha')
        company_b = _make_company('SEC01 Default Remove Beta')
        actor = _make_user(company_a.id, '911900050', 'owner')
        target = _make_user(company_a.id, '911900051', 'employee')
        _make_membership(target.id, company_b.id, 'accountant', can_edit_salary=True)
        linked_employee = _make_employee(company_b.id, 'SEC01-D1', user_id=target.id)
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'actor_phone': actor.phone,
            'target': target.id,
            'linked_employee': linked_employee.id,
        }
    _login(client, ids['actor_phone'])

    response = client.post(f'/settings/team/remove/{ids["target"]}', follow_redirects=True)
    assert response.status_code == 200
    assert 'Team member removed' in response.get_data(as_text=True)

    with app.app_context():
        db.session.expire_all()
        removed = db.session.get(User, ids['target'])
        assert removed.company_id is None
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
        membership = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one()
        assert membership.role == 'accountant'
        assert membership.can_edit_salary is True
        assert Employee.query.filter_by(company_id=ids['b'], id=ids['linked_employee']).one().user_id == ids['target']
        audit = AuditLog.query.filter_by(company_id=ids['a'], action='team_member_removed').one()
        assert audit.details['removed_user_id'] == ids['target']
        assert removed.get_role_for_company(ids['a']) is None
        assert removed.get_role_for_company(ids['b']) == 'accountant'


def test_remove_explicit_member_with_other_default_preserves_default_and_links(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Explicit Remove Alpha')
        company_b = _make_company('SEC01 Explicit Remove Beta')
        company_c = _make_company('SEC01 Explicit Remove Gamma')
        actor = _make_user(company_a.id, '911900060', 'owner')
        target = _make_user(company_b.id, '911900061', 'employee')
        _make_membership(target.id, company_b.id, 'employee')
        _make_membership(target.id, company_a.id, 'accountant', can_edit_salary=True)
        _make_membership(target.id, company_c.id, 'owner')
        linked_employee = _make_employee(company_c.id, 'SEC01-E1', user_id=target.id)
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'c': company_c.id,
            'actor_phone': actor.phone,
            'target': target.id,
            'linked_employee': linked_employee.id,
        }
    _login(client, ids['actor_phone'])

    response = client.post(f'/settings/team/remove/{ids["target"]}', follow_redirects=True)
    assert response.status_code == 200

    with app.app_context():
        db.session.expire_all()
        removed = db.session.get(User, ids['target'])
        assert removed.company_id == ids['b']
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
        membership_b = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one()
        assert membership_b.role == 'employee'
        membership_c = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['c']).one()
        assert membership_c.role == 'owner'
        assert Employee.query.filter_by(company_id=ids['c'], id=ids['linked_employee']).one().user_id == ids['target']
        assert _audit_count(ids['a'], 'team_member_removed') == 1
        assert removed.get_role_for_company(ids['a']) is None
        assert removed.get_role_for_company(ids['b']) == 'employee'
        assert removed.get_role_for_company(ids['c']) == 'owner'


def test_remove_member_with_default_and_explicit_row_in_active_company(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Both Remove Alpha')
        company_b = _make_company('SEC01 Both Remove Beta')
        actor = _make_user(company_a.id, '911900070', 'owner')
        target = _make_user(company_a.id, '911900071', 'employee')
        _make_membership(target.id, company_a.id, 'employee')
        _make_membership(target.id, company_b.id, 'accountant', can_edit_salary=True)
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'actor_phone': actor.phone,
            'target': target.id,
        }
    _login(client, ids['actor_phone'])

    response = client.post(f'/settings/team/remove/{ids["target"]}', follow_redirects=True)
    assert response.status_code == 200

    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['target']).company_id is None
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
        membership = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one()
        assert membership.role == 'accountant'
        assert membership.can_edit_salary is True
        assert _audit_count(ids['a'], 'team_member_removed') == 1


def test_remove_self_is_blocked_without_changes(app, client):
    with app.app_context():
        company = _make_company('SEC01 Self Remove Co')
        owner = _make_user(company.id, '911900080', 'owner')
        _make_membership(owner.id, company.id, 'owner')
        db.session.commit()
        ids = {'company': company.id, 'owner': owner.id, 'owner_phone': owner.phone}
    _login(client, ids['owner_phone'])

    response = client.post(f'/settings/team/remove/{ids["owner"]}', follow_redirects=True)
    assert response.status_code == 200
    assert 'cannot remove yourself' in response.get_data(as_text=True).lower()

    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['owner']).company_id == ids['company']
        assert UserCompany.query.filter_by(user_id=ids['owner'], company_id=ids['company']).count() == 1
        assert _audit_count(ids['company'], 'team_member_removed') == 0


def test_owner_in_non_default_active_company_links_in_active_company_only(app, client):
    with app.app_context():
        company_default = _make_company('SEC01 NonDefault Link Default')
        company_active = _make_company('SEC01 NonDefault Link Active')
        actor = _make_user(company_default.id, '911900090', 'owner')
        _make_membership(actor.id, company_active.id, 'owner')
        emp_default = _make_employee(company_default.id, 'SEC01-ND1')
        user_default = _make_user(company_default.id, '911900091', 'employee')
        emp_active = _make_employee(company_active.id, 'SEC01-ND2')
        user_active = _make_user(company_active.id, '911900092', 'employee')
        db.session.commit()
        ids = {
            'default': company_default.id,
            'active': company_active.id,
            'actor': actor.id,
            'actor_phone': actor.phone,
            'emp_default': emp_default.id,
            'user_default': user_default.id,
            'emp_active': emp_active.id,
            'user_active': user_active.id,
        }
    _login(client, ids['actor_phone'])
    switch = client.get(f'/switch-company/{ids["active"]}')
    assert switch.status_code == 302

    rejected = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp_default'], 'user_id': ids['user_default']},
    )
    assert rejected.status_code == 404
    assert Employee.query.filter_by(company_id=ids['default'], id=ids['emp_default']).one().user_id is None

    accepted = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp_active'], 'user_id': ids['user_active']},
        follow_redirects=True,
    )
    assert accepted.status_code == 200

    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['default'], id=ids['emp_default']).one().user_id is None
        assert (
            Employee.query.filter_by(company_id=ids['active'], id=ids['emp_active']).one().user_id == ids['user_active']
        )
        assert db.session.get(User, ids['actor']).company_id == ids['default']
        assert _audit_count(ids['default'], 'employee_user_linked') == 0
        assert _audit_count(ids['active'], 'employee_user_linked') == 1


def test_owner_in_non_default_active_company_removes_in_active_company_only(app, client):
    with app.app_context():
        company_default = _make_company('SEC01 NonDefault Remove Default')
        company_active = _make_company('SEC01 NonDefault Remove Active')
        actor = _make_user(company_default.id, '911900100', 'owner')
        _make_membership(actor.id, company_active.id, 'owner')
        target_default = _make_user(company_default.id, '911900101', 'employee')
        target_active = _make_user(company_active.id, '911900102', 'employee')
        db.session.commit()
        ids = {
            'default': company_default.id,
            'active': company_active.id,
            'actor': actor.id,
            'actor_phone': actor.phone,
            'target_default': target_default.id,
            'target_active': target_active.id,
        }
    _login(client, ids['actor_phone'])
    switch = client.get(f'/switch-company/{ids["active"]}')
    assert switch.status_code == 302

    rejected = client.post(f'/settings/team/remove/{ids["target_default"]}')
    assert rejected.status_code == 404
    assert db.session.get(User, ids['target_default']).company_id == ids['default']

    accepted = client.post(f'/settings/team/remove/{ids["target_active"]}', follow_redirects=True)
    assert accepted.status_code == 200

    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['target_default']).company_id == ids['default']
        assert db.session.get(User, ids['target_active']).company_id is None
        assert db.session.get(User, ids['actor']).company_id == ids['default']
        assert _audit_count(ids['default'], 'team_member_removed') == 0
        assert _audit_count(ids['active'], 'team_member_removed') == 1


def test_settings_user_routes_keep_login_and_role_guards(app, client):
    with app.app_context():
        company = _make_company('SEC01 Guards Co')
        owner = _make_user(company.id, '911900110', 'owner')
        accountant = _make_user(company.id, '911900111', 'accountant')
        employee_user = _make_user(company.id, '911900112', 'employee')
        target = _make_user(company.id, '911900113', 'employee')
        account = _make_user(company.id, '911900114', 'employee')
        emp = _make_employee(company.id, 'SEC01-G1')
        db.session.commit()
        ids = {
            'company': company.id,
            'owner_phone': owner.phone,
            'accountant_phone': accountant.phone,
            'employee_phone': employee_user.phone,
            'target': target.id,
            'account': account.id,
            'emp': emp.id,
        }

    # Unauthenticated requests must be sent to login.
    anon = app.test_client()
    for response in (
        anon.post('/settings/link-employee', data={'employee_id': ids['emp'], 'user_id': ids['account']}),
        anon.post(f'/settings/team/remove/{ids["target"]}'),
    ):
        assert response.status_code == 302
        assert '/auth/login' in response.headers.get('Location', '')
    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id is None
        assert db.session.get(User, ids['target']).company_id == ids['company']
        assert _audit_count(ids['company'], 'employee_user_linked') == 0
        assert _audit_count(ids['company'], 'team_member_removed') == 0

    # Employee role is denied on both routes.
    _login(client, ids['employee_phone'])
    assert (
        client.post('/settings/link-employee', data={'employee_id': ids['emp'], 'user_id': ids['account']}).status_code
        == 403
    )
    assert client.post(f'/settings/team/remove/{ids["target"]}').status_code == 403

    # Accountant keeps link access but cannot remove team members.
    client.get('/auth/logout', follow_redirects=True)
    _login(client, ids['accountant_phone'])
    assert client.get('/settings/link-employee').status_code == 200
    assert client.post(f'/settings/team/remove/{ids["target"]}').status_code == 403

    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id is None
        assert db.session.get(User, ids['target']).company_id == ids['company']
        assert _audit_count(ids['company'], 'employee_user_linked') == 0
        assert _audit_count(ids['company'], 'team_member_removed') == 0


def _csrf_token_from(response):
    html = response.get_data(as_text=True)
    marker = 'name="csrf_token" value="'
    assert marker in html
    return html.split(marker, 1)[1].split('"', 1)[0]


def test_settings_user_routes_keep_csrf_protection(app):
    app.config['WTF_CSRF_ENABLED'] = True
    client = app.test_client()
    with app.app_context():
        company = _make_company('SEC01 CSRF Co')
        owner = _make_user(company.id, '911900120', 'owner')
        target = _make_user(company.id, '911900121', 'employee')
        account = _make_user(company.id, '911900122', 'employee')
        emp = _make_employee(company.id, 'SEC01-C1')
        db.session.commit()
        ids = {
            'company': company.id,
            'owner_phone': owner.phone,
            'target': target.id,
            'account': account.id,
            'emp': emp.id,
        }

    login_token = _csrf_token_from(client.get('/auth/login'))
    login_response = client.post(
        '/auth/login',
        data={'login_id': ids['owner_phone'], 'password': PASSWORD, 'csrf_token': login_token},
    )
    assert login_response.status_code == 302

    link_page = client.get('/settings/link-employee')
    assert link_page.status_code == 200
    link_token = _csrf_token_from(link_page)
    missing = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp'], 'user_id': ids['account']},
        follow_redirects=True,
    )
    assert missing.status_code == 200
    assert 'session expired' in missing.get_data(as_text=True).lower()
    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id is None
        assert _audit_count(ids['company'], 'employee_user_linked') == 0

    linked = client.post(
        '/settings/link-employee',
        data={
            'employee_id': ids['emp'],
            'user_id': ids['account'],
            'csrf_token': link_token,
        },
    )
    assert linked.status_code == 302
    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id == ids['account']
        assert _audit_count(ids['company'], 'employee_user_linked') == 1

    team_page = client.get('/settings/team')
    assert team_page.status_code == 200
    team_token = _csrf_token_from(team_page)
    missing_remove = client.post(f'/settings/team/remove/{ids["target"]}', follow_redirects=True)
    assert missing_remove.status_code == 200
    assert 'session expired' in missing_remove.get_data(as_text=True).lower()
    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['target']).company_id == ids['company']
        assert _audit_count(ids['company'], 'team_member_removed') == 0

    removed = client.post(
        f'/settings/team/remove/{ids["target"]}',
        data={'csrf_token': team_token},
    )
    assert removed.status_code == 302
    with app.app_context():
        db.session.expire_all()
        assert db.session.get(User, ids['target']).company_id is None
        assert _audit_count(ids['company'], 'team_member_removed') == 1


def _picker_user_ids(response):
    html = response.get_data(as_text=True)
    match = re.search(r'<select[^>]*id="user_id"[^>]*>(.*?)</select>', html, re.S)
    assert match, 'user_id picker missing'
    return {int(value) for value in re.findall(r'<option value="(\d+)"', match.group(1))}


def test_link_employee_picker_lists_only_accounts_post_will_accept(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Picker Alpha')
        company_b = _make_company('SEC01 Picker Beta')
        actor = _make_user(company_a.id, '911900200', 'owner')
        valid = _make_user(company_a.id, '911900201', 'employee')
        valid_after_deleted_link = _make_user(company_a.id, '911900202', 'employee')
        _make_employee(company_a.id, 'SEC01-P1', user_id=valid_after_deleted_link.id, is_deleted=True)
        target_owner = _make_user(company_a.id, '911900203', 'owner')
        target_accountant = _make_user(company_a.id, '911900204', 'accountant')
        target_effective_accountant = _make_user(company_a.id, '911900205', 'employee')
        _make_membership(target_effective_accountant.id, company_a.id, 'accountant')
        target_effective_owner = _make_user(company_a.id, '911900206', 'employee')
        _make_membership(target_effective_owner.id, company_a.id, 'owner')
        target_legacy_accountant = _make_user(company_a.id, '911900207', 'accountant')
        _make_membership(target_legacy_accountant.id, company_a.id, 'employee')
        target_already_linked = _make_user(company_a.id, '911900208', 'employee')
        _make_employee(company_a.id, 'SEC01-P2', user_id=target_already_linked.id)
        foreign_user = _make_user(company_b.id, '911900209', 'employee')
        foreign_member = _make_user(company_b.id, '911900210', 'employee')
        _make_membership(foreign_member.id, company_a.id, 'employee')
        emp = _make_employee(company_a.id, 'SEC01-P3')
        db.session.commit()
        ids = {
            'company': company_a.id,
            'actor_phone': actor.phone,
            'valid': valid.id,
            'valid_after_deleted_link': valid_after_deleted_link.id,
            'emp': emp.id,
            'excluded': [
                actor.id,
                target_owner.id,
                target_accountant.id,
                target_effective_accountant.id,
                target_effective_owner.id,
                target_legacy_accountant.id,
                target_already_linked.id,
                foreign_user.id,
                foreign_member.id,
            ],
        }
    _login(client, ids['actor_phone'])

    page = client.get('/settings/link-employee')
    assert page.status_code == 200
    visible_ids = _picker_user_ids(page)
    assert visible_ids == {ids['valid'], ids['valid_after_deleted_link']}
    assert visible_ids.isdisjoint(ids['excluded'])

    # A shown account is accepted by the POST handler.
    linked = client.post(
        '/settings/link-employee',
        data={'employee_id': ids['emp'], 'user_id': ids['valid']},
    )
    assert linked.status_code == 302
    assert linked.headers['Location'].endswith('/settings/team')
    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['company'], id=ids['emp']).one().user_id == ids['valid']
        assert _audit_count(ids['company'], 'employee_user_linked') == 1


def test_removed_default_company_user_can_login_select_remaining_company_and_use_its_settings(app, client):
    with app.app_context():
        company_a = _make_company('SEC01 Flow Removed Co')
        company_b = _make_company('SEC01 Flow Kept Co')
        actor = _make_user(company_a.id, '911900300', 'owner')
        target = _make_user(company_a.id, '911900301', 'employee')
        _make_membership(target.id, company_b.id, 'owner')
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'a_name': company_a.name,
            'b_name': company_b.name,
            'actor_phone': actor.phone,
            'target': target.id,
            'target_phone': target.phone,
        }

    _login(client, ids['actor_phone'])
    removed = client.post(f'/settings/team/remove/{ids["target"]}')
    assert removed.status_code == 302
    assert removed.headers['Location'].endswith('/settings/team')

    with app.app_context():
        db.session.expire_all()
        target_user = db.session.get(User, ids['target'])
        assert target_user.company_id is None
        assert target_user.company_id != ids['b']
        assert {company.id for company in target_user.companies} == {ids['b']}
        assert target_user.get_role_for_company(ids['a']) is None
        assert target_user.get_role_for_company(None) is None
        assert target_user.get_role_for_company(ids['b']) == 'owner'
        assert target_user.can_access_company(ids['a']) is False
        assert target_user.can_access_company(None) is False
        assert target_user.can_access_company(ids['b']) is True
        membership = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one()
        assert membership.role == 'owner'
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
        a_settings_before = _audit_count(ids['a'], 'company_settings_change')
        b_settings_before = _audit_count(ids['b'], 'company_settings_change')

    logout = client.get('/auth/logout', follow_redirects=True)
    assert logout.status_code == 200

    login = client.post(
        '/auth/login',
        data={'login_id': ids['target_phone'], 'password': PASSWORD},
        follow_redirects=False,
    )
    assert login.status_code == 302
    assert login.headers['Location'] == '/'
    with client.session_transaction() as session:
        assert session.get('active_company_id') is None

    home = client.get('/')
    assert home.status_code == 302
    assert home.headers['Location'].endswith('/companies')

    settings_before_choice = client.get('/settings/team')
    assert settings_before_choice.status_code == 302
    assert settings_before_choice.headers['Location'].endswith('/companies')

    companies = client.get('/companies')
    assert companies.status_code == 200
    companies_html = companies.get_data(as_text=True)
    assert ids['b_name'] in companies_html
    assert ids['a_name'] not in companies_html

    switch = client.post(f'/switch-company/{ids["b"]}')
    assert switch.status_code == 302
    assert switch.headers['Location'] == '/'
    with client.session_transaction() as session:
        assert session.get('active_company_id') == ids['b']

    dashboard = client.get('/')
    assert dashboard.status_code == 200
    assert ids['b_name'] in dashboard.get_data(as_text=True)

    team = client.get('/settings/team')
    assert team.status_code == 200
    team_html = team.get_data(as_text=True)
    assert ids['b_name'] in team_html
    assert ids['target_phone'] in team_html

    profile = client.get('/settings/company')
    assert profile.status_code == 200
    assert ids['b_name'] in profile.get_data(as_text=True)

    new_address = 'Fake SEC01 Kept Address'
    update = client.post(
        '/settings/company',
        data={
            'name': ids['b_name'],
            'address': new_address,
            'phone': '',
            'tin': '',
            'webhook_url': '',
            'webhook_secret': '',
        },
    )
    assert update.status_code == 302
    assert update.headers['Location'].endswith('/settings/company')
    with app.app_context():
        db.session.expire_all()
        assert db.session.get(Company, ids['b']).address == new_address
        assert db.session.get(Company, ids['a']).name == ids['a_name']
        assert db.session.get(Company, ids['a']).address != new_address
        assert _audit_count(ids['b'], 'company_settings_change') == b_settings_before + 1
        assert _audit_count(ids['a'], 'company_settings_change') == a_settings_before
        assert db.session.get(User, ids['target']).company_id is None

    # Regaining the removed company is impossible via either switch route.
    assert client.get(f'/switch-company/{ids["a"]}').status_code == 403
    assert client.post(f'/switch-company/{ids["a"]}').status_code == 403
    assert client.get(f'/companies/{ids["a"]}/switch').status_code == 403

    # A stale active-company session for the removed company is denied.
    with client.session_transaction() as session:
        session['active_company_id'] = ids['a']
    assert client.get('/settings/team').status_code == 403
    assert client.get('/settings/company').status_code == 403
    assert client.get('/settings/link-employee').status_code == 403
    assert client.post('/settings/company', data={'name': 'SEC01 Hacked A'}).status_code == 403
    stale_home = client.get('/')
    assert stale_home.status_code == 302
    assert stale_home.headers['Location'].endswith('/companies')

    restored = client.post(f'/switch-company/{ids["b"]}')
    assert restored.status_code == 302
    assert client.get('/settings/company').status_code == 200

    with app.app_context():
        db.session.expire_all()
        target_user = db.session.get(User, ids['target'])
        assert target_user.company_id is None
        assert target_user.company_id not in (ids['a'], ids['b'])
        assert db.session.get(Company, ids['a']).name == ids['a_name']
        assert db.session.get(Company, ids['b']).address == new_address
        membership = UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one()
        assert membership.role == 'owner'
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
        assert _audit_count(ids['a'], 'company_settings_change') == a_settings_before
        assert _audit_count(ids['b'], 'company_settings_change') == b_settings_before + 1


def _login_with_csrf(client, phone):
    page = client.get('/auth/login')
    token = _csrf_token_from(page)
    response = client.post(
        '/auth/login',
        data={'login_id': phone, 'password': PASSWORD, 'csrf_token': token},
    )
    assert response.status_code == 302
    return response


def _switch_form(html, company_id):
    for match in re.finditer(r'<form\b[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html, re.S):
        action, body = match.group(1), match.group(2)
        if action.endswith(f'/switch-company/{company_id}') or action.endswith(f'/companies/{company_id}/switch'):
            token_match = re.search(r'name="csrf_token" value="([^"]+)"', body)
            assert token_match, 'switch form is missing its CSRF token'
            return action, token_match.group(1)
    raise AssertionError(f'switch form for company {company_id} not found')


def _rendered_workspace_context(app, client, path):
    captured = {}

    def record_context(sender, template, context, **extra):
        captured.update(context)

    template_rendered.connect(record_context, app)
    try:
        response = client.get(path)
    finally:
        template_rendered.disconnect(record_context, app)
    return response, captured


def test_rendered_switch_form_with_csrf_keeps_removed_default_user_in_remaining_company(app, client):
    app.config['WTF_CSRF_ENABLED'] = True
    with app.app_context():
        company_a = _make_company('SEC01 CSRF Flow Removed')
        company_b = _make_company('SEC01 CSRF Flow Kept')
        actor = _make_user(company_a.id, '911900400', 'owner')
        target = _make_user(company_a.id, '911900401', 'employee')
        _make_membership(target.id, company_b.id, 'owner')
        b_employee = _make_employee(company_b.id, 'SEC01-CF1')
        b_user = _make_user(company_b.id, '911900402', 'employee')
        db.session.commit()
        ids = {
            'a': company_a.id,
            'b': company_b.id,
            'a_name': company_a.name,
            'b_name': company_b.name,
            'actor_phone': actor.phone,
            'target': target.id,
            'target_phone': target.phone,
            'b_employee': b_employee.id,
            'b_user': b_user.id,
        }

    _login_with_csrf(client, ids['actor_phone'])
    team_page = client.get('/settings/team')
    assert team_page.status_code == 200
    remove_token = _csrf_token_from(team_page)
    removed = client.post(
        f'/settings/team/remove/{ids["target"]}',
        data={'csrf_token': remove_token},
    )
    assert removed.status_code == 302
    assert removed.headers['Location'].endswith('/settings/team')

    with app.app_context():
        db.session.expire_all()
        target_user = db.session.get(User, ids['target'])
        assert target_user.company_id is None
        assert {company.id for company in target_user.companies} == {ids['b']}
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0

    assert client.get('/auth/logout').status_code == 302
    login = _login_with_csrf(client, ids['target_phone'])
    assert login.headers['Location'] == '/'

    home = client.get('/')
    assert home.status_code == 302
    assert home.headers['Location'].endswith('/companies')

    companies = client.get('/companies')
    assert companies.status_code == 200
    companies_html = companies.get_data(as_text=True)
    assert ids['b_name'] in companies_html
    assert ids['a_name'] not in companies_html
    assert f'/switch-company/{ids["a"]}' not in companies_html
    assert f'/companies/{ids["a"]}/switch' not in companies_html

    action, switch_token = _switch_form(companies_html, ids['b'])
    switch = client.post(action, data={'csrf_token': switch_token})
    assert switch.status_code == 302
    assert switch.headers['Location'] == '/'
    with client.session_transaction() as session:
        assert session.get('active_company_id') == ids['b']

    dashboard = client.get('/')
    assert dashboard.status_code == 200
    assert ids['b_name'] in dashboard.get_data(as_text=True)

    unrelated, unrelated_context = _rendered_workspace_context(app, client, '/referral')
    assert unrelated.status_code == 200
    assert unrelated_context['workspace_company'] is None
    assert unrelated_context['workspace_role'] == 'employee'

    link_page = client.get('/settings/link-employee')
    assert link_page.status_code == 200
    link_token = _csrf_token_from(link_page)
    linked = client.post(
        '/settings/link-employee',
        data={
            'employee_id': ids['b_employee'],
            'user_id': ids['b_user'],
            'csrf_token': link_token,
        },
    )
    assert linked.status_code == 302
    assert linked.headers['Location'].endswith('/settings/team')

    with app.app_context():
        db.session.expire_all()
        assert Employee.query.filter_by(company_id=ids['b'], id=ids['b_employee']).one().user_id == ids['b_user']
        assert _audit_count(ids['b'], 'employee_user_linked') == 1
        assert _audit_count(ids['a'], 'employee_user_linked') == 0
        assert db.session.get(User, ids['target']).company_id is None
        assert db.session.get(Company, ids['a']).name == ids['a_name']
        assert db.session.get(Company, ids['b']).name == ids['b_name']

    # The removed company stays inaccessible even with a valid CSRF token.
    assert client.get(f'/switch-company/{ids["a"]}').status_code == 403
    assert client.post(f'/switch-company/{ids["a"]}', data={'csrf_token': switch_token}).status_code == 403
    assert client.get(f'/companies/{ids["a"]}/switch').status_code == 403

    with client.session_transaction() as session:
        session['active_company_id'] = ids['a']
    assert client.get('/settings/team').status_code == 403
    assert client.get('/settings/link-employee').status_code == 403
    stale_home = client.get('/')
    assert stale_home.status_code == 302
    assert stale_home.headers['Location'].endswith('/companies')

    with app.app_context():
        db.session.expire_all()
        target_user = db.session.get(User, ids['target'])
        assert target_user.company_id is None
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['b']).one().role == 'owner'
        assert UserCompany.query.filter_by(user_id=ids['target'], company_id=ids['a']).count() == 0
