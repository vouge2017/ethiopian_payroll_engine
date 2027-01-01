import os

import click
from flask_migrate import stamp

from payroll_engine import create_app, db

app = create_app()

@app.cli.command("init-db")
def init_db():
    """Initialize the database for local development.

    Creates every table from the models and stamps Alembic at the migration
    head. This is the SQLite-friendly setup path: the full migration history
    uses ALTER TABLE / ADD CONSTRAINT statements SQLite cannot run, so
    ``flask db upgrade`` is for PostgreSQL. Run ``flask db upgrade`` instead
    when you develop against PostgreSQL.
    """
    db.create_all()
    stamp()
    print("Database initialized (tables created, migrations stamped at head).")


@app.cli.command("seed-tax-rules")
def seed_tax_rules_cmd():
    """Seed the initial 2025 tax rule (idempotent; payroll needs it)."""
    from seed_tax_rules import seed

    seed()

@app.cli.command("seed-db")
def seed_db():
    """Seed database with sample data."""

    from payroll_engine.models import Company, Employee, User

    # Create demo company
    company = Company(name="Demo Company")
    db.session.add(company)
    db.session.flush()
    from payroll_engine.catalog import seed_company_catalog

    seed_company_catalog(company.id, commit=False)
    db.session.commit()

    # Create admin user
    admin = User(email="admin@demo.com", company_id=company.id, role="owner")
    admin.set_password("password123")
    db.session.add(admin)

    # Create sample employees
    employees = [
        Employee(employee_id="EMP001", name="Abebe Kebede", basic_salary=8000, allowances=2000, bank_or_telebirr="telebirr:0912345678", company_id=company.id),
        Employee(employee_id="EMP002", name="Bekelech Wondimu", basic_salary=12000, allowances=3000, bank_or_telebirr="bank:cbe", company_id=company.id),
        Employee(employee_id="EMP003", name="Daniel Tesfaye", basic_salary=5000, allowances=1000, bank_or_telebirr="telebirr:0987654321", company_id=company.id),
    ]
    for emp in employees:
        db.session.add(emp)

    db.session.commit()
    print("Database seeded.")
    print("  Admin: admin@demo.com / password123")
    print("  Company: Demo Company")
    print(f"  Employees: {len(employees)}")

@app.cli.command("seed-staging")
@click.option("--database-name", required=True)
@click.option("--database-host", required=True)
def seed_staging_cmd(database_name, database_host):
    """Provision the explicitly selected synthetic preview database."""
    from seed_staging import PreviewSeedError, seed

    try:
        result = seed(
            database_name=database_name,
            database_host=database_host,
            owner_password=os.environ.get("PREVIEW_OWNER_PASSWORD"),
            accountant_password=os.environ.get("PREVIEW_ACCOUNTANT_PASSWORD"),
        )
    except PreviewSeedError as error:
        raise click.ClickException(str(error)) from None
    except Exception as error:
        raise click.ClickException(f"Preview seed failed ({type(error).__name__}).") from None
    click.echo(result["status"])


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True, host="0.0.0.0", port=5000)
