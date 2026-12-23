from importlib import import_module
from unittest import TestCase

with_current_menus = import_module(
    'tasaf_payment.migrations.0091_reports_grievance_registry_menus').with_current_menus


def _ids(config, menu_id):
    return [e['id'] for m in config['menus'] if m['id'] == menu_id for e in m['submenus']]


class CurrentMenusTest(TestCase):
    config = {'theme': {'name': 'corporateTeal'}, 'menus': [
        {'id': 'ReportMainMenu', 'name': 'Reports', 'submenus': [
            {'position': 1, 'id': 'report.reports'},
            {'position': 2, 'id': 'grievance.reports.CHANNEL'},
            {'position': 3, 'id': 'other.report', 'icon': 'Star'}]},
        {'id': 'PSSN2RegistryMenu', 'name': 'PSSN II Registry', 'submenus': []},
        {'id': 'TasksMainMenu', 'name': 'Tasks', 'submenus': [{'position': 1, 'id': 'task.allTasks'}]},
    ]}

    def test_old_reports_are_replaced_and_hand_added_entries_stay(self):
        self.assertEqual(_ids(with_current_menus(self.config), 'ReportMainMenu'), [
            'grievance.reportsTab', 'tasafPayment.reportsTab', 'tasafPayment.auditReportsTab',
            'caseManagement.reportsTab', 'other.report'])

    def test_registry_is_renamed_and_the_rest_is_untouched(self):
        result = with_current_menus(self.config)
        self.assertEqual(result['menus'][1]['name'], 'Other Registry')
        self.assertEqual(result['menus'][2], self.config['menus'][2])
        self.assertEqual(result['theme'], self.config['theme'])

    def test_second_run_changes_nothing_and_no_menus_is_fine(self):
        once = with_current_menus(self.config)
        self.assertEqual(with_current_menus(once), once)
        self.assertEqual(with_current_menus({}), {})
