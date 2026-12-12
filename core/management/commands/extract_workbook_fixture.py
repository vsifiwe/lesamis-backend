import difflib
import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

from core.workbook_manifest import write_private_json


MEMBER_ALIASES = {
    'Chrisitan': 'Christian',
    'Obadias': 'Obadiah',
}
FRENCH_MONTHS = {
    'janvier': 1, 'fevrier': 2, 'février': 2, 'werurwe': 3, 'mars': 3,
    'avril': 4, 'mata': 4, 'mai': 5, 'juin': 6, 'kamena': 6,
    'juillet': 7, 'nyakanga': 7, 'aout': 8, 'août': 8, 'septembre': 9,
    'nzeri': 9, 'octobre': 10, 'novembre': 11, 'decembre': 12,
    'décembre': 12, 'ukuboza': 12, 'mutarama': 1,
}


def decimal_string(value):
    return str(Decimal(str(value or 0)).quantize(Decimal('0.01')))


def parse_date(value):
    if value in (None, ''):
        return None
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    text = str(value).strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    match = re.match(r'(\d{1,2})\s+([^\s]+)\s+(\d{4})', text.lower())
    if match and match.group(2) in FRENCH_MONTHS:
        return date(int(match.group(3)), FRENCH_MONTHS[match.group(2)], int(match.group(1))).isoformat()
    raise CommandError(f'Cannot parse workbook date: {value!r}')


