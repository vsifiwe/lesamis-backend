from decimal import Decimal

from django.db import connection, transaction
from django.db.models import Q, Sum

from .models import (
    BankReconciliationSnapshot,
    ContributionCycle,
    ContributionReceipt,
    HistoricalContributionEntry,
    ImportBatch,
    IncomeEntry,
    Investment,
    InvestmentProfitEntry,
    LedgerEntry,
    Loan,
    LoanProduct,
    LoanRepayment,
    LoanRepaymentSchedule,
    Member,
    MemberContributionObligation,
    MemberShareAccount,
    OtherCharge,
    Penalty,
    ShareWithdrawal,
    SocialActivityRecord,
    SourceReference,
)
from .workbook_manifest import (
    CONTRIBUTION_FUNDS,
    WITHDRAWAL_FIELDS,
    expected_assets,
    expected_counts,
    financial_report,
    member_names,
)
from .workbook_writer import write_workbook


RECORD_QUERIES = {
    'members': Member.objects.all(),
    'share_accounts': MemberShareAccount.objects.all(),
    'contributions': HistoricalContributionEntry.objects.all(),
    'active_loans': Loan.objects.filter(is_opening_balance=False),
    'historical_loans': Loan.objects.filter(is_opening_balance=True),
    'loan_repayments': LoanRepayment.objects.all(),
    'loan_installments': LoanRepaymentSchedule.objects.all(),
    'social_expenses': SocialActivityRecord.objects.all(),
    'income': IncomeEntry.objects.all(),
    'bank_charges': OtherCharge.objects.all(),
    'investments': Investment.objects.all(),
    'investment_profits': InvestmentProfitEntry.objects.all(),
    'share_withdrawals': ShareWithdrawal.objects.all(),
    'bank_snapshots': BankReconciliationSnapshot.objects.all(),
    'ledger_entries': LedgerEntry.objects.all(),
    'source_references': SourceReference.objects.all(),
}
BUSINESS_MODELS = {
    *(query.model for query in RECORD_QUERIES.values()),
    ImportBatch, LoanProduct, ContributionCycle, ContributionReceipt,
}
# Children first, because most of these relations are protected.
REPLACED_MODELS = (
    LedgerEntry, SourceReference, LoanRepaymentSchedule, LoanRepayment, Loan, InvestmentProfitEntry, Investment,
    OtherCharge, IncomeEntry, SocialActivityRecord, ShareWithdrawal, BankReconciliationSnapshot,
    HistoricalContributionEntry,
)


class WorkbookImportError(Exception):
    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report or {}


def database_totals():
    def total(queryset, field='amount'):
        return queryset.aggregate(value=Sum(field))['value'] or Decimal('0.00')

    active = Loan.objects.filter(status=Loan.Status.ACTIVE)
    totals = {
        f'contribution_{fund}': total(HistoricalContributionEntry.objects.filter(fund_type=fund))
        for fund in CONTRIBUTION_FUNDS
    }
    totals.update(
        social_expenses=total(SocialActivityRecord.objects.filter(fund_account__code='SOCIAL')),
        social_plus_expenses=total(SocialActivityRecord.objects.filter(fund_account__code='SOCIAL_PLUS')),
        bank_interest=total(IncomeEntry.objects.filter(income_type='bank_interest')),
        joining_fees=total(IncomeEntry.objects.filter(income_type='joining_fee')),
        collected_penalties=total(IncomeEntry.objects.filter(
            income_type__in=('contribution_penalty', 'loan_exit_penalty'),
        )),
        bank_charges=total(OtherCharge.objects.filter(charge_type='bank_charge', direction='debit')),
        loan_principal=total(Loan.objects.all(), 'principal_amount'),
        loan_repayments=total(LoanRepayment.objects.all(), 'amount_paid'),
        active_loan_principal=total(active, 'principal_amount'),
        active_loan_outstanding=total(active.with_balances(), 'outstanding_amount'),
        investments=total(Investment.objects.all(), 'amount_invested'),
        investment_profits=total(InvestmentProfitEntry.objects.all()),
        calculated_cash_balance=(
            total(LedgerEntry.objects.filter(direction=LedgerEntry.Direction.CREDIT))
            - total(LedgerEntry.objects.filter(direction=LedgerEntry.Direction.DEBIT))
        ),
        shares=total(MemberShareAccount.objects.all(), 'share_count'),
    )
    for withdrawal_type, key in WITHDRAWAL_FIELDS.items():
        withdrawals = ShareWithdrawal.objects.filter(withdrawal_type=withdrawal_type)
        totals[key] = total(withdrawals, 'share_amount') + total(withdrawals, 'interest_amount')
    totals['loan_interest'] = total(Loan.objects.all(), 'total_repayment_amount') - totals['loan_principal']
    totals['expected_total_assets'] = expected_assets(totals)
    return totals


