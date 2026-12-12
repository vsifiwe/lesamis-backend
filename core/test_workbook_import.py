import hashlib
import importlib.util
import json
from copy import deepcopy
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase

from .models import (
    BankReconciliationSnapshot,
    ContributionCycle,
    HistoricalContributionEntry,
    ImportBatch,
    InvestmentProfitEntry,
    LedgerEntry,
    Loan,
    Member,
    MemberContributionObligation,
    OtherCharge,
    FundAccount,
    ShareWithdrawal,
    SourceReference,
    User,
)
from .serializers import CreateInvestmentProfitEntrySerializer
from .tasks import first_live_contribution_month
from .workbook_manifest import TOTAL_FIELDS
from .workbook_writer import write_workbook


def example_manifest():
    source = {'sheet': 'Tracker', 'cell': 'A1', 'formula': '', 'value': '100', 'notes': ''}
    totals = dict.fromkeys(TOTAL_FIELDS, '0.00')
    totals.update(
        contribution_capital='100.00', investments='50.00', investment_profits='20.00',
        calculated_cash_balance='70.00', expected_total_assets='120.00', shares='1.00',
    )
    return {
        'fixture_version': 2, 'source_name': 'Tracker.xlsx', 'source_sha256': 'f' * 64,
        'declared_summary_date': '2026-03-05', 'latest_transaction_date': None,
        'members': [{
            'member_number': 'MBR-0001', 'source_name': 'Example', 'first_name': 'Example',
            'last_name': '', 'aliases': [], 'join_date': '2026-11-01', 'share_count': 1, 'source': source,
        }],
        'contributions': [{
            'member_number': 'MBR-0001', 'year': 2026, 'month': 11, 'fund': 'capital',
            'amount': '100.00', 'source': source,
        }],
        'loans': {'active': [], 'historical': []},
        'social_expenses': [], 'income': [], 'bank_charges': [],
        'investments': [{
            'name': 'Example bond', 'type': 'bond', 'date': '2026-01-01', 'rate': '7.00',
            'vesting_months': 24, 'amount': '50.00', 'source': source,
            'profits': [{'date': None, 'amount': '20.00', 'source': source}],
        }],
        'reconciliation': {
            'as_of_date': None, 'calculated_cash_balance': '70.00', 'stated_bank_balance': '60.00',
            'variance': '-10.00', 'expected_total_assets': '120.00', 'source': source,
        },
        'targets': totals,
    }


def register_manifest():
    """The same cooperative a month later, in the version 3 format, with one more member who left."""
    data = example_manifest()
    source = data['members'][0]['source']
    data.update(fixture_version=3, source_sha256='e' * 64)
    data['members'][0].update(
        source_name='Family Example', last_name='Family', aliases=['Example'], share_count=2, status='active',
    )
    data['members'].append({
        'member_number': 'MBR-0002', 'source_name': 'Gone', 'first_name': 'Gone', 'last_name': '', 'aliases': [],
        'join_date': '2026-10-01', 'share_count': 0, 'status': 'exited', 'source': source,
    })
    data['contributions'] += [
        {'member_number': 'MBR-0002', 'year': 2026, 'month': 10, 'fund': 'capital', 'amount': '40.00', 'source': source},
        {'member_number': 'MBR-0001', 'year': 2026, 'month': 12, 'fund': 'capital', 'amount': '15.00', 'source': source,
         'kind': 'additional_share', 'paid_date': '2026-12-07'},
    ]
    data['loans']['active'] = [{
        'member_name': 'Family Example', 'principal': '30.00', 'interest': '3.00', 'paid': '3.00',
        'outstanding': '30.00', 'duration_months': 3, 'rate_percent': '10.00', 'date': '2026-11-02',
        'maturity_date': '2027-02-02', 'source': source,
        'repayments': [{'date': '2026-12-08', 'amount': '10.00', 'source': source}],
    }]
    data['withdrawals'] = [
        {'member_number': 'MBR-0002', 'type': 'exit', 'share_amount': '40.00', 'interest_amount': '2.00',
         'date': None, 'notes': '', 'source': source},
        {'member_number': 'MBR-0001', 'type': 'conversion', 'share_amount': '5.00', 'interest_amount': '0.00',
         'date': None, 'notes': '', 'source': source},
    ]
    # Cash: 155 contributed + 20 profit + 13 repaid - 50 invested - 30 lent = 108, less 42 and 5 withdrawn.
    # The workbook leaves out the withdrawals and the dated repayment.
    data['targets'].update(
        contribution_capital='155.00', loan_principal='30.00', loan_interest='3.00', loan_repayments='3.00',
        active_loan_principal='30.00', active_loan_outstanding='30.00', shares='2.00',
        calculated_cash_balance='98.00', expected_total_assets='178.00', member_exits='42.00', share_conversions='5.00',
    )
    data['adjustments'] = [
        {'total': 'calculated_cash_balance', 'amount': '-47.00', 'reason': 'Withdrawals'},
        {'total': 'expected_total_assets', 'amount': '-47.00', 'reason': 'Withdrawals'},
        {'total': 'calculated_cash_balance', 'amount': '10.00', 'reason': 'Repayment'},
        {'total': 'loan_repayments', 'amount': '10.00', 'reason': 'Repayment'},
        {'total': 'active_loan_outstanding', 'amount': '-10.00', 'reason': 'Repayment'},
    ]
    data['reconciliation'].update(
        calculated_cash_balance='61.00', expected_total_assets='131.00', variance='-1.00',
    )
    return data


