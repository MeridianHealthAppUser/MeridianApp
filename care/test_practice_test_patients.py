"""Test patients for Dr Czech to try starting plans on, and removing them after (care.practice_test_patients;
`manage.py add_test_patients` and `remove_test_patients`; James, 10 Dec 2026)."""
import re
from decimal import Decimal
from io import StringIO
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from care.followups import request_callback
from care.legacy_invites import send_invite
from care.messaging import start_conversation
from care.models import (
    AuditEvent, CallbackRequest, ClinicalNote, ClinicianAssignment, Lead, LegacyRecord, Shipment, StartingPlan,
)
from care.practice_test_patients import (
    ADDED, APP_PATIENTS, CHANGE_LOG, LEGACY_REFS, REMOVABLE, REMOVED, TEST_EMAILS,
)
from care.services import record_audit
from care.starting_plans import initiate_prescription, offered_plans
from practices.models import Company, CompanyMembership, Patient

# The demo seeders' Super Admin and doctor; on live it is drjczech@meridianhealth.co.za, the default.
JOSH = 'joshua.czech@meridianhealth.co.za'


def counts(labels=None):
    return {model._meta.label_lower: model._base_manager.count() for model in apps.get_models()
            if labels is None or model._meta.label_lower in labels}


@override_settings(DEBUG=True, MULTI_PRACTICE_ENABLED=False, SINGLE_PRACTICE_SLUG='meridian-health',
                   PAYMENT_PROVIDER='sandbox')
class PracticeTestPatientsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', stdout=StringIO())
        cls.company = Company.objects.get(slug='meridian-health')
        cls.josh = get_user_model().objects.get(email=JOSH)
        # Super Admin and doctor, as Dr Czech is on live.
        CompanyMembership.objects.filter(company=cls.company, user=cls.josh).update(clinician_type='doctor')
        # The Please Call lead James wants gone, with its change-log entry; and someone else's, which stays.
        cls.lead = Lead.objects.create(company=cls.company, first_name='Tirzepatide', last_name='Test-Patient',
                                       email='ttp@test.com', phone='1', submission_key=uuid4())
        request_callback(lead=cls.lead, phone='071 555 0100')
        record_audit(company=cls.company, actor=None, action='lead.created', target=cls.lead)
        cls.real_lead = Lead.objects.create(company=cls.company, first_name='Real', last_name='Person',
                                            email='real.person@example.org', submission_key=uuid4())
        request_callback(lead=cls.real_lead, phone='071 555 0101')
        cls.real_patient = Patient.objects.filter(company=cls.company, user__isnull=False).first()

    def command(self, name, *args):
        out = StringIO()
        extra = ('--doctor', JOSH) if name == 'add_test_patients' else ()
        call_command(name, *extra, *args, stdout=out)
        return out.getvalue()

    def add(self, *args):
        return self.command('add_test_patients', '--dry-run=false', '--noinput', *args)

    def passwords(self, output):
        return dict(re.findall(r'(\S+@example\.com)\s+(Meridian-\S+)', output))

    def test_the_dry_runs_change_nothing(self):
        before = counts()
        output = self.command('add_test_patients')
        self.assertIn('DRY RUN', output)
        self.assertIn('Lead Tirzepatide Test-Patient (ttp@test.com)', output)
        self.assertIn('wegovy.test-user@example.com', output)
        self.assertIn('MH-ZOHO-TEST-3', output)
        self.assertNotIn('Meridian-', output)  # No passwords until it runs for real.
        self.assertEqual(counts(), before)
        self.add()
        before = counts()
        output = self.command('remove_test_patients')
        self.assertIn('DRY RUN', output)
        self.assertIn('Patient Zoho User2', output)
        self.assertEqual(counts(), before)

    def test_adding_removes_the_lead_and_adds_the_test_patients(self):
        lead_entries = AuditEvent.objects.filter(target_type='care.lead', target_id=str(self.lead.pk))
        self.assertTrue(lead_entries.exists())
        output = self.add()
        # The lead goes with its Please Call request and change-log entries; someone else's stays.
        self.assertFalse(Lead.objects.filter(email='ttp@test.com').exists())
        self.assertFalse(CallbackRequest.objects.filter(lead_id=self.lead.pk).exists())
        self.assertFalse(lead_entries.exists())
        self.assertTrue(CallbackRequest.objects.filter(lead=self.real_lead).exists())
        # Five logins, each shown once with its password, with Dr Czech as Prescribing doctor.
        passwords = self.passwords(output)
        self.assertEqual(set(passwords), {spec.email for spec in APP_PATIENTS})
        for spec in APP_PATIENTS:
            patient = Patient.objects.select_related('user').get(company=self.company, user__email=spec.email)
            self.assertTrue(patient.user.check_password(passwords[spec.email]))
            self.assertEqual((patient.first_name, patient.last_name, patient.assigned_doctor), (spec.first_name, spec.last_name, self.josh))
            self.assertTrue(ClinicianAssignment.objects.filter(patient=patient, clinician=self.josh).exists())
            self.assertEqual(patient.delivery_address.business, 'TEST PATIENT - DO NOT SHIP')
            self.assertEqual(patient.clinical_summary.start_weight_kg, Decimal(spec.start_weight_kg))
        # Three legacy patients from "Zoho", without logins, as the legacy import brings them in.
        legacy = Patient.objects.filter(company=self.company, medical_record_number__in=LEGACY_REFS)
        self.assertEqual(sorted(patient.last_name for patient in legacy), ['User1', 'User2', 'User3'])
        for patient in legacy:
            self.assertTrue(patient.is_legacy)
            self.assertIsNone(patient.user_id)
            self.assertEqual(patient.assigned_doctor, self.josh)
            self.assertTrue(LegacyRecord.objects.filter(patient=patient).exists())
            self.assertTrue(ClinicalNote.objects.filter(patient=patient, tags__name='Legacy').exists())
        self.assertTrue(AuditEvent.objects.filter(action=ADDED).exists())
        # Again: nothing new, and the passwords stay unless asked.
        before = counts()
        output = self.add()
        self.assertIn('already there', output)
        self.assertEqual(self.passwords(output), {})
        after = counts()
        self.assertEqual(after.pop(CHANGE_LOG), before.pop(CHANGE_LOG) + 1)
        self.assertEqual(after, before)
        renewed = self.passwords(self.add('--new-passwords'))
        user = get_user_model().objects.get(email=APP_PATIENTS[0].email)
        self.assertFalse(user.check_password(passwords[user.email]))
        self.assertTrue(user.check_password(renewed[user.email]))

    def test_removing_takes_the_test_patients_and_everything_about_them_and_nothing_else(self):
        self.add()
        # Dr Czech's testing: a starting plan with its parcels, a note, a patient's message, an invite to the app, and
        # a lead from the screening with a test email.
        wegovy = Patient.objects.get(user__email='wegovy.test-user@example.com')
        initiate_prescription(company=self.company, patient=wegovy, actor=self.josh, current=None,
                              plan=offered_plans(self.company)[0], weeks=24)
        self.assertTrue(Shipment.objects.filter(patient=wegovy).exists())
        ClinicalNote.objects.create(company=self.company, patient=wegovy, author=self.josh, body='Test note.')
        start_conversation(patient=wegovy, opened_by=wegovy.user, subject='Test', body='Hello', recipient=self.josh)
        send_invite(company=self.company, patient=Patient.objects.get(medical_record_number='MH-ZOHO-TEST-1'),
                    actor=self.josh)
        lead = Lead.objects.create(company=self.company, first_name='Test', last_name='User1',
                                   email='Test.User1@example.com', submission_key=uuid4())
        request_callback(lead=lead, phone='000 000 0003')
        removed_patients = list(Patient.objects.filter(company=self.company).filter(
            user__email__in=TEST_EMAILS).values_list('pk', flat=True)) + list(Patient.objects.filter(
                medical_record_number__in=LEGACY_REFS).values_list('pk', flat=True))
        kept_labels = {model._meta.label_lower for model in apps.get_models()} - REMOVABLE - {CHANGE_LOG}
        kept_before, plans = counts(kept_labels), StartingPlan.objects.count()
        others = Patient.objects.exclude(pk__in=removed_patients).count()

        output = self.command('remove_test_patients', '--dry-run=false', '--noinput')
        self.assertIn('Done.', output)
        self.assertFalse(get_user_model().objects.filter(email__in=TEST_EMAILS).exists())
        self.assertFalse(Patient.objects.filter(pk__in=removed_patients).exists())
        self.assertFalse(Lead.objects.filter(pk=lead.pk).exists())
        self.assertFalse(AuditEvent.objects.filter(patient_id__in=removed_patients).exists())
        self.assertTrue(AuditEvent.objects.filter(action=REMOVED).exists())
        # Everyone and everything else stays: staff, the catalogue, setup, other patients and their records.
        self.assertEqual(counts(kept_labels), kept_before)
        self.assertEqual((StartingPlan.objects.count(), Patient.objects.count()), (plans, others))
        self.assertTrue(CallbackRequest.objects.filter(lead=self.real_lead).exists())
        self.assertTrue(CompanyMembership.objects.filter(user=self.josh, is_active=True).exists())
        self.assertIn('There are no test patients to remove.', self.command('remove_test_patients'))

    def test_a_test_record_linked_to_another_patients_stops_the_removal(self):
        self.add()
        wegovy = Patient.objects.get(user__email='wegovy.test-user@example.com')
        first = initiate_prescription(company=self.company, patient=wegovy, actor=self.josh, current=None,
                                      plan=offered_plans(self.company)[0], weeks=24)
        # Another patient's parcel on the test patient's prescription.
        Shipment.objects.filter(patient=wegovy, authorization=first).update(patient=self.real_patient)
        before = counts()
        with self.assertRaisesMessage(CommandError, 'isn\'t theirs'):
            self.command('remove_test_patients', '--dry-run=false', '--noinput')
        self.assertEqual(counts(), before)

    def test_a_staff_login_on_a_test_record_stays(self):
        self.add()
        staff = get_user_model().objects.create_user(email='jackie@example.org', password='Long-Enough-Phrase-42')
        CompanyMembership.objects.create(company=self.company, user=staff, role='practice_admin')
        zoho = Patient.objects.get(medical_record_number='MH-ZOHO-TEST-2')
        Patient.objects.filter(pk=zoho.pk).update(user=staff)
        self.assertIn('jackie@example.org (a staff login)', self.command('remove_test_patients'))
        self.command('remove_test_patients', '--dry-run=false', '--noinput')
        self.assertFalse(Patient.objects.filter(pk=zoho.pk).exists())
        self.assertTrue(CompanyMembership.objects.filter(user=staff, is_active=True).exists())
