from django.db import migrations

ARCHIVES = (260001, 260011, 260051, 260061)
GRANT = {
    'PCT Officer': (200001, 202001, 157101, 201001, 160001, 151201, 270202, 270501, 270801, 251602,
                    270401, 270402, *ARCHIVES),
    'PCT Manager': (271001, 270202, 270501, 270401, 270402, 270403, *ARCHIVES,
                    290101, 290102, 290201, 290205, 290301, 290401, 290501),
}
REVOKE = {}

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


def _revoke(cursor, role, right):
    cursor.execute(
        f"""UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN ({ROLE})""",
        [right, role],
    )


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _grant(cursor, role, right)
        for role, rights in REVOKE.items():
            for right in rights:
                _revoke(cursor, role, right)


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _revoke(cursor, role, right)
        for role, rights in REVOKE.items():
            for right in rights:
                _grant(cursor, role, right)


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0067_epayment_unit_rights'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
