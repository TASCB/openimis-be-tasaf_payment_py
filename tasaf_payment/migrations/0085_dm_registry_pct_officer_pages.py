from django.db import migrations

# Disbursement Manager reads the registry (no imports); PCT Officer gets the rights the programme, payment plan
# and payroll pages need to open (their pages are hidden without update/create). Same as the role catalogue.
GRANT = {
    'Disbursement Manager': (159001, 180001, 260001, 260011, 260051, 260061),
    'PCT Officer': (160003, 157103, 202002),
}

ROLE = 'SELECT "RoleID" FROM "tblRole" WHERE "RoleName" = %s AND "ValidityTo" IS NULL'


def _grant(cursor, role, right):
    cursor.execute(
        f"""
        INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
        SELECT r."RoleID", %s, NOW(), 1 FROM ({ROLE}) r
        WHERE NOT EXISTS (SELECT 1 FROM "tblRoleRight" x
                          WHERE x."RoleID" = r."RoleID" AND x."RightID" = %s AND x."ValidityTo" IS NULL)
        """,
        [right, role, right],
    )


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _grant(cursor, role, right)


def backwards(apps, schema_editor):
    pass  # grants only: a role may have held these rights before, so nothing is taken back


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0084_basic_reads_every_role'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
