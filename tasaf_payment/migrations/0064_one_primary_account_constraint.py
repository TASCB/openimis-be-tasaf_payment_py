# Its own migration, so the index is built once the household column is filled.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0063_one_primary_account_per_household'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='paymentaccount',
            constraint=models.UniqueConstraint(condition=models.Q(('is_deleted', False), ('is_primary', True)), fields=('group',), name='tasaf_pa_one_primary_per_household'),
        ),
    ]
