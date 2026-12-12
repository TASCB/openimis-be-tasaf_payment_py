from celery.signals import task_prerun
from django.core.signals import request_started
from django.db import close_old_connections
from django.test import TestCase

from core.models import User
from core.utils import clear_current_user, get_current_user, set_current_user
from tasaf_payment.models import MuseSettings


class CurrentUserTest(TestCase):
    """A REST login on a server thread must not sign the next request's changes."""

    def setUp(self):
        users = list(User.objects.filter(i_user__isnull=False).order_by('username')[:2])
        if len(users) < 2:
            self.skipTest('needs two users')
        self.earlier, self.decider = users
        self.addCleanup(clear_current_user)
        request_started.disconnect(close_old_connections)
        self.addCleanup(request_started.connect, close_old_connections)

    def test_a_new_request_records_its_own_user(self):
        set_current_user(self.earlier)
        request_started.send(sender=self.__class__)
        row = MuseSettings()
        row.save(user=self.decider)
        self.assertEqual(row.user_created_id, self.decider.id)

    def test_a_new_task_forgets_the_last_user(self):
        set_current_user(self.earlier)
        task_prerun.send(sender=None, task_id='t', task=None)
        self.assertIsNone(get_current_user())
