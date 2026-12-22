from django.db import migrations

OLD, NEW = 'Internal Audit clearance', 'Director of Internal Audit clearance'


def _rename(old, new):
    def run(apps, schema_editor):
        with schema_editor.connection.cursor() as cursor:
            cursor.execute('UPDATE approval_approvalstep SET label = %s WHERE code = %s AND label = %s',
                           [new, 'INTERNAL_AUDIT', old])
            cursor.execute(
                """UPDATE "tasaf_Disbursement"
                   SET "Json_ext" = jsonb_set("Json_ext", '{returned,step}', to_jsonb(%s::text))
                   WHERE "Json_ext" -> 'returned' ->> 'step' = %s""", [new, old])
            cursor.execute(
                """UPDATE "tasaf_Disbursement" SET "Json_ext" = jsonb_set("Json_ext", '{holds}', (
                       SELECT jsonb_agg(CASE WHEN h ->> 'step' = %s
                                             THEN jsonb_set(h, '{step}', to_jsonb(%s::text)) ELSE h END)
                       FROM jsonb_array_elements("Json_ext" -> 'holds') h))
                   WHERE jsonb_typeof("Json_ext" -> 'holds') = 'array'
                     AND EXISTS (SELECT 1 FROM jsonb_array_elements("Json_ext" -> 'holds') h
                                 WHERE h ->> 'step' = %s)""",
                [old, new, old])
            cursor.execute(
                """UPDATE "tasaf_PaylistItem" SET "Json_ext" = jsonb_set("Json_ext", '{held_by_signer,step}',
                                                                         to_jsonb(%s::text))
                   WHERE "Json_ext" -> 'held_by_signer' ->> 'step' = %s""", [new, old])
    return run


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0089_pre_audit_one_open_finding'),
        ('approval', '0004_approvalstep_assigned_group_id'),
    ]

    operations = [migrations.RunPython(_rename(OLD, NEW), _rename(NEW, OLD))]
