import copy
import json

from django.db import migrations

MENUS = {
    'ReportMainMenu': (
        {'id': 'grievance.reportsTab'},
        {'id': 'tasafPayment.reportsTab'},
        {'id': 'tasafPayment.auditReportsTab'},
        {'id': 'caseManagement.reportsTab'},
    ),
    'GrievanceMainMenu': (
        {'id': 'grievance.add', 'icon': 'Add'},
        {'id': 'grievance.grievances'},
        {'id': 'grievance.categories', 'icon': 'ListAlt'},
        {'id': 'grievance.types', 'icon': 'ListAlt'},
        {'id': 'grievance.channels', 'icon': 'ListAlt'},
        {'id': 'grievance.dashboard', 'icon': 'Dashboard'},
    ),
    'PSSN2RegistryMenu': (
        {'id': 'legacy_individual.groups'},
        {'id': 'legacy_individual.individuals'},
        {'id': 'legacy_individual.rm4Groups'},
        {'id': 'legacy_individual.rm4Individuals'},
        {'id': 'legacy_individual.imports'},
    ),
}
RENAMED = {'PSSN2RegistryMenu': {'name': 'Other Registry', 'description': 'Legacy and RM4 archive registries'}}


def _replaced(entry_id):
    return entry_id == 'report.reports' or entry_id.startswith('grievance.reports.')


def with_current_menus(config):
    result = copy.deepcopy(config)
    for menu in result.get('menus') or []:
        wanted = MENUS.get(menu.get('id'))
        if wanted is None:
            continue
        ids = {entry['id'] for entry in wanted}
        added_by_hand = [
            entry for entry in menu.get('submenus') or []
            if entry.get('id') not in ids and not _replaced(entry.get('id') or '')
        ]
        menu['submenus'] = [
            {**entry, 'position': position} for position, entry in enumerate([*wanted, *added_by_hand], start=1)
        ]
        menu.update(RENAMED.get(menu['id'], {}))
    return result


def forwards(apps, schema_editor):
    ModuleConfiguration = apps.get_model('core', 'ModuleConfiguration')
    for row in ModuleConfiguration.objects.filter(module='fe-core', layer='fe'):
        config = json.loads(row.config or '{}')
        updated = with_current_menus(config)
        if updated != config:
            ModuleConfiguration.objects.filter(pk=row.pk).update(config=json.dumps(updated))


class Migration(migrations.Migration):

    dependencies = [
        ('tasaf_payment', '0090_director_of_internal_audit_step'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
