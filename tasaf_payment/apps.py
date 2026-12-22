from django.apps import AppConfig

MODULE_NAME = 'tasaf_payment'

MUSE_REJECTION_REASON_CLASSES = {
    "MSISDN invalid": "DATA",
    "The receiver number must be a customer number": "DATA",
    "Beneficiary name mismatch": "DATA",
    "Dormant account": "DATA",
    "Account closed": "DATA",
    "The {0} receiver is in the {1} state which does not support the current service": "DATA",
    "System internal error": "TRANSIENT",
    "System not available": "TRANSIENT",
    "Timeout": "TRANSIENT",
}

DEFAULT_CONFIG = {
    "gql_payment_account_search_perms": ["270001"],
    "gql_payment_account_create_perms": ["270002"],
    "gql_payment_account_update_perms": ["270003"],
    "gql_payment_account_delete_perms": ["270004"],
    # Entity 01: Verification workflow
    "gql_run_verification_perms":        ["270101"],
    "gql_approve_account_perms":         ["270102"],
    "gql_account_check_perms":           ["270104"],
    "account_check_max_rows": 50000,
    "account_check_max_mb": 10,
    "account_check_retention_days": 30,
    "account_check_unsent_retention_days": 7,
    # Entity 02: Pre-audit
    "gql_pre_audit_search_perms":        ["270202"],
    "gql_run_pre_audit_perms":           ["270201"],
    "gql_pre_audit_send_perms":          ["270203"],
    "gql_pre_audit_answer_perms":        ["270204"],
    "pre_audit_attachment_extensions":   ["pdf", "png", "jpg", "jpeg", "xlsx", "xls", "csv", "docx", "doc"],
    "pre_audit_attachment_max_mb":       10,
    "pre_audit_attachment_max_files":    5,
    # Entity 03: Paylist
    "gql_paylist_search_perms":          ["270301"],
    "gql_generate_paylist_perms":        ["270302"],
    "gql_approve_paylist_perms":         ["270303"],
    "gql_submit_paylist_perms":          ["270304"],
    "gql_sign_disbursement_perms":       ["270305"],
    # Disbursement Manager: releases a signed disbursement's batches to the E-Payment Officer.
    "gql_release_disbursement_perms":    ["270306"],
    # Approve a programme, payment plan or window made by someone without this right (PCT Manager).
    "gql_pct_creation_approve_perms":    ["270311"],
    # Entity 04: Return feedback
    "gql_return_feedback_search_perms":  ["270401"],
    "gql_unapplied_decide_perms":        ["270402"],
    # PCT Manager
    "gql_unapplied_manage_perms":        ["270403"],
    # Entity 05: Dashboard
    "gql_dashboard_perms":               ["270501"],
    # Auditor-facing reports — deliberately separate from the operational rights.
    "gql_reports_perms":                 ["270801"],
    "gql_audit_reports_perms":           ["270802"],
    "gql_cycle_closure_search_perms":    ["271101"],
    "gql_cycle_closure_request_perms":   ["271102"],
    "gql_cycle_closure_approve_perms":   ["271103"],
    "gql_paa_review_search_perms":       ["271001"],
    "gql_paa_review_confirm_perms":      ["271002"],
    "gql_paa_review_override_perms":     ["271003"],
    # Entity 06: Muse verification records
    "gql_muse_verification_search_perms": ["270601"],

    "gql_withdrawal_charge_search_perms": ["270701"],
    "gql_withdrawal_charge_manage_perms": ["270702"],
    "gql_muse_settings_search_perms": ["270901"],
    "gql_muse_settings_propose_perms": ["270902"],
    "gql_muse_settings_approve_perms": ["270903"],
    "muse_change_approval_flow": "MUSE_SETTINGS_CHANGE",
    "disbursement_approval_flow": "DISBURSEMENT_APPROVAL",
    "pct_creation_approval_flow": "PCT_CREATION_APPROVAL",
    # Signers whose step may hold districts or households out of a disbursement (role names).
    "disbursement_hold_roles": ["Disbursement Signer - DIA", "Disbursement Signer - DFA"],
    # Sign-offs a payment window may have after its main one.
    "window_topups_max": 1,
    # SEND: real GovESB send. RECORD_ONLY: demo servers without GovESB — marks SUBMITTED unsent.
    "muse_submit_mode": "SEND",
    "muse_send_max_attempts": 3,
    "muse_send_backoff_seconds": 2,
    # NORMAL: request to MUSE's own End Point (apiCode). PUSH: our push End Point (pushCode).
    "muse_request_type": "NORMAL",
    # Also push TASAF's ACKs over GovESB (they are always returned in the HTTP response).
    "muse_ack_push": False,
    "muse_rejection_reason_classes": MUSE_REJECTION_REASON_CLASSES,
    "muse_transient_retry_limit": 2,
    "muse_end_to_end_suffix": "",
    "withdrawn_hold_grace_days": 0,
    "withdrawn_hold_days_without_cycle": 30,
    # Repay refused once a payment came back this many times.
    "unapplied_max_returns": 2,
    "unapplied_reminder_days": 7,
    "unapplied_bulk_max": 10000,
    "unapplied_bulk_inline_max": 200,
    # Off only on test servers holding seeded paylists: a benefit without a PCT breakdown no longer blocks Submit.
    "breakdown_required": True,

    "fsp_code_aliases": {
        "Vodacom M-Pesa": "MPESA",
        "M-Pesa": "MPESA",
        "Airtel Money": "AIRTELMONEY",
        "Tigo Pesa": "TIGOPESA",
        "Mixx by Yas": "TIGOPESA",
        "MIXX": "TIGOPESA",
        "T-Pesa": "TTCL",
        "Halopesa": "HALOPESA",
        "Ezy Pesa": "EZYPESA",
        "NMB Bank": "NMB",
        "CRDB Bank": "CRDB",
        "NBC Bank": "NBC",
        "Equity Bank": "EQUITY",
        "Akiba Bank": "AKIBA",
        "Azania Bank": "AZANIA",
        "TPB Bank": "TPB",
    },
    "mobile_prefixes": {
        "MPESA": ["074", "075", "076", "079"],
        "TIGOPESA": ["065", "067", "071", "077"],
        "AIRTELMONEY": ["068", "069", "078"],
        "HALOPESA": ["061", "062"],
        "TTCL": ["073"],
        "EZYPESA": ["077"],
    },
    "sub_budget_classes": [
        # "unapplied": the class an unapplied re-send of a payment under this class goes with.
        {"code": 211, "description": "UN Agencies", "unapplied": 353},
        {"code": 212, "description": "Government of Tanzania", "unapplied": 352},
        {"code": 213, "description": "OPEC"},
        {"code": 214, "description": "World Bank (IDA)", "unapplied": 355},
        {"code": 215, "description": "Development Partners (DPs)", "unapplied": 337},
        {"code": 216, "description": "GOT II", "unapplied": 352},
    ],
    "batch_inline_fallback_limit": 1000,
    # Rows per GePG verification request (one FSP each; larger FSPs are split).
    "verification_batch_max_rows": 50000,
    "gepg_message_format": "XML",
    "gepg_send_max_attempts": 3,
    "gepg_send_backoff_seconds": 2,
    # GePG usually answers in minutes: remind after this, release unanswered accounts after the timeout.
    "gepg_answer_warning_minutes": 30,
    "withdrawal_answer_warning_minutes": 30,
    "gepg_answer_timeout_hours": 6,
    # GePG codes meaning "could not check" (provider unreachable or silent): the account goes back to
    # where it was instead of failing: 7353 provider not enabled, 7355 no answer, 7356 our account not set up.
    "gepg_retry_codes": ["7353", "7355", "7356"],
    "tips_bulk_max_rows": 1000,
    "tips_send_max_attempts": 3,
    "tips_answer_timeout_hours": 6,
    "require_first_payment_check": True,
    "check_mobile_prefix": True,
    "name_match": {
        "verified_min": 80,
        "manual_min": 60,
        "token_min_ratio": 0.80,
        "initial_credit": 0.5,
        "min_tokens_matched": 2,
        "require_surname": True,
        "surname_min_ratio": 0.90,
    },
    # Applied at paylist generation. Off by default: turning it on changes disbursed totals.
    "apply_withdrawal_charges": False,
    "charges_require_approval": True,

    "paylist_max_batch_size": 50000,
    "paylist_pdf_max_rows": 2000,
    "default_payment_destination": "MUSE",
    "paylist_async_threshold": 20000,
    "paa_review_from": None,
    "audit_report_export_limit": 50000,
    # Service account attributed to gateway callbacks (no logged-in user exists).
    "inbound_system_username": "Admin",
}


class TasafPaymentConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = MODULE_NAME

    gql_payment_account_search_perms = None
    gql_payment_account_create_perms = None
    gql_payment_account_update_perms = None
    gql_payment_account_delete_perms = None
    gql_run_verification_perms = None
    gql_approve_account_perms = None
    gql_pre_audit_search_perms = None
    gql_run_pre_audit_perms = None
    gql_pre_audit_send_perms = None
    gql_pre_audit_answer_perms = None
    pre_audit_attachment_extensions = None
    pre_audit_attachment_max_mb = None
    pre_audit_attachment_max_files = None
    gql_paylist_search_perms = None
    gql_generate_paylist_perms = None
    gql_approve_paylist_perms = None
    gql_submit_paylist_perms = None
    gql_sign_disbursement_perms = None
    gql_release_disbursement_perms = None
    gql_pct_creation_approve_perms = None
    gql_return_feedback_search_perms = None
    gql_unapplied_decide_perms = None
    gql_unapplied_manage_perms = None
    gql_dashboard_perms = None
    gql_reports_perms = None
    gql_audit_reports_perms = None
    gql_cycle_closure_search_perms = None
    gql_cycle_closure_request_perms = None
    gql_cycle_closure_approve_perms = None
    gql_paa_review_search_perms = None
    gql_paa_review_confirm_perms = None
    gql_paa_review_override_perms = None
    gql_muse_verification_search_perms = None
    gql_withdrawal_charge_search_perms = None
    gql_withdrawal_charge_manage_perms = None
    gql_muse_settings_search_perms = None
    gql_muse_settings_propose_perms = None
    gql_muse_settings_approve_perms = None
    muse_change_approval_flow = None
    disbursement_approval_flow = None
    pct_creation_approval_flow = None
    disbursement_hold_roles = None
    window_topups_max = None
    muse_submit_mode = None
    muse_send_max_attempts = None
    muse_send_backoff_seconds = None
    muse_request_type = None
    muse_ack_push = None
    muse_rejection_reason_classes = MUSE_REJECTION_REASON_CLASSES
    muse_transient_retry_limit = 2
    muse_end_to_end_suffix = ""
    withdrawn_hold_grace_days = 0
    withdrawn_hold_days_without_cycle = 30
    unapplied_max_returns = 2
    unapplied_reminder_days = 7
    unapplied_bulk_max = 10000
    unapplied_bulk_inline_max = 200
    breakdown_required = True
    fsp_code_aliases = {}
    mobile_prefixes = {}
    sub_budget_classes = []
    batch_inline_fallback_limit = 1000
    verification_batch_max_rows = 50000
    gql_account_check_perms = None
    account_check_max_rows = 50000
    account_check_max_mb = 10
    account_check_retention_days = 30
    account_check_unsent_retention_days = 7
    gepg_message_format = 'XML'
    gepg_send_max_attempts = 3
    gepg_send_backoff_seconds = 2
    gepg_answer_warning_minutes = 30
    withdrawal_answer_warning_minutes = 30
    gepg_answer_timeout_hours = 6
    gepg_retry_codes = ["7353", "7355", "7356"]
    tips_bulk_max_rows = 1000
    tips_send_max_attempts = 3
    tips_answer_timeout_hours = 6
    require_first_payment_check = True
    check_mobile_prefix = True
    name_match = {}
    apply_withdrawal_charges = False
    charges_require_approval = True

    paylist_max_batch_size = None
    paylist_pdf_max_rows = 2000
    default_payment_destination = "MUSE"
    paylist_async_threshold = None
    paa_review_from = None
    audit_report_export_limit = None
    inbound_system_username = None

    def ready(self):
        from core.models import ModuleConfiguration

        cfg = ModuleConfiguration.get_or_default(self.name, DEFAULT_CONFIG)
        self.__load_config(cfg)

        from tasaf_payment.signals import bind_service_signals
        bind_service_signals()

        from tasaf_payment.closure import connect_signals
        connect_signals()

        from tasaf_payment import creation_approval
        creation_approval.connect_signals()

        from tasaf_payment import current_user
        current_user.connect_signals()

    @classmethod
    def __load_config(cls, cfg):
        for field in cfg:
            if hasattr(TasafPaymentConfig, field):
                setattr(TasafPaymentConfig, field, cfg[field])
