"""Legacy patients from Zoho (James and Dr Czech, 9 Dec 2026): the import from the cleaned workbook, and what staff see.
The workbook here is made up, laid out as the real one is (a band of groups above the Patients header)."""

import tempfile
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from care.legacy_import import REVIEW_SHEET, import_reviewed_addresses, legacy_doctors, write_address_review
from care.models import (AuditEvent, ClinicalNote, ClinicalNoteTagAssignment, ClinicianAssignment, DeliveryAddress,
                         LegacyRecord, PatientClinicalSummary, RecordTag, WeightEntry)
from care.services import record_audit
from portal.record_access import openable_patients
from portal.test_operations import OperationsPortalFixture
from practices.models import CompanyMembership, Patient

PATIENT_COLUMNS = (
    'Legacy ref', 'Import status', 'Legacy stage', 'Flags', 'First name', 'Last name', 'ID / passport number', 'ID type',
    'ID valid?', 'Date of birth', 'Sex', 'Age (as recorded)', 'Mobile (+27)', 'Mobile (local)', 'Other numbers', 'Email',
    'Heard about us', 'Meds from us?', 'Clinicians', 'Consult entries', 'First consult', 'Last consult', 'Last clinician',
    'Height (cm)', 'Start weight (kg)', 'Goal weight (kg)', 'BMI (recorded)', 'BMI (calculated)',
    'Medical / surgical history?', 'Medical & surgical history', 'Allergies?', 'Allergies', 'Planned surgery?',
    'Planned surgeries', 'Chronic medication?', 'Chronic medication', 'Background', 'Lab results', 'Recipient',
    'Business / complex', 'Street', 'Suburb', 'City / town', 'Province', 'Postal code', 'Address check',
    'Address as entered', 'Alternate address (Zoho)', 'Zoho rows', 'Rows merged')
LOG_COLUMNS = ('Legacy ref', 'Patient', 'Date', 'Clinician', 'Channel', 'Note', 'Zoho row', 'Taken from', 'Date as written')
ON_MEDS, ELSEWHERE, CONSULTED, ENQUIRY = ('Patient – on medication', 'Consulted – not on our medication', 'Consulted',
                                          'Enquiry only')
ADDRESS = {'Recipient': 'Ann Example', 'Street': '12 Long Street', 'Suburb': 'Gardens', 'City / town': 'Cape Town',
           'Province': 'WC', 'Postal code': '8001', 'Address check': 'Parsed – check',
           'Address as entered': '12 Long Street, Gardens, Cape Town 8001'}


def person(ref, status='Ready to import', stage=ON_MEDS, **values):
    return {'Legacy ref': ref, 'Import status': status, 'Legacy stage': stage, 'First name': 'Test',
            'Last name': f'Person {ref[-2:]}', 'Sex': 'Female', 'Email': f'{ref.lower()}@example.test',
            'Mobile (+27)': '+27825550100', 'Mobile (local)': '082 555 0100', 'Address check': 'Not recorded',
            'Medical / surgical history?': 'Not recorded', 'Allergies?': 'Not recorded', 'Planned surgery?': 'No',
            'Chronic medication?': 'Not recorded', 'Meds from us?': 'Yes', 'Zoho rows': ref[-2:], **values}


