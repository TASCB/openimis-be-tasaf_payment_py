from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = ("Households with more than one primary account, and the one migration 0063 keeps "
            "(last used on a paylist, else verified and pre-audited, else newest). Changes nothing.")

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=20, help='Households to list (default 20).')

    def handle(self, *args, **options):
        from collections import Counter
        from tasaf_payment.models import PaylistItem, PaymentAccount
        from tasaf_payment.primary_account import extra_primaries

        found = extra_primaries(PaymentAccount, PaylistItem, household='group_beneficiary__group_id')
        demoted = sum(len(others) for _g, _k, others in found)
        self.stdout.write(f"{len(found)} household(s) with more than one primary account; "
                          f"{demoted} account(s) would be set to not primary.")
        seeds = Counter((a['json_ext'] or {}).get('_seed') or 'not seeded'
                        for _g, kept, others in found for a in [kept, *others])
        self.stdout.write(f"made by: {dict(seeds)}")
        for group_id, kept, others in found[:options['limit']]:
            self.stdout.write(f"household {group_id}")
            for label, account in [('keep ', kept)] + [('clear', a) for a in others]:
                self.stdout.write(f"  {label} {account['account_number']:>16} {account['fsp_name'] or '':20} "
                                  f"verified={account['verification_status']} pre-audit={account['pre_audit_status']} "
                                  f"last paylist={str(account['last_used'] or '-')[:10]}")
