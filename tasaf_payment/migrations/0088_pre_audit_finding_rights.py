from django.db import migrations

GRANT = {'Internal Auditor': (270203,), 'PCT Officer': (270204,)}

ROLE = 'SELECT "RoleID" FROM "tblRole" WHERE "RoleName" = %s AND "ValidityTo" IS NULL'


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                cursor.execute(
                    f"""
                    INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
                    SELECT r."RoleID", %s, NOW(), 1 FROM ({ROLE}) r
                    WHERE NOT EXISTS (SELECT 1 FROM "tblRoleRight" x
                                      WHERE x."RoleID" = r."RoleID" AND x."RightID" = %s AND x."ValidityTo" IS NULL)
                    """,
                    [right, role, right],
                )


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                cursor.execute(
                    f"""UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
                        WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN ({ROLE})""",
                    [right, role],
                )


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0087_pre_audit_findings'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
