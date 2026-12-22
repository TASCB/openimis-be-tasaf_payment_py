from django.urls import path
from tasaf_payment.views import (
    MuseReturnFeedbackView,
    MuseSettlementView,
    MuseMessageView,
    GepgMessageView,
    TipsMessageView,
    account_check_upload,
    pre_audit_attachment,
    pre_audit_findings,
)

urlpatterns = [
    path(
        'muse/return_feedback/',
        MuseReturnFeedbackView.as_view(),
        name='muse-return-feedback',
    ),
    # Successful payment confirmations — the counterpart to return_feedback.
    path(
        'muse/settlement/',
        MuseSettlementView.as_view(),
        name='muse-settlement',
    ),
    # Every message MUSE sends: ACK / RESPONSE (batch) and PAYMENT_STATUS (per payment).
    path(
        'muse/message/',
        MuseMessageView.as_view(),
        name='muse-message',
    ),
    path('account_check/upload/', account_check_upload, name='account-check-upload'),
    path('pre_audit/findings/', pre_audit_findings, name='pre-audit-findings'),
    path('pre_audit/attachment/<uuid:attachment_id>/', pre_audit_attachment, name='pre-audit-attachment'),
    path(
        'gepg/message/',
        GepgMessageView.as_view(),
        name='gepg-message',
    ),
    path('tips/message/', TipsMessageView.as_view(), name='tips-message'),
]
