from django.db import migrations

SIGN = 270305
ROLE = 'Internal Auditor'


def grant(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
            SELECT r."RoleID", %s, NOW(), 1
            FROM "tblRole" r
            WHERE r."RoleName" = %s AND r."ValidityTo" IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM "tblRoleRight" x
                  WHERE x."RoleID" = r."RoleID" AND x."RightID" = %s AND x."ValidityTo" IS NULL
              )
            """,
            [SIGN, ROLE, SIGN],
        )


def revoke(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN (
                SELECT r."RoleID" FROM "tblRole" r WHERE r."ValidityTo" IS NULL AND r."RoleName" = %s)
            """,
            [SIGN, ROLE],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0055_pre_audit_to_internal_auditor'),
    ]

    operations = [migrations.RunPython(grant, revoke)]
