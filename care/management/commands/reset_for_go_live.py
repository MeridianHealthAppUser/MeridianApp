"""Clear every test record before go-live, keeping only the practice's Super Admin (drjczech@meridianhealth.co.za on
the live database), the practice's setup and Insights' history (care.go_live_reset; James, 5 Dec 2026).

    python manage.py reset_for_go_live                    # dry run (the default): lists what would go, changes nothing
    python manage.py reset_for_go_live --dry-run=false    # deletes it, after you type the kept account's email
    python manage.py reset_for_go_live --keep joshua.czech@meridianhealth.co.za   # another database's Super Admin

The dry run rehearses the whole reset inside a transaction and rolls it back, so it also proves every delete will
succeed. --noinput skips the typed confirmation, for a run without a terminal.
"""
import argparse
import sys

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError

from care.go_live_reset import (
    CALENDAR, COMPANY, KEEP_EMAIL, MEMBERSHIP, SETUP, USER, ResetRefused, plan_reset, run_reset,
)


def true_or_false(value):
    text = str(value).strip().lower()
    if text in ('true', 't', 'yes', 'y', '1', 'on'):
        return True
    if text in ('false', 'f', 'no', 'n', '0', 'off'):
        return False
    raise argparse.ArgumentTypeError('use --dry-run=true or --dry-run=false')


# Clearer names than Django's automatic plurals ("practice settingss", "delivery addresss").
NAMES = {
    'accounts.user': 'Users (logins)',
    'practices.company': 'Practices',
    'practices.companymembership': 'Practice memberships',
    'care.companyinvite': 'Staff invites',
    'admin.logentry': 'Admin log entries',
    'care.callbackrequest': 'Please Call Me requests',
    'care.practicesettings': 'Practice settings',
    'care.consentdocument': 'Policy versions (T&C, Privacy Policy)',
    'care.screeningformversion': 'Screening versions',
    'care.recordtag': 'Record labels',
    'care.insightfigure': 'Insights figures from before the app',
    'care.insightnote': 'Insights chart notes',
    'care.doctorworkingpattern': 'Working hours',
    'care.doctortimeoff': 'Time off',
    'care.doctorspecialday': 'Special days',
    'care.treatmentauthorization': 'Authorisations (prescriptions)',
    'care.weightentry': 'Weight entries',
    'care.emaildelivery': 'Emails sent',
    'care.patientclinicalsummary': 'Patient clinical summaries',
    'care.deliveryaddress': 'Delivery addresses',
    'care.patientdatarequestreply': 'Patient data request replies',
}


def name(label):
    return NAMES.get(label) or str(apps.get_model(label)._meta.verbose_name_plural).capitalize()