class WorkbookExtractor:
    """Reads the tracker layout used up to November 2026."""

    fixture_version = 2
    social_sheet = 'Social Loisirs'
    details_offset = (0, 0)  # Columns and rows the Details sheet moved by since that layout.

    def __init__(self, source):
        self.source = Path(source)
        payload = self.source.read_bytes()
        self.sha256 = hashlib.sha256(payload).hexdigest()
        self.values = load_workbook(BytesIO(payload), data_only=True)
        self.formulas = load_workbook(BytesIO(payload), data_only=False)

    def detail(self, cell):
        column, row = coordinate_from_string(cell)
        columns, rows = self.details_offset
        return f'{get_column_letter(column_index_from_string(column) + columns)}{row + rows}'

    def source_ref(self, sheet, cell, notes=''):
        value_cell = self.values[sheet][cell]
        formula_cell = self.formulas[sheet][cell]
        if isinstance(value_cell, tuple):
            values = {item.coordinate: item.value for row in value_cell for item in row}
            formulas = {
                item.coordinate: item.value for row in formula_cell for item in row if item.data_type == 'f'
            }
            value = json.dumps(values, default=str, ensure_ascii=False)
            formula = json.dumps(formulas, ensure_ascii=False) if formulas else ''
        else:
            value = value_cell.value
            formula = formula_cell.value if formula_cell.data_type == 'f' else ''
        return {
            'sheet': sheet,
            'cell': cell,
            'formula': formula,
            'value': '' if value is None else str(value),
            'notes': notes,
        }

    def number(self, cell, *, optional=False):
        formula = self.formulas[cell.parent.title][cell.coordinate]
        value = cell.value
        if value is None and optional and formula.data_type != 'f':
            return Decimal('0')
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CommandError(f'Expected a saved number at {cell.parent.title}!{cell.coordinate}.')
        return Decimal(str(value))

    def amount(self, cell, *, optional=False):
        return decimal_string(self.number(cell, optional=optional))

    def whole_number(self, cell, *, optional=False):
        value = self.number(cell, optional=optional)
        if value < 0 or value != int(value):
            raise CommandError(f'Expected a whole number at {cell.parent.title}!{cell.coordinate}.')
        return int(value)

    def extract(self):
        summary = self.values["Vue d'Ensemble"]
        declared = parse_date(str(summary['B3'].value).removeprefix('Ku wa '))
        members, contributions = self.extract_contributions()
        loans = self.extract_loans()
        social_expenses = self.extract_social_expenses()
        dated_records = loans['active'] + social_expenses
        target_cells = {
            'contribution_capital': 'C15',
            'contribution_social': 'C6',
            'contribution_social_plus': 'C9',
            'social_expenses': 'C7',
            'social_plus_expenses': 'C10',
            'bank_interest': 'C16',
            'joining_fees': 'C17',
            'collected_penalties': 'C18',
            'bank_charges': 'C19',
            'loan_principal': 'C22',
            'loan_interest': 'C23',
            'loan_repayments': 'C24',
            'calculated_cash_balance': 'C39',
            'expected_total_assets': 'C40',
        }
        targets = {key: self.amount(summary[cell]) for key, cell in target_cells.items()}
        targets.update(
            active_loan_principal=self.amount(self.values['Details de credits']['G52']),
            active_loan_outstanding=self.amount(self.values['Details de credits']['L52']),
            investments=decimal_string(sum(self.number(summary[cell]) for cell in ('C27', 'C29', 'C31', 'C33'))),
            investment_profits=decimal_string(sum(self.number(summary[cell]) for cell in ('C28', 'C30', 'C32', 'C34'))),
            shares=self.whole_number(self.values['Details'][self.detail('V53')]),
        )
        return {
            'fixture_version': self.fixture_version,
            'source_name': self.source.name,
            'source_sha256': self.sha256,
            'declared_summary_date': declared,
            'latest_transaction_date': max((row['date'] for row in dated_records if row['date']), default=None),
            'members': members,
            'contributions': contributions,
            'loans': loans,
            'social_expenses': social_expenses,
            'income': self.extract_income(),
            'bank_charges': [{
                'amount': targets['bank_charges'],
                'description': summary['B19'].value,
                'date': None,
                'date_precision': 'unknown',
                'source': self.source_ref(summary.title, 'C19'),
            }],
            'investments': self.extract_investments(),
            'reconciliation': {
                'as_of_date': None,
                'calculated_cash_balance': targets['calculated_cash_balance'],
                'stated_bank_balance': self.amount(summary['E39']),
                'variance': self.amount(summary['G39']),
                'expected_total_assets': targets['expected_total_assets'],
                'source': self.source_ref(summary.title, 'C39:G40'),
            },
            'targets': targets,
        }

    def extract_contributions(self):
        sheet = self.values['Contribution Individuel Mensuel']
        periods = []
        year = 2020
        month = 8
        while (year, month) <= (2021, 4):
            periods.append((year, month, ('capital', 'social')))
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        year, month = 2021, 5
        while (year, month) <= (2026, 12):
            periods.append((year, month, ('capital', 'social', 'social_plus')))
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)

        details = self.values['Details']
        members = []
        contributions = []
        for row in range(3, 52):
            source_name = sheet.cell(row, 2).value
            if not isinstance(source_name, str) or not source_name.strip():
                raise CommandError(f'Expected a member name at {sheet.title}!B{row}.')
            identity = self.member_identity(row, source_name)
            first_period = None
            member_number = f'MBR-{row - 2:04d}'
            row_contributions = []
            scan_column = 3
            for period_year, period_month, funds in periods:
                for offset, fund in enumerate(funds):
                    cell = sheet.cell(row, scan_column + offset)
                    amount = self.number(cell, optional=True)
                    if amount:
                        first_period = first_period or date(period_year, period_month, 1)
                        row_contributions.append({
                            'member_number': member_number,
                            'year': period_year,
                            'month': period_month,
                            'fund': fund,
                            'amount': decimal_string(amount),
                            'source': self.source_ref(sheet.title, cell.coordinate),
                        })
                scan_column += len(funds)
            if first_period is None:
                raise CommandError(f'No contribution month available to derive a join date at {sheet.title}!B{row}.')
            contributions.extend(row_contributions)
            share_cell = self.detail(f'V{row + 1}')
            members.append({
                'member_number': member_number,
                **identity,
                'join_date': first_period.isoformat(),
                'share_count': self.whole_number(details[share_cell], optional=True),
                'source': self.source_ref('Details', share_cell, f'Join date derived from {sheet.title}!{row_contributions[0]["source"]["cell"]}.'),
            })
        headers = {'capital': {'capital'}, 'social': {'social'}, 'social_plus': {'social+', 'kwidagadura'}}
        column = 3
        for year, month, funds in periods:
            heading = sheet.cell(1, column)
            label = str(heading.value).lower().replace('/', ' ').split()
            if not label or FRENCH_MONTHS.get(label[0]) != month or (len(label) > 1 and label[-1] != str(year)):
                raise CommandError(f'Unexpected month heading at {sheet.title}!{heading.coordinate}.')
            for fund in funds:
                heading = sheet.cell(2, column)
                if str(heading.value).replace(' ', '').lower() not in headers[fund]:
                    raise CommandError(f'Unexpected fund heading at {sheet.title}!{heading.coordinate}.')
                column += 1
        return members, contributions

    def member_identity(self, row, source_name):
        detail_name = self.values['Details'].cell(row + 1, 3).value
        canonical = MEMBER_ALIASES.get(source_name, source_name)
        if MEMBER_ALIASES.get(detail_name, detail_name) != canonical:
            raise CommandError(f'Member and share rows disagree at Contribution Individuel Mensuel!B{row}.')
        return {
            'source_name': source_name,
            'first_name': canonical,
            'last_name': '',
            'aliases': sorted({source_name} - {canonical}),
        }

    def loan_member(self, row, source_name):
        return MEMBER_ALIASES.get(source_name, source_name)

    def extract_loans(self):
        sheet = self.values['Details de credits']
        active = []
        historical = []
        for row in range(3, 52):
            source_name = sheet.cell(row, 3).value
            if not source_name:
                continue
            total_principal = self.number(sheet.cell(row, 4), optional=True)
            total_interest = self.number(sheet.cell(row, 5), optional=True)
            total_paid = self.number(sheet.cell(row, 6), optional=True)
            active_principal = self.number(sheet.cell(row, 7), optional=True)
            duration = self.whole_number(sheet.cell(row, 8), optional=True)
            rate_fraction = self.number(sheet.cell(row, 9), optional=True)
            active_interest = active_principal * rate_fraction
            active_paid = self.number(sheet.cell(row, 11), optional=True)
            active_outstanding = self.number(sheet.cell(row, 12), optional=True)
            if not (total_principal or total_interest or total_paid or active_principal):
                continue
            member_name = self.loan_member(row, source_name)
            if active_principal:
                active.append({
                    'member_name': member_name,
                    'principal': decimal_string(active_principal),
                    'interest': decimal_string(active_interest),
                    'paid': decimal_string(active_paid),
                    'outstanding': decimal_string(active_outstanding),
                    'duration_months': duration,
                    'rate_percent': decimal_string(rate_fraction * 100),
                    'date': parse_date(sheet.cell(row, 13).value),
                    'maturity_date': parse_date(sheet.cell(row, 14).value),
                    'source': self.source_ref('Details de credits', f'G{row}:N{row}'),
                })
            opening_principal = total_principal - active_principal
            opening_interest = total_interest - active_interest
            opening_paid = total_paid - active_paid
            if opening_principal or opening_interest or opening_paid:
                historical.append({
                    'member_name': member_name,
                    'principal': decimal_string(opening_principal),
                    'interest': decimal_string(opening_interest),
                    'paid': decimal_string(opening_paid),
                    'source': self.source_ref('Details de credits', f'D{row}:L{row}', 'Aggregate totals less the active loan amounts.'),
                })
        return {'active': active, 'historical': historical}

    def extract_social_expenses(self):
        rows = []
        details_sources = [
            ('SOCIAL', 'E57', 'Ayakoreshejwe muri social'), ('SOCIAL', 'G57', 'Guhemba Sandrine'),
            ('SOCIAL', 'H57', 'Muhazi'), ('SOCIAL', 'I57', 'Guhemba Diane & Thadee'),
            ('SOCIAL', 'G59', 'Gufata mu mugongo Clement'), ('SOCIAL', 'I59', 'Guhemba Tuyizere & Edissa'),
            ('SOCIAL', 'K57', 'Guhemba Venuste'), ('SOCIAL', 'K59', 'Gutwerera Semanzi'),
            ('SOCIAL', 'K61', 'Guhemba Yvonne'), ('SOCIAL', 'U57', 'Guhemba Arnauld & Joelle'),
            ('SOCIAL', 'U63', 'Intwererano Vital'), ('SOCIAL', 'U65', 'Guhemba Phoebe & Semanzi'),
            ('SOCIAL', 'S57', 'Gutwerera Vanessa Mupenzi'), ('SOCIAL', 'L57', 'Guhemba Tuyizere & Edissa Mars 2024'),
            ('SOCIAL', 'L59', 'Cadeau Tuyizere & Edissa Mars 2024'),
            ('SOCIAL_PLUS', 'U59', 'Inama rusange du 24 Juin'), ('SOCIAL_PLUS', 'U61', 'Inama rusange du 24 Juin'),
            ('SOCIAL_PLUS', 'U67', 'Inama rusange du 22 Decembre'), ('SOCIAL_PLUS', 'U68', 'Inama rusange du 22 Decembre supplement'),
            ('SOCIAL_PLUS', 'U70', 'Avance sortie 27 Janvier 2024'), ('SOCIAL_PLUS', 'U72', 'Inama 11 Gicurasi 2024'),
        ]
        for fund, cell, name in details_sources:
            cell = self.detail(cell)
            amount = self.amount(self.values['Details'][cell])
            rows.append({'fund': fund, 'date': None, 'date_precision': 'unknown', 'category': 'support' if fund == 'SOCIAL' else 'event',
                         'name': name, 'amount': amount, 'source': self.source_ref('Details', cell)})
        rows.append({'fund': 'SOCIAL_PLUS', 'date': None, 'date_precision': 'unknown', 'category': 'event',
                     'name': 'Kwidagadura hardcoded expenses', 'amount': decimal_string(1948000),
                     'source': self.source_ref("Vue d'Ensemble", 'C10', 'Hardcoded formula constants total 1,948,000.')})
        social = self.values[self.social_sheet]
        for row in range(3, 23):
            for fund, date_col, name_col, amount_col in [('SOCIAL', 1, 2, 3), ('SOCIAL_PLUS', 5, 6, 7)]:
                amount = self.number(social.cell(row, amount_col), optional=True)
                if amount:
                    rows.append({
                        'fund': fund, 'date': parse_date(social.cell(row, date_col).value), 'date_precision': 'exact',
                        'category': 'support' if fund == 'SOCIAL' else 'event',
                        'name': social.cell(row, name_col).value, 'amount': decimal_string(amount),
                        'source': self.source_ref(self.social_sheet, f'{get_column_letter(amount_col)}{row}'),
                    })
        return rows

    def extract_income(self):
        details = self.values['Details']
        summary = self.values["Vue d'Ensemble"]
        return [
            {'type': 'bank_interest', 'amount': self.amount(summary['C16']), 'source': self.source_ref("Vue d'Ensemble", 'C16')},
            {'type': 'joining_fee', 'amount': self.amount(summary['C17']), 'source': self.source_ref("Vue d'Ensemble", 'C17')},
            {'type': 'contribution_penalty', 'amount': self.amount(details[self.detail('H53')]), 'source': self.source_ref('Details', self.detail('H53'))},
            {'type': 'loan_exit_penalty', 'amount': self.amount(details[self.detail('J53')]), 'source': self.source_ref('Details', self.detail('J53'))},
        ]

    def extract_investments(self):
        summary = self.values["Vue d'Ensemble"]
        bonds = [
            (27, 'BRD Sustainability Bond August 2024', '2024-08-01', '12.90', 84),
            (29, 'Treasury Bond April 2025', '2025-04-01', '12.15', 120),
            (31, 'Treasury Bond May 2025', '2025-05-01', '13.27', 240),
            (33, 'Treasury Bond Jan 2026', '2026-01-01', '12.15', 120),
        ]
        investments = []
        for row, name, month, rate, term in bonds:
            amount_cell = f'C{row}'
            profit_cell = f'C{row + 1}'
            profit = self.amount(summary[profit_cell])
            investments.append({
                'name': name, 'type': 'bond', 'date': month, 'rate': rate, 'vesting_months': term,
                'amount': self.amount(summary[amount_cell]),
                'source': self.source_ref(summary.title, f'B{row}:C{row}', 'Purchase month from workbook label.'),
                'profits': [{
                    'date': None, 'amount': profit, 'source': self.source_ref(summary.title, profit_cell),
                }] if Decimal(profit) else [],
            })
        return investments