def lock_import_tables():
    tables = ', '.join(connection.ops.quote_name(name) for name in sorted(
        model._meta.db_table for model in BUSINESS_MODELS
    ))
    # Also blocks business writes from other connections between the empty check and commit.
    with connection.cursor() as cursor:
        cursor.execute(f'LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE')


def app_records():
    """Count records entered in the app, which the workbook cannot be assumed to contain."""
    Obligation = MemberContributionObligation
    queries = {
        'contribution receipts': ContributionReceipt.objects.all(),
        'paid obligations': Obligation.objects.exclude(
            status__in=[Obligation.Status.EXPECTED, Obligation.Status.UNPAID],
        ),
        'share purchases': Obligation.objects.filter(obligation_type=Obligation.ObligationType.SHARE_PURCHASE),
        'manual or waived penalties': Penalty.objects.filter(Q(auto_generated=False) | Q(waived=True)),
        'loans': Loan.objects.filter(import_batch=None),
        'loan repayments': LoanRepayment.objects.exclude(recorded_by=None),
        'investments': Investment.objects.filter(import_batch=None),
        'investment profits': InvestmentProfitEntry.objects.exclude(recorded_by=None),
        'other charges': OtherCharge.objects.filter(import_batch=None),
        'social activities': SocialActivityRecord.objects.filter(import_batch=None),
        'income entries': IncomeEntry.objects.filter(import_batch=None),
        'share withdrawals': ShareWithdrawal.objects.filter(import_batch=None),
        'ledger entries': LedgerEntry.objects.exclude(recorded_by=None),
    }
    return {name: count for name, query in queries.items() if (count := query.count())}


def _words(*names):
    return {word for name in names for word in name.casefold().split()}


def check_members_match(data):
    """Member numbers come from workbook rows, so make sure each still belongs to the same person."""
    rows = {row['member_number']: row for row in data['members']}
    problems = []
    for member in Member.objects.order_by('member_number'):
        row = rows.get(member.member_number)
        if row is None:
            problems.append(f'{member.member_number} is not in the workbook.')
        elif not _words(member.get_full_name()) & _words(row['first_name'], *member_names(row)):
            problems.append(f'{member.member_number} is a different person in the workbook.')
    return problems


def member_changes(data):
    current = {
        account.member.member_number: {
            'name': account.member.get_full_name(), 'status': account.member.status, 'shares': account.share_count,
        }
        for account in MemberShareAccount.objects.select_related('member')
    }
    changes = {}
    for row in data['members']:
        before = current.get(row['member_number'], {})
        after = {
            'name': f"{row['first_name']} {row['last_name']}".strip(),
            'status': row['status'], 'shares': row['share_count'],
        }
        changed = {key: [before.get(key), value] for key, value in after.items() if before.get(key) != value}
        if changed:
            changes[row['member_number']] = changed
    return changes


