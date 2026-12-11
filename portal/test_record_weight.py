"""Exact, compact weight histories retain the staff record's practice boundary."""

from django.test import override_settings
import json
import os
import shutil
import subprocess
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from care.models import WeightEntry
from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY
from .patient_progress import weight_chart


class WeightChartGeometryTests(SimpleTestCase):
    def entry(self, day, weight):
        return SimpleNamespace(recorded_on=date(2026, 1, 1) + timedelta(days=day), weight_kg=Decimal(weight))

    def test_actual_date_spacing_not_equal_entry_spacing(self):
        chart = weight_chart([self.entry(0, '94.20'), self.entry(1, '94.10'), self.entry(10, '90.25')])
        self.assertEqual([point['x'] for point in chart['points']], ['62.00', '125.00', '692.00'])
        self.assertEqual([point['weight'] for point in chart['points']], list(map(Decimal, ('94.20', '94.10', '90.25'))))
        self.assertEqual(chart['minimum'], Decimal('90.25'))

    def test_single_checkin_is_centered_and_empty_history_has_no_chart(self):
        chart = weight_chart([self.entry(0, '90')])
        self.assertEqual((chart['points'][0]['x'], chart['points'][0]['y']), ('377.00', '122.00'))
        self.assertIsNone(weight_chart([]))

    def test_flat_history_has_a_finite_horizontal_line(self):
        chart = weight_chart([self.entry(0, '90'), self.entry(30, '90')])
        self.assertEqual([point['y'] for point in chart['points']], ['122.00', '122.00'])
        self.assertNotIn('NaN', chart['polyline'])
        self.assertNotIn('Infinity', chart['polyline'])