class WorkbookCommandFiles:
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manifest_path = Path(directory.name) / 'manifest.json'
        self.report_path = Path(directory.name) / 'report.json'
        self.manifest = example_manifest()
        self.write_manifest()

    def write_manifest(self):
        payload = json.dumps(self.manifest).encode()
        self.manifest_path.write_bytes(payload)
        self.digest = hashlib.sha256(payload).hexdigest()

    def run_import(self, *flags):
        call_command(
            'import_workbook', str(self.manifest_path), '--report', str(self.report_path),
            *flags, stdout=StringIO(),
        )
        return json.loads(self.report_path.read_text())


class WorkbookPreviewTests(WorkbookCommandFiles, SimpleTestCase):
    def test_preview_reconciles_without_a_database(self):
        report = self.run_import()
        self.assertEqual(report['status'], 'preview')
        self.assertEqual(report['manifest_sha256'], self.digest)
        self.assertEqual(report['latest_contribution_month'], '2026-11')
        self.assertEqual(report['expected_counts']['members'], 1)
        self.assertEqual(report['reconciliation']['calculated_totals']['calculated_cash_balance'], '70.00')
        self.assertEqual(report['reconciliation']['reported_bank_variance'], '-10.00')
        self.assertEqual(report['reconciliation']['discrepancies'], {})
        self.assertEqual(self.report_path.stat().st_mode & 0o777, 0o600)

    def test_invalid_records_and_mismatched_totals_report_errors(self):
        original = deepcopy(self.manifest)
        self.manifest['contributions'].append(self.manifest['contributions'][0])
        self.write_manifest()
        with self.assertRaisesMessage(CommandError, 'Manifest validation failed'):
            self.run_import()
        self.assertIn('contributions', json.loads(self.report_path.read_text())['validation_errors'])

        self.manifest = original
        self.manifest['targets']['contribution_capital'] = '99.00'
        self.write_manifest()
        with self.assertRaisesMessage(CommandError, 'Manifest totals do not reconcile'):
            self.run_import()
        reconciliation = json.loads(self.report_path.read_text())['reconciliation']
        self.assertEqual(reconciliation['discrepancies']['contribution_capital'], {
            'expected': '99.00', 'calculated': '100.00',
        })

    def test_joining_fees_are_included_in_cash_and_assets(self):
        self.manifest['income'].append({
            'type': 'joining_fee',
            'amount': '10.00',
            'source': self.manifest['contributions'][0]['source'],
        })
        self.manifest['targets'].update(
            joining_fees='10.00', calculated_cash_balance='80.00', expected_total_assets='130.00',
        )
        self.manifest['reconciliation'].update(
            calculated_cash_balance='80.00', expected_total_assets='130.00', variance='-20.00',
        )
        self.write_manifest()

        report = self.run_import()
        self.assertEqual(report['reconciliation']['calculated_totals']['joining_fees'], '10.00')
        self.assertEqual(report['reconciliation']['discrepancies'], {})

    def test_wrong_reviewed_hash_is_rejected_before_connecting(self):
        with self.assertRaisesMessage(CommandError, 'does not match'):
            self.run_import('--apply', '--expect-sha256', '0' * 64, '--operator', 'Test operator')
        self.assertEqual(json.loads(self.report_path.read_text())['status'], 'rejected')

    def test_manually_recorded_profit_requires_a_date(self):
        serializer = CreateInvestmentProfitEntrySerializer(data={'profit_date': None, 'amount': '20.00'})
        self.assertFalse(serializer.is_valid())
        self.assertIn('profit_date', serializer.errors)


class CleanWorkbookSchemaTests(TestCase):
    def test_migrations_do_not_seed_workbook_data(self):
        self.assertFalse(ImportBatch.objects.exists())
        self.assertFalse(Member.objects.exists())
        self.assertFalse(LedgerEntry.objects.exists())


