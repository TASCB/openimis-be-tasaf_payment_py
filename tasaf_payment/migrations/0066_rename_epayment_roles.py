from django.db import migrations

RENAMES = (('Disbursement Maker', 'E-Payment Officer'), ('Finance Manager (Reviewer)', 'E-Payment Coordinator'))


def _rename(schema_editor, pairs):
    with schema_editor.connection.cursor() as cursor:
        for old, new in pairs:
            cursor.execute(
                """
                UPDATE "tblRole" SET "RoleName" = %s
                WHERE "RoleName" = %s AND "ValidityTo" IS NULL
                  AND NOT EXISTS (SELECT 1 FROM "tblRole" WHERE "RoleName" = %s AND "ValidityTo" IS NULL)
                """,
                [new, old, new],
            )


def forwards(apps, schema_editor):
    _rename(schema_editor, RENAMES)


def backwards(apps, schema_editor):
    _rename(schema_editor, [(new, old) for old, new in RENAMES])


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0065_full_account_numbers_for_reviewers'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
