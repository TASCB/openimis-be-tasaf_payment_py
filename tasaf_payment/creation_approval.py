"""A programme, payment plan or payment window made by a user without 270311 waits for the PCT Manager.

The record is saved at once; until its request is approved no one can enrol into it or build a payroll on it.
Records without a request (made before this rule, or by an approver) are never blocked.
"""
import logging

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models.signals import post_save, pre_save
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

DOMAIN = 'tasaf_payment.PctCreation'
CLEAR_KEY, CLEAR_SECONDS = 'tasaf_payment:creation_clear:{}', 300
KINDS = {'benefitplan': 'programme', 'paymentplan': 'payment_plan', 'paymentcycle': 'payment_window'}


def flow_code():
    from tasaf_payment.apps import TasafPaymentConfig
    return TasafPaymentConfig.pct_creation_approval_flow or 'PCT_CREATION_APPROVAL'


def is_approver(user):
    from tasaf_payment.apps import TasafPaymentConfig
    return bool(user) and (user.is_superuser or user.has_perms(TasafPaymentConfig.gql_pct_creation_approve_perms))


def summary(instance):
    kind = KINDS[instance._meta.model_name]
    out = {'kind': kind, 'code': getattr(instance, 'code', None), 'name': getattr(instance, 'name', None)}
    if kind == 'payment_window':
        out.update(start_date=str(instance.start_date), end_date=str(instance.end_date))
    if kind == 'payment_plan':
        out['programme'] = getattr(instance.benefit_plan, 'code', None) if instance.benefit_plan_id else None
    return {k: v for k, v in out.items() if v}


def on_created(sender, instance, created, **kwargs):
    if not created or kwargs.get('raw'):
        return
    user = instance.user_created
    if is_approver(user):
        return
    from approval.services import ApprovalService
    res = ApprovalService(user).request_approval(instance, flow_code(), summary=summary(instance))
    if not res.get('success'):
        # Creates are not atomic upstream: hide the record so it is never usable without a request.
        logger.error("PCT creation approval request failed for %s %s: %s", sender.__name__, instance.pk, res)
        sender.objects.filter(pk=instance.pk).update(is_deleted=True)
        raise ValidationError(_("tasaf_payment.error.creation_approval_not_ready"))


def pending_state(instance_or_model, object_id):
    """'PENDING', 'RETURNED' or 'REJECTED' while blocked; None when the record may be used."""
    if not object_id:
        return None
    key = CLEAR_KEY.format(object_id)
    if cache.get(key):
        return None
    from approval.models import ApprovalRequest
    from django.contrib.contenttypes.models import ContentType
    status = (ApprovalRequest.objects
              .filter(content_type=ContentType.objects.get_for_model(instance_or_model), object_id=str(object_id),
                      flow__domain=DOMAIN, is_deleted=False)
              .order_by('-date_created').values_list('status', flat=True).first())
    if status in (None, 'APPROVED'):
        cache.set(key, True, CLEAR_SECONDS)  # approval never reverts
        return None
    return status


def require_usable(benefit_plan_id=None, payment_plan_id=None, payment_cycle_id=None):
    from contribution_plan.models import PaymentPlan
    from payment_cycle.models import PaymentCycle
    from social_protection.models import BenefitPlan
    if payment_plan_id and not benefit_plan_id:
        benefit_plan_id = (PaymentPlan.objects.filter(id=payment_plan_id)
                           .values_list('benefit_plan_id', flat=True).first())
    for model, object_id, kind in ((BenefitPlan, benefit_plan_id, 'programme'),
                                   (PaymentPlan, payment_plan_id, 'payment_plan'),
                                   (PaymentCycle, payment_cycle_id, 'payment_window')):
        state = pending_state(model, object_id)
        if state:
            outcome = 'rejected' if state == 'REJECTED' else 'waiting_approval'
            raise ValidationError(_(f"tasaf_payment.error.{kind}_{outcome}"))


def check_payroll(**kwargs):
    try:
        data = kwargs.get('data', [[], {}])[0][0]
    except (IndexError, TypeError, KeyError):
        return
    require_usable(payment_plan_id=data.get('payment_plan_id'), payment_cycle_id=data.get('payment_cycle_id'))


def check_enrolment(sender, instance, **kwargs):
    if instance._state.adding and not kwargs.get('raw'):
        require_usable(benefit_plan_id=instance.benefit_plan_id)


def connect_signals():
    from contribution_plan.models import PaymentPlan
    from core.service_signals import ServiceSignalBindType
    from core.signals import bind_service_signal
    from payment_cycle.models import PaymentCycle
    from social_protection.models import BenefitPlan, Beneficiary, GroupBeneficiary

    for model in (BenefitPlan, PaymentPlan, PaymentCycle):
        post_save.connect(on_created, sender=model, dispatch_uid=f'tasaf_creation_approval_{model.__name__}')
    for model in (Beneficiary, GroupBeneficiary):
        pre_save.connect(check_enrolment, sender=model, dispatch_uid=f'tasaf_creation_enrol_{model.__name__}')
    bind_service_signal('payroll_service.create', check_payroll, bind_type=ServiceSignalBindType.BEFORE)