class RegisterWorkbookExtractor(WorkbookExtractor):
    """
    Reads the layout introduced in December 2026.

    The older sheets, now hidden, still hold the history. New registers hold member IDs and full names,
    dated repayments and share payments, bond details, and the members who left or converted shares.
    Problems that need a person to check are collected in `warnings`.
    """

    fixture_version = 3
    social_sheet = 'Social'
    details_offset = (1, 2)
    first_row = 3  # First member row in the history sheets; LAM 001 is in row 2 of Members.

    def __init__(self, source):
        super().__init__(source)
        self.warnings = []
        sheet = self.values['Members']
        self.register = {}
        for row in range(2, sheet.max_row + 1):
            member_id, name, status = (sheet.cell(row, column).value for column in (2, 3, 4))
            if not member_id:
                continue
            if member_id != f'LAM {row - 1:03d}' or not name or status not in ('Active', 'Left'):
                raise CommandError(f'Unexpected member at Members!B{row}.')
            self.register[member_id] = {
                'number': f'MBR-{row - 1:04d}', 'name': ' '.join(name.split()), 'status': status,
            }

    def rows(self, sheet_name, columns):
        """Yield filled register rows as (row number, value, value, ...)."""
        sheet = self.values[sheet_name]
        for row in range(2, sheet.max_row + 1):
            values = [sheet[f'{column}{row}'].value for column in columns]
            if values[0] not in (None, ''):
                yield row, *values

    def member_by_id(self, member_id, sheet, row):
        if member_id not in self.register:
            raise CommandError(f'Unknown member ID at {sheet} row {row}.')
        return self.register[member_id]

    def extract(self):
        self.check_unsupported_registers()
        data = super().extract()
        registry = self.add_repayments(data)
        self.mark_additional_shares(data)
        data['withdrawals'] = self.extract_withdrawals(data)

        def total(rows):
            return sum((Decimal(row['share_amount']) + Decimal(row['interest_amount']) for row in rows), Decimal('0'))

        exits = total(row for row in data['withdrawals'] if row['type'] == 'exit')
        conversions = total(row for row in data['withdrawals'] if row['type'] == 'conversion')
        repaid = sum(
            (Decimal(item['amount']) for row in data['loans']['active'] for item in row['repayments']), Decimal('0'),
        )
        targets = data['targets']
        targets.update(member_exits=decimal_string(exits), share_conversions=decimal_string(conversions))
        data['adjustments'] = [
            {'total': key, 'amount': decimal_string(amount), 'reason': reason}
            for key, amount, reason in (
                ('calculated_cash_balance', -exits, 'The workbook does not subtract money paid to members who left.'),
                ('expected_total_assets', -exits, 'The workbook does not subtract money paid to members who left.'),
                ('calculated_cash_balance', -conversions, 'Shares converted to settle loans brought in no cash. The November workbook also subtracted them.'),
                ('expected_total_assets', -conversions, 'Shares given up to settle loans no longer belong to the fund.'),
                ('calculated_cash_balance', repaid, 'Repayments in the new register are missing from the workbook total.'),
                ('loan_repayments', repaid, 'Repayments in the new register are missing from the workbook total.'),
                ('active_loan_outstanding', -repaid, 'Repayments in the new register are missing from the workbook total.'),
            ) if amount
        ]
        snapshot = data['reconciliation']
        for key in ('calculated_cash_balance', 'expected_total_assets'):
            corrected = Decimal(targets[key]) + sum(
                Decimal(row['amount']) for row in data['adjustments'] if row['total'] == key
            )
            snapshot[key] = decimal_string(corrected)
        snapshot['variance'] = decimal_string(
            Decimal(snapshot['stated_bank_balance']) - Decimal(snapshot['calculated_cash_balance'])
        )

        dates = [data['latest_transaction_date'], *(row['paid_date'] for row in data['contributions'] if row.get('paid_date'))]
        dates += [item['date'] for row in data['loans']['active'] for item in row['repayments']]
        data['latest_transaction_date'] = max(filter(None, dates), default=None)
        self.check_registry(data, registry)
        self.check_past_loans(data)
        self.check_text_amounts()
        data['warnings'] = self.warnings
        return data

    def check_unsupported_registers(self):
        for sheet_name in ('Social Expenses', 'Bank Expenses&Interests'):
            for row in self.values[sheet_name].iter_rows(min_row=2):
                if any(isinstance(cell.value, (int, float)) and cell.value for cell in row):
                    raise CommandError(
                        f'{sheet_name} now has entries, which this extractor does not read yet (row {row[0].row}).'
                    )

    def check_text_amounts(self):
        sheet = self.values['Details']
        for row in range(self.first_row + 3, self.first_row + 3 + len(self.register)):
            for column in (*range(5, 24), 26, 27):
                cell = sheet.cell(row, column)
                if isinstance(cell.value, str) and cell.value.strip() not in ('', '-'):
                    self.warnings.append(
                        f'Details!{cell.coordinate} holds the text {cell.value!r} instead of an amount, so it counts as zero.'
                    )

    def member_identity(self, row, source_name):
        member = self.register.get(f'LAM {row - 2:03d}')
        details = self.values['Details']
        if member is None or details.cell(row + 3, 3).value != f'LAM {row - 2:03d}' or (
            ' '.join(str(details.cell(row + 3, 4).value).split()) != member['name']
        ):
            raise CommandError(f'Members and Details disagree at Details!C{row + 3}.')

        # The old sheets use one short name per member; find the matching part of the full name.
        parts = member['name'].split()
        short = MEMBER_ALIASES.get(source_name, source_name).split()[0]
        match = difflib.get_close_matches(short, parts, n=1, cutoff=0.55)
        if not match:
            raise CommandError(f'Member names disagree at Contribution Individuel Mensuel!B{row}.')
        parts.remove(match[0])
        return {
            'source_name': member['name'],
            'first_name': match[0],
            'last_name': ' '.join(parts),
            'aliases': sorted({source_name, MEMBER_ALIASES.get(source_name, source_name)} - {member['name']}),
            'status': 'active' if member['status'] == 'Active' else 'exited',
        }

    def loan_member(self, row, source_name):
        # This sheet mixes full and short names, so rely on the row and only check the name.
        member = self.register[f'LAM {row - 2:03d}']
        short = self.values['Contribution Individuel Mensuel'].cell(row, 2).value
        known = {member['name'], short, MEMBER_ALIASES.get(short, short)}
        if ' '.join(source_name.split()) not in known:
            raise CommandError(f'Loan and member rows disagree at Details de credits!C{row}.')
        return member['name']

    def add_repayments(self, data):
        registry = {}
        for row, loan_id, member_id in self.rows('Loan Registry', 'AC'):
            if not str(loan_id).startswith('Loans '):
                continue
            registry[loan_id] = (row, self.member_by_id(member_id, 'Loan Registry', row))
        loans = {row['member_name']: row for row in data['loans']['active']}
        for loan in loans.values():
            loan['repayments'] = []

        for row, paid_date, member_id, loan_id, amount, penalty in self.rows('Loan Repayments', 'ACDFG'):
            if loan_id not in registry or registry[loan_id][1] != self.member_by_id(member_id, 'Loan Repayments', row):
                raise CommandError(f'Unknown loan at Loan Repayments!D{row}.')
            if penalty:
                raise CommandError(f'Penalties paid with a repayment are not supported yet (Loan Repayments!G{row}).')
            registry_row, member = registry[loan_id]
            loan = loans.get(member['name'])
            already_paid = self.number(self.values['Loan Registry'][f'J{registry_row}'], optional=True)
            if loan is None or Decimal(loan['paid']) != already_paid:
                raise CommandError(
                    f'Cannot tell whether the old sheets already include Loan Repayments row {row}. '
                    f'Compare Loan Registry!J{registry_row} with Details de credits.'
                )
            loan['repayments'].append({
                'date': parse_date(paid_date), 'amount': decimal_string(amount),
                'source': self.source_ref('Loan Repayments', f'A{row}:F{row}'),
            })
        return registry

    def check_registry(self, data, registry):
        sheet = self.values['Loan Registry']
        loans = {row['member_name']: row for row in data['loans']['active']}
        names = [member['name'] for _, member in registry.values()]
        if sorted(names) != sorted(loans):
            raise CommandError('Loan Registry and Details de credits list different active loans.')
        for loan_id, (row, member) in registry.items():
            loan = loans[member['name']]
            for label, column, value in (
                ('principal', 'D', loan['principal']), ('interest', 'G', loan['interest']), ('amount paid', 'J', loan['paid']),
            ):
                registered = self.amount(sheet[f'{column}{row}'], optional=True)
                if registered != value:
                    self.warnings.append(
                        f'{loan_id} ({member["name"]}): the Loan Registry {label} is {registered} but '
                        f'Details de credits has {value}. The import uses Details de credits.'
                    )
            if parse_date(sheet[f'M{row}'].value) != loan['date']:
                self.warnings.append(f'{loan_id} ({member["name"]}): the start dates differ between the two loan sheets.')

    def check_past_loans(self, data):
        converted = {row['member_number'] for row in data['withdrawals'] if row['type'] == 'conversion'}
        numbers = {member['name']: member['number'] for member in self.register.values()}
        for row in data['loans']['historical']:
            left = Decimal(row['principal']) + Decimal(row['interest']) - Decimal(row['paid'])
            if abs(left) < 1000:
                continue
            state = f'{left} unpaid' if left > 0 else f'{-left} more than was owed'
            message = f'{row["member_name"]}: past loans add up to {state}, yet they are treated as closed.'
            if numbers[row['member_name']] in converted:
                message += ' Check whether the converted shares are in the amount repaid.'
            self.warnings.append(message)

    def mark_additional_shares(self, data):
        """The share register repeats payments already in the monthly grid, so label those instead of adding them."""
        capital = {
            (row['member_number'], row['year'], row['month']): row
            for row in data['contributions'] if row['fund'] == 'capital'
        }
        for row, paid_date, member_id, share_type, amount in self.rows('New Contribution Format', 'BCEF'):
            member = self.member_by_id(member_id, 'New Contribution Format', row)
            paid = parse_date(paid_date)
            entry = capital.get((member['number'], int(paid[:4]), int(paid[5:7])))
            if share_type != 'Additional Share' or entry is None or entry['amount'] != decimal_string(amount):
                raise CommandError(
                    f'New Contribution Format row {row} is not an additional share found in the monthly grid. '
                    'Extend the extractor before importing it.'
                )
            entry.update(kind='additional_share', paid_date=paid)
            self.warnings.append(
                f'{member["name"]} paid {entry["amount"]} for an additional share on {paid}. '
                'Check whether the share count in Details should go up.'
            )

    def extract_withdrawals(self, data):
        contributed = {}
        for row in data['contributions']:
            if row['fund'] == 'capital':
                number = row['member_number']
                contributed[number] = contributed.get(number, Decimal('0')) + Decimal(row['amount'])

        details = self.values['Details']
        sheet = self.values['Exits & Conversions']
        withdrawals = []
        left = set()
        for row in range(2, sheet.max_row + 1):
            if not sheet[f'C{row}'].value:
                continue
            member_id = sheet[f'B{row}'].value
            member = self.member_by_id(member_id, sheet.title, row)
            kind = {'Exit': 'exit', 'Conversion': 'conversion'}.get(sheet[f'D{row}'].value)
            if kind is None:
                raise CommandError(f'Expected Exit or Conversion at {sheet.title}!D{row}.')
            shares = self.number(sheet[f'E{row}'], optional=True)
            interest = self.number(sheet[f'F{row}'], optional=True)
            details_row = int(member_id[4:]) + 5
            details_shares = self.number(details[f'Z{details_row}'], optional=True)
            details_interest = self.number(details[f'AA{details_row}'], optional=True)
            who = f'{member["name"]} ({sheet.title} row {row})'
            notes = str(sheet[f'I{row}'].value or '')
            if kind == 'exit':
                left.add(member_id)
                if shares != contributed[member['number']]:
                    self.warnings.append(
                        f'{who}: {shares} of shares paid out, but the member contributed {contributed[member["number"]]}.'
                    )
                if interest != details_interest:
                    self.warnings.append(f'{who}: interest is {interest} here and {details_interest} in Details.')
            else:
                if not shares:
                    shares = details_shares
                    self.warnings.append(f'{who}: the converted amount is blank, so {shares} was taken from Details.')
                if details_interest and not interest:
                    self.warnings.append(
                        f'{who}: Details shows {details_interest} of interest paid out. No payment is recorded, so it is not imported.'
                    )
            if shares != details_shares:
                self.warnings.append(f'{who}: shares are {shares} here and {details_shares} in Details.')
            if shares + interest:
                withdrawals.append({
                    'member_number': member['number'], 'type': kind,
                    'share_amount': decimal_string(shares), 'interest_amount': decimal_string(interest),
                    'date': parse_date(sheet[f'A{row}'].value), 'notes': notes,
                    'source': self.source_ref(sheet.title, f'A{row}:I{row}'),
                })
        if left != {key for key, member in self.register.items() if member['status'] == 'Left'}:
            raise CommandError('Members marked Left and the exits listed in Exits & Conversions differ.')
        return withdrawals

    def extract_investments(self):
        sheet = self.values['Investments']
        profits = {row[2]: row for row in self.rows('Investments', 'ABE') if row[0] > 10}
        investments = []
        for row, name, purchased, amount, rate, matures in self.rows('Investments', 'ABDEF'):
            if row > 9:
                break
            purchase = parse_date(purchased)
            if purchase is None:
                purchase = '2024-08-01'  # Only the BRD bond has no purchase date; the old sheet gives its month.
                if not name.startswith('BRD'):
                    raise CommandError(f'Expected a purchase date at Investments!B{row}.')
            start, end = date.fromisoformat(purchase), date.fromisoformat(parse_date(matures))
            profit = profits.get(name)
            investments.append({
                'name': name, 'type': 'bond', 'date': purchase, 'date_precision': 'exact' if purchased else 'month',
                'rate': decimal_string(Decimal(str(rate)) * 100),
                'vesting_months': (end.year - start.year) * 12 + end.month - start.month,
                'amount': self.amount(sheet[f'D{row}']),
                'source': self.source_ref(sheet.title, f'A{row}:J{row}'),
                'profits': [{
                    # The register gives one date for all the coupons received so far.
                    'date': None, 'amount': self.amount(sheet[f'E{profit[0]}']),
                    'source': self.source_ref(sheet.title, f'A{profit[0]}:E{profit[0]}'),
                }] if profit else [],
            })
        return investments


def open_workbook(source):
    sheets = load_workbook(source, read_only=True).sheetnames
    return (RegisterWorkbookExtractor if 'Loan Registry' in sheets else WorkbookExtractor)(source)


class Command(BaseCommand):
    help = 'Extract the tracker into a deterministic normalized JSON manifest.'

    def add_arguments(self, parser):
        parser.add_argument('workbook')
        parser.add_argument('--output', required=True, type=Path)

    def handle(self, *args, **options):
        output = options['output']
        source = Path(options['workbook'])
        legacy_fixture = Path(__file__).resolve().parents[2] / 'fixtures' / 'workbook_import_v1.json'
        if output.resolve() in (source.resolve(), legacy_fixture):
            raise CommandError('Choose an output path separate from the workbook and archived fixture.')
        try:
            data = open_workbook(source).extract()
            write_private_json(output, data)
        except (OSError, KeyError, ValueError) as exc:
            raise CommandError(f'Cannot extract workbook: {exc}') from exc
        self.stdout.write(self.style.SUCCESS(f'Wrote workbook manifest to {output}'))
