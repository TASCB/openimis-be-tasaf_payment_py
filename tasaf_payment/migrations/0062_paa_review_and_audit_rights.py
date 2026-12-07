from django.db import migrations

VIEW, CONFIRM, OVERRIDE, AUDIT_REPORTS = 271001, 271002, 271003, 270802
GRANTS = {
    VIEW: ('PSSN Coordinator', 'TMO', 'TMU Reviewer', 'Disbursement Maker', 'Internal Auditor',
           'IMIS Administrator'),
    CONFIRM: ('PSSN Coordinator', 'IMIS Administrator'),
    OVERRIDE: ('TMU Reviewer', 'IMIS Administrator'),
    AUDIT_REPORTS: ('Internal Auditor', 'IMIS Administrator'),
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
        ('tasaf_payment', '0061_paa_district_review'),
    ]

    operations = [migrations.RunPython(grant, revoke)]
