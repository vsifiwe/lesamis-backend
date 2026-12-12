from datetime import date
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from .models import ContributionReceipt, ContributionReceiptItem, Member, MemberContributionObligation, User


class ReceiptFilterTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='admin@example.com', password='test-password', full_name='Admin', role=User.Role.ADMIN,
        )
        self.alice = self._create_member('Alice')
        self.bob = self._create_member('Bob')
        # Alice's bank receipt covers two obligations, so a plain join would list it twice.
        self.alice_bank = self._create_receipt([self.alice, self.alice], date(2024, 1, 10), 'bank')
        self.alice_cash = self._create_receipt([self.alice], date(2024, 2, 10), 'cash')
        self.bob_cash = self._create_receipt([self.bob], date(2024, 3, 10), 'cash')
        self.client.force_authenticate(user=self.admin)

    def _create_member(self, name):
        return Member.objects.create(
            first_name=name, last_name='Member', email=f'{name.lower()}@example.com', join_date=date(2024, 1, 1),
        )

    def _create_receipt(self, members, received_date, payment_method):
        receipt = ContributionReceipt.objects.create(
            amount_received=Decimal('10000.00') * len(members),
            received_date=received_date,
            payment_method=payment_method,
            status=ContributionReceipt.Status.CONFIRMED,
            confirmed_by=self.admin,
            created_by=self.admin,
        )
        for member in members:
            obligation = MemberContributionObligation.objects.create(
                member=member,
                obligation_type=MemberContributionObligation.ObligationType.SHARE_PURCHASE,
                share_count_snapshot=1,
                share_unit_value_snapshot=10000,
                capital_amount_expected=10000,
                total_amount_expected=10000,
            )
            ContributionReceiptItem.objects.create(
                receipt=receipt, obligation=obligation, amount_applied=Decimal('10000.00'),
            )
        return receipt

    def _ids(self, **params):
        response = self.client.get('/api/v1/receipts/', params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [row['id'] for row in response.data['results']]

    def test_no_filters_returns_everything(self):
        self.assertEqual(
            self._ids(), [str(self.bob_cash.id), str(self.alice_cash.id), str(self.alice_bank.id)],
        )

    def test_filters_by_member_without_repeating_a_receipt(self):
        self.assertEqual(
            self._ids(member=self.alice.id), [str(self.alice_cash.id), str(self.alice_bank.id)],
        )

    def test_filters_by_payment_method(self):
        self.assertEqual(self._ids(payment_method='bank'), [str(self.alice_bank.id)])

    def test_date_range_includes_both_ends(self):
        self.assertEqual(
            self._ids(received_from='2024-01-10', received_to='2024-02-10'),
            [str(self.alice_cash.id), str(self.alice_bank.id)],
        )

    def test_filters_combine(self):
        self.assertEqual(self._ids(member=self.alice.id, payment_method='cash'), [str(self.alice_cash.id)])

    def test_next_page_keeps_the_filters(self):
        first = self.client.get('/api/v1/receipts/', {'member': self.alice.id, 'page_size': 1})
        second = self.client.get(first.data['next'])
        self.assertEqual([row['id'] for row in second.data['results']], [str(self.alice_bank.id)])
        self.assertIsNone(second.data['next'])

    def test_rejects_invalid_values(self):
        for params in ({'member': 'nobody'}, {'payment_method': 'cheque'}, {'received_from': 'yesterday'}):
            with self.subTest(params=params):
                response = self.client.get('/api/v1/receipts/', params)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