PEOPLE = [
    person('MH-L0001', **ADDRESS, **{
        'ID / passport number': '8106080073080', 'Date of birth': datetime(1981, 6, 8), 'Heard about us': 'Google, Instagram',
        'Clinicians': 'JC, JB', 'First consult': datetime(2025, 3, 4), 'Last consult': datetime(2025, 4, 1),
        'Height (cm)': 165, 'Start weight (kg)': 92.4, 'Goal weight (kg)': 70,
        'Medical / surgical history?': 'Yes', 'Medical & surgical history': 'Hypertension',
        'Planned surgery?': 'Yes', 'Planned surgeries': 'Knee replacement in March',
        'Chronic medication?': 'No', 'Chronic medication': 'None',
        'Background': 'Gained 10kg since January.\nGoal 70kg', 'Lab results': 'HbA1c 5.8'}),
    person('MH-L0002', stage=ELSEWHERE, Sex='Male', **{'Address check': 'Partial – review', 'Street': '4 Main Road',
                                                       'Address as entered': '4 Main Road somewhere'}),
    person('MH-L0003'),  # On medication, no address in Zoho.
    person('MH-L0004', stage=ENQUIRY),  # Only filled in the questionnaire: stays out.
    person('MH-L0005', stage=ENQUIRY, Background='No show. Called twice.'),
    person('MH-L0006', status='Needs review', stage=CONSULTED),
    person('MH-L0007', status='Exclude – test', stage=CONSULTED),
    person('MH-L0008', stage=CONSULTED, **{'ID / passport number': '9001015009087'}),
]
LOG = [
    ('MH-L0001', datetime(2025, 4, 1), 'JB', 'Email', 'Going up to 5mg.'),
    ('MH-L0001', datetime(2025, 3, 4), 'JC', 'Zoom', 'Start semaglutide 0.25mg.\nReview in 4 weeks.'),
    ('MH-L0001', None, 'jc', None, 'Text before the first date.'),
    ('MH-L0002', datetime(2025, 5, 6), None, 'Phone', 'Uses his own pharmacy.'),
    ('MH-L0003', datetime(2026, 2, 10), 'AVN', 'WhatsApp', 'Parcel query.'),
    ('MH-L0006', datetime(2026, 2, 11), 'JC', 'Zoom', 'Needs review first.'),
    ('MH-L0007', datetime(2026, 2, 12), 'JC', 'Zoom', 'A test row.'),
    ('MH-L0008', datetime(2026, 2, 13), 'JC', 'Zoom', 'Already signed up in the app.'),
]


def write_workbook(path, people=PEOPLE, log=LOG, columns=PATIENT_COLUMNS):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Patients'
    sheet.append(['Record', None, None, None, 'Identity'])  # The band of groups above the header.
    sheet.append(columns)
    for row in people:
        sheet.append([row.get(column) for column in columns])
    consults = book.create_sheet('Consult log')
    consults.append(LOG_COLUMNS)
    for ref, on, initials, channel, note in log:
        consults.append([ref, 'Test person', on, initials, channel, note, 1, 'Plan col.', on and f'{on:%-d/%-m/%Y}'])
    book.save(path)
    return path


class LegacyImportFixture(OperationsPortalFixture):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.workbook = write_workbook(self.folder / 'legacy.xlsx')
        # Someone from Zoho who has since signed up in the app, with the same ID number.
        Patient.objects.filter(pk=self.other_patient.pk).update(id_number='9001015009087')

    def run_import(self, *args):
        out = StringIO()
        call_command('import_legacy_patients', str(self.workbook), '--company', self.company.slug, *args, stdout=out)
        return out.getvalue()

    def legacy(self, ref):
        return Patient.objects.select_related('legacy_record', 'clinical_summary').get(company=self.company,
                                                                                       medical_record_number=ref)


