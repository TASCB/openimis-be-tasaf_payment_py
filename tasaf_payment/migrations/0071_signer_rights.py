from django.db import migrations

SIGNER_CONTEXT = (270501, 270202, 271001)
GRANT = {
    'Disbursement Signer - Director of Programs': SIGNER_CONTEXT,
    'Disbursement Signer - Executive Director': SIGNER_CONTEXT,
    'Disbursement Signer - DFA': SIGNER_CONTEXT,
}
REVOKE = {'Payment Approver': (290501,)}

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
        ('tasaf_payment', '0070_internal_audit_rights'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
