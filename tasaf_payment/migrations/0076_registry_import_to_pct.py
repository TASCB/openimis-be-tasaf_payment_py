from django.db import migrations

DATA_IMPORT = (159002, 953001, 953002, 953101, 260021, 260031, 260041)
GRANT = {'PCT Officer': DATA_IMPORT, 'PCT Manager': DATA_IMPORT, 'E-Payment Officer': (270104,)}
REVOKE = {'Data Import Officer': DATA_IMPORT}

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
        cursor.execute(
            """UPDATE "tblRole" SET "ValidityTo" = NOW(), "IsBlocked" = TRUE
               WHERE "RoleName" = 'Data Import Officer' AND "ValidityTo" IS NULL
                 AND NOT EXISTS (SELECT 1 FROM "tblUserRole" u
                                 WHERE u."RoleID" = "tblRole"."RoleID" AND u."ValidityTo" IS NULL)""")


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
        ('tasaf_payment', '0075_retire_stub_roles'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