class LegacyImportTests(LegacyImportFixture):
    def test_a_dry_run_changes_nothing(self):
        output = self.run_import()
        self.assertIn('Would bring in 4 legacy patients', output)
        self.assertIn('DRY RUN: nothing was changed', output)
        self.assertFalse(Patient.objects.filter(is_legacy=True).exists())
        self.assertFalse(ClinicalNote.objects.exists())

    def test_only_people_who_became_patients_come_in(self):
        output = self.run_import('--dry-run=false')
        imported = set(LegacyRecord.objects.values_list('legacy_ref', flat=True))
        # A consult note or a Background makes them a patient (James, 9 Dec 2026); the questionnaire alone doesn't.
        self.assertEqual(imported, {'MH-L0001', 'MH-L0002', 'MH-L0003', 'MH-L0005'})
        self.assertIn('1  No consult note, background or lab results (enquiry only) (MH-L0004)', output)
        self.assertIn('1  Still Needs review in the workbook (MH-L0006)', output)
        self.assertIn('1  Test row (MH-L0007)', output)
        self.assertIn('1  Already a patient in the app (MH-L0008 (same ID number))', output)

    def test_a_legacy_patient_has_no_login_and_keeps_what_zoho_said(self):
        self.run_import('--dry-run=false')
        patient = self.legacy('MH-L0001')
        self.assertTrue(patient.is_legacy)
        self.assertIsNone(patient.user)
        self.assertFalse(patient.has_app_access)
        self.assertEqual((patient.email, patient.title, patient.date_of_birth, patient.id_number, patient.phone),
                         ('mh-l0001@example.test', 'MS', date(1981, 6, 8), '8106080073080', '082 555 0100'))
        self.assertIsNone(patient.assigned_doctor)
        record = patient.legacy_record
        self.assertEqual((record.stage, record.meds_from_us, record.clinicians, record.consult_entries),
                         (LegacyRecord.Stage.ON_MEDICATION, 'Yes', 'JC, JB', 3))
        # Google is Search Results (James, 9 Dec 2026).
        self.assertEqual(record.heard_from, 'Google (Search Results), Instagram')
        self.assertEqual((record.first_consult_on, record.last_consult_on), (date(2025, 3, 4), date(2025, 4, 1)))
        self.assertEqual(self.legacy('MH-L0002').title, 'MR')
        summary = patient.clinical_summary
        self.assertEqual((summary.height_cm, summary.start_weight_kg, summary.goal_weight_kg),
                         (Decimal('165'), Decimal('92.4'), Decimal('70')))
        self.assertEqual((summary.medical_history, summary.surgical_history, summary.chronic_medication, summary.allergies),
                         ('Hypertension', 'Planned: Knee replacement in March', 'None', ''))
        self.assertEqual(list(WeightEntry.objects.filter(patient=patient).values_list('recorded_on', 'weight_kg')),
                         [(date(2025, 3, 4), Decimal('92.4'))])
        self.assertTrue(AuditEvent.objects.filter(action='patient.legacy_imported', patient=patient,
                                                  metadata__legacy_ref='MH-L0001').exists())

    def test_notes_are_dated_tagged_legacy_and_start_with_the_initials(self):
        self.run_import('--dry-run=false')
        notes = list(ClinicalNote.objects.filter(patient=self.legacy('MH-L0001')).order_by('created_at'))
        self.assertEqual([note.body.split('\n')[0] for note in notes],
                         ['Background', 'Lab results', 'JC · Undated in Zoho', 'JC · Zoom', 'JB · Email'])
        self.assertEqual([timezone.localtime(note.created_at).date() for note in notes],
                         [date(2025, 3, 4)] * 4 + [date(2025, 4, 1)])
        self.assertEqual(notes[3].body, 'JC · Zoom\nStart semaglutide 0.25mg.\nReview in 4 weeks.')
        self.assertEqual([note.note_type for note in notes], ['general', 'general', 'general', 'consult', 'general'])
        self.assertTrue(all(note.author_id is None for note in notes))
        self.assertTrue(all([tag.name for tag in note.tags.all()] == ['Legacy'] for note in notes))
        phone = ClinicalNote.objects.get(patient=self.legacy('MH-L0002'))
        self.assertEqual((phone.note_type, phone.body), ('phone', 'Phone\nUses his own pharmacy.'))

    def test_running_again_brings_in_only_the_next_ones(self):
        self.run_import('--limit', '2', '--dry-run=false')
        self.assertEqual(set(LegacyRecord.objects.values_list('legacy_ref', flat=True)), {'MH-L0001', 'MH-L0002'})
        output = self.run_import('--limit', '2', '--dry-run=false')
        self.assertIn('2  Already imported (MH-L0001, MH-L0002)', output)
        self.assertEqual(LegacyRecord.objects.count(), 4)
        self.assertEqual(ClinicalNote.objects.filter(patient__medical_record_number='MH-L0001').count(), 5)

    def test_a_row_with_an_impossible_date_or_too_long_a_ref_is_listed_and_the_rest_come_in(self):
        # One bad row used to stop the whole import (10 Dec 2026): now it's listed with why, and the others come in.
        long_ref = 'MH-L0010-' + 'X' * 20
        write_workbook(self.workbook, PEOPLE + [
            person('MH-L0009', stage=CONSULTED, Background='Seen once.', **{'Date of birth': '1990-13-01'}),
            person(long_ref, stage=CONSULTED, Background='Seen once.')])
        output = self.run_import('--dry-run=false')
        self.assertEqual(set(LegacyRecord.objects.values_list('legacy_ref', flat=True)),
                         {'MH-L0001', 'MH-L0002', 'MH-L0003', 'MH-L0005'})
        self.assertIn('Could not be brought in (2)', output)
        self.assertIn('MH-L0009: “1990-13-01” isn’t a real date. Correct it in the workbook.', output)
        self.assertIn(f'{long_ref}: The Legacy ref is longer than 20 characters.', output)
        self.assertFalse(Patient.objects.filter(medical_record_number__in=['MH-L0009', long_ref]).exists())

    def test_a_clean_address_is_saved_and_the_rest_go_for_review(self):
        review = self.folder / 'review.xlsx'
        output = self.run_import('--dry-run=false', '--address-review', str(review))
        self.assertIn('1 delivery addresses; 2 to review', output)
        address = DeliveryAddress.objects.get(patient=self.legacy('MH-L0001'))
        self.assertEqual((address.recipient, address.street, address.city, address.province, address.postal_code, address.phone),
                         ('Ann Example', '12 Long Street', 'Cape Town', 'WC', '8001', '082 555 0100'))
        sheet = load_workbook(review)[REVIEW_SHEET]
        rows = [dict(zip([cell.value for cell in sheet[1]], [cell.value for cell in row])) for row in sheet.iter_rows(min_row=2)]
        self.assertEqual([(row['Legacy ref'], row['Why it needs a look']) for row in rows],
                         [('MH-L0002', 'Only partly split from Zoho'), ('MH-L0003', 'On medication, no address in Zoho')])

        # Dr Czech completes one of them; the other is still missing its parts.
        sheet['J2'], sheet['K2'], sheet['L2'], sheet['M2'] = 'Rondebosch', 'Cape Town', 'Western Cape', '7700'
        sheet.parent.save(review)
        result = import_reviewed_addresses(self.company, review)
        self.assertEqual(result.saved, ['MH-L0002'])
        self.assertEqual(list(result.skipped.values()), [['MH-L0003']])
        saved = DeliveryAddress.objects.get(patient=self.legacy('MH-L0002'))
        self.assertEqual((saved.street, saved.suburb, saved.province), ('4 Main Road', 'Rondebosch', 'WC'))
        # Brought in again, nothing changes: they have an address now.
        self.assertEqual(dict(import_reviewed_addresses(self.company, review).skipped)['Already has an address'], ['MH-L0002'])

    def test_a_file_the_practice_checks_brings_in_only_those_marked_correct(self):
        # Dr Czech checks each of the split files against Zoho first (9 Dec 2026): Checked? and Check notes.
        checked = {'MH-L0001': 'Correct', 'MH-L0002': 'Needs correction', 'MH-L0005': 'Correct'}
        people = [{**row, 'Checked?': checked.get(row['Legacy ref'])} for row in PEOPLE]
        self.workbook = write_workbook(self.folder / 'part 1.xlsx', people,
                                       columns=PATIENT_COLUMNS + ('Checked?', 'Check notes'))
        output = self.run_import('--dry-run=false')
        self.assertEqual(set(LegacyRecord.objects.values_list('legacy_ref', flat=True)), {'MH-L0001', 'MH-L0005'})
        self.assertIn('1  Marked Needs correction by the practice (MH-L0002)', output)
        self.assertIn('3  Not checked by the practice yet (Checked? is blank) (MH-L0003, MH-L0006, MH-L0008)', output)
        # Trying it locally before the check takes the blank ones too, never one marked Needs correction.
        output = self.run_import('--include-unchecked', '--dry-run=false')
        self.assertEqual(set(LegacyRecord.objects.values_list('legacy_ref', flat=True)), {'MH-L0001', 'MH-L0003', 'MH-L0005'})
        self.assertIn('1  Marked Needs correction by the practice (MH-L0002)', output)

    def clinician(self, email, first_name, last_name, company=None):
        user = get_user_model().objects.create_user(email, first_name=first_name, last_name=last_name)
        CompanyMembership.objects.create(company=company or self.company, user=user, role='doctor')
        return user

    def with_last_clinicians(self):
        """MH-L0001 last saw JB (not in the app here), MH-L0002 JC, MH-L0003 KDG (not mapped), MH-L0005 nobody."""
        last = {'MH-L0001': 'JB', 'MH-L0002': 'jc', 'MH-L0003': 'KDG'}
        people = [{**row, 'Last clinician': last.get(row['Legacy ref'])} for row in PEOPLE]
        self.workbook = write_workbook(self.folder / 'clinicians.xlsx', people)

    def test_the_last_clinician_becomes_the_prescribing_doctor_when_they_are_in_the_app(self):
        # JC, JB and AVN become Prescribing doctors if they exist on the system (James, 9 Dec 2026).
        joshua = self.clinician('jc@example.test', 'Joshua', 'Czech')
        self.with_last_clinicians()
        output = self.run_import('--dry-run=false')
        assigned = dict(Patient.objects.filter(is_legacy=True).values_list('medical_record_number', 'assigned_doctor'))
        self.assertEqual(assigned, {'MH-L0001': None, 'MH-L0002': joshua.pk, 'MH-L0003': None, 'MH-L0005': None})
        patient = self.legacy('MH-L0002')
        self.assertTrue(ClinicianAssignment.objects.filter(patient=patient, clinician=joshua, ended_at__isnull=True).exists())
        event = AuditEvent.objects.get(patient=patient, action='patient.doctor_assigned')
        self.assertEqual((event.metadata['source'], event.metadata['zoho_initials']), ('legacy_import', 'JC'))
        # As their Prescribing doctor, Dr Czech's Clinician login now opens the record.
        self.assertIn(patient, openable_patients(Patient.objects.all(), joshua))
        self.assertIn('1  JC → Joshua Czech (jc@example.test)', output)
        self.assertIn('1  JB: none, James Beningfield isn’t an active clinician in the app', output)
        self.assertIn('0  AVN: none, Anli van Niekerk isn’t an active clinician in the app', output)
        self.assertIn('1  none, initials not mapped to anyone in the app (KDG 1)', output)
        self.assertIn('1  none, no Last clinician in Zoho', output)

    def test_patients_already_brought_in_get_their_doctor_with_doctors(self):
        self.with_last_clinicians()
        self.run_import('--dry-run=false')
        self.assertFalse(Patient.objects.filter(is_legacy=True, assigned_doctor__isnull=False).exists())
        james = self.clinician('jb@example.test', 'James', 'Beningfield')

        output = self.run_import('--doctors')
        self.assertIn('Would give 1 of 4 imported patients without one a Prescribing doctor.', output)
        self.assertIsNone(self.legacy('MH-L0001').assigned_doctor)

        output = self.run_import('--doctors', '--dry-run=false')
        self.assertIn('Gave 1 of 4', output)
        self.assertIn('4  Not imported yet (MH-L0004, MH-L0006, MH-L0007, MH-L0008)', output)
        self.assertEqual(self.legacy('MH-L0001').assigned_doctor, james)
        self.assertEqual(ClinicianAssignment.objects.filter(patient__is_legacy=True).count(), 1)
        # Run again, it leaves the patient who has a Prescribing doctor alone.
        output = self.run_import('--doctors', '--dry-run=false')
        self.assertIn('1  Already has a Prescribing doctor (MH-L0001)', output)
        self.assertEqual(ClinicianAssignment.objects.filter(patient__is_legacy=True).count(), 1)

    def test_initials_match_one_active_clinician_in_this_practice_or_nobody(self):
        self.clinician('anli@beta.test', 'Anli', 'van Niekerk', company=self.beta)
        self.clinician('jc@example.test', 'Joshua', 'Czech')
        self.clinician('jc2@example.test', 'Jo', 'czech')
        doctors = legacy_doctors(self.company)
        self.assertIsNone(doctors['AVN'].user)  # In another practice only.
        self.assertIsNone(doctors['JC'].user)
        self.assertEqual(doctors['JC'].problem, 'matches more than one clinician in the app')
        # Live spells it "Van Niekerk"; case doesn't matter.
        anli = self.clinician('anli@example.test', 'Anli', 'Van Niekerk')
        self.assertEqual(legacy_doctors(self.company)['AVN'].user, anli)

    def test_the_review_sheet_writes_even_when_empty(self):
        path = self.folder / 'empty.xlsx'
        write_address_review([], path)
        self.assertEqual(load_workbook(path)[REVIEW_SHEET].max_row, 1)


