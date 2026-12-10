"""Bring the legacy patients from Zoho into the app from the cleaned workbook (care.legacy_import). A dry run, the
default, reads the workbook and rehearses the import in a transaction it rolls back, so it shows exactly what a real
run would do. Running it again skips everyone already brought in, so a small test batch can come first.

    manage.py import_legacy_patients "~/Downloads/Meridian - Legacy Patients (cleaned).xlsx" --limit 20
    manage.py import_legacy_patients "~/Downloads/Meridian Legacy 2 - Current patients part 1.xlsx"   (Checked? = Correct only)
    manage.py import_legacy_patients WORKBOOK --address-review "Legacy addresses to review.xlsx"
    manage.py import_legacy_patients WORKBOOK --dry-run=false
    manage.py import_legacy_patients "Legacy addresses to review.xlsx" --addresses --dry-run=false
    manage.py import_legacy_patients WORKBOOK --doctors --dry-run=false   (Prescribing doctors for those already in)

The workbook holds patients' health information: keep it and the review sheet out of the repository.
"""

from collections import Counter
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care.legacy_import import (assign_legacy_doctors, import_people, import_reviewed_addresses, imported_refs,
                                read_workbook, select_people, write_address_review)
from care.management.commands.reset_for_go_live import true_or_false
from practices.models import Company


class Rollback(Exception):
    pass


