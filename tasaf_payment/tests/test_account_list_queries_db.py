from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from core.models import User
from tasaf_payment.models import PaymentAccount

LIST_FIELDS = '''lastFailureReason lastRequest id uuid accountNumber accountName recipientName householdVillage householdDistrict
 firstPaymentCheck
 fspType fspName verificationStatus preAuditStatus isPrimary jsonExt dateCreated
 groupBeneficiary { id uuid group { id uuid code } }
 verificationAttempts { result failureReason receivedAt matchScore }'''


class AccountListQueriesDbTest(TestCase):

    def setUp(self):
        self.user = User.objects.filter(username='Admin').first()
        if not self.user or PaymentAccount.objects.filter(is_deleted=False).count() < 25:
            self.skipTest('needs the Admin user and 25 payment accounts')

    def queries_for(self, size):
        from openIMIS.schema import schema
        request = RequestFactory().post('/api/graphql', HTTP_X_CSRFTOKEN='x')
        request.user, request.session = self.user, {'csrftoken': 'x'}
        query = '{ paymentAccount(first: %d, isDeleted: false, orderBy: ["-dateCreated"]) { totalCount edges { node { %s } } } }'
        with CaptureQueriesContext(connection) as queries:
            result = schema.execute(query % (size, LIST_FIELDS), context_value=request)
        self.assertIsNone(result.errors)
        self.assertEqual(len(result.data['paymentAccount']['edges']), size)
        return len(queries)

    def test_the_list_does_not_query_per_row(self):
        self.queries_for(5)
        self.assertEqual(self.queries_for(25), self.queries_for(5))