@skipUnless(connection.vendor == 'postgresql', 'Workbook apply requires PostgreSQL')
class WorkbookApplyTests(WorkbookCommandFiles, TestCase):
    def apply(self):
        return self.run_import('--apply', '--expect-sha256', self.digest, '--operator', 'Test operator')

    def test_apply_persists_audit_and_repeat_is_idempotent(self):
        report = self.apply()
        batch = ImportBatch.objects.get()
        self.assertEqual(report, batch.audit_summary)
        self.assertEqual(batch.manifest_sha256, self.digest)
        self.assertEqual(batch.operator, 'Test operator')
        self.assertEqual(report['inserted_counts'], report['expected_counts'])
        self.assertEqual(report['database_reconciliation']['discrepancies'], {})
        self.assertEqual(Member.objects.count(), 1)
        self.assertEqual(SourceReference.objects.filter(import_batch=batch).count(), 5)

        self.assertEqual(HistoricalContributionEntry.objects.get().amount, Decimal('100.00'))
        self.assertIsNone(InvestmentProfitEntry.objects.get().profit_date)
        ledger = LedgerEntry.objects.get(entry_type='investment_profit')
        self.assertIsNone(ledger.entry_date)
        self.assertEqual(ledger.date_precision, 'unknown')
        snapshot = BankReconciliationSnapshot.objects.get()
        self.assertIsNone(snapshot.as_of_date)
        self.assertEqual(snapshot.variance, Decimal('-10.00'))
        self.assertEqual(first_live_contribution_month(2026, 11), (2026, 12))
        self.assertEqual(first_live_contribution_month(2027, 1), (2027, 1))

        repeat = self.apply()
        self.assertEqual(repeat, {**report, 'status': 'already_applied'})
        self.assertEqual(ImportBatch.objects.count(), 1)
        self.assertEqual(LedgerEntry.objects.count(), 3)

    def test_apply_refuses_a_populated_target(self):
        Member.objects.create(first_name='Existing', join_date=date(2026, 1, 1))
        with self.assertRaisesMessage(CommandError, 'already contains business records'):
            self.apply()
        self.assertEqual(Member.objects.count(), 1)
        self.assertFalse(ImportBatch.objects.exists())

    def test_failed_reconciliation_rolls_back_entities_and_audit(self):
        def write_with_missing_ledger(data, batch):
            write_workbook(data, batch)
            LedgerEntry.objects.filter(entry_type='investment_profit').delete()

        with patch('core.workbook_import.write_workbook', side_effect=write_with_missing_ledger):
            with self.assertRaisesMessage(CommandError, 'import was rolled back'):
                self.apply()
        report = json.loads(self.report_path.read_text())
        self.assertIn('ledger_entries', report['count_discrepancies'])
        self.assertIn('calculated_cash_balance', report['database_reconciliation']['discrepancies'])
        self.assertFalse(Member.objects.exists())
        self.assertFalse(ImportBatch.objects.exists())
        self.assertFalse(SourceReference.objects.exists())


