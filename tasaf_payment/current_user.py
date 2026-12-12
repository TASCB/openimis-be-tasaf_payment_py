"""Forget core's per-thread "current user" between requests and tasks.

core's REST JWT login and its Celery mutation task set it and never clear it, and HistoryModel.save
prefers it over the user it is given: a later request or task on the same thread was recorded as
whoever that thread last served.
"""


def _forget(**kwargs):
    from core.utils import clear_current_user
    clear_current_user()


def connect_signals():
    from celery.signals import task_postrun, task_prerun
    from django.core.signals import request_finished, request_started

    for signal in (request_started, request_finished, task_prerun, task_postrun):
        signal.connect(_forget, dispatch_uid='tasaf_payment_forget_user')
