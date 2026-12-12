import uuid
from decimal import Decimal

from django.db import models
from django.db.models import Q


class ShareWithdrawal(models.Model):
    """Shares a member gave up, either paid out on leaving or converted to settle a loan."""

    class WithdrawalType(models.TextChoices):
        EXIT = 'exit', 'Exit'
        CONVERSION = 'conversion', 'Conversion'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    member = models.ForeignKey('Member', on_delete=models.PROTECT, related_name='share_withdrawals')
    withdrawal_type = models.CharField(max_length=20, choices=WithdrawalType.choices)
    share_amount = models.DecimalField(max_digits=14, decimal_places=2)
    interest_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    withdrawal_date = models.DateField(null=True, blank=True)
    date_precision = models.CharField(max_length=10, choices=[
        ('exact', 'Exact'), ('month', 'Month'), ('period', 'Period'), ('unknown', 'Unknown'),
    ], default='exact')
    notes = models.TextField(blank=True, default='')
    import_batch = models.ForeignKey('ImportBatch', on_delete=models.SET_NULL, null=True, blank=True, related_name='share_withdrawals')
    recorded_by = models.ForeignKey('User', on_delete=models.PROTECT, null=True, blank=True, related_name='recorded_share_withdrawals')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-withdrawal_date', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(date_precision='unknown', withdrawal_date__isnull=True)
                    | Q(date_precision__in=['exact', 'month', 'period'], withdrawal_date__isnull=False)
                ),
                name='share_withdrawal_date_matches_precision',
            ),
            models.CheckConstraint(
                condition=Q(share_amount__gte=0, interest_amount__gte=0),
                name='share_withdrawal_amounts_not_negative',
            ),
        ]

    def __str__(self):
        return f'{self.get_withdrawal_type_display()} {self.member}: {self.share_amount}'

    @property
    def total_amount(self):
        return self.share_amount + self.interest_amount
