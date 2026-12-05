from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Cancel open paylist approvals (PAYMENT_APPROVAL) so their payments are generated again as disbursements."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', dest='dry_run')

    def handle(self, *args, **options):
        from approval.models import ApprovalRequest
        from approval.services import ApprovalService
        from core.models import User
        from django.utils import timezone
        from tasaf_payment.models import Paylist, PaylistStatus

        admin = User.objects.filter(i_user__login_name='Admin').first() or User.objects.order_by('id').first()
        open_requests = list(ApprovalRequest.objects.filter(
            flow__code='PAYMENT_APPROVAL', status__in=('PENDING', 'RETURNED'), is_deleted=False))
        self.stdout.write(f"{len(open_requests)} open paylist approval(s)")
        done = 0
        with transaction.atomic():
            for req in open_requests:
                paylist = Paylist.objects.filter(id=req.object_id, is_deleted=False).first()
                label = f"paylist {getattr(paylist, 'uuid', req.object_id)} ({getattr(paylist, 'status', 'missing')})"
                if paylist is None or paylist.status != PaylistStatus.PENDING_APPROVAL:
                    if not options['dry_run']:
                        ApprovalRequest.objects.filter(id=req.id).update(status='CANCELLED', completed_at=timezone.now())
                    self.stdout.write(f"{'[dry-run] would close' if options['dry_run'] else 'closed'} stale request, "
                                      f"{label} left unchanged")
                    continue
                if options['dry_run']:
                    self.stdout.write(f"[dry-run] would cancel {label}")
                    continue
                res = ApprovalService(admin).cancel(str(req.id), reason='Replaced by disbursement sign-off')
                ok = res.get('success')
                done += bool(ok)
                self.stdout.write(f"{'cancelled' if ok else 'FAILED'} {label}{'' if ok else ': ' + str(res)}")
        self.stdout.write(self.style.SUCCESS(f"Done. cancelled={done}"))
