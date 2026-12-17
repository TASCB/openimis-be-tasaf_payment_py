import json

from django.db import migrations

# PCT Officer creates programmes, payment plans and windows; the PCT Manager approves them (270311)
# in Approvals, so the window Tasks check (payment_cycle gql_check_payment_cycle) is switched off.
GRANT = {
    'PCT Officer': (160002, 209001, 157102, 200002),
    'PCT Manager': (270311,),
}
CHECK_KEY = 'gql_check_payment_cycle'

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


def _window_tasks(apps, enabled):
    ModuleConfiguration = apps.get_model('core', 'ModuleConfiguration')
    row = ModuleConfiguration.objects.filter(module='payment_cycle', layer='be').first()
    if row is None:
        if enabled:
            return
        row = ModuleConfiguration(module='payment_cycle', layer='be', version='1', config='{}')
    config = json.loads(row.config or '{}')
    if enabled:
        config.pop(CHECK_KEY, None)
    else:
        config[CHECK_KEY] = False
    row.config = json.dumps(config)
    row.save()


def forwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _grant(cursor, role, right)
    _window_tasks(apps, enabled=False)


def backwards(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANT.items():
            for right in rights:
                _revoke(cursor, role, right)
    _window_tasks(apps, enabled=True)


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0080_epayment_officer_registry_case_charges'),
        ('core', '0001_initial'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
