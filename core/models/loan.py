import uuid
from decimal import Decimal

from django.db import models
from django.db.models import Case, DecimalField, F, OuterRef, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, Greatest

from .loan_repayment import LoanRepayment

_MONEY = DecimalField(max_digits=14, decimal_places=2)
_ZERO = Value(Decimal('0.00'), output_field=_MONEY)


def _sum_repayments(**filters):
    # A subquery, not a join, so callers can safely aggregate the loan's own amounts.
    totals = (
        LoanRepayment.objects
        .filter(loan=OuterRef('pk'), **filters)
        .order_by()
        .values('loan')
        .annotate(total=Sum('amount_paid'))
        .values('total')
    )
    return Coalesce(Subquery(totals, output_field=_MONEY), _ZERO)


class LoanQuerySet(models.QuerySet):
    def with_balances(self):
        """
        Annotate each loan with `total_paid` and `outstanding_amount`.

        Imported loans start from the workbook's outstanding balance. That figure is already
        net of the undated repayment aggregates imported with it, so only dated repayments
        reduce it further.
        """
        return self.annotate(total_paid=_sum_repayments()).annotate(
            outstanding_amount=Greatest(
                Case(
                    When(
                        source_outstanding_amount__isnull=True,
                        then=F('total_repayment_amount') - F('total_paid'),
                    ),
                    default=F('source_outstanding_amount') - _sum_repayments(paid_date__isnull=False),
                    output_field=_MONEY,
                ),
                _ZERO,
                output_field=_MONEY,
            ),
        )


class Loan(models.Model):

    class Status(models.TextChoices):
        ACTIVE    = 'active',    'Active'
        CLOSED    = 'closed',    'Closed'
        DEFAULTED = 'defaulted', 'Defaulted'
        CANCELLED = 'cancelled', 'Cancelled'

    id                              = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    member                          = models.ForeignKey('Member', on_delete=models.PROTECT, related_name='loans')
    loan_product                    = models.ForeignKey('LoanProduct', on_delete=models.PROTECT, related_name='loans')
    principal_amount                = models.DecimalField(max_digits=12, decimal_places=2)
    interest_rate_percent_snapshot  = models.DecimalField(max_digits=5, decimal_places=2)
    duration_months_snapshot        = models.PositiveSmallIntegerField()
    total_repayment_amount          = models.DecimalField(max_digits=12, decimal_places=2)
    monthly_installment_amount      = models.DecimalField(max_digits=12, decimal_places=2)
    issued_date                     = models.DateField(null=True, blank=True)
    first_due_date                  = models.DateField(null=True, blank=True)
    is_opening_balance              = models.BooleanField(default=False)
    opening_principal_amount        = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    opening_interest_amount         = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    opening_paid_amount             = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    source_outstanding_amount       = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    import_batch                    = models.ForeignKey('ImportBatch', on_delete=models.SET_NULL, null=True, blank=True, related_name='loans')
    status                          = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    notes                           = models.TextField(blank=True, default='')
    created_by                      = models.ForeignKey('User', on_delete=models.PROTECT, null=True, blank=True, related_name='created_loans')
    created_at                      = models.DateTimeField(auto_now_add=True)
    updated_at                      = models.DateTimeField(auto_now=True)

    objects = LoanQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(is_opening_balance=True, issued_date__isnull=True, first_due_date__isnull=True)
                    | models.Q(is_opening_balance=False, issued_date__isnull=False, first_due_date__isnull=False)
                ),
                name='loan_opening_balance_dates',
            ),
        ]

    def __str__(self):
        return f'Loan {self.id} — {self.member} ({self.status})'