class Command(BaseCommand):
    help = 'Bring legacy patients (Zoho) in from the cleaned workbook. A dry run unless --dry-run=false.'

    def add_arguments(self, parser):
        parser.add_argument('workbook', help='The cleaned workbook (or, with --addresses, the reviewed address sheet).')
        parser.add_argument('--company', default=settings.SINGLE_PRACTICE_SLUG, help='Practice slug (default: this deployment’s).')
        parser.add_argument('--dry-run', type=true_or_false, nargs='?', const=True, default=True, metavar='true|false',
                            help='true (the default) shows what would happen and changes nothing; false imports.')
        parser.add_argument('--limit', type=int, help='Only the first N people who qualify, in Legacy ref order.')
        parser.add_argument('--ref', action='append', default=[], metavar='MH-L0001',
                            help='Only these Legacy refs (repeat it for several).')
        parser.add_argument('--address-review', metavar='FILE.xlsx',
                            help='Also write the partial and missing addresses to this sheet for Dr Czech to review.')
        parser.add_argument('--include-unchecked', action='store_true',
                            help='In a file the practice checks, also take people whose Checked? is still blank '
                                 '(for trying it locally). Never those marked Needs correction.')
        parser.add_argument('--addresses', action='store_true',
                            help='The file is a reviewed address sheet: save its addresses for patients already imported.')
        parser.add_argument('--doctors', action='store_true',
                            help='Only give the workbook\'s patients already imported their Prescribing doctor (Zoho\'s '
                                 'Last clinician, if JC, JB or AVN is in the app), where they have none.')

    def handle(self, *args, workbook, company, dry_run, limit, ref, address_review, addresses, include_unchecked=False,
               doctors=False, **options):
        practice = Company.objects.filter(slug=company).first()
        if practice is None:
            raise CommandError(f'No practice with the slug “{company}”.')
        path = Path(workbook).expanduser()
        if not path.is_file():
            raise CommandError(f'No file at {path}.')
        if limit is not None and limit < 1:
            raise CommandError('--limit must be 1 or more.')
        heading = 'DRY RUN, nothing will be changed' if dry_run else 'REAL RUN'
        try:
            if addresses:
                self.addresses(practice, path, dry_run, heading)
            elif doctors:
                self.assign_doctors(practice, path, dry_run, heading)
            else:
                self.patients(practice, path, dry_run, heading, limit=limit, refs=ref, review_path=address_review,
                              include_unchecked=include_unchecked)
        except ValidationError as error:
            raise CommandError(' '.join(error.messages))

    def patients(self, practice, path, dry_run, heading, *, limit, refs, review_path, include_unchecked):
        self.stdout.write(self.style.MIGRATE_HEADING(f'Legacy patients for {practice.name}: {heading}'))
        people, log = read_workbook(path)
        selection = select_people(people, log, refs=refs, limit=limit, imported=imported_refs(practice),
                                  include_unchecked=include_unchecked)
        self.stdout.write(f'{len(people)} people in the workbook; {len(selection.people)} chosen to bring in.')
        try:
            with transaction.atomic():
                result = import_people(practice, selection.people, log)
                if dry_run:
                    raise Rollback
        except Rollback:
            pass
        verb = 'Would bring in' if dry_run else 'Brought in'
        stages = Counter(stage.label for _, stage in result.imported)
        self.stdout.write(self.style.SUCCESS(f'\n{verb} {len(result.imported)} legacy patients:'))
        for stage, count in stages.most_common():
            self.stdout.write(f'  {count:5}  {stage}')
        self.stdout.write(f'  with {result.notes} notes tagged Legacy, {result.weights} start weights and '
                          f'{result.addresses} delivery addresses; {len(result.address_review)} to review.')
        skipped = {**selection.skipped, **result.skipped}
        if skipped:
            self.stdout.write('\nLeft out:')
            for reason, refs_left in skipped.items():
                self.stdout.write(f'  {len(refs_left):5}  {reason}{self.examples(refs_left)}')
        if result.imported:
            self.doctors(result)
        if result.failed:
            self.stdout.write(self.style.WARNING(f'\nCould not be brought in ({len(result.failed)}): fix them in the workbook'))
            for failed_ref, why in result.failed:
                self.stdout.write(f'  {failed_ref}: {why}')
        if result.warnings:
            self.stdout.write(self.style.WARNING(f'\nValues left out ({len(result.warnings)}):'))
            for warned_ref, what in result.warnings:
                self.stdout.write(f'  {warned_ref}: {what}')
        if result.odd_dates:
            self.stdout.write(self.style.WARNING('\nConsult dates to check (before Nov 2024 or after today):'))
            for odd_ref, on in result.odd_dates:
                self.stdout.write(f'  {odd_ref}: {on:%-d %b %Y}')
        if review_path:
            target = Path(review_path).expanduser()
            write_address_review(result.address_review, target)
            self.stdout.write(f'\nAddresses to review written to {target} ({len(result.address_review)} rows).')
        if dry_run:
            self.stdout.write('\nDRY RUN: nothing was changed. To import for real, add --dry-run=false.')

    def addresses(self, practice, path, dry_run, heading):
        self.stdout.write(self.style.MIGRATE_HEADING(f'Reviewed legacy addresses for {practice.name}: {heading}'))
        try:
            with transaction.atomic():
                result = import_reviewed_addresses(practice, path)
                if dry_run:
                    raise Rollback
        except Rollback:
            pass
        self.stdout.write(self.style.SUCCESS(f'{"Would save" if dry_run else "Saved"} {len(result.saved)} addresses.'))
        for reason, refs_left in result.skipped.items():
            self.stdout.write(f'  {len(refs_left):5}  {reason}{self.examples(refs_left)}')
        if dry_run:
            self.stdout.write('\nDRY RUN: nothing was changed. To save them, add --dry-run=false.')

    def assign_doctors(self, practice, path, dry_run, heading):
        self.stdout.write(self.style.MIGRATE_HEADING(f'Prescribing doctors for legacy patients in {practice.name}: {heading}'))
        people, _ = read_workbook(path)
        try:
            with transaction.atomic():
                result = assign_legacy_doctors(practice, people)
                if dry_run:
                    raise Rollback
        except Rollback:
            pass
        given = sum(count for initials, count in result.last_clinicians.items()
                    if initials in result.doctors and result.doctors[initials].user)
        self.stdout.write(self.style.SUCCESS(f'{"Would give" if dry_run else "Gave"} {given} of '
                                             f'{sum(result.last_clinicians.values())} imported patients without one a '
                                             f'Prescribing doctor.'))
        self.doctors(result)
        if result.skipped:
            self.stdout.write('\nLeft as they are:')
            for reason, refs_left in result.skipped.items():
                self.stdout.write(f'  {len(refs_left):5}  {reason}{self.examples(refs_left)}')
        if dry_run:
            self.stdout.write('\nDRY RUN: nothing was changed. To assign them, add --dry-run=false.')

    def doctors(self, result):
        """Who became each patient's Prescribing doctor, by Zoho's Last clinician, and who has none and why."""
        counts = result.last_clinicians
        self.stdout.write('\nPrescribing doctor, from Zoho\'s Last clinician:')
        for initials, match in result.doctors.items():
            if match.user:
                name = match.user.get_full_name()
                self.stdout.write(f'  {counts[initials]:5}  {initials} → {name} ({match.user.email})' if name
                                  else f'  {counts[initials]:5}  {initials} → {match.user.email}')
            else:
                self.stdout.write(f'  {counts[initials]:5}  {initials}: none, {match.name} {match.problem}')
        others = Counter({initials: count for initials, count in counts.items()
                          if initials and initials not in result.doctors})
        if others:
            listed = ', '.join(f'{initials} {count}' for initials, count in others.most_common())
            self.stdout.write(f'  {sum(others.values()):5}  none, initials not mapped to anyone in the app ({listed})')
        if counts['']:
            self.stdout.write(f'  {counts[""]:5}  none, no Last clinician in Zoho')

    @staticmethod
    def examples(refs):
        shown = ', '.join(refs[:5])
        return f' ({shown}{", …" if len(refs) > 5 else ""})' if refs else ''