@override_settings(MULTI_PRACTICE_ENABLED=True)
class RecordWeightTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Weight Alpha', slug='weight-alpha')
        cls.beta = Company.objects.create(name='Weight Beta', slug='weight-beta')
        cls.doctor = get_user_model().objects.create_user(email='weight-doctor@example.test', first_name='Example', last_name='Doctor')
        cls.user = get_user_model().objects.create_user(email='weight-patient@example.test')
        # A Super Admin who is a doctor: the Clinician role has no Weight tab (see test_a_clinician_has_no_weight_tab).
        for company in (cls.company, cls.beta):
            CompanyMembership.objects.create(company=company, user=cls.doctor, role=CompanyMembership.Role.SUPER_ADMIN,
                                             clinician_type='doctor')
        cls.patient = Patient.objects.create(company=cls.company, user=cls.user, first_name='Example', last_name='Patient', assigned_doctor=cls.doctor)
        cls.beta_patient = Patient.objects.create(company=cls.beta, user=cls.user, first_name='Example', last_name='Patient', assigned_doctor=cls.doctor)
        cls.other_patient = Patient.objects.create(company=cls.company, first_name='Other', last_name='Patient', assigned_doctor=cls.doctor)
        cls.day = date(2026, 1, 1)

    def login(self, user=None, company=None):
        self.client.force_login(user or self.doctor)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = (company or self.company).pk
        session.save()

    def url(self, patient=None):
        return reverse('portal:patient-detail', args=[(patient or self.patient).pk]) + '?tab=weights'

    def entry(self, day=0, weight='90.00', **extra):
        values = dict(company=self.company, patient=self.patient, recorded_on=self.day + timedelta(days=day),
                      weight_kg=weight, recorded_by=self.doctor)
        values.update(extra)
        return WeightEntry.objects.create(**values)

    def test_a_clinician_has_no_weight_tab(self):
        clinician = get_user_model().objects.create_user(email='weight-clinician@example.test', first_name='Cleo', last_name='Clinician')
        CompanyMembership.objects.create(company=self.company, user=clinician, role=CompanyMembership.Role.DOCTOR, clinician_type='doctor')
        patient = Patient.objects.create(company=self.company, first_name='Their', last_name='Patient', assigned_doctor=clinician)
        self.login(clinician)
        overview = reverse('portal:patient-detail', args=[patient.pk]) + '?tab=overview'
        self.assertRedirects(self.client.get(self.url(patient)), overview, fetch_redirect_response=False)
        self.assertNotIn('weights', [tab['name'] for tab in self.client.get(overview).context['workspace_tabs']])

    def test_chart_summary_and_table_use_only_this_patient_at_this_practice(self):
        self.login()
        first = self.entry(0, '94.20')
        latest = self.entry(10, '90.25', note='Real check-in <script>unsafe()</script>')
        self.entry(20, '333.33', company=self.beta, patient=self.beta_patient, note='Other practice marker')
        self.entry(30, '222.22', patient=self.other_patient, note='Other patient marker')
        self.entry(40, '111.11', company=self.beta, note='Malformed company marker')
        response = self.client.get(self.url(), {'tab': 'weights', 'patient': self.beta_patient.pk, 'company': self.beta.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['record_weight_total'], 2)
        self.assertEqual(response.context['record_weight_first'].pk, first.pk)
        self.assertEqual(response.context['record_weight_latest'].pk, latest.pk)
        self.assertEqual(response.context['record_weight_change'], Decimal('-3.95'))
        self.assertEqual([point['title'] for point in response.context['weight_chart']['points']],
                         ['1 Jan 2026 · 94.2 kg', '11 Jan 2026 · 90.25 kg'])
        self.assertEqual([row.pk for row in response.context['weights']], [latest.pk, first.pk])
        self.assertContains(response, '<figure class="record-chart">')
        self.assertContains(response, '<table class="record-weight-table record-weight-table--tab"')
        self.assertContains(response, 'aria-label="Recorded weight summary"')
        self.assertContains(response, '&lt;script&gt;unsafe()&lt;/script&gt;')
        for marker in ('Other practice marker', 'Other patient marker', 'Malformed company marker', '<script>unsafe()'):
            self.assertNotContains(response, marker)
        self.assertEqual(WeightEntry.objects.count(), 5)
        first.refresh_from_db()
        self.assertEqual(first.weight_kg, Decimal('94.20'))

    def test_empty_record_is_compact_without_fake_chart_or_summary(self):
        self.login()
        response = self.client.get(self.url())
        self.assertContains(response, 'The chart will appear after the first check-in.')
        self.assertContains(response, '0 check-ins')
        self.assertIsNone(response.context['weight_chart'])
        self.assertNotContains(response, 'class="record-chart"')
        self.assertNotContains(response, 'class="record-weight-stats"')

    def test_single_and_unchanged_checkins_have_clear_non_clinical_states(self):
        self.login()
        self.entry()
        response = self.client.get(self.url())
        self.assertContains(response, 'A trend line appears after the next check-in.')
        self.assertNotIn(' L', response.context['weight_chart']['line'])
        self.entry(10)
        response = self.client.get(self.url())
        self.assertEqual(response.context['record_weight_change'], Decimal('0.00'))
        self.assertIn(' L', response.context['weight_chart']['line'])
        self.assertNotContains(response, 'A trend line appears after the next check-in.')
        self.assertContains(response, 'not daily measurements')

    def test_every_checkin_remains_reachable_and_summary_does_not_follow_table_page(self):
        self.login()
        for day in range(13):
            self.entry(day, str(100 - day))
        response = self.client.get(self.url())
        self.assertEqual(len(response.context['weights']), 10)
        self.assertEqual(response.context['record_weight_total'], 13)
        self.assertEqual(len(response.context['weight_chart']['points']), 13)
        self.assertEqual(response.context['record_weight_next_url'], self.url() + '&weight_page=2#weights')
        response = self.client.get(self.url(), {'tab': 'weights', 'weight_page': 2})
        self.assertEqual(len(response.context['weights']), 3)
        self.assertEqual(response.context['record_weight_first'].weight_kg, Decimal('100.00'))
        self.assertEqual(response.context['record_weight_latest'].weight_kg, Decimal('88.00'))
        self.assertEqual(response.context['record_weight_change'], Decimal('-12.00'))
        self.assertEqual(response.context['record_weight_previous_url'], self.url() + '&weight_page=1#weights')
        self.assertContains(response, 'Page 2 of 2')
        for invalid in ('bad', '9' * 5000):
            response = self.client.get(self.url(), {'tab': 'weights', 'weight_page': invalid})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['record_weight_page'].number, 1)

    def test_long_history_is_charted_whole_as_on_the_overview_and_the_table_pages(self):
        self.login()
        WeightEntry.objects.bulk_create([
            WeightEntry(company=self.company, patient=self.patient, recorded_on=self.day + timedelta(days=day), weight_kg='90.00')
            for day in range(305)
        ])
        response = self.client.get(self.url(), {'tab': 'weights', 'weight_page': 31})
        self.assertEqual(response.context['record_weight_total'], 305)
        self.assertEqual(len(response.context['weight_chart']['points']), 305)
        self.assertEqual(len(response.context['weights']), 5)
        self.assertEqual(response.context['record_weight_first'].recorded_on, self.day)
        self.assertNotContains(response, 'Latest 300 check-ins shown.')

    def test_staff_record_permissions_and_active_practice_still_apply(self):
        self.assertEqual(self.client.get(self.url()).status_code, 302)
        self.login(self.user)
        self.assertEqual(self.client.get(self.url()).status_code, 403)
        self.login()
        self.assertEqual(self.client.get(self.url(self.beta_patient)).status_code, 404)
        self.login(company=self.beta)
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.login()
        self.patient.is_active = False
        self.patient.save(update_fields=['is_active'])
        self.assertEqual(self.client.get(self.url()).status_code, 404)

    @skipUnless(os.getenv('MERIDIAN_PLAYWRIGHT_PATH'), 'Optional local Chrome layout test is not configured')
    def test_optional_responsive_chart_and_no_sibling_height_stretch(self):
        self.login()
        empty = self.client.get(self.url())
        for day in (0, 1, 5, 30):
            self.entry(day, str(94 - day / 10), note='A long note ' + 'x' * 160)
        populated = self.client.get(self.url())
        node = os.getenv('MERIDIAN_NODE') or shutil.which('node')
        self.assertIsNotNone(node, 'Install Node or configure MERIDIAN_NODE.')
        result = subprocess.run(
            [node, str(settings.BASE_DIR / 'scripts' / 'test_record_weight.cjs')],
            input=json.dumps([{'name': 'empty', 'html': empty.content.decode()},
                              {'name': 'populated', 'html': populated.content.decode()}]),
            cwd=settings.BASE_DIR, text=True, capture_output=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['checked'], 6)


