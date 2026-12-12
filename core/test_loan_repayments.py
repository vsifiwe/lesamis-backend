from datetime import date
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from .ledger_service import create_repayment_schedule, get_capital_balance
from .models import LedgerEntry, Loan, LoanProduct, LoanRepayment, Member, MemberShareAccount, User


class LoanRepaymentEndpointTests(APITestCase):
    def setUp(self):
        self.member = Member.objects.create(
            first_name='Alice', last_name='Member', email='alice@example.com', join_date=date(2024, 1, 1),
        )
        MemberShareAccount.objects.create(member=self.member, share_count=50)
        self.admin = User.objects.create_user(
            email='admin@example.com', password='test-password', full_name='Admin', role=User.Role.ADMIN,
        )
        self.viewer = User.objects.create_user(
            email='alice@example.com', password='test-password', full_name='Alice Member',
            role=User.Role.VIEWER, member=self.member,
        )
        self.product = LoanProduct.objects.create(
            name='Standard', duration_months=3, interest_rate_percent=Decimal('10.00'),
        )
        self.loan = self._create_loan()
        self.client.force_authenticate(user=self.admin)

    def _create_loan(self, **overrides):
        loan = Loan.objects.create(**{
            'member': self.member,
            'loan_product': self.product,
            'principal_amount': Decimal('300000.00'),
            'interest_rate_percent_snapshot': Decimal('10.00'),
            'duration_months_snapshot': 3,
            'total_repayment_amount': Decimal('330000.00'),
            'monthly_installment_amount': Decimal('110000.00'),
            'issued_date': date(2024, 1, 15),
            'first_due_date': date(2024, 2, 15),
            'created_by': self.admin,
            **overrides,
        })
        create_repayment_schedule(loan)
        return loan

    def _repay(self, amount, loan=None, **overrides):
        return self.client.post(f'/api/v1/loans/{(loan or self.loan).id}/repayments/', {
            'amount_paid': amount, 'paid_date': '2024-02-15', 'payment_method': 'bank', **overrides,
        }, format='json')

    def _installment_statuses(self, loan=None):
        return list((loan or self.loan).repayment_schedule.values_list('status', flat=True))

    def assert_nothing_recorded(self, loan=None):
        self.assertFalse(LoanRepayment.objects.filter(loan=loan or self.loan).exists())
        self.assertFalse(LedgerEntry.objects.filter(entry_type='loan_repayment').exists())

    def test_partial_repayment_credits_capital_and_reduces_balance(self):
        capital_before = get_capital_balance()

        response = self._repay('150000.00', notes='February')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['total_paid'], '150000.00')
        self.assertEqual(response.data['outstanding_amount'], '180000.00')
        self.assertEqual(response.data['status'], 'active')
        self.assertEqual(response.data['repayments'][0]['notes'], 'February')
        self.assertEqual(response.data['repayments'][0]['recorded_by_email'], self.admin.email)
        self.assertEqual(get_capital_balance() - capital_before, Decimal('150000.00'))
        entry = LedgerEntry.objects.get(entry_type='loan_repayment')
        self.assertEqual(entry.reference_id, LoanRepayment.objects.get().id)
        self.assertEqual(entry.member, self.member)

    def test_installments_are_settled_oldest_first_only_when_fully_covered(self):
        self._repay('150000.00')
        self.assertEqual(self._installment_statuses(), ['paid', 'pending', 'pending'])

        self._repay('70000.00')
        self.assertEqual(self._installment_statuses(), ['paid', 'paid', 'pending'])

    def test_full_repayment_closes_the_loan(self):
        self._repay('300000.00')
        response = self._repay('30000.00')

        self.assertEqual(response.data['status'], 'closed')
        self.assertEqual(response.data['outstanding_amount'], '0.00')
        self.assertEqual(self._installment_statuses(), ['paid', 'paid', 'paid'])
        self.assertEqual(self._repay('1.00').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(LoanRepayment.objects.filter(loan=self.loan).count(), 2)

    def test_invalid_repayments_are_rejected_without_moving_money(self):
        for field, response in [
            ('amount_paid', self._repay('330000.01')),
            ('amount_paid', self._repay('0')),
            ('amount_paid', self._repay('-5')),
            ('paid_date', self._repay('1000', paid_date='2024-01-14')),
            ('paid_date', self._repay('1000', paid_date=None)),
            ('payment_method', self._repay('1000', payment_method='cheque')),
        ]:
            with self.subTest(field=field):
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)
        self.assert_nothing_recorded()

    def test_only_active_loans_accept_repayments(self):
        Loan.objects.filter(pk=self.loan.pk).update(status=Loan.Status.CANCELLED)

        self.assertEqual(self._repay('1000').status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_nothing_recorded()

    def test_members_cannot_record_repayments(self):
        self.client.force_authenticate(user=self.viewer)

        self.assertEqual(self._repay('1000').status_code, status.HTTP_403_FORBIDDEN)
        self.assert_nothing_recorded()

    def test_imported_loan_balance_starts_from_the_workbook(self):
        # Mirrors workbook_writer: the undated aggregate is already reflected in the source balance.
        loan = self._create_loan(source_outstanding_amount=Decimal('210000.00'))
        LoanRepayment.objects.create(
            loan=loan, amount_paid=Decimal('120000.00'), paid_date=None,
            date_precision='unknown', payment_method='bank',
        )
        self.assertEqual(Loan.objects.with_balances().get(pk=loan.pk).outstanding_amount, Decimal('210000.00'))

        response = self._repay('100000.00', loan=loan)

        self.assertEqual(response.data['total_paid'], '220000.00')
        self.assertEqual(response.data['outstanding_amount'], '110000.00')
        self.assertEqual(response.data['source_outstanding_amount'], '210000.00')
        self.assertEqual(self._installment_statuses(loan), ['paid', 'paid', 'pending'])

        self.client.force_authenticate(user=self.viewer)
        member_loans = {row['id']: row for row in self.client.get('/api/v1/me/loans/').data}
        self.assertEqual(member_loans[str(loan.id)]['outstanding_amount'], '110000.00')

    def test_dashboard_counts_each_loan_once_however_many_repayments_it_has(self):
        before = self.client.get('/api/v1/dashboard/summary/').data
        self._repay('50000.00')
        self._repay('50000.00')
        after = self.client.get('/api/v1/dashboard/summary/').data

        self.assertEqual(after['total_loans_disbursed'], before['total_loans_disbursed'])
        self.assertEqual(after['expected_interest'], before['expected_interest'])
        self.assertEqual(after['total_loan_interest_paid'], Decimal('100000.00'))
        self.assertEqual(before['fund_summary']['loan_receivables'], Decimal('330000.00'))
        self.assertEqual(after['fund_summary']['loan_receivables'], Decimal('230000.00'))
        # Money moves from receivable to cash, so the projection is unchanged.
        self.assertEqual(
            after['fund_summary']['calculated_projection'], before['fund_summary']['calculated_projection'],
        )
