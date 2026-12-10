"""Remove the test patients that add_test_patients made, with everything recorded about them since, after Dr Czech's
testing (care.practice_test_patients; James, 10 Dec 2026). Staff, the catalogue, suppliers, stock, purchase orders, the
practice's setup and every other patient stay.

    python manage.py remove_test_patients                    # dry run (the default): lists what would go, changes nothing
    python manage.py remove_test_patients --dry-run=false    # removes it, after you type yes

The dry run rehearses the whole removal in a transaction and rolls it back, so it also proves every delete will
succeed. --noinput skips the typed confirmation, for a run without a terminal.
"""
import sys

from django.core.management.base import BaseCommand, CommandError

from care.management.commands.reset_for_go_live import name, true_or_false
from care.practice_test_patients import (
    LEGACY_REFS, OLD_LEAD_EMAILS, TEST_EMAILS, Refused, find_practice, plan_removal, remove_test_patients,
)


class Command(BaseCommand):
    help = ('Remove the test patients from add_test_patients (and the lead ttp@test.com) with everything about them. '
            'A dry run unless --dry-run=false.')

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', type=true_or_false, nargs='?', const=True, default=True, metavar='true|false',
                            help='true (the default) lists what would be removed and changes nothing; false removes it.')
        parser.add_argument('--noinput', '--no-input', action='store_false', dest='interactive',
                            help='Skip typing yes to confirm a real run.')

    def handle(self, *args, dry_run=True, interactive=True, **options):
        try:
            company = find_practice()
            plan = plan_removal(company, emails=TEST_EMAILS + OLD_LEAD_EMAILS, refs=LEGACY_REFS)
        except Refused as error:
            raise CommandError(str(error))
        self.stdout.write(self.style.MIGRATE_HEADING(
            f'Remove test patients: {"DRY RUN, nothing will be changed" if dry_run else "REAL RUN"}'))
        self.stdout.write(f'Practice: {company.name}.\n')
        if not plan.total:
            self.stdout.write('There are no test patients to remove.')
            return
        self.show(plan, dry_run)
        if dry_run:
            try:
                result = remove_test_patients(plan, commit=False)
            except Refused as error:
                raise CommandError(f'The rehearsal failed: {error}')
            except Exception as error:
                raise CommandError(f'The rehearsal failed, so the real run would fail too: {error!r}. Nothing was changed.')
            self.stdout.write(self.style.SUCCESS(
                f'\nDRY RUN: nothing was changed. The removal was rehearsed in a transaction and rolled back: all '
                f'{sum(result["removed"].values())} records and {result["change_log"]} change-log entries would go, and '
                'the checks passed.'))
            self.stdout.write('To remove them for real:  python manage.py remove_test_patients --dry-run=false')
            return
        if interactive:
            if not sys.stdin.isatty():
                raise CommandError('A real run asks you to type yes. Run it in a terminal, or add --noinput. Nothing '
                                   'was changed.')
            if input('\nThis permanently removes everything listed above. Type yes to continue: ').strip().lower() != 'yes':
                raise CommandError('Nothing was changed.')
        try:
            result = remove_test_patients(plan, commit=True)
        except Refused as error:
            raise CommandError(str(error))
        self.stdout.write(self.style.SUCCESS(
            f'\nDone. Removed {sum(result["removed"].values())} records and {result["change_log"]} change-log entries; '
            'one new change-log entry records the removal.'))
        if plan.file_keys:
            line = f'Stored patient files deleted: {result["files_deleted"]} of {len(plan.file_keys)}.'
            if result['files_failed']:
                self.stdout.write(self.style.WARNING(
                    f'{line} {result["files_failed"]} could not be deleted; remove them from the Space by hand.'))
            else:
                self.stdout.write(line)

    def show(self, plan, dry_run):
        self.stdout.write(self.style.MIGRATE_HEADING('Test patients and leads'))
        for person in plan.people():
            self.stdout.write(f'    {person}')
        self.stdout.write(self.style.MIGRATE_HEADING(
            f'\n{"Would remove" if dry_run else "Removing"} ({plan.total} records)'))
        for label, count in plan.counts.items():
            self.stdout.write(f'    {name(label):<44}{count:>7}')
        self.stdout.write(f'    {"Change-log entries about them":<44}{len(plan.change_log):>7}  (one new entry records '
                          'the removal)')
        if plan.file_keys:
            self.stdout.write(f'    {"Files in the patient file storage":<44}{len(plan.file_keys):>7}  (deleted after '
                              'the database commits)')
        if plan.kept_logins:
            self.stdout.write(self.style.MIGRATE_HEADING('\nLogins kept (not a test patient\'s)'))
            for login in plan.kept_logins:
                self.stdout.write(f'    {login}')
        if plan.cleared:
            self.stdout.write(self.style.MIGRATE_HEADING('\nLinks emptied on records that stay'))
            for label, field_name, count in plan.cleared:
                self.stdout.write(f'    {name(label)}: "{field_name}" on {count} record(s)')
        self.stdout.write(self.style.MIGRATE_HEADING('\nNot touched'))
        self.stdout.write('    Staff and their logins, the catalogue and starting plans, suppliers, stock, purchase '
                          'orders, the practice\'s setup and every other patient.')
