from django.db import transaction
from decimal import Decimal

from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_yasg.utils import swagger_auto_schema
from rest_framework.pagination import CursorPagination
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import BankReconciliationSnapshot, ContributionReceipt, ContributionReceiptItem, FundAccount, HistoricalContributionEntry, Investment, InvestmentProfitEntry, Loan, LoanProduct, LoanRepayment, LedgerEntry, Member, MemberContributionObligation, MemberShareAccount, OtherCharge, Penalty, SocialActivityRecord, User
from .permissions import IsAdminUser, IsAnyAuthenticatedUser
from .serializers import (
    AdvanceContributionReceiptSerializer,
    AdvanceReceiptPreviewResponseSerializer,
    AdjustSharesSerializer,
    build_advance_receipt_preview,
    ContributionReceiptSerializer,
    CreateContributionReceiptSerializer,
    CreateInvestmentSerializer,
    CreateInvestmentProfitEntrySerializer,
    CreateLoanRepaymentSerializer,
    CreateLoanSerializer,
    CreateMemberSerializer,
    CreateOtherChargeSerializer,
    InvestmentSerializer,
    InvestmentProfitEntrySerializer,
    LoanProductSerializer,
    LoanSerializer,
    MemberContributionObligationSerializer,
    MemberContributionPendingSerializer,
    MemberContributionReceivedSerializer,
    MemberDetailSerializer,
    MemberSharePurchaseSerializer,
    MemberLoanSerializer,
    MemberPenaltySerializer,
    MemberSerializer,
    MemberShareAccountSerializer,
    OtherChargeSerializer,
    PenaltySerializer,
    ReceiptFilterSerializer,
    SocialActivityRecordSerializer,
    CreateSocialActivityRecordSerializer,
    UpdateMemberNationalIDSerializer,
)


class ReceiptCursorPagination(CursorPagination):
    page_size = 15
    page_size_query_param = 'page_size'
    max_page_size = 100
    ordering = ('-received_date', '-created_at', '-id')


class MemberListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        members = Member.objects.select_related('share_account').all()
        serializer = MemberSerializer(members, many=True)
        return Response(serializer.data)

    @swagger_auto_schema(
        request_body=CreateMemberSerializer,
        responses={201: MemberSerializer},
        operation_summary='Create a member',
        operation_description=(
            'Creates a new club member and automatically provisions a linked User account '
            'with the `viewer` role using the supplied `default_password`. '
            'A share account is also created for the member with 0 shares.'
        ),
    )
    def post(self, request):
        serializer = CreateMemberSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = serializer.save()
        return Response(MemberSerializer(member).data, status=status.HTTP_201_CREATED)


