from django.db import migrations

VIEW, REQUEST, APPROVE = 271101, 271102, 271103
SIGNERS = ('Disbursement Signer - Director of Programs', 'Disbursement Signer - Executive Director',
           'Disbursement Signer - DFA')
GRANTS = {
    VIEW: ('Disbursement Maker', 'Finance Manager (Reviewer)', 'Internal Auditor', 'IMIS Administrator', *SIGNERS),
    REQUEST: ('Disbursement Maker', 'IMIS Administrator'),
    APPROVE: ('Finance Manager (Reviewer)', 'IMIS Administrator'),
}


def grant(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for right, roles in GRANTS.items():
            for role in roles:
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
                    [right, role, right],
                )


def revoke(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute('UPDATE "tblRoleRight" SET "ValidityTo" = NOW() '
                       'WHERE "RightID" = ANY(%s) AND "ValidityTo" IS NULL', [list(GRANTS)])


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0059_payment_cycle_closure'),
    ]

    operations = [migrations.RunPython(grant, revoke)]
