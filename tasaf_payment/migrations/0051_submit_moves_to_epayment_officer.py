from django.db import migrations

SUBMIT = 270304
SIGNER, OFFICER = 'Payment Approver', 'Disbursement Maker'


def _grant(cursor, role_name):
    cursor.execute(
        """
        INSERT INTO "tblRoleRight" ("RoleID", "RightID", "ValidityFrom", "AuditUserId")
        SELECT r."RoleID", %s, NOW(), 1
        FROM "tblRole" r
        WHERE r."ValidityTo" IS NULL AND r."RoleName" = %s
          AND NOT EXISTS (
              SELECT 1 FROM "tblRoleRight" x
              WHERE x."RoleID" = r."RoleID" AND x."RightID" = %s AND x."ValidityTo" IS NULL
          )
        """,
        [SUBMIT, role_name, SUBMIT],
    )


def _revoke(cursor, role_name):
    cursor.execute(
        """
        UPDATE "tblRoleRight" SET "ValidityTo" = NOW()
        WHERE "RightID" = %s AND "ValidityTo" IS NULL AND "RoleID" IN (
            SELECT r."RoleID" FROM "tblRole" r WHERE r."ValidityTo" IS NULL AND r."RoleName" = %s)
        """,
        [SUBMIT, role_name],
    )


def forward(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        _grant(cursor, OFFICER)
        _revoke(cursor, SIGNER)


def backward(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        _grant(cursor, SIGNER)
        _revoke(cursor, OFFICER)


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0050_account_check_tips_channel'),
    ]

    operations = [migrations.RunPython(forward, backward)]
