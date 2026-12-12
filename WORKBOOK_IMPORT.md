# Tracker import

Staging and production deployments load the approved tracker once per database, after Django migrations. The VPS reads the manifest and checksum from the Git release.

## Extract and preview

Run these commands from the backend directory. Generated previews and audit reports in `workbook-import/` are ignored by Git.

```bash
python manage.py extract_workbook_fixture "../Situation les Amis Sept 2023 Version (1).xlsx" \
  --output workbook-import/tracker.json

python manage.py import_workbook workbook-import/tracker.json \
  --report workbook-import/preview.json
```

The extractor reads the saved values in the tracker. If a required formula cache is missing or invalid, open the workbook in Excel, recalculate, and save before trying again. The manifest records the workbook SHA-256 and source cells. It reads both tracker layouts: the one used up to November 2026, and the one with separate registers introduced in December 2026. It stops with the sheet and row if it finds something it cannot place, such as the first entry in a new register. Extend the extractor before importing those rows.

Lines starting with `Check:` point to places where the tracker contradicts itself. Review them with the treasurer. They do not block the import.

Review the counts, totals, and discrepancies in the preview. The approved baseline is `workbook-import/tracker-november-2026.json`. Its `.sha256` file contains the reviewed `manifest_sha256` as a single lowercase digest. Both files are committed to the public repository. Keep the original workbook and audit reports in private storage.

## Verify a deployment

Check the VPS deployment log for `applied` on the first deployment and `already_applied` on subsequent deployments. In Django admin, check Import batches for the release SHA, inserted counts, and reconciliation totals. See [Deployment](DEPLOYMENT.md) for rollout steps.

## Apply manually to fresh PostgreSQL

Point the backend database settings at the fresh PostgreSQL target. For a new Supabase project used only by Django, disable its Data API before loading tracker data. Keep the web service and scheduler stopped on the target during setup.

```bash
python manage.py migrate --noinput

python manage.py import_workbook workbook-import/tracker.json \
  --report workbook-import/applied.json \
  --apply --expect-sha256 "<manifest_sha256 from preview.json>" \
  --operator "<operator name>"
```

The import verifies the hash, checks that the database is empty of business records, and compares the inserted counts and totals before it commits. It stores the result and source references in Django admin under Import batches and Source references. Running the same apply command again regenerates the report from the saved batch. Review the dashboard and investment totals before enabling the application. Provision admin accounts using `python manage.py createsuperuser`.

## Refresh a database that already holds an import

Use this when a newer tracker arrives. It replaces the records written by earlier imports. Members, share accounts, users, national IDs and contribution cycles keep their IDs. Unpaid obligations are removed for the months the tracker now covers and for members who left.

Back up the database, then rehearse. `--dry-run` does all the work, reports the result and rolls back:

```bash
python manage.py migrate --noinput

python manage.py import_workbook workbook-import/tracker-december-2026.json \
  --report workbook-import/dry-run.json \
  --apply --refresh --dry-run --expect-sha256 "<manifest_sha256>" \
  --operator "<operator name>"
```

Check `refresh.member_changes`, `refresh.previous_totals` and `database_reconciliation` in the report. Run the command again without `--dry-run` to apply it.

A refresh stops without changing anything if:

- Records were entered in the app, such as receipts, repayments or charges. The tracker may not contain them, so a refresh could lose them.
- A member number belongs to someone else in the tracker, or a member is missing from it.
- The counts or totals differ from the tracker after the import.

Deployments still offer the November manifest. Once a database has been refreshed, they report `superseded` and leave it alone.

## Accounting

- Money paid to members who left, and shares converted to settle loans, are share withdrawals. They reduce capital and cash. The December tracker lists them but leaves them out of its cash total, so the manifest records each correction under `adjustments`, with the reason.
- Repayments and share payments from the new registers keep their exact dates. An additional share does not count as that month's regular contribution.
- Penalties still owed are not imported. The tracker recalculates them from today's date, so they change daily.
- Contributions are historical monthly entries. Imported periods end at the latest month with contribution activity. Automatic cycles and advance payments start after that month.
- Loans and repayments retain exact dates where available. Undated loan aggregates, expenses, income, bank charges, and bond coupon totals retain blank dates. The workbook cover date is separate from the unverified bank balance date.
- The audit reports the variance between the workbook’s stated bank balance and its calculated cash. The ledger retains the underlying amounts and signed corrections.
