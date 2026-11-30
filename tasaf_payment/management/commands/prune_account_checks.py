from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = ("Delete finished bulk account checks after account_check_retention_days (30) and never-sent ones after "
            "account_check_unsent_retention_days (7), with their rows and GePG/TIPS requests. Checks still waiting "
            "for an answer are kept. Run daily. Dry run unless --apply.")

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=None, help='Keep finished checks this many days; default 30.')
        parser.add_argument('--unsent-days', type=int, default=None,
                            help='Keep checks never sent this many days; default 7.')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        from tasaf_payment.account_check import prune, retention_days, unsent_retention_days

        days = options['days'] or retention_days()
        unsent_days = options['unsent_days'] or unsent_retention_days()
        rows = prune(days, apply=options['apply'], unsent_days=unsent_days)
        for row in rows:
            self.stdout.write(f"{row['uuid']}  {row['created_at']:%Y-%m-%d}  {row['status']:<9} "
                              f"{row['created_by']:<20} {row['row_count']} row(s)  {row['file_name']}")
        self.stdout.write(f'{len(rows)} check(s): finished over {days} days old, or never sent over {unsent_days} days')
        if not options['apply']:
            self.stdout.write(self.style.WARNING('Dry run: nothing was changed. Add --apply to do it.'))