@override_settings(MULTI_PRACTICE_ENABLED=True)
class LogWeightTests(TestCase):
    """Log Weight on the record (James, 11 Dec 2026): the patient's doctor or a Super Admin adds a check-in, and the
    newest-dated check-in is the current weight wherever one is shown."""

    @classmethod
    def setUpTestData(cls):
        from django.utils import timezone

        cls.company = Company.objects.create(name='Log Weight Practice', slug='log-weight')
        users = get_user_model().objects
        cls.admin = users.create_user(email='log-weight-admin@example.test', first_name='Sam', last_name='Admin')
        cls.doctor = users.create_user(email='log-weight-doctor@example.test', first_name='Dee', last_name='Doctor')
        cls.cover = users.create_user(email='log-weight-cover@example.test', first_name='Cee', last_name='Cover')
        cls.past = users.create_user(email='log-weight-past@example.test', first_name='Pat', last_name='Past')
        cls.pa = users.create_user(email='log-weight-pa@example.test', first_name='Pia', last_name='Assistant')
        Role = CompanyMembership.Role
        CompanyMembership.objects.create(company=cls.company, user=cls.admin, role=Role.SUPER_ADMIN)
        for user in (cls.doctor, cls.cover, cls.past):
            CompanyMembership.objects.create(company=cls.company, user=user, role=Role.DOCTOR, clinician_type='doctor')
        CompanyMembership.objects.create(company=cls.company, user=cls.pa, role=Role.PRACTICE_ADMIN)
        cls.patient = Patient.objects.create(company=cls.company, first_name='Lee', last_name='Patient', assigned_doctor=cls.doctor)
        from care.models import Appointment, ClinicianAssignment

        ClinicianAssignment.objects.create(company=cls.company, patient=cls.patient, clinician=cls.past, ended_at=timezone.now())
        Appointment.objects.create(company=cls.company, patient=cls.patient, clinician=cls.cover,
                                   starts_at=timezone.now() + timedelta(days=1), duration_minutes=30)
        cls.today = timezone.localdate()
        WeightEntry.objects.create(company=cls.company, patient=cls.patient, recorded_on=cls.today - timedelta(days=30),
                                   weight_kg='96.00')

    def login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session.save()

    def log(self, **data):
        values = {'recorded_on': self.today.isoformat(), 'weight_kg': '92.4', 'note': ''}
        values.update(data)
        return self.client.post(reverse('portal:patient-weight-log', args=[self.patient.pk]), values)

    def record(self, tab='overview'):
        return self.client.get(reverse('portal:patient-detail', args=[self.patient.pk]), {'tab': tab})

    def test_the_patients_doctor_logs_a_weight_on_the_overview_and_it_becomes_the_current_weight(self):
        from care.models import AuditEvent
        from .patient_workspace import workspace_url

        self.login(self.doctor)
        page = self.record()
        self.assertContains(page, 'data-dialog-open="record-weight-log"')
        self.assertContains(page, 'id="record-weight-log"')
        self.assertEqual(page.context['summary_weight']['current'], '96.0')
        response = self.log(weight_kg='92,4', note='Weighed at the consult.')
        self.assertRedirects(response, workspace_url(self.patient) + '#record-weight', fetch_redirect_response=False)
        entry = WeightEntry.objects.get(patient=self.patient, recorded_on=self.today)
        self.assertEqual((entry.weight_kg, entry.recorded_by, entry.note), (Decimal('92.40'), self.doctor, 'Weighed at the consult.'))
        self.assertTrue(AuditEvent.objects.filter(action='weight_entry.created', actor=self.doctor, patient=self.patient).exists())
        page = self.record()
        self.assertEqual(page.context['summary_weight']['current'], '92.4')
        self.assertContains(page, 'Weight logged: 92.4 kg on')

    def test_a_back_dated_weight_joins_the_history_but_the_latest_date_stays_current(self):
        self.login(self.admin)
        self.log(weight_kg='90')
        response = self.log(recorded_on=(self.today - timedelta(days=10)).isoformat(), weight_kg='94', return_to='weights')
        self.assertRedirects(response, reverse('portal:patient-detail', args=[self.patient.pk]) + '?tab=weights#weights',
                             fetch_redirect_response=False)
        self.assertEqual(self.record().context['summary_weight']['current'], '90.0')
        tab = self.record('weights')
        self.assertEqual(tab.context['record_weight_total'], 3)
        self.assertEqual(tab.context['record_weight_latest'].weight_kg, Decimal('90.00'))
        self.assertContains(tab, 'data-dialog-open="record-weight-log"')

    def test_a_second_weight_for_a_day_or_a_future_date_reopens_the_dialog_with_the_reason(self):
        self.login(self.admin)
        self.log()
        duplicate = self.log(weight_kg='91')
        self.assertEqual(duplicate.status_code, 400)
        self.assertContains(duplicate, 'A weight has already been recorded for this date.', status_code=400)
        self.assertContains(duplicate, 'id="record-weight-log" aria-labelledby="record-weight-log-title" open', status_code=400)
        future = self.log(recorded_on=(self.today + timedelta(days=1)).isoformat())
        self.assertContains(future, 'Choose today or an earlier date.', status_code=400)
        self.assertEqual(WeightEntry.objects.filter(patient=self.patient).count(), 2)

    def test_cover_past_doctors_and_practice_admins_cannot_log_a_weight(self):
        for user in (self.cover, self.past):
            self.login(user)
            self.assertNotContains(self.record(), 'record-weight-log')
            self.log()
        self.login(self.pa)
        self.assertEqual(self.log().status_code, 403)
        self.assertFalse(WeightEntry.objects.filter(patient=self.patient, recorded_on=self.today).exists())
