from django.db import migrations

RUN, VIEW = 270201, 270202
AUDITOR = 'Internal Auditor'
KEEP_RUN = (AUDITOR, 'IMIS Administrator')
GENERATE = 270302


def grant(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for right in (RUN, VIEW):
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
                [right, AUDITOR, right],
            )
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN (
                SELECT r."RoleID" FROM "tblRole" r WHERE r."ValidityTo" IS NULL AND NOT r."RoleName" = ANY(%s))
            """,
            [RUN, list(KEEP_RUN)],
        )


def revoke(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
            WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN (
                SELECT r."RoleID" FROM "tblRole" r WHERE r."ValidityTo" IS NULL AND r."RoleName" = %s)
            """,
            [RUN, AUDITOR],
        )
        cursor.execute(
            """
            INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
            SELECT DISTINCT rr."RoleID", %s, NOW(), 1
            FROM "tblRoleRight" rr
            WHERE rr."RightID" = %s AND rr."ValidityTo" IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM "tblRoleRight" x
                  WHERE x."RoleID" = rr."RoleID" AND x."RightID" = %s AND x."ValidityTo" IS NULL
              )
            """,
            [RUN, GENERATE, RUN],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0054_account_check_all_accounts'),
    ]

    operations = [migrations.RunPython(grant, revoke)]
