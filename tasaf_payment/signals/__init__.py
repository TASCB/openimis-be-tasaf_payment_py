"""Service-signal hooks for TASAF payment business rules."""

import logging

from django.core.exceptions import ValidationError

from core.service_signals import ServiceSignalBindType
from core.signals import bind_service_signal

logger = logging.getLogger(__name__)


def bind_service_signals():
    """Wire tasaf_payment signal handlers."""

    def apply_fsp_charges_on_approval(**kwargs):
        """Approving an FSP tariff task replaces that FSP's whole band set atomically."""
        from tasaf_payment.charges import FSP_CHARGES_EVENT, apply_band_set
        try:
            task = kwargs.get('result', {}).get('data', {}).get('task')
            if not task or task.get('business_event') != FSP_CHARGES_EVENT:
                return
            if (task.get('status') or '').upper() != 'COMPLETED':
                return
            payload = task.get('data') or {}
            bands = payload.get('bands') or []
            if not bands:
                return
            from core.models import User
            user = User.objects.filter(id=task.get('user_updated_id')).first()
            apply_band_set(payload['fsp_code'], bands, user, payload.get('effective_from'))
            logger.info("tasaf_payment: applied %d band(s) for %s after approval",
                        len(bands), payload['fsp_code'])
        except Exception:
            logger.error("tasaf_payment: failed to apply approved FSP charges", exc_info=True)

    bind_service_signal(
        'task_service.complete_task',
        apply_fsp_charges_on_approval,
        bind_type=ServiceSignalBindType.AFTER,
    )

    # Approving a tariff-change task runs the real write, mirroring PmtGlobalFormulaService.
    try:
        from tasks_management.services import on_task_complete_service_handler
        from tasaf_payment.services import WithdrawalChargeService
        bind_service_signal(
            'task_service.complete_task',
            on_task_complete_service_handler(WithdrawalChargeService),
            bind_type=ServiceSignalBindType.AFTER,
        )
    except Exception:
        logger.warning("tasaf_payment: charge maker-checker binding skipped", exc_info=True)

    def check_cycle_open(**kwargs):
        from tasaf_payment.closure import CycleClosedError, require_open
        try:
            obj_data = kwargs.get('data', [[], {}])[0][0]
        except (IndexError, TypeError, KeyError):
            return
        try:
            require_open(obj_data.get('payment_cycle_id'))
        except CycleClosedError as exc:
            raise ValidationError(str(exc))

    bind_service_signal('payroll_service.create', check_cycle_open, bind_type=ServiceSignalBindType.BEFORE)

    from tasaf_payment.payment_change_check import on_decided
    bind_service_signal('case_pending_service.decide', on_decided, bind_type=ServiceSignalBindType.AFTER)

    try:
        from tasaf_payment.approval_adapter import PaylistApprovalAdapter
        from tasaf_payment.muse.setup import on_approval_finalized as on_muse_change_finalized
        bind_service_signal(
            'approval_service.finalized',
            PaylistApprovalAdapter.on_finalized,
            bind_type=ServiceSignalBindType.AFTER,
        )
        bind_service_signal(
            'approval_service.finalized',
            on_muse_change_finalized,
            bind_type=ServiceSignalBindType.AFTER,
        )
        from tasaf_payment.disbursement import on_approval_finalized as on_disbursement_finalized
        from tasaf_payment.disbursement import on_returned_for_correction
        bind_service_signal(
            'approval_service.finalized',
            on_disbursement_finalized,
            bind_type=ServiceSignalBindType.AFTER,
        )
        bind_service_signal(
            'approval_service.return_for_correction',
            on_returned_for_correction,
            bind_type=ServiceSignalBindType.AFTER,
        )
        from tasaf_payment import closure
        bind_service_signal('approval_service.finalized', closure.on_approval_finalized,
                            bind_type=ServiceSignalBindType.AFTER)
        bind_service_signal('approval_service.return_for_correction', closure.on_returned_for_correction,
                            bind_type=ServiceSignalBindType.AFTER)
    except Exception as exc:
        logger.warning("tasaf_payment: approval-engine binding skipped (%s)", exc)