class LegacyPatientPagesTests(LegacyImportFixture):
    def setUp(self):
        super().setUp()
        self.run_import('--dry-run=false')
        self.login(self.super_admin)

    def directory(self, **params):
        return self.client.get(reverse('portal:patient-list'), params).content.decode()

    def test_patient_records_tags_and_filters_legacy_patients(self):
        html = self.directory()
        self.assertEqual(html.count('console-status--legacy'), 4)
        self.assertEqual(html.count('console-status--no-access'), 4)
        self.assertIn('mh-l0001@example.test', html)  # Their contact email, as they have no login.
        legacy = self.directory(group='legacy')
        self.assertIn('Person 01', legacy)
        self.assertNotIn('Alpha Patient', legacy)
        new = self.directory(group='new')
        self.assertIn('Alpha Patient', new)
        self.assertNotIn('Person 01', new)
        self.assertNotIn('console-status--no-access', new)
        self.assertEqual(self.directory(group='no_access').count('console-status--no-access'), 4)

    def test_the_overview_shows_the_legacy_record_and_notes_from_zoho(self):
        patient = self.legacy('MH-L0001')
        response = self.client.get(reverse('portal:patient-detail', args=[patient.pk]))
        self.assertContains(response, 'Legacy Record')
        self.assertContains(response, 'Google (Search Results), Instagram')
        self.assertContains(response, 'record-log__by">From Zoho', count=5)
        self.assertContains(response, 'record-log__tag--legacy', count=5)
        self.assertContains(response, 'MH-L0001 · <img class="zoho-email-tag"')
        self.assertContains(response, 'when they join.">mh-l0001@example.test')
        notes = self.client.get(reverse('portal:patient-detail', args=[patient.pk]), {'tab': 'notes'})
        self.assertContains(notes, '<span class="record-tag">Legacy</span>', count=5)
        # And on History (James, 10 Dec 2026): the 5 notes and the start weight, From Zoho with the same tag, not
        # "Recorded clinician" or "Recorded user".
        history = self.client.get(reverse('portal:patient-detail', args=[patient.pk]), {'tab': 'history'})
        self.assertContains(history, 'record-timeline__actor">From Zoho<span class="record-timeline__tag record-timeline__tag--legacy"', count=6)
        self.assertEqual([entry['kind'] for entry in history.context['timeline_entries'] if entry.get('legacy')].count('weight'), 1)
        self.assertNotContains(history, 'Recorded clinician')
        self.assertNotContains(history, 'Recorded user')

    def test_zoho_notes_show_their_day_only_and_a_note_written_in_the_app_is_never_from_zoho(self):
        patient = self.legacy('MH-L0001')
        # A doctor's own note they tag Legacy is still theirs (10 Dec 2026): Zoho's notes have no author.
        note = ClinicalNote.objects.create(company=self.company, patient=patient, author=self.doctor, body='Tagged by hand.')
        ClinicalNoteTagAssignment.objects.create(company=self.company, note=note,
                                                 tag=RecordTag.objects.get(company=self.company, name='Legacy'))
        overview = self.client.get(reverse('portal:patient-detail', args=[patient.pk]))
        entry = next(entry for entry in overview.context['clinical_log'] if entry['id'] == f'note-{note.pk}')
        self.assertEqual((entry['legacy'], entry['by']), (False, self.doctor.titled_name))
        self.assertContains(overview, 'record-log__by">From Zoho', count=5)
        history = self.client.get(reverse('portal:patient-detail', args=[patient.pk]), {'tab': 'history'})
        entry = next(entry for entry in history.context['timeline_entries'] if entry['kind'] == 'note' and entry['id'] == note.pk)
        self.assertEqual((entry['legacy'], entry['actor']), (False, self.doctor.full_name))
        # Zoho gave only the day, so its notes show no time; the note written here keeps its time.
        self.assertContains(history, '>4 Mar 2025</time>', count=4)
        self.assertContains(history, '>1 Apr 2025</time>', count=1)
        self.assertNotRegex(history.content.decode(), r'(4 Mar|1 Apr) 2025 · \d\d:\d\d')
        self.assertRegex(history.content.decode(), rf'{timezone.localtime(note.created_at):%-d %b %Y} · \d\d:\d\d</time>')
        notes = self.client.get(reverse('portal:patient-detail', args=[patient.pk]), {'tab': 'notes'})
        self.assertContains(notes, ' · 4 Mar 2025 · From Zoho</small>', count=4)
        self.assertContains(notes, ' · 1 Apr 2025 · From Zoho</small>', count=1)
        self.assertContains(notes, f' · {self.doctor.full_name}</small>', count=1)

    def test_history_lists_bringing_in_inviting_and_joining_for_reference(self):
        patient = self.legacy('MH-L0001')
        for action in ('patient.invited', 'patient.joined_app'):
            record_audit(company=self.company, actor=self.super_admin, patient=patient, action=action, target=patient)
        history = self.client.get(reverse('portal:patient-detail', args=[patient.pk]), {'tab': 'history'})
        titles = [entry['title'] for entry in history.context['timeline_entries'] if entry['kind'] == 'audit']
        self.assertTrue({'Brought over from Zoho', 'Invited to the app', 'Joined the app'} <= set(titles))
        imported = next(entry for entry in history.context['timeline_entries'] if entry['title'] == 'Brought over from Zoho')
        self.assertTrue(imported['legacy'])

    def test_staff_see_a_zoho_email_tagged_until_they_join(self):
        patient = self.legacy('MH-L0001')
        tag = '<img class="zoho-email-tag" src="/static/images/zoho-icon.png"'
        record = self.client.get(reverse('portal:patient-detail', args=[patient.pk]))
        self.assertContains(record, tag)
        # The Zoho icon comes before the email (James, 10 Dec 2026).
        self.assertContains(record, 'when they join.">mh-l0001@example.test')
        self.assertEqual(self.directory().count('class="zoho-email-tag"'), 4)
        self.assertNotContains(self.client.get(reverse('portal:patient-detail', args=[self.patient.pk])), 'zoho-email-tag')
        # Once they've joined, it's their login's email, untagged.
        user = get_user_model().objects.create_user(email='mh-l0001@example.test', password='a-Long-safe-phrase-42')
        Patient.objects.filter(pk=patient.pk).update(user=user)
        page = self.client.get(reverse('portal:patient-detail', args=[patient.pk]))
        self.assertContains(page, 'mh-l0001@example.test')
        self.assertNotContains(page, 'zoho-email-tag')

    def test_a_patient_who_signed_up_has_no_legacy_card_or_tags(self):
        response = self.client.get(reverse('portal:patient-detail', args=[self.patient.pk]))
        self.assertNotContains(response, 'Legacy Record')
        self.assertNotContains(response, 'console-status--legacy')
        self.assertNotContains(response, 'console-status--no-access')
