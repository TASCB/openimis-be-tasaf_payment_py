from django.db import migrations

UNUSED = """
    SELECT r."RoleID" FROM "tblRole" r
    WHERE r."RoleName" LIKE '%%(stub)' AND r."IsSystem" = 0 AND r."ValidityTo" IS NULL
      AND NOT EXISTS (SELECT 1 FROM "tblUserRole" u WHERE u."RoleID" = r."RoleID" AND u."ValidityTo" IS NULL)
"""


def retire(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f'UPDATE "tblRoleRight" SET "ValidityTo" = NOW() '
                       f'WHERE "ValidityTo" IS NULL AND "RoleID" IN ({UNUSED})', [])
        cursor.execute(f'UPDATE "tblRole" SET "ValidityTo" = NOW(), "IsBlocked" = TRUE '
                       f'WHERE "RoleID" IN ({UNUSED})', [])


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0074_district_roles_rights'),
    ]

    operations = [migrations.RunPython(retire, migrations.RunPython.noop)]
