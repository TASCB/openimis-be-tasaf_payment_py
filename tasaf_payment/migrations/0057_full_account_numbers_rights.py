from django.db import migrations

VIEW_MASKED = 900101
ROLES = ('Disbursement Maker', 'PAA Facilitator', 'TMO', 'TMU Reviewer', 'IMIS Administrator')


def grant(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role in ROLES:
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
                [VIEW_MASKED, role, VIEW_MASKED],
            )


def revoke(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN (
                SELECT r."RoleID" FROM "tblRole" r WHERE r."ValidityTo" IS NULL AND r."RoleName" = ANY(%s))
            """,
            [VIEW_MASKED, list(ROLES)],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0056_internal_audit_clearance_right'),
    ]

    operations = [migrations.RunPython(grant, revoke)]
