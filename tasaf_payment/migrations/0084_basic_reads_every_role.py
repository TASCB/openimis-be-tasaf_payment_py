from django.db import migrations

# Basics for every role (17 Dec): council roles read Training and Communications; every TASAF staff role
# gets the Unified calendar. Same lists as the role catalogue's _add_basic_reads.
TRAINING_READ = (210101, 210201, 210301, 210401, 210501, 210601, 210701, 210801, 210901, 211001, 211101, 211201,
                 211301, 211401)
COMMS_READ = (220101, 220201, 220301, 220401, 220501, 220601, 220701, 220801, 220901, 221001, 221101, 221201,
              221301, 221401, 221501, 221601, 221701, 221801, 221901)
COUNCIL_ROLES = ('PSSN Coordinator', 'PAA Facilitator', 'Council Coordinator')
STAFF_ROLES = (
    'E-Payment Officer', 'E-Payment Coordinator', 'Payment Approver', 'Disbursement Manager',
    'Disbursement Signer - Director of Programs', 'Disbursement Signer - Executive Director',
    'Disbursement Signer - DFA', 'PCT Officer', 'PCT Manager', 'GRM Intake', 'Grievance Officer',
    'Grievance Manager', 'M&E Officer', 'M&E Manager', 'System Administrator', 'Access Request Sponsor',
    'ICT Access Approver', 'Internal Auditor', 'Director of Programs', 'TMO', 'TMU Reviewer',
    'Coordination Officer (maker)', 'Coordination Line Manager', 'Coordination Officer (approver)',
    'Coordination Manager', 'Communications Officer', 'Communications Manager', 'Executive Viewer',
    'Finance and Administration Viewer', 'Delivery Systems Viewer', 'Programs Viewer', 'Registry Viewer',
    'Reports Viewer',
)
UNIFIED_CALENDAR = 251602

GRANT = {**{role: TRAINING_READ + COMMS_READ for role in COUNCIL_ROLES},
         **{role: (UNIFIED_CALENDAR,) for role in STAFF_ROLES}}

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


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _grant(cursor, role, right)


def backwards(apps, schema_editor):
    pass  # grants only: a role may have held these rights before, so nothing is taken back


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0083_account_check_payment_change_source'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
