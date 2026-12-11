from django.db import migrations, models
from django.db.models import OuterRef, Subquery
import django.db.models.deletion


def fill_households(apps, schema_editor):
    PaymentAccount = apps.get_model('tasaf_payment', 'PaymentAccount')
    GroupBeneficiary = apps.get_model('social_protection', 'GroupBeneficiary')
    PaymentAccount.objects.filter(group_beneficiary__isnull=False).update(group_id=Subquery(
        GroupBeneficiary.objects.filter(id=OuterRef('group_beneficiary_id')).values('group_id')[:1]))


def keep_one_primary(apps, schema_editor):
    from tasaf_payment.primary_account import demote_extra_primaries
    demoted = demote_extra_primaries(apps.get_model('tasaf_payment', 'PaymentAccount'),
                                     apps.get_model('tasaf_payment', 'PaylistItem'))
    if demoted:
        print(f'\n  {demoted} extra primary account(s) set to not primary (one primary per household)')


class Migration(migrations.Migration):

    dependencies = [
        ('individual', '0003_group_groupindividual_historicalgroup_historicalgroupindividual'),
        ('tasaf_payment', '0062_paa_review_and_audit_rights'),
    ]

    operations = [
        migrations.AlterField(
            model_name='historicalpaymentaccount',
            name='is_primary',
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name='paymentaccount',
            name='is_primary',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='historicalpaymentaccount',
            name='group',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='individual.group'),
        ),
        migrations.AddField(
            model_name='paymentaccount',
            name='group',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.DO_NOTHING, related_name='payment_accounts', to='individual.group'),
        ),
        migrations.RunPython(fill_households, migrations.RunPython.noop),
        migrations.RunPython(keep_one_primary, migrations.RunPython.noop),
        # Flush the deferred FK checks so the column's index can be built.
        migrations.RunSQL('SET CONSTRAINTS ALL IMMEDIATE', migrations.RunSQL.noop),
    ]