@method_decorator(never_cache, name='dispatch')
class MemberDetailView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(responses={200: MemberDetailSerializer})
    def get(self, request, pk):
        member = get_object_or_404(Member.objects.select_related('share_account', 'national_id'), pk=pk)
        return Response(MemberDetailSerializer(member).data)

    @swagger_auto_schema(
        request_body=UpdateMemberNationalIDSerializer,
        responses={200: MemberDetailSerializer},
        operation_summary='Update a member’s national ID',
        operation_description='Set the member’s national ID, or send null to clear it.',
    )
    @transaction.atomic
    def patch(self, request, pk):
        member = get_object_or_404(Member.objects.select_for_update(), pk=pk)
        serializer = UpdateMemberNationalIDSerializer(member, data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(MemberDetailSerializer(serializer.save()).data)


class MemberDeactivateView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        member = get_object_or_404(Member, pk=pk)
        if member.status == Member.Status.EXITED:
            return Response(
                {'detail': 'Member has already exited.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        member.status = Member.Status.EXITED
        member.exit_date = member.exit_date or timezone.now().date()
        member.save(update_fields=['status', 'exit_date', 'updated_at'])
        return Response(MemberSerializer(member).data)


class ShareAdjustView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        request_body=AdjustSharesSerializer,
        responses={200: MemberShareAccountSerializer},
        operation_summary='Adjust member share count',
        operation_description=(
            'Increases or decreases a member\'s share count by the given amount. '
            'A DECREASE that would push the share count below 0 is rejected.'
        ),
    )
    def post(self, request):
        serializer = AdjustSharesSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        member_id = serializer.validated_data['member_id']
        action    = serializer.validated_data['action']
        amount    = serializer.validated_data['amount']

        account = get_object_or_404(MemberShareAccount, member_id=member_id)

        if action == 'DECREASE':
            if account.share_count < amount:
                return Response(
                    {'detail': f'Cannot decrease by {amount}: current share count is only {account.share_count}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            with transaction.atomic():
                account.share_count -= amount
                account.save(update_fields=['share_count', 'updated_at'])
        else:
            from .serializers import _get_current_share_price
            price = _get_current_share_price()

            with transaction.atomic():
                MemberContributionObligation.objects.create(
                    member=account.member,
                    contribution_cycle=None,
                    obligation_type=MemberContributionObligation.ObligationType.SHARE_PURCHASE,
                    share_count_snapshot=amount,
                    shares_to_grant=amount,
                    share_unit_value_snapshot=price,
                    capital_amount_expected=amount * price,
                    social_amount_expected=0,
                    social_plus_amount_expected=0,
                    total_amount_expected=amount * price,
                    status=MemberContributionObligation.Status.EXPECTED,
                )

        return Response(MemberShareAccountSerializer(account).data)


class ObligationListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        obligations = (
            MemberContributionObligation.objects
            .exclude(status=MemberContributionObligation.Status.CONFIRMED)
            .select_related('member', 'contribution_cycle')
            .prefetch_related('receipt_items__receipt')
        )
        serializer = MemberContributionObligationSerializer(obligations, many=True)
        return Response(serializer.data)


class ContributionReceiptListCreateView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        query_serializer=ReceiptFilterSerializer,
        operation_summary='List contribution receipts',
    )
    def get(self, request):
        filters = ReceiptFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        filters = filters.validated_data

        receipts = (
            ContributionReceipt.objects
            .select_related('confirmed_by', 'created_by')
            .prefetch_related('items__obligation__member')
            .order_by('-received_date', '-created_at', '-id')
        )
        if 'member' in filters:
            # A subquery, so a receipt covering several of their months is listed once.
            receipts = receipts.filter(
                pk__in=ContributionReceiptItem.objects
                .filter(obligation__member=filters['member'])
                .values('receipt')
            )
        if 'payment_method' in filters:
            receipts = receipts.filter(payment_method=filters['payment_method'])
        if 'received_from' in filters:
            receipts = receipts.filter(received_date__gte=filters['received_from'])
        if 'received_to' in filters:
            receipts = receipts.filter(received_date__lte=filters['received_to'])

        paginator = ReceiptCursorPagination()
        page = paginator.paginate_queryset(receipts, request, view=self)
        serializer = ContributionReceiptSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @swagger_auto_schema(
        request_body=CreateContributionReceiptSerializer,
        responses={201: ContributionReceiptSerializer},
        operation_summary='Create a contribution receipt',
        operation_description=(
            'Records a payment received from one or more members. '
            'Each item in `items` links the receipt to a specific obligation '
            'and records how much is applied to it.'
        ),
    )
    def post(self, request):
        serializer = CreateContributionReceiptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save(created_by=request.user)
        return Response(
            ContributionReceiptSerializer(
                ContributionReceipt.objects
                .select_related('confirmed_by', 'created_by')
                .prefetch_related('items__obligation__member')
                .get(pk=receipt.pk)
            ).data,
            status=status.HTTP_201_CREATED,
        )


class AdvanceContributionReceiptPreviewView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        request_body=AdvanceContributionReceiptSerializer,
        responses={200: AdvanceReceiptPreviewResponseSerializer},
        operation_summary='Preview an advance contribution receipt',
    )
    def post(self, request):
        serializer = AdvanceContributionReceiptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(build_advance_receipt_preview(serializer.validated_data))


class AdvanceContributionReceiptCreateView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        request_body=AdvanceContributionReceiptSerializer,
        responses={201: ContributionReceiptSerializer},
        operation_summary='Create an advance contribution receipt',
        operation_description=(
            'Creates future monthly contribution cycles and obligations as needed, '
            'then records one confirmed receipt that fully settles the next N months.'
        ),
    )
    def post(self, request):
        serializer = AdvanceContributionReceiptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save(created_by=request.user)
        return Response(
            ContributionReceiptSerializer(
                ContributionReceipt.objects
                .select_related('confirmed_by', 'created_by')
                .prefetch_related('items__obligation__member')
                .get(pk=receipt.pk)
            ).data,
            status=status.HTTP_201_CREATED,
        )


class InvestmentListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get_permissions(self):
        if self.request.method == 'GET':
            return [IsAnyAuthenticatedUser()]
        return [IsAdminUser()]

    def get(self, request):
        investments = Investment.objects.select_related('created_by').annotate(
            total_profit=Coalesce(
                Sum('profit_entries__amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )
        return Response(InvestmentSerializer(investments, many=True).data)

    @swagger_auto_schema(
        request_body=CreateInvestmentSerializer,
        responses={201: InvestmentSerializer},
        operation_summary='Create an investment',
        operation_description=(
            'Creates a new investment record and immediately records the matching '
            'CAPITAL debit ledger entry for the purchase.'
        ),
    )
    def post(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .ledger_service import record_investment_purchase
        serializer = CreateInvestmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                investment = serializer.save(created_by=request.user)
                record_investment_purchase(investment, request.user)
        except DjangoValidationError as exc:
            raise DRFValidationError(detail=exc.message)
        return Response(
            InvestmentSerializer(
                Investment.objects.select_related('created_by').annotate(
                    total_profit=Coalesce(
                        Sum('profit_entries__amount'),
                        Decimal('0.00'),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    )
                ).get(pk=investment.pk)
            ).data,
            status=status.HTTP_201_CREATED,
        )


class InvestmentProfitEntryCreateView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        request_body=CreateInvestmentProfitEntrySerializer,
        responses={201: InvestmentProfitEntrySerializer},
        operation_summary='Create an investment profit entry',
        operation_description=(
            'Records profit earned from an existing investment and immediately records '
            'the matching CAPITAL credit ledger entry.'
        ),
    )
    def post(self, request, pk):
        investment = get_object_or_404(Investment, pk=pk)
        serializer = CreateInvestmentProfitEntrySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profit_entry = serializer.save(investment=investment, recorded_by=request.user)
        from .ledger_service import record_investment_profit
        record_investment_profit(profit_entry, request.user)
        return Response(
            InvestmentProfitEntrySerializer(
                InvestmentProfitEntry.objects.select_related('recorded_by', 'investment').get(pk=profit_entry.pk)
            ).data,
            status=status.HTTP_201_CREATED,
        )


class LoanProductListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        products = LoanProduct.objects.all()
        return Response(LoanProductSerializer(products, many=True).data)

    @swagger_auto_schema(
        request_body=LoanProductSerializer,
        responses={201: LoanProductSerializer},
        operation_summary='Create a loan product',
    )
    def post(self, request):
        serializer = LoanProductSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class LoanProductArchiveView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        product = get_object_or_404(LoanProduct, pk=pk)
        if not product.is_active:
            return Response({'detail': 'Loan product is already archived.'}, status=status.HTTP_400_BAD_REQUEST)
        product.is_active = False
        product.save(update_fields=['is_active', 'updated_at'])
        return Response(LoanProductSerializer(product).data)


class LoanListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        loans = (
            Loan.objects
            .with_balances()
            .select_related('member', 'loan_product', 'created_by')
            .prefetch_related('repayment_schedule', 'repayments__recorded_by')
        )
        return Response(LoanSerializer(loans, many=True).data)

    @swagger_auto_schema(
        request_body=CreateLoanSerializer,
        responses={201: LoanSerializer},
        operation_summary='Issue a loan to a member',
        operation_description=(
            'Creates a loan for a member. '
            'Snapshots the product\'s interest rate and duration. '
            'Total repayment = principal × (1 + rate/100). '
            'Monthly installment = total / duration_months. '
            'Principal is capped at member share count × 10,000.'
        ),
    )
    def post(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .ledger_service import create_repayment_schedule, record_loan_disbursement
        serializer = CreateLoanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                loan = serializer.save(created_by=request.user)
                create_repayment_schedule(loan)
                record_loan_disbursement(loan, request.user)
        except DjangoValidationError as exc:
            raise DRFValidationError(detail=exc.message)
        return Response(
            LoanSerializer(
                Loan.objects.with_balances().select_related('member', 'loan_product', 'created_by').get(pk=loan.pk)
            ).data,
            status=status.HTTP_201_CREATED,
        )


class LoanRepaymentCreateView(APIView):
    permission_classes = [IsAdminUser]

    @swagger_auto_schema(
        request_body=CreateLoanRepaymentSerializer,
        responses={201: LoanSerializer},
        operation_summary='Record a loan repayment',
        operation_description=(
            'Records money received against an active loan and credits it to CAPITAL. '
            'Installments are marked paid oldest first, and the loan closes once nothing is outstanding. '
            'Amounts above the outstanding balance are rejected. Returns the updated loan.'
        ),
    )
    @transaction.atomic
    def post(self, request, pk):
        from .ledger_service import record_loan_repayment, settle_repayment_schedule

        # Lock first, so concurrent repayments are checked against an up-to-date balance.
        get_object_or_404(Loan.objects.select_for_update(), pk=pk)
        loan = Loan.objects.with_balances().get(pk=pk)
        if loan.status != Loan.Status.ACTIVE:
            return Response(
                {'detail': f'Repayments can only be recorded on active loans. This loan is {loan.status}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CreateLoanRepaymentSerializer(data=request.data, context={'loan': loan})
        serializer.is_valid(raise_exception=True)
        repayment = serializer.save(loan=loan, recorded_by=request.user)
        record_loan_repayment(repayment, request.user)

        outstanding = loan.outstanding_amount - repayment.amount_paid
        settle_repayment_schedule(loan, loan.total_repayment_amount - outstanding)
        if outstanding == 0:
            loan.status = Loan.Status.CLOSED
            loan.save(update_fields=['status', 'updated_at'])

        updated = (
            Loan.objects
            .with_balances()
            .select_related('member', 'loan_product', 'created_by')
            .prefetch_related('repayment_schedule', 'repayments__recorded_by')
            .get(pk=pk)
        )
        return Response(LoanSerializer(updated).data, status=status.HTTP_201_CREATED)


class PenaltyListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        penalties = (
            Penalty.objects
            .select_related(
                'contribution_obligation__member',
                'contribution_obligation__contribution_cycle',
                'waived_by',
            )
            .all()
        )
        return Response(PenaltySerializer(penalties, many=True).data)


class PenaltyWaiveView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        penalty = get_object_or_404(Penalty, pk=pk)

        if penalty.waived:
            return Response({'detail': 'Penalty is already waived.'}, status=status.HTTP_400_BAD_REQUEST)
        if penalty.receipt is not None:
            return Response({'detail': 'Cannot waive a penalty that has already been paid.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            penalty.waived    = True
            penalty.waived_by = request.user
            penalty.waived_at = timezone.now()
            penalty.save(update_fields=['waived', 'waived_by', 'waived_at', 'updated_at'])

            obligation = penalty.contribution_obligation
            obligation.total_amount_expected -= int(penalty.amount)
            obligation.save(update_fields=['total_amount_expected', 'updated_at'])

        penalty.refresh_from_db(fields=['waived_by'])
        return Response(PenaltySerializer(penalty).data)


class FundAccountBalanceView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        accounts = FundAccount.objects.annotate(
            total_credits=Coalesce(
                Sum('ledger_entries__amount', filter=Q(ledger_entries__direction=LedgerEntry.Direction.CREDIT)),
                0,
                output_field=DecimalField(),
            ),
            total_debits=Coalesce(
                Sum('ledger_entries__amount', filter=Q(ledger_entries__direction=LedgerEntry.Direction.DEBIT)),
                0,
                output_field=DecimalField(),
            ),
        )

        data = [
            {
                'id':            str(account.id),
                'code':          account.code,
                'name':          account.name,
                'total_credits': account.total_credits,
                'total_debits':  account.total_debits,
                'balance':       account.total_credits - account.total_debits,
            }
            for account in accounts
        ]
        return Response(data)


class DashboardSummaryView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        loan_totals = Loan.objects.aggregate(
            total_loans_disbursed=Coalesce(
                Sum('principal_amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            expected_interest=Coalesce(
                Sum(F('total_repayment_amount') - F('principal_amount')),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )
        # Summed separately: joining repayments would count a loan once per repayment.
        total_repaid = LoanRepayment.objects.aggregate(
            total=Coalesce(
                Sum('amount_paid'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )['total']

        ledger_totals = LedgerEntry.objects.aggregate(
            total_credit=Coalesce(
                Sum('amount', filter=Q(direction=LedgerEntry.Direction.CREDIT)),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            total_debit=Coalesce(
                Sum('amount', filter=Q(direction=LedgerEntry.Direction.DEBIT)),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )

        fund_balances = FundAccount.objects.annotate(
            total_credits=Coalesce(
                Sum('ledger_entries__amount', filter=Q(ledger_entries__direction=LedgerEntry.Direction.CREDIT)),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            total_debits=Coalesce(
                Sum('ledger_entries__amount', filter=Q(ledger_entries__direction=LedgerEntry.Direction.DEBIT)),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )

        balance_by_code = {
            account.code: account.total_credits - account.total_debits
            for account in fund_balances
        }

        socials = (
            balance_by_code.get(FundAccount.Code.SOCIAL, Decimal('0.00')) +
            balance_by_code.get(FundAccount.Code.SOCIAL_PLUS, Decimal('0.00'))
        )

        current_available = ledger_totals['total_credit'] - ledger_totals['total_debit']
        available_for_investment = current_available - socials

        loan_projection_totals = Loan.objects.annotate(
            total_repaid=Coalesce(
                Sum('repayments__amount_paid'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        ).aggregate(
            outstanding_loan_repayments=Coalesce(
                Sum(F('total_repayment_amount') - F('total_repaid')),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )

        unpaid_penalties_total = Penalty.objects.filter(
            receipt__isnull=True,
            waived=False,
        ).aggregate(
            total=Coalesce(
                Sum('amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )['total']

        investment_projection_total = Decimal('0.00')
        realized_profits = Decimal('0.00')
        investments = Investment.objects.annotate(
            total_profit=Coalesce(
                Sum('profit_entries__amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        ).exclude(expected_interest_rate_percent__isnull=True)

        for investment in investments:
            realized_profits += investment.total_profit
            expected_maturity_value = investment.amount_invested + (
                investment.amount_invested * investment.expected_interest_rate_percent / Decimal('100')
            )
            investment_projection_total += expected_maturity_value - investment.total_profit

        calculated_expected_total = (
            current_available +
            loan_projection_totals['outstanding_loan_repayments'] +
            unpaid_penalties_total +
            investment_projection_total
        )
        bank_reconciliation = BankReconciliationSnapshot.objects.first()
        expected_total = (
            bank_reconciliation.expected_total_assets
            if bank_reconciliation is not None
            else calculated_expected_total
        )
        loan_receivables = (
            Loan.objects.filter(status=Loan.Status.ACTIVE)
            .with_balances()
            .aggregate(total=Coalesce(
                Sum('outstanding_amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )
        investment_assets = (
            Investment.objects.aggregate(total=Coalesce(
                Sum('amount_invested'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )

        data = {
            'total_loans_disbursed': loan_totals['total_loans_disbursed'],
            'expected_interest': loan_totals['expected_interest'],
            'total_loan_interest_paid': total_repaid,
            'fund_summary': {
                'total_credit': ledger_totals['total_credit'],
                'total_debit': ledger_totals['total_debit'],
                'current_available': current_available,
                'realized_profits': realized_profits.quantize(Decimal('0.01')),
                'expected_total': expected_total.quantize(Decimal('0.01')),
                'available_for_investment': available_for_investment.quantize(Decimal('0.01')),
                'cash_balance': current_available.quantize(Decimal('0.01')),
                'loan_receivables': loan_receivables.quantize(Decimal('0.01')),
                'investment_assets': investment_assets.quantize(Decimal('0.01')),
                'restricted_social_balance': socials.quantize(Decimal('0.01')),
                'projected_total_assets': expected_total.quantize(Decimal('0.01')),
                'calculated_projection': calculated_expected_total.quantize(Decimal('0.01')),
                'stated_bank_balance': bank_reconciliation.stated_bank_balance if bank_reconciliation else None,
                'bank_reconciliation_variance': bank_reconciliation.variance if bank_reconciliation else None,
            },
        }
        return Response(data)


class MemberSummaryView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        member = getattr(request.user, 'member', None)
        if member is None:
            return Response(
                {'detail': 'No member account linked to this user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        receipt_contributions = (
            ContributionReceiptItem.objects
            .filter(
                obligation__member=member,
                receipt__status=ContributionReceipt.Status.CONFIRMED,
            )
            .aggregate(total=Coalesce(
                Sum('amount_applied'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )

        share_purchase_contributions = (
            MemberContributionObligation.objects
            .filter(
                member=member,
                obligation_type=MemberContributionObligation.ObligationType.SHARE_PURCHASE,
                status=MemberContributionObligation.Status.CONFIRMED,
                receipt_items__isnull=True,
            )
            .aggregate(total=Coalesce(
                Sum('total_amount_expected'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )

        historical_contributions = (
            HistoricalContributionEntry.objects
            .filter(member=member)
            .aggregate(total=Coalesce(
                Sum('amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )

        total_contributions = receipt_contributions + share_purchase_contributions + historical_contributions

        active_loans_agg = Loan.objects.filter(
            member=member, status=Loan.Status.ACTIVE
        ).aggregate(
            count=Count('id'),
            total_amount=Coalesce(
                Sum('principal_amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
        )

        total_penalties = (
            Penalty.objects
            .filter(
                contribution_obligation__member=member,
                receipt__isnull=True,
                waived=False,
            )
            .aggregate(total=Coalesce(
                Sum('amount'),
                Decimal('0.00'),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ))['total']
        )

        return Response({
            'total_contributions': total_contributions,
            'active_loans': active_loans_agg['count'],
            'active_loan_amount': active_loans_agg['total_amount'],
            'total_penalties': total_penalties,
        })


def _member_contributions_payload(member):
    received = (
        ContributionReceiptItem.objects
        .filter(
            obligation__member=member,
            obligation__obligation_type=MemberContributionObligation.ObligationType.CONTRIBUTION,
            receipt__status=ContributionReceipt.Status.CONFIRMED,
        )
        .select_related('obligation__contribution_cycle', 'receipt')
        .order_by('-receipt__received_date', '-id')
    )

    pending = (
        MemberContributionObligation.objects
        .filter(member=member, obligation_type=MemberContributionObligation.ObligationType.CONTRIBUTION)
        .exclude(status=MemberContributionObligation.Status.CONFIRMED)
        .select_related('contribution_cycle')
        .prefetch_related('receipt_items__receipt')
        .order_by('contribution_cycle__year', 'contribution_cycle__month')
    )

    purchases = (
        MemberContributionObligation.objects
        .filter(member=member, obligation_type=MemberContributionObligation.ObligationType.SHARE_PURCHASE)
        .prefetch_related('receipt_items__receipt')
        .order_by('-created_at')
    )

    return {
        'received': MemberContributionReceivedSerializer(received, many=True).data,
        'historical': list(
            HistoricalContributionEntry.objects
            .filter(member=member)
            .order_by('-year', '-month', 'fund_type')
            .values('id', 'year', 'month', 'fund_type', 'amount')
        ),
        'pending': MemberContributionPendingSerializer(pending, many=True).data,
        'purchases': MemberSharePurchaseSerializer(purchases, many=True).data,
    }


class MemberContributionsView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        member = getattr(request.user, 'member', None)
        if member is None:
            return Response(
                {'detail': 'No member account linked to this user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        return Response(_member_contributions_payload(member))


class AdminMemberContributionsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        member = get_object_or_404(
            Member.objects.select_related('share_account'),
            pk=pk,
        )
        return Response({
            'member': MemberSerializer(member).data,
            **_member_contributions_payload(member),
        })


class MemberLoansView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        member = getattr(request.user, 'member', None)
        if member is None:
            return Response(
                {'detail': 'No member account linked to this user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        loans = (
            Loan.objects
            .filter(member=member)
            .with_balances()
            .select_related('loan_product')
            .prefetch_related('repayment_schedule')
            .order_by('-issued_date', '-created_at')
        )

        return Response(MemberLoanSerializer(loans, many=True).data)


class MemberPenaltiesView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        member = getattr(request.user, 'member', None)
        if member is None:
            return Response(
                {'detail': 'No member account linked to this user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        penalties = (
            Penalty.objects
            .filter(contribution_obligation__member=member)
            .select_related('contribution_obligation__contribution_cycle')
            .order_by('-created_at')
        )

        return Response(MemberPenaltySerializer(penalties, many=True).data)


class MeView(APIView):
    permission_classes = [IsAnyAuthenticatedUser]

    def get(self, request):
        user = request.user
        member = getattr(user, 'member', None)
        role = "Admin" if user.role == User.Role.ADMIN else "Member"
        return Response({
            "full_name": user.full_name,
            "role": role,
            "member_id": str(member.id) if member else None,
            "member_number": member.member_number if member else None,
            "has_member_profile": member is not None,
        })


class OtherChargeListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        charges = OtherCharge.objects.select_related('fund_account', 'recorded_by').all()
        return Response(OtherChargeSerializer(charges, many=True).data)

    def post(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .ledger_service import record_other_charge
        serializer = CreateOtherChargeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                charge = serializer.save(recorded_by=request.user)
                record_other_charge(charge, request.user)
        except DjangoValidationError as exc:
            raise DRFValidationError(detail=exc.message)
        return Response(OtherChargeSerializer(charge).data, status=status.HTTP_201_CREATED)


class SocialActivityRecordListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        records = SocialActivityRecord.objects.select_related('fund_account', 'recorded_by').all()
        return Response(SocialActivityRecordSerializer(records, many=True).data)

    def post(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .ledger_service import record_social_expense
        serializer = CreateSocialActivityRecordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                record = serializer.save(recorded_by=request.user)
                record_social_expense(record, request.user)
        except DjangoValidationError as exc:
            raise DRFValidationError(detail=exc.message)
        return Response(SocialActivityRecordSerializer(record).data, status=status.HTTP_201_CREATED)
