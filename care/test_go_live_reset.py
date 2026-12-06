"""The go-live reset (care.go_live_reset, `manage.py reset_for_go_live`; James, 5 Dec 2026): everything but Josh's
account, the practice's setup and Insights' history goes; a dry run, the default, changes nothing."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock
from uuid import uuid4

from django.apps import apps
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from care import go_live_reset
from care.demo_data import create_demo_data
from care.followups import request_callback
from care.go_live_reset import ACTION, CALENDAR, REMOVED, SETUP
from care.management.commands.reset_for_go_live import true_or_false
from care.models import (
    AuditEvent, BloodResult, CompanyInvite, DoctorWorkingPattern, InsightFigure, InsightNote, Lead, PatientFile,
    PatientSubscription, PracticeSettings, SubscriptionCycle, SubscriptionDiscount, TreatmentAuthorization,
)
from care.patient_files import get_storage, move_to_storage, store_patient_file
from care.services import record_audit
from care.team_messaging import start_team_conversation
from practices.models import Company, CompanyMembership, Patient

# The demo seeders' Super Admin; the live database's is the default, KEEP_EMAIL.
JOSH = 'joshua.czech@meridianhealth.co.za'


def counts():
    return {model._meta.label_lower: model._base_manager.count() for model in apps.get_models()}


@override_settings(DEBUG=True, MULTI_PRACTICE_ENABLED=False, SINGLE_PRACTICE_SLUG='meridian-health', PAYMENT_PROVIDER='sandbox')
class GoLiveResetTests(TestCase):
    """The demo seeders' practice, plus the links that make deleting awkward: a cycle and discount pointing at each
    other, an authorisation replacing another, a stored file, other clinicians' calendars, kept setup pointing at a
    doctor being removed, and a second practice Josh also runs."""

    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', stdout=StringIO())
        call_command('seed_operations_demo', stdout=StringIO())
        users = get_user_model().objects
        cls.company = Company.objects.get(slug='meridian-health')
        cls.josh = users.get(email=JOSH)
        cls.sam = users.get(email='sam.marchant@meridianhealth.co.za')
        create_demo_data(company=cls.company, actor=cls.josh, submission_key=uuid4())
        patient = Patient.objects.filter(company=cls.company, user__isnull=False).first()
        start_team_conversation(company=cls.company, actor=cls.josh, members=[cls.sam], subject='Rota', body='Friday?')
        lead = Lead.objects.create(company=cls.company, first_name='Pieter', last_name='Lead', email='pieter@reset.test',
                                   submission_key=str(uuid4()))
        request_callback(lead=lead, phone='071 555 0199')
        CompanyInvite.objects.create(company=cls.company, email='new@reset.test', role='doctor', token=uuid4().hex,
                                     invited_by=cls.josh, expires_at=timezone.now() + timedelta(days=3))
        LogEntry.objects.create(user=cls.sam, action_flag=ADDITION, object_repr='x')
        # A loop: a discount aimed at a cycle that points back at the discount.
        subscription = PatientSubscription.objects.filter(company=cls.company, cycles__isnull=False).first()
        cycle = subscription.cycles.first()
        discount = SubscriptionDiscount.objects.create(
            company=cls.company, patient=subscription.patient, subscription=subscription, effective_on=cycle.starts_on,
            target_cycle=cycle, kind='amount', value=Decimal('50'), created_by=cls.sam)
        SubscriptionCycle.objects.filter(pk=cycle.pk).update(discount=discount)
        # A record pointing at one like it: an authorisation that replaced another.
        first, second = TreatmentAuthorization.objects.filter(company=cls.company)[:2]
        TreatmentAuthorization.objects.filter(pk=second.pk).update(replaces=first)
        # Kept setup pointing at people being removed: the link empties, the setup stays.
        PracticeSettings.objects.filter(company=cls.company).update(po_doctor=cls.sam)
        InsightFigure.objects.create(company=cls.company, month=date(2019, 1, 1),
                                     metric=InsightFigure.Metric.NEW_BOOKINGS, value=40, updated_by=cls.sam)
        InsightNote.objects.create(company=cls.company, chart=InsightNote.Chart.BOOKINGS, on=timezone.localdate(),
                                   label='Decreased price to R1000', created_by=cls.sam)
        # Josh's own working hours stay; another clinician's go.
        DoctorWorkingPattern.objects.create(company=cls.company, clinician=cls.josh, weekday=0, is_working=False)
        DoctorWorkingPattern.objects.get_or_create(company=cls.company, clinician=cls.sam, weekday=1,
                                                   defaults={'is_working': False})
        # Another practice Josh runs too: all of it goes.
        cls.other = Company.objects.create(name='Orion', slug='orion-reset-test')
        PracticeSettings.objects.create(company=cls.other)
        CompanyMembership.objects.create(company=cls.other, user=cls.josh, role='super_admin')
        record_audit(company=cls.company, actor=cls.sam, action='test.entry', patient=patient)

    def setUp(self):
        # A signed-in session, which the reset ends too.
        Client().force_login(self.sam)
        # A blood result's file, moved to storage (stored files outlive each test's rollback, so one per test).
        patient = Patient.objects.filter(company=self.company, user__isnull=False).first()
        self.file = store_patient_file(company=self.company, patient=patient, kind=PatientFile.Kind.BLOOD_RESULT,
                                       filename='bloods.pdf', content=b'%PDF-1.4 test', uploaded_by=self.sam)
        self.assertTrue(move_to_storage(self.file.pk))
        BloodResult.objects.create(company=self.company, patient=patient, taken_on=timezone.localdate(), lab_name='Lab',
                                   results='Normal', recorded_by=self.sam, file=self.file)
        self.key = PatientFile.objects.get(pk=self.file.pk).storage_key

    def run_reset(self, *args, **kwargs):
        out = StringIO()
        call_command('reset_for_go_live', '--keep', JOSH, *args, stdout=out, **kwargs)
        return out.getvalue()

    def test_the_seeded_practice_covers_the_awkward_links(self):
        self.assertTrue(DoctorWorkingPattern.objects.filter(clinician=self.sam).exists())
        self.assertTrue(self.key and get_storage().exists(self.key))
        self.assertTrue(Session.objects.exists())

    def test_a_dry_run_is_the_default_changes_nothing_and_rehearses_the_whole_reset(self):
        before = counts()
        output = self.run_reset()
        self.assertEqual(counts(), before)
        self.assertIn('DRY RUN', output)
        self.assertIn(f'Keeping {JOSH}, Super Admin of Meridian Health', output)
        self.assertIn('Users (logins)', output)
        self.assertIn('Insights figures from before the app', output)
        self.assertIn('Change-log entries', output)
        self.assertIn('Files in the patient file storage', output)
        self.assertIn('the checks passed', output)
        self.assertIn(f'reset_for_go_live --dry-run=false --keep {JOSH}', output)
        # So is --dry-run=true, and --dry-run on its own.
        self.run_reset('--dry-run=true')
        self.run_reset('--dry-run')
        self.assertEqual(counts(), before)

    def test_a_real_run_leaves_only_josh_the_setup_and_insights_history(self):
        key = self.key
        setup_before = {label: apps.get_model(label)._base_manager.filter(company=self.company).count() for label in SETUP}
        with self.captureOnCommitCallbacks(execute=True):
            output = self.run_reset('--dry-run=false', '--noinput')
        self.assertIn('Done.', output)
        for group in REMOVED.values():
            for label in group:
                with self.subTest(label=label):
                    self.assertFalse(apps.get_model(label)._base_manager.exists())
        # One account, its one membership, one practice.
        self.assertEqual(list(get_user_model()._base_manager.values_list('email', flat=True)), [JOSH])
        self.assertEqual(list(CompanyMembership.objects.values_list('company__slug', 'role')), [('meridian-health', 'super_admin')])
        self.assertEqual(list(Company.objects.values_list('slug', flat=True)), ['meridian-health'])
        # The setup and Insights' history stay; links to removed people empty.
        self.assertEqual({label: apps.get_model(label)._base_manager.count() for label in SETUP}, setup_before)
        self.assertIsNone(PracticeSettings.objects.get(company=self.company).po_doctor)
        self.assertIsNone(InsightNote.objects.get().created_by)
        self.assertEqual(InsightFigure.objects.get(value=40).updated_by, None)
        self.assertEqual(list(DoctorWorkingPattern.objects.values_list('clinician__email', flat=True)), [JOSH])
        for label in CALENDAR:
            self.assertFalse(apps.get_model(label)._base_manager.exclude(clinician=self.josh).exists())
        # The change log holds one entry: the reset's own.
        entry = AuditEvent.objects.get()
        self.assertEqual((entry.action, entry.actor_id, entry.company_id), (ACTION, None, self.company.pk))
        self.assertEqual(entry.metadata['kept_account'], JOSH)
        self.assertGreater(entry.metadata['change_log_entries_removed'], 0)
        # The stored file went once the database committed, and every session ended.
        self.assertFalse(get_storage().exists(key))
        self.assertFalse(Session.objects.exists())

    def test_stored_files_go_only_after_the_reset_commits(self):
        plan = go_live_reset.plan_reset(JOSH)
        self.assertEqual(plan.file_keys, [self.key])
        go_live_reset.run_reset(plan, commit=False)
        self.assertTrue(get_storage().exists(self.key))
        with self.captureOnCommitCallbacks(execute=True):
            result = go_live_reset.run_reset(go_live_reset.plan_reset(JOSH), commit=True)
            self.assertTrue(get_storage().exists(self.key))
        self.assertEqual((result.files_deleted, result.files_failed), (1, 0))
        self.assertFalse(get_storage().exists(self.key))

    def test_a_real_run_asks_for_the_kept_email_first(self):
        before = counts()
        with mock.patch('sys.stdin') as stdin:
            stdin.isatty.return_value = False
            with self.assertRaisesMessage(CommandError, 'Run it in a terminal, or add --noinput'):
                self.run_reset('--dry-run=false')
            stdin.isatty.return_value = True
            with mock.patch('builtins.input', return_value='yes'):
                with self.assertRaisesMessage(CommandError, "That didn't match. Nothing was changed."):
                    self.run_reset('--dry-run=false')
        self.assertEqual(counts(), before)
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value=f'  {JOSH.upper()} '):
            stdin.isatty.return_value = True
            self.assertIn('Done.', self.run_reset('--dry-run=false'))

    def test_it_refuses_unless_josh_is_this_practices_super_admin(self):
        before = counts()
        CompanyMembership.objects.filter(user=self.josh, company=self.company).update(role='doctor')
        with self.assertRaisesMessage(CommandError, f'{JOSH} is not an active Super Admin of Meridian Health'):
            self.run_reset('--dry-run=false', '--noinput')
        CompanyMembership.objects.filter(user=self.josh, company=self.company).update(role='super_admin')
        get_user_model().objects.filter(pk=self.josh.pk).update(email='someone@else.test')
        with self.assertRaisesMessage(CommandError, f'Expected exactly one account for {JOSH}, found 0'):
            self.run_reset()
        before.pop('practices.companymembership'), before.pop('accounts.user')
        after = counts()
        after.pop('practices.companymembership'), after.pop('accounts.user')
        self.assertEqual(after, before)

    def test_it_refuses_while_any_table_is_unlisted(self):
        shortened = {**REMOVED, 'Shipping': ('care.shipment',)}
        with mock.patch.object(go_live_reset, 'REMOVED', shortened):
            with self.assertRaisesMessage(CommandError, 'not listed in care.go_live_reset as removed or kept, so nothing '
                                                        'was changed: care.shipmentitem'):
                self.run_reset('--dry-run=false', '--noinput')
        self.assertTrue(apps.get_model('care.shipmentitem').objects.exists())

    @override_settings(MULTI_PRACTICE_ENABLED=True)
    def test_it_refuses_on_a_multi_practice_deployment(self):
        with self.assertRaisesMessage(CommandError, 'single-practice deployment'):
            self.run_reset()

    def test_it_keeps_the_live_super_admin_unless_told_otherwise(self):
        self.assertEqual(go_live_reset.KEEP_EMAIL, 'drjczech@meridianhealth.co.za')
        before = counts()
        out = StringIO()
        with self.assertRaisesMessage(CommandError, 'Expected exactly one account for drjczech@meridianhealth.co.za, found 0'):
            call_command('reset_for_go_live', '--dry-run=false', '--noinput', stdout=out)
        self.assertEqual(counts(), before)
        # With that account as this practice's Super Admin, it is the one kept.
        dr = get_user_model().objects.create_user(email='drjczech@meridianhealth.co.za', password='Reset-Test-2026!')
        CompanyMembership.objects.create(company=self.company, user=dr, role='super_admin')
        with mock.patch('sys.stdin') as stdin, mock.patch('builtins.input', return_value='drjczech@meridianhealth.co.za'):
            stdin.isatty.return_value = True
            call_command('reset_for_go_live', '--dry-run=false', stdout=out)
        self.assertEqual(list(get_user_model()._base_manager.values_list('email', flat=True)), [dr.email])
        self.assertEqual(list(CompanyMembership.objects.values_list('user__email', flat=True)), [dr.email])

    def test_dry_run_reads_true_or_false(self):
        for value in ('true', 'True', 'yes', '1', 'on'):
            self.assertIs(true_or_false(value), True)
        for value in ('false', 'FALSE', 'no', '0', 'off'):
            self.assertIs(true_or_false(value), False)
        with self.assertRaises(CommandError):
            self.run_reset('--dry-run=maybe')
