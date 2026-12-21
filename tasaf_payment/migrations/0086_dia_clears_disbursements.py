from django.db import migrations

DIA = 'Disbursement Signer - DIA'
SIGN = 270305
DIA_RIGHTS = (SIGN, 270301, 200001, 202001, 157101, 201001, 160001, 151201, 270801, 271101,
              270501, 270202, 271001, 280001, 280002, 280003)
REVOKE = {'Internal Auditor': (SIGN,)}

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
        cursor.execute(
            f"""
            INSERT INTO "tblRole" ("RoleUUID", "RoleName", "IsSystem", "IsBlocked", "ValidityFrom", "AuditUserID")
            SELECT gen_random_uuid()::text, %s, 0, FALSE, NOW(), 1
            WHERE NOT EXISTS ({ROLE})
            """,
            [DIA, DIA],
        )
        for right in DIA_RIGHTS:
            _grant(cursor, DIA, right)
        for role, rights in REVOKE.items():
            for right in rights:
                _revoke(cursor, role, right)


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in REVOKE.items():
            for right in rights:
                _grant(cursor, role, right)


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0085_dm_registry_pct_officer_pages'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