class Command(BaseCommand):
    help = (f'Delete every test record before go-live, keeping only {KEEP_EMAIL} (or --keep), the practice\'s '
            'setup and Insights\' history. A dry run unless --dry-run=false.')

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', type=true_or_false, nargs='?', const=True, default=True, metavar='true|false',
                            help='true (the default) lists what would be deleted and changes nothing; false deletes it.')
        parser.add_argument('--keep', default=KEEP_EMAIL, metavar='EMAIL',
                            help=f'The Super Admin account to keep (default {KEEP_EMAIL}, the live database\'s).')
        parser.add_argument('--noinput', '--no-input', action='store_false', dest='interactive',
                            help='Skip typing the kept account\'s email to confirm a real run.')

    def handle(self, *args, dry_run=True, interactive=True, keep=KEEP_EMAIL, **options):
        try:
            plan = plan_reset(keep.strip())
        except ResetRefused as error:
            raise CommandError(str(error))
        self.show(plan, dry_run)
        if dry_run:
            try:
                result = run_reset(plan, commit=False)
            except ResetRefused as error:
                raise CommandError(f'The rehearsal failed: {error}')
            except Exception as error:
                raise CommandError(f'The rehearsal failed, so the real run would fail too: {error!r}. Nothing was changed.')
            self.stdout.write(self.style.SUCCESS(
                f'\nDRY RUN: nothing was changed. The reset was rehearsed in a transaction and rolled back: all '
                f'{sum(result.removed.values())} rows and {result.change_log_entries} change-log entries would go, '
                'and the checks passed.'))
            keep_option = '' if plan.keeper.email.lower() == KEEP_EMAIL else f' --keep {plan.keeper.email}'
            self.stdout.write(f'To delete for real:  python manage.py reset_for_go_live --dry-run=false{keep_option}')
            return
        if interactive:
            if not sys.stdin.isatty():
                raise CommandError('A real run asks you to type the kept account\'s email. Run it in a terminal, or add '
                                   '--noinput. Nothing was changed.')
            answer = input(f'\nThis permanently deletes everything listed above. Type {plan.keeper.email} to continue: ')
            if answer.strip().lower() != plan.keeper.email.lower():
                raise CommandError('That didn\'t match. Nothing was changed.')
        try:
            result = run_reset(plan, commit=True)
        except ResetRefused as error:
            raise CommandError(str(error))
        self.stdout.write(self.style.SUCCESS(
            f'\nDone. Deleted {sum(result.removed.values())} rows and {result.change_log_entries} change-log entries; '
            'one new change-log entry records the reset.'))
        if plan.file_keys:
            line = f'Stored patient files deleted: {result.files_deleted} of {len(plan.file_keys)}.'
            if result.files_failed:
                self.stdout.write(self.style.WARNING(
                    f'{line} {result.files_failed} could not be deleted (see the log); remove them from the Space by hand.'))
            else:
                self.stdout.write(line)
        self.stdout.write(f'Kept: {plan.keeper.email}, Super Admin of {plan.company.name}. Sign in again: every session ended.')

    def show(self, plan, dry_run):
        verb = 'Would delete' if dry_run else 'Deleting'
        self.stdout.write(self.style.MIGRATE_HEADING(
            f'Reset for go-live: {"DRY RUN, nothing will be changed" if dry_run else "REAL RUN"}'))
        self.stdout.write(f'Keeping {plan.keeper.email}, Super Admin of {plan.company.name} ({plan.company.slug}).\n')
        self.stdout.write(self.style.MIGRATE_HEADING(f'{verb} ({plan.total} rows)'))
        empty = 0
        for group, rows in plan.groups().items():
            shown = [(label, count) for label, count in rows if count]
            empty += len(rows) - len(shown)
            if not shown:
                continue
            self.stdout.write(f'  {group}')
            for label, count in shown:
                note = ''
                if label == USER:
                    note = f'  (everyone except {plan.keeper.email})'
                elif label == MEMBERSHIP:
                    note = '  (everyone else\'s, and any in another practice)'
                elif label in CALENDAR:
                    note = '  (other clinicians\')'
                elif label == COMPANY or label in SETUP:
                    note = f'  (not {plan.company.slug})'
                self.stdout.write(f'    {name(label):<44}{count:>7}{note}')
        self.stdout.write('  Change log')
        self.stdout.write(f'    {"Change-log entries":<44}{plan.change_log_entries:>7}  (one new entry will record the reset)')
        self.stdout.write('  Stored patient files')
        self.stdout.write(f'    {"Files in the patient file storage":<44}{len(plan.file_keys):>7}  (deleted after the database commits)')
        self.stdout.write(f'  ({empty} other tables are already empty.)\n')
        self.stdout.write(self.style.MIGRATE_HEADING('Keeping'))
        self.stdout.write(f'    {"Account":<44}{plan.keeper.email}')
        self.stdout.write(f'    {"Practice":<44}{plan.company.name}')
        for label in (MEMBERSHIP, *CALENDAR, *SETUP):
            self.stdout.write(f'    {name(label):<44}{plan.keeping[label]:>7}')
        if plan.cleared:
            self.stdout.write(self.style.MIGRATE_HEADING('\nLinks emptied on kept records (they point at someone or '
                                                         'something being deleted)'))
            for label, field_name, rows in plan.cleared:
                field_label = apps.get_model(label)._meta.get_field(field_name).verbose_name
                self.stdout.write(f'    {name(label)}: "{field_label}" on {rows} row(s)')