@skipUnless(connection.vendor == 'postgresql', 'Workbook apply requires PostgreSQL')
class WorkbookRefreshTests(WorkbookCommandFiles, TestCase):
    def setUp(self):
        super().setUp()
        self.apply()
        self.first_digest, self.first_payload = self.digest, self.manifest_path.read_bytes()
        self.member = Member.objects.get()
        self.manifest = register_manifest()
        self.write_manifest()

    def apply(self, *flags):
        return self.run_import('--apply', '--expect-sha256', self.digest, '--operator', 'Test operator', *flags)

    def obligation(self, member, month, **fields):
        cycle, _ = ContributionCycle.objects.get_or_create(year=2026, month=month, defaults={
            'due_date': date(2026, month, 20), 'late_penalty_start_date': date(2026, month, 25),
            'extra_penalty_start_date': date(2026, month, 28), 'status': 'open',
        })
        return MemberContributionObligation.objects.create(
            member=member, contribution_cycle=cycle, share_count_snapshot=1, share_unit_value_snapshot=10000,
            capital_amount_expected=10000, total_amount_expected=15000, **fields,
        )

    def test_refresh_replaces_records_and_keeps_members(self):
        user = User.objects.create_user(email='member@example.com', password='x', member=self.member)
        covered = self.obligation(self.member, 11)
        current = self.obligation(self.member, 12)

        report = self.apply('--refresh')

        self.assertEqual(report['status'], 'applied')
        self.assertEqual(report['database_reconciliation']['discrepancies'], {})
        self.assertEqual(report['inserted_counts'], report['expected_counts'])
        self.assertEqual(report['refresh']['previous_totals']['calculated_cash_balance'], '70.00')
        self.assertEqual(report['refresh']['member_changes']['MBR-0001']['shares'], [1, 2])
        user.refresh_from_db()
        self.assertEqual(user.member_id, self.member.pk)
        self.assertEqual(user.member.get_full_name(), 'Example Family')
        self.assertEqual(Member.objects.get(member_number='MBR-0002').status, 'exited')

        self.assertEqual(ShareWithdrawal.objects.count(), 2)
        self.assertEqual(LedgerEntry.objects.get(entry_type='member_exit').amount, Decimal('42.00'))
        self.assertEqual(LedgerEntry.objects.get(entry_type='loan_repayment', date_precision='exact').amount, Decimal('10.00'))
        self.assertEqual(Loan.objects.with_balances().get().outstanding_amount, Decimal('20.00'))
        # An additional share bought in December leaves December's regular contribution still due.
        self.assertEqual(first_live_contribution_month(2026, 12), (2026, 12))
        remaining = MemberContributionObligation.objects.values_list('pk', flat=True)
        self.assertEqual(list(remaining), [current.pk])
        self.assertNotIn(covered.pk, remaining)

    def test_older_manifest_does_not_undo_a_refresh(self):
        self.apply('--refresh')
        self.assertEqual(self.apply('--refresh')['status'], 'already_applied')
        self.manifest_path.write_bytes(self.first_payload)
        self.digest = self.first_digest
        self.assertEqual(self.apply()['status'], 'superseded')
        self.assertEqual(self.apply('--refresh')['status'], 'superseded')
        self.assertEqual(Member.objects.count(), 2)

    def test_dry_run_changes_nothing(self):
        report = self.apply('--refresh', '--dry-run')
        self.assertEqual(report['status'], 'dry_run')
        self.assertEqual(report['database_reconciliation']['discrepancies'], {})
        self.assertEqual(ImportBatch.objects.get().manifest_sha256, self.first_digest)
        self.assertEqual(Member.objects.get().get_full_name(), 'Example')

    def test_refresh_must_be_requested(self):
        with self.assertRaisesMessage(CommandError, 'already contains business records'):
            self.apply()

    def test_refresh_refuses_to_lose_app_records(self):
        OtherCharge.objects.create(
            charge_type='bank_charge', amount=5, direction='debit', charge_date=date(2026, 12, 1),
            fund_account=FundAccount.objects.get(code='CAPITAL'), description='Entered in the app',
        )
        with self.assertRaisesMessage(CommandError, 'records entered in the app'):
            self.apply('--refresh')
        self.assertEqual(json.loads(self.report_path.read_text())['app_records'], {'other charges': 1})
        self.assertEqual(HistoricalContributionEntry.objects.count(), 1)

    def test_refresh_refuses_a_member_number_that_moved(self):
        Member.objects.filter(pk=self.member.pk).update(first_name='Somebody')
        with self.assertRaisesMessage(CommandError, 'Members do not match'):
            self.apply('--refresh')


WORKBOOK = Path(__file__).resolve().parents[2] / 'Situation les Amis Sept 2023 Version (1).xlsx'
WORKBOOK_SHA256 = '9334189e6925fa18da5f5042f793a8dee63e7a23d8684296524107da5aa0879a'


@skipUnless(
    importlib.util.find_spec('openpyxl') and WORKBOOK.is_file()
    and hashlib.sha256(WORKBOOK.read_bytes()).hexdigest() == WORKBOOK_SHA256,
    'The November 2026 tracker and openpyxl are required',
)
class WorkbookExtractorTests(SimpleTestCase):
    def test_latest_tracker_is_deterministic_and_reconciles(self):
        from .management.commands.extract_workbook_fixture import WorkbookExtractor
        from .workbook_manifest import ManifestSerializer, financial_report, manifest_totals

        raw = WorkbookExtractor(WORKBOOK).extract()
        self.assertEqual(raw, WorkbookExtractor(WORKBOOK).extract())
        self.assertEqual(raw['source_sha256'], WORKBOOK_SHA256)
        self.assertEqual(raw['declared_summary_date'], '2026-03-05')
        self.assertEqual(raw['latest_transaction_date'], '2026-11-02')
        self.assertEqual(len(raw['members']), 49)
        self.assertEqual(len(raw['contributions']), 6184)
        self.assertEqual(raw['targets']['investment_profits'], '9506550.00')

        serializer = ManifestSerializer(data=raw)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        data = serializer.validated_data
        report = financial_report(data, manifest_totals(data))
        self.assertEqual(report['discrepancies'], {})
        self.assertEqual(report['calculated_totals']['calculated_cash_balance'], '26184193.00')
        self.assertEqual(report['reported_bank_variance'], '-9186438.00')

    def test_missing_formula_cache_fails_with_cell_reference(self):
        from .management.commands.extract_workbook_fixture import WorkbookExtractor

        extractor = WorkbookExtractor(WORKBOOK)
        extractor.values["Vue d'Ensemble"]['C28'].value = None
        with self.assertRaisesMessage(CommandError, "Vue d'Ensemble!C28"):
            extractor.extract()
