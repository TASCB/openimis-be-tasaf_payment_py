from django.db import migrations

# Generate checks every new endtoEndId against benefit codes; without this each check reads the whole table.
INDEX = 'tasaf_benefitconsumption_code'


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('tasaf_payment', '0078_window_signoff_rights'),
    ]

    operations = [
        migrations.RunSQL(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{INDEX}" ON "payroll_benefitconsumption" ("code")',
            f'DROP INDEX CONCURRENTLY IF EXISTS "{INDEX}"',
        ),
    ]
