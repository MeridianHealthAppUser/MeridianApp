"""Add test patients for Dr Czech to try starting plans on, after removing the Please Call lead ttp@test.com
(care.practice_test_patients; James, 10 Dec 2026).

    python manage.py add_test_patients                    # dry run (the default): shows what it would do, changes nothing
    python manage.py add_test_patients --dry-run=false    # does it, after you type yes; shows each login's password once
    python manage.py add_test_patients --dry-run=false --new-passwords   # new passwords for test logins already there
    python manage.py add_test_patients --doctor joshua.czech@meridianhealth.co.za   # another database's doctor

Running it again adds only the test patients that aren't there yet. Remove them all with remove_test_patients.
"""
import sys

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from care.management.commands.reset_for_go_live import name, true_or_false
from care.practice_test_patients import (
    APP_PATIENTS, DOCTOR_EMAIL, LEGACY_PATIENTS, OLD_LEAD_EMAILS, Refused, add_test_patients, find_doctor,
    find_practice, plan_removal,
)


class Command(BaseCommand):
    help = ('Remove the Please Call lead ttp@test.com and add test patients (five with logins, three legacy from Zoho) '
            'for Dr Czech. A dry run unless --dry-run=false.')

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', type=true_or_false, nargs='?', const=True, default=True, metavar='true|false',
                            help='true (the default) shows what it would do and changes nothing; false does it.')
        parser.add_argument('--doctor', default=DOCTOR_EMAIL, metavar='EMAIL',
                            help=f'The test patients\' Prescribing doctor (default {DOCTOR_EMAIL}, the live database\'s).')
        parser.add_argument('--new-passwords', action='store_true',
                            help='Give the test logins that are already there new passwords (shown once).')
        parser.add_argument('--noinput', '--no-input', action='store_false', dest='interactive',
                            help='Skip typing yes to confirm a real run.')

    def handle(self, *args, dry_run=True, doctor=DOCTOR_EMAIL, new_passwords=False, interactive=True, **options):
        try:
            company = find_practice()
            prescriber = find_doctor(company, doctor)
            lead_plan = plan_removal(company, emails=OLD_LEAD_EMAILS, refs=())
        except Refused as error:
            raise CommandError(str(error))
        self.stdout.write(self.style.MIGRATE_HEADING(
            f'Add test patients: {"DRY RUN, nothing will be changed" if dry_run else "REAL RUN"}'))
        self.stdout.write(f'Practice: {company.name}. Prescribing doctor: {prescriber.get_full_name()} ({prescriber.email}).\n')
        self.show_lead(lead_plan, dry_run)
        if not dry_run and interactive:
            if not sys.stdin.isatty():
                raise CommandError('A real run asks you to type yes. Run it in a terminal, or add --noinput. Nothing '
                                   'was changed.')
            if input('\nType yes to remove the lead and add the test patients: ').strip().lower() != 'yes':
                raise CommandError('Nothing was changed.')
        try:
            result = add_test_patients(company, prescriber, commit=not dry_run, new_passwords=new_passwords)
        except (Refused, ValidationError) as error:
            messages = error.messages if isinstance(error, ValidationError) else [str(error)]
            raise CommandError(' '.join(messages) + ('' if dry_run else ' Nothing was changed.'))
        self.show_patients(result, dry_run)
        if dry_run:
            self.stdout.write(self.style.SUCCESS(
                '\nDRY RUN: nothing was changed. It was rehearsed in a transaction and rolled back, and the checks passed.'))
            doctor_option = '' if prescriber.email.lower() == DOCTOR_EMAIL else f' --doctor {prescriber.email}'
            self.stdout.write(f'To do it for real:  python manage.py add_test_patients --dry-run=false{doctor_option}')
            return
        self.stdout.write(self.style.SUCCESS('\nDone.'))
        if result.passwords:
            self.stdout.write(self.style.MIGRATE_HEADING('\nSign-in details (shown only now: copy them somewhere safe)'))
            for spec in APP_PATIENTS:
                if spec.email in result.passwords:
                    self.stdout.write(f'    {spec.name:<24}{spec.email:<38}{result.passwords[spec.email]}')
        elif result.already:
            self.stdout.write('The test logins were already there and keep their passwords. Add --new-passwords for new '
                              'ones.')
        self.stdout.write('Remove them all after testing with:  python manage.py remove_test_patients')

    def show_lead(self, plan, dry_run):
        if not plan.total:
            self.stdout.write(f'No lead with {", ".join(OLD_LEAD_EMAILS)} to remove.\n')
            return
        verb = 'Would remove' if dry_run else 'Removing'
        self.stdout.write(self.style.MIGRATE_HEADING(f'{verb} {", ".join(OLD_LEAD_EMAILS)} and its history'))
        for person in plan.people():
            self.stdout.write(f'    {person}')
        for label, count in plan.counts.items():
            self.stdout.write(f'    {name(label):<44}{count:>5}')
        self.stdout.write(f'    {"Change-log entries about it":<44}{len(plan.change_log):>5}')
        for label, field_name, count in plan.cleared:
            self.stdout.write(f'    Link emptied on {count} kept {name(label).lower()} ({field_name})')
        self.stdout.write('')

    def show_patients(self, result, dry_run):
        verb = 'Would add' if dry_run else 'Added'
        self.stdout.write(self.style.MIGRATE_HEADING(f'{verb}: patients with logins (Prescribing doctor set, '
                                                     'address marked TEST PATIENT - DO NOT SHIP)'))
        for spec in APP_PATIENTS:
            state = 'already there' if spec in result.already else spec.use
            self.stdout.write(f'    {spec.name:<24}{spec.email:<38}{state}')
        self.stdout.write(self.style.MIGRATE_HEADING(f'{verb}: legacy patients from "Zoho" (no login)'))
        for row, _ in LEGACY_PATIENTS:
            ref = row['Legacy ref']
            state = row['Legacy stage'] if ref in result.legacy_added else 'already there'
            self.stdout.write(f'    {row["First name"] + " " + row["Last name"]:<24}{ref:<38}{state}')
        if dry_run:
            self.stdout.write('Passwords are made when it runs for real, and shown then.')