def clear_previous_import(data):
    """Remove what earlier imports wrote, keeping members, share accounts, users and contribution cycles."""
    if not ImportBatch.objects.exists():
        raise WorkbookImportError('There is no earlier import to refresh. Run again without --refresh.')
    entered = app_records()
    if entered:
        raise WorkbookImportError(
            'The database holds records entered in the app. A refresh would lose them.', {'app_records': entered},
        )
    problems = check_members_match(data)
    if problems:
        raise WorkbookImportError('Members do not match the workbook.', {'member_problems': problems})

    report = {'member_changes': member_changes(data), 'previous_totals': {
        key: format(value, '.2f') for key, value in database_totals().items()
    }}
    for model in REPLACED_MODELS:
        model.objects.all().delete()

    # The workbook now covers these months, and members who left owe no further contributions.
    year, month = max(
        (row['year'], row['month']) for row in data['contributions'] if row['kind'] == 'monthly'
    )
    obligations = MemberContributionObligation.objects.filter(
        Q(contribution_cycle__year__lt=year)
        | Q(contribution_cycle__year=year, contribution_cycle__month__lte=month)
        | Q(member__member_number__in=[
            row['member_number'] for row in data['members'] if row['status'] == 'exited'
        ])
    )
    Penalty.objects.filter(contribution_obligation__in=obligations).delete()
    report['removed_unpaid_obligations'] = obligations.delete()[0]
    return report


@transaction.atomic
def apply_workbook(data, manifest_sha256, operator, preview, *, refresh=False, dry_run=False):
    if connection.vendor != 'postgresql':
        raise WorkbookImportError('Applying a workbook requires PostgreSQL.')

    lock_import_tables()
    batch = ImportBatch.objects.filter(manifest_sha256=manifest_sha256).first()
    if batch is not None:
        # Deployments run this every time, so an older manifest must not undo a later refresh.
        return {**batch.audit_summary, 'status': 'superseded' if batch.superseded_by_id else 'already_applied'}

    if refresh:
        preview = {**preview, 'refresh': clear_previous_import(data)}
    else:
        populated = sorted(model._meta.model_name for model in BUSINESS_MODELS if model.objects.exists())
        if populated:
            raise WorkbookImportError('The target database already contains business records.', {
                'populated_tables': populated,
            })

    batch = ImportBatch.objects.create(
        source_name=data['source_name'],
        source_sha256=data['source_sha256'],
        fixture_version=data['fixture_version'],
        declared_summary_date=data['declared_summary_date'],
        latest_transaction_date=data['latest_transaction_date'],
        manifest_sha256=manifest_sha256,
        operator=operator,
    )
    ImportBatch.objects.filter(superseded_by=None).exclude(pk=batch.pk).update(superseded_by=batch)
    write_workbook(data, batch)
    counts = {key: queryset.count() for key, queryset in RECORD_QUERIES.items()}
    differences = {
        key: {'expected': expected, 'inserted': counts[key]}
        for key, expected in expected_counts(data).items() if counts[key] != expected
    }
    reconciliation = financial_report(data, database_totals())
    snapshot = BankReconciliationSnapshot.objects.get(import_batch=batch)
    if any(getattr(snapshot, key) != value for key, value in data['reconciliation'].items() if key != 'source'):
        reconciliation['discrepancies']['bank_snapshot'] = 'Saved snapshot differs from the manifest.'

    if differences or reconciliation['discrepancies']:
        raise WorkbookImportError('Inserted records failed reconciliation. The import was rolled back.', {
            'inserted_counts': counts,
            'count_discrepancies': differences,
            'database_reconciliation': reconciliation,
        })

    if dry_run:
        transaction.set_rollback(True)
        return {
            **preview, 'status': 'dry_run', 'inserted_counts': counts, 'database_reconciliation': reconciliation,
        }

    report = {
        **preview,
        'status': 'applied',
        'batch_id': str(batch.pk),
        'operator': batch.operator,
        'imported_at': batch.imported_at.isoformat(),
        'inserted_counts': counts,
        'database_reconciliation': reconciliation,
    }
    batch.audit_summary = report
    batch.save(update_fields=['audit_summary'])
    return report
