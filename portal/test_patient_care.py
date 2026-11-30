"""Patient care pages retain tenant, identity, availability and version boundaries."""

from django.test import override_settings
from datetime import datetime, time, timedelta
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from care.availability import SAST
from care.models import (
    Appointment, AuditEvent, AvailabilitySlot, DoctorTimeOff, DoctorWorkingPattern,
    PatientEvent, PatientMedicalProfile, PatientMedicalProfileRevision, PatientSubscription, WeightEntry,
)
from care.patient_care import book_patient_appointment
from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY, ACTIVE_PATIENT_COMPANY_SESSION_KEY


@override_settings(MULTI_PRACTICE_ENABLED=True)
class PatientCareTests(TestCase):
    pages = ('patient-appointments', 'patient-medical-profile', 'patient-updates')

    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Care Alpha', slug='patient-care-alpha')
        cls.beta = Company.objects.create(name='Care Beta', slug='patient-care-beta')
        cls.user = get_user_model().objects.create_user(email='care-patient@example.test', first_name='Alice')
        cls.other_user = get_user_model().objects.create_user(email='care-other@example.test')
        cls.doctor = get_user_model().objects.create_user(email='care-doctor@example.test', first_name='Doctor', last_name='One')
        cls.other_doctor = get_user_model().objects.create_user(email='care-doctor-two@example.test', first_name='Doctor', last_name='Two')
        cls.beta_doctor = get_user_model().objects.create_user(email='care-beta-doctor@example.test', first_name='Beta Doctor')
        cls.admin = get_user_model().objects.create_user(email='care-admin@example.test')
        for doctor in (cls.doctor, cls.other_doctor):
            for company in (cls.company, cls.beta):
                CompanyMembership.objects.create(company=company, user=doctor, role=CompanyMembership.Role.DOCTOR)
        CompanyMembership.objects.create(company=cls.beta, user=cls.beta_doctor, role=CompanyMembership.Role.DOCTOR)
        CompanyMembership.objects.create(company=cls.company, user=cls.admin, role=CompanyMembership.Role.PRACTICE_ADMIN)
        cls.patient = Patient.objects.create(company=cls.company, user=cls.user, first_name='Alice', last_name='Alpha', assigned_doctor=cls.doctor)
        cls.beta_patient = Patient.objects.create(company=cls.beta, user=cls.user, first_name='Alice', last_name='Beta', assigned_doctor=cls.doctor)
        cls.other_patient = Patient.objects.create(company=cls.company, user=cls.other_user, first_name='Other', last_name='Patient')
        # Patients book follow-ups only with an active subscription (care.patient_care, 28 Nov 2026).
        for patient in (cls.patient, cls.beta_patient, cls.other_patient):
            PatientSubscription.objects.create(company=patient.company, patient=patient, plan_name='Care plan')
        cls.day = timezone.localdate() + timedelta(days=2)
        cls.starts_at = datetime.combine(cls.day, time(10), tzinfo=SAST)
        cls.slot = AvailabilitySlot.objects.create(company=cls.company, clinician=cls.doctor, starts_at=cls.starts_at, ends_at=cls.starts_at + timedelta(minutes=30))
        cls.later_slot = AvailabilitySlot.objects.create(company=cls.company, clinician=cls.doctor, starts_at=cls.starts_at + timedelta(hours=1), ends_at=cls.starts_at + timedelta(hours=1, minutes=30))

    def login(self, user=None, company=None):
        self.client.force_login(user or self.user)
        session = self.client.session
        session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = (company or self.company).pk
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session.save()

    def url(self, name, **kwargs):
        return reverse(f'portal:{name}', kwargs=kwargs or None)

    def booking_page(self, **changes):
        data = {'book': 1, 'date': self.day.isoformat(), 'clinician': self.doctor.pk, 'appointment_type': 'follow_up'}
        data.update(changes)
        return self.client.get(self.url('patient-appointments'), data)

    def times(self, **changes):
        """What Book appointment's Time list offers."""
        return self.client.get(self.url('patient-booking-times'), {'clinician': self.doctor.pk, 'date': self.day.isoformat(), **changes})

    def booking_data(self, **changes):
        response = self.booking_page()
        self.assertEqual(response.status_code, 200)
        self.assertIn('10:00', self.times().json()['times'])
        return {'clinician': self.doctor.pk, 'appointment_type': 'follow_up', 'date': self.day.isoformat(), 'time': '10:00',
                'patient_context': response.context['patient_context'], **changes}

    def create_appointment(self, **changes):
        values = dict(company=self.company, patient=self.patient, clinician=self.doctor,
                      starts_at=self.starts_at, duration_minutes=15, appointment_type=Appointment.Type.INITIAL)
        values.update(changes)
        return Appointment.objects.create(**values)

    def event(self, title='Visible care update', **changes):
        values = dict(company=self.company, patient=self.patient, category=PatientEvent.Category.APPOINTMENT,
                      title=title, detail='Shared safely with the patient', is_patient_visible=True)
        values.update(changes)
        return PatientEvent.objects.create(**values)

    def counts(self):
        return {model.__name__: model.objects.count() for model in (
            Appointment, AuditEvent, PatientEvent, PatientMedicalProfile, PatientMedicalProfileRevision, get_user_model(),
        )}

    def test_pages_require_authenticated_patient(self):
        for name in self.pages:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(self.url(name)).status_code, 302)
        for user in (self.doctor, self.admin):
            self.login(user)
            for name in self.pages:
                with self.subTest(user=user.pk, name=name):
                    self.assertEqual(self.client.get(self.url(name)).status_code, 403)

    def test_read_pages_are_private_and_have_no_incidental_writes(self):
        self.login()
        before = self.counts()
        for name in self.pages:
            for method in ('get', 'head'):
                with self.subTest(name=name, method=method):
                    response = getattr(self.client, method)(self.url(name))
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(before, self.counts())

    def test_book_appointment_is_a_button_that_opens_the_booking_dialog(self):
        self.login()
        page = self.client.get(self.url('patient-appointments'))
        self.assertContains(page, f'<a class="console-button console-button--primary" href="{self.url("patient-appointments")}?book=1" '
                                  'data-modal-open="book-appointment" aria-haspopup="dialog">Book Appointment</a>', html=True)
        self.assertContains(page, '<dialog class="app-dialog" id="book-appointment" aria-labelledby="book-appointment-title">')
        self.assertNotContains(page, 'Book a Consult')
        form = page.context['booking_form']
        # The type is fixed; patients choose a clinician, date and time.
        self.assertEqual(list(form.fields), ['clinician', 'appointment_type', 'date', 'time'])
        self.assertEqual(list(form.fields['appointment_type'].choices), [('follow_up', 'Follow-up · 15 minutes')])
        self.assertTrue(form['appointment_type'].is_hidden)
        self.assertEqual(form['appointment_type'].value(), 'follow_up')
        self.assertContains(page, '15-minute follow-ups are included with your subscription: one each calendar month.')
        self.assertNotContains(page, '<select name="appointment_type"')
        self.assertEqual(form['clinician'].value(), self.doctor.pk)
        self.assertContains(page, f'data-booking-form data-times-url="{self.url("patient-booking-times")}"')
        self.assertContains(page, f'action="{self.url("patient-book-appointment")}"')
        # Links from other pages, and the old booking address, open it.
        self.assertContains(self.booking_page(), 'aria-labelledby="book-appointment-title" open>')
        response = self.client.get(self.url('patient-book-appointment'), {'date': self.day.isoformat(), 'clinician': self.doctor.pk})
        self.assertRedirects(response, f"{self.url('patient-appointments')}?book=1&date={self.day.isoformat()}&clinician={self.doctor.pk}",
                             fetch_redirect_response=False)

    def test_a_title_typed_into_the_name_is_not_doubled(self):
        get_user_model().objects.filter(pk=self.doctor.pk).update(title='DR', first_name='Dr Sam')
        self.login()
        page = self.client.get(self.url('patient-appointments'))
        self.assertContains(page, f'<option value="{self.doctor.pk}" selected>Dr Sam One</option>', html=True)
        self.assertNotContains(page, 'Dr Dr')

    def test_the_booked_banner_shows_once_after_booking(self):
        self.login()
        self.create_appointment(starts_at=self.starts_at + timedelta(days=1))
        self.assertIsNone(self.client.get(self.url('patient-appointments')).context['just_booked'])
        # Without a new booking the banner is the next consult, as on My Treatment.
        self.assertContains(self.client.get(self.url('patient-appointments')), 'data-waiting-text="Your Next Consult">Your Next Consult</p>')
        self.client.post(self.url('patient-book-appointment'), self.booking_data())
        appointment = Appointment.objects.get(starts_at=self.starts_at)
        page = self.client.get(self.url('patient-appointments'))
        self.assertEqual(page.context['just_booked'], appointment)
        self.assertContains(page, 'data-waiting-text="Booked">Booked</p>')
        # Its one action is Open Meeting Room, greyed out until the room opens; there's no appointment page to open.
        self.assertContains(page, f'aria-disabled="true" aria-describedby="next-consult-video-{appointment.pk}"><svg')
        self.assertNotContains(page, f'href="{self.url("patient-appointment-detail", pk=appointment.pk)}"')
        # Back to the next consult when they come back.
        again = self.client.get(self.url('patient-appointments'))
        self.assertNotContains(again, '>Booked</p>')
        self.assertContains(again, '>Your Next Consult</p>')

    def test_appointments_upcoming_and_past_tabs_and_their_filters(self):
        self.login()
        now = timezone.localtime()
        # Upcoming and Past split on the scheduled end (start + length), so one under way is still on Upcoming. Today's
        # two follow-ups sit either side of now; the earlier one is never before midnight, the later one never after
        # (tests run any time of day). A 15-minute one that started 20 minutes ago has ended.
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        started = self.create_appointment(starts_at=max(now - timedelta(minutes=5), midnight), appointment_type='follow_up')
        ended = self.create_appointment(starts_at=now - timedelta(minutes=20))
        soon = self.create_appointment(starts_at=min(now + timedelta(minutes=5), midnight + timedelta(hours=23, minutes=59)),
                                       appointment_type='follow_up')
        later = self.create_appointment(starts_at=now + timedelta(days=40), clinician=self.other_doctor)
        past = self.create_appointment(starts_at=now - timedelta(days=3), status='completed')

        def listed(**query):
            return self.client.get(self.url('patient-appointments'), query).context['appointments']

        # Upcoming to start with, soonest first; Past latest first. It moves to Past once its time is up.
        self.assertEqual(listed(), [started, soon, later])
        self.assertEqual(listed(tab='past'), [ended, past])
        self.assertEqual(listed(when='today'), [started, soon])
        self.assertEqual(listed(tab='past', when='today'), [ended] if timezone.localtime(ended.starts_at).date() == now.date() else [])
        self.assertEqual(listed(when='month'), [started, soon] if later.starts_at.month != now.month else [started, soon, later])
        self.assertEqual(listed(clinician=self.other_doctor.pk), [later])
        self.assertEqual(listed(type='follow_up'), [started, soon])
        self.assertEqual(listed(type=['follow_up', 'initial']), [started, soon, later])
        # The next consult's banner sits on top, as on My Treatment (the one under way, until it ends).
        top = self.client.get(self.url('patient-appointments'))
        self.assertEqual(top.context['next_consult'], started)
        self.assertContains(top, '>Your Next Consult</p>')
        page = self.client.get(self.url('patient-appointments'), {'tab': 'past', 'clinician': self.other_doctor.pk, 'type': 'initial'})
        self.assertContains(page, '<h2 id="patient-appointments-heading">My Appointments</h2>', html=True)
        # The tabs keep the filters; the filters (and Clear) keep the tab.
        tabs = f'{self.url("patient-appointments")}?clinician={self.other_doctor.pk}&amp;type=initial'
        past_tab = f'{self.url("patient-appointments")}?tab=past&amp;clinician={self.other_doctor.pk}&amp;type=initial'
        # The same pill tabs as Purchasing's.
        self.assertContains(page, f'<nav class="patient-order-subtabs" aria-label="Appointments"><a href="{tabs}">Upcoming</a>'
                                  f'<a href="{past_tab}" class="is-active" aria-current="page">Past</a></nav>')
        self.assertContains(page, '<input type="hidden" name="tab" value="past">')
        self.assertContains(page, 'No past appointments match these filters.')
        # The count of what's shown sits beside Filters, as on Purchasing; no "in this view · times in SAST" line.
        self.assertContains(page, '<span class="staff-page-card__count">0 appointments</span>', html=True)
        self.assertContains(self.client.get(self.url('patient-appointments'), {'tab': 'past'}),
                            '<span class="staff-page-card__count">2 appointments</span>', html=True)
        self.assertNotContains(page, 'in this view')
        menu = page.context['filter_menu']
        self.assertEqual(menu['clear_url'], f'{self.url("patient-appointments")}?tab=past')
        self.assertEqual([section['label'] for section in menu['sections']], ['Status', 'Date', 'Clinician', 'Appointment type'])
        self.assertEqual([option['label'] for option in menu['sections'][1]['options']], ['Any time', 'Today', 'This week', 'This month'])
        # Only the clinicians they've had appointments with.
        self.assertEqual([option['label'] for option in menu['sections'][2]['options']], ['Doctor One', 'Doctor Two'])
        self.assertEqual(menu['count'], 2)
        self.assertContains(page, 'class="filter-menu filter-menu--compact"')
        # Status, ticking any of them: all four on Past, but only Booked and Cancelled on Upcoming (attendance is
        # recorded once it has ended). Each tab keeps its own; switching tabs drops it.
        cancelled = self.create_appointment(starts_at=now - timedelta(days=5), status='cancelled')
        no_show = self.create_appointment(starts_at=now - timedelta(days=6), status='no_show')
        called_off = self.create_appointment(starts_at=now + timedelta(days=50), status='cancelled')
        self.assertEqual(listed(tab='past'), [ended, past, cancelled, no_show])
        self.assertEqual(listed(tab='past', status='completed'), [past])
        self.assertEqual(listed(tab='past', status=['cancelled', 'no_show']), [cancelled, no_show])
        self.assertEqual(listed(tab='past', status='booked'), [ended])
        self.assertEqual(listed(tab='past', status='invented'), [ended, past, cancelled, no_show])
        self.assertEqual(listed(), [started, soon, later, called_off])
        self.assertEqual(listed(status='booked'), [started, soon, later])
        self.assertEqual(listed(status='cancelled'), [called_off])
        self.assertEqual(listed(status='completed'), [started, soon, later, called_off])
        page = self.client.get(self.url('patient-appointments'), {'tab': 'past', 'status': ['completed', 'cancelled'], 'when': 'week'})
        menu = page.context['filter_menu']
        self.assertEqual([section['label'] for section in menu['sections']], ['Status', 'Date', 'Clinician', 'Appointment type'])
        self.assertEqual([(option['label'], option['checked']) for option in menu['sections'][0]['options']],
                         [('Booked', False), ('Completed', True), ('Cancelled', True), ('No show', False)])
        self.assertEqual(menu['count'], 3)
        self.assertContains(page, f'<a href="{self.url("patient-appointments")}?when=week">Upcoming</a>')
        self.assertContains(page, f'href="{self.url("patient-appointments")}?tab=past&amp;status=completed&amp;status=cancelled&amp;when=week"')
        page = self.client.get(self.url('patient-appointments'), {'status': 'cancelled', 'when': 'week'})
        menu = page.context['filter_menu']
        self.assertEqual([(option['label'], option['checked']) for option in menu['sections'][0]['options']],
                         [('Booked', False), ('Cancelled', True)])
        self.assertContains(page, f'<a href="{self.url("patient-appointments")}?tab=past&amp;when=week">Past</a>')
        self.assertContains(page, f'href="{self.url("patient-appointments")}?status=cancelled&amp;when=week"')
        # Upcoming is the page's own address.
        upcoming = self.client.get(self.url('patient-appointments'))
        self.assertContains(upcoming, f'<a href="{self.url("patient-appointments")}" class="is-active" aria-current="page">Upcoming</a>')
        self.assertNotContains(upcoming, 'name="tab"')

    def test_csrf_protects_booking(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(self.url('patient-book-appointment'), {}).status_code, 403)

    def test_booking_shows_only_active_practice_doctors(self):
        self.login()
        response = self.booking_page()
        self.assertNotContains(response, 'Beta Doctor')
        self.assertEqual(self.times(clinician=self.beta_doctor.pk).status_code, 400)
        response = self.client.post(self.url('patient-book-appointment'), self.booking_data(clinician=self.beta_doctor.pk))
        self.assertTrue(response.context['booking_form'].errors['clinician'])
        self.assertFalse(Appointment.objects.exists())

    def test_invalid_dates_offer_no_times(self):
        self.login()
        for date in ('invalid', '9999-12-31', (self.day - timedelta(days=5)).isoformat(), (self.day + timedelta(days=91)).isoformat()):
            with self.subTest(date=date):
                self.assertEqual(self.times(date=date).status_code, 400)
                response = self.client.post(self.url('patient-book-appointment'), self.booking_data(date=date))
                self.assertTrue(response.context['booking_form'].errors['date'])
        self.assertFalse(Appointment.objects.exists())

    def test_booking_needs_a_time(self):
        self.login()
        before = self.counts()
        response = self.client.post(self.url('patient-book-appointment'), self.booking_data(time=''))
        self.assertEqual(response.context['booking_form'].errors['time'], ['Choose a time.'])
        # The dialog stays open to show it.
        self.assertContains(response, 'aria-labelledby="book-appointment-title" open>')
        self.assertEqual(before, self.counts())

    def test_booking_creates_one_owned_appointment_and_event_without_account(self):
        self.login()
        data = self.booking_data()
        users = get_user_model().objects.count()
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertRedirects(response, self.url('patient-appointments'))
        appointment = Appointment.objects.get()
        self.assertEqual((appointment.company_id, appointment.patient_id, appointment.clinician_id), (self.company.pk, self.patient.pk, self.doctor.pk))
        self.assertEqual(appointment.duration_minutes, 15)
        self.assertEqual(appointment.appointment_type, Appointment.Type.FOLLOW_UP)
        self.assertEqual(appointment.starts_at, self.starts_at)
        self.assertEqual(appointment.video_link, '')
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.appointment_id, appointment.pk)
        self.assertEqual(get_user_model().objects.count(), users)
        self.assertEqual(PatientEvent.objects.filter(is_patient_visible=True).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action='appointment.patient_booked').count(), 1)

    def blocked_booking_data(self):
        """What the dialog would send if the browser offered 10:00 anyway."""
        return {'clinician': self.doctor.pk, 'appointment_type': 'follow_up', 'date': self.day.isoformat(), 'time': '10:00',
                'patient_context': self.client.get(self.url('patient-appointments')).context['patient_context']}

    def follow_up(self, starts_at, status=Appointment.Status.BOOKED):
        return Appointment.objects.create(company=self.company, patient=self.patient, clinician=self.other_doctor, starts_at=starts_at,
                                          duration_minutes=15, appointment_type=Appointment.Type.FOLLOW_UP, status=status)

    def test_follow_ups_need_an_active_subscription(self):
        # James, 28 Nov 2026: the proposal's follow-ups are "included for active subscribers".
        self.login()
        plan = PatientSubscription.objects.get(patient=self.patient)
        for status, allowed in (('payment_retry', True), ('paused', False), ('cancelled', False)):
            with self.subTest(status=status):
                PatientSubscription.objects.filter(pk=plan.pk).update(status=status)
                page = self.booking_page()
                self.assertEqual(bool(page.context['booking_notice']), not allowed)
                self.assertEqual(bool(self.times().json().get('notice')), not allowed)
                if not allowed:
                    self.assertContains(page, 'Follow-ups are included with an active subscription.')
                    self.assertContains(page, f'href="{self.url("patient-treatment")}">Go to My Treatment</a>')
                    self.assertNotContains(page, f'action="{self.url("patient-book-appointment")}"')
                    self.client.post(self.url('patient-book-appointment'), self.blocked_booking_data())
                    self.assertFalse(Appointment.objects.exists())

    def test_patients_book_one_follow_up_each_calendar_month(self):
        self.login()
        other = self.follow_up(self.starts_at + timedelta(hours=3))
        for status in (Appointment.Status.BOOKED, Appointment.Status.COMPLETED, Appointment.Status.NO_SHOW):
            with self.subTest(status=status):
                Appointment.objects.filter(pk=other.pk).update(status=status)
                answer = self.times().json()
                self.assertEqual((answer['times'], answer['slots']), ([], []))
                self.assertIn('You already have a follow-up on', answer['notice'])
                self.assertIn('One follow-up is included each calendar month', answer['notice'])
                response = self.client.post(self.url('patient-book-appointment'), self.blocked_booking_data())
                self.assertContains(response, 'You already have a follow-up on')
                self.assertEqual(Appointment.objects.count(), 1)
        # A cancelled one doesn't count, nor does one in another month.
        Appointment.objects.filter(pk=other.pk).update(status=Appointment.Status.CANCELLED)
        self.follow_up(self.starts_at + timedelta(days=40))
        self.assertNotIn('notice', self.times().json())
        self.assertRedirects(self.client.post(self.url('patient-book-appointment'), self.booking_data()), self.url('patient-appointments'))
        self.assertEqual(Appointment.objects.filter(status=Appointment.Status.BOOKED).count(), 2)

    def test_staff_booking_a_follow_up_see_a_warning_but_can_book(self):
        self.login(self.admin)
        def warning(**changes):
            query = {'clinician': self.doctor.pk, 'date': self.day.isoformat(), 'duration': 15, 'patient': self.patient.pk,
                     'type': 'follow_up', **changes}
            return self.client.get(reverse('portal:appointment-book-times'), query).json()['warning']
        self.assertEqual(warning(), '')
        other = self.follow_up(self.starts_at + timedelta(hours=3))
        self.assertIn('Alice Alpha already has a follow-up on', warning())
        self.assertIn('you can still book this one', warning())
        self.assertEqual(warning(type='initial', duration=30), '')
        # Moving that follow-up within its month doesn't warn about itself.
        self.assertEqual(warning(appointment=other.pk), '')
        Appointment.objects.filter(pk=other.pk).update(status=Appointment.Status.CANCELLED)
        PatientSubscription.objects.filter(patient=self.patient).update(status='cancelled')
        self.assertIn('Alice Alpha has no active subscription', warning())

    def test_duplicate_booking_is_idempotent(self):
        self.login()
        data = self.booking_data()
        self.client.post(self.url('patient-book-appointment'), data)
        before = self.counts()
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(before, self.counts())

    def test_only_offered_times_can_be_booked(self):
        self.login()
        # 10:15 is inside the clinician's 10:00 slot but isn't a time it offers; 10:03 isn't a quarter hour.
        self.assertNotIn('10:15', self.times().json()['times'])
        response = self.client.post(self.url('patient-book-appointment'), self.booking_data(time='10:15'))
        self.assertTrue(response.context['booking_form'].non_field_errors())
        response = self.client.post(self.url('patient-book-appointment'), self.booking_data(time='10:03'))
        self.assertTrue(response.context['booking_form'].errors['time'])
        self.assertFalse(Appointment.objects.exists())

    def test_stale_practice_booking_cannot_write_other_practice(self):
        self.login()
        data = self.booking_data()
        self.login(company=self.beta)
        before = self.counts()
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertEqual(before, self.counts())

    def test_foreign_patient_cannot_replay_booking(self):
        self.login()
        data = self.booking_data()
        self.login(self.other_user)
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertFalse(Appointment.objects.exists())

    def test_booking_rechecks_clinician_occupancy_across_practices(self):
        self.login()
        data = self.booking_data()
        self.create_appointment(company=self.beta, patient=self.beta_patient, starts_at=self.starts_at - timedelta(minutes=5), duration_minutes=30, outcome_notes='Private beta appointment outcome')
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertEqual(Appointment.objects.count(), 1)
        self.assertNotContains(response, 'Private beta appointment outcome')

    def test_booking_rechecks_patient_occupancy_with_another_doctor(self):
        self.login()
        data = self.booking_data()
        self.create_appointment(company=self.beta, patient=self.beta_patient, clinician=self.other_doctor)
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertEqual(Appointment.objects.count(), 1)

    def test_busy_patient_slots_are_not_advertised(self):
        self.login()
        self.create_appointment(company=self.beta, patient=self.beta_patient, clinician=self.other_doctor)
        self.assertNotIn('10:00', self.times().json()['times'])

    def test_booking_rechecks_global_time_off_without_revealing_reason(self):
        self.login()
        data = self.booking_data()
        DoctorTimeOff.objects.create(company=self.beta, clinician=self.doctor, starts_at=self.starts_at,
                                     ends_at=self.starts_at + timedelta(hours=1), reason='personal')
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertNotContains(response, 'Personal')
        self.assertFalse(Appointment.objects.exists())

    def test_booking_rechecks_changed_working_pattern(self):
        self.login()
        data = self.booking_data()
        DoctorWorkingPattern.objects.create(company=self.company, clinician=self.doctor, weekday=self.day.weekday(), is_working=False)
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].non_field_errors())
        self.assertFalse(Appointment.objects.exists())

    def test_booking_uses_generated_working_pattern_slot(self):
        self.login()
        DoctorWorkingPattern.objects.create(company=self.company, clinician=self.doctor, weekday=self.day.weekday(),
                                            is_working=True, starts_at=time(10), ends_at=time(11))
        data = self.booking_data()
        self.assertEqual(self.client.post(self.url('patient-book-appointment'), data).status_code, 302)
        self.assertEqual(Appointment.objects.count(), 1)
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_booked)

    def test_booking_rechecks_inactive_doctor_and_membership(self):
        self.login()
        data = self.booking_data()
        CompanyMembership.objects.filter(company=self.company, user=self.doctor).update(is_active=False)
        response = self.client.post(self.url('patient-book-appointment'), data)
        self.assertTrue(response.context['booking_form'].errors)
        self.assertFalse(Appointment.objects.exists())

    def test_patient_booking_rejects_other_types_even_when_the_form_is_forged(self):
        self.login()
        data = self.booking_data()
        before = self.counts()
        for appointment_type in ('initial', 'review', 'ad_hoc'):
            with self.subTest(appointment_type=appointment_type):
                response = self.client.post(self.url('patient-book-appointment'), {**data, 'appointment_type': appointment_type})
                self.assertIn('appointment_type', response.context['booking_form'].errors)
                self.assertContains(response, 'aria-labelledby="book-appointment-title" open>')
        self.assertEqual(before, self.counts())
        # A stale or hand-edited booking link cannot change the fixed form value.
        form = self.booking_page(appointment_type='review').context['booking_form']
        self.assertEqual(form['appointment_type'].value(), 'follow_up')

    def test_booking_service_rejects_unoffered_time_and_non_follow_up_types(self):
        for values in (
            {'starts_at': self.starts_at + timedelta(minutes=3), 'appointment_type': 'follow_up'},
            {'starts_at': self.starts_at, 'appointment_type': 'initial'},
            {'starts_at': self.starts_at, 'appointment_type': 'review'},
            {'starts_at': self.starts_at, 'appointment_type': 'ad_hoc'},
        ):
            with self.assertRaises(ValidationError):
                book_patient_appointment(company=self.company, patient=self.patient, actor=self.user, clinician_id=self.doctor.pk, **values)
        self.assertFalse(Appointment.objects.exists())

    def test_stale_booking_type_can_retry_with_returned_follow_up_field(self):
        class HiddenFields(HTMLParser):
            def __init__(self):
                super().__init__()
                self.values = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'input' and attrs.get('type') == 'hidden' and attrs.get('name') in ('appointment_type', 'patient_context'):
                    self.values[attrs['name']] = attrs.get('value', '')

        self.login()
        data = self.booking_data(appointment_type='review')
        before = self.counts()
        response = self.client.post(self.url('patient-book-appointment'), data)
        form = response.context['booking_form']
        self.assertIn('appointment_type', form.errors)
        self.assertEqual(form['appointment_type'].value(), 'review')
        self.assertEqual(self.counts(), before)
        for name in ('clinician', 'date', 'time'):
            self.assertEqual(str(form[name].value()), str(data[name]))
            self.assertContains(response, form[name].as_widget(), html=True)
        fields = HiddenFields()
        fields.feed(response.content.decode())
        self.assertEqual(fields.values['appointment_type'], 'follow_up')
        retry = self.client.post(self.url('patient-book-appointment'), {**data, **fields.values})
        self.assertRedirects(retry, self.url('patient-appointments'), fetch_redirect_response=False)
        appointment = Appointment.objects.get()
        self.assertEqual((appointment.clinician_id, appointment.starts_at, appointment.appointment_type, appointment.duration_minutes),
                         (self.doctor.pk, self.starts_at, Appointment.Type.FOLLOW_UP, 15))

    def test_medical_information_is_read_only_with_what_the_clinician_records(self):
        from care.clinical_summary import edit_summary

        CompanyMembership.objects.filter(company=self.company, user=self.doctor).update(clinician_type='doctor')
        doctor = get_user_model().objects.get(pk=self.doctor.pk)
        # Answers a patient saved before the form was removed are kept.
        PatientMedicalProfile.objects.create(company=self.company, patient=self.patient, revision=1, saved_by=self.user,
                                             answers={'allergies': 'None known', 'goals': 'Lose 10 kg'})
        edit_summary(company=self.company, patient=self.patient, actor=doctor, field='allergies', value='Bees')
        self.login()
        before = self.counts()
        page = self.client.get(self.url('patient-medical-profile'))
        self.assertContains(page, '<div><dt>Allergies</dt><dd>Bees</dd></div>', html=True)
        self.assertContains(page, 'Tell My Doctor Something Has Changed')
        # Grouping the record must preserve every medical field exactly once.
        displayed_rows = page.context['medical_measurements'] + [
            row for section in page.context['medical_sections'] for row in section['rows']]
        self.assertEqual(displayed_rows, page.context['medical_rows'])
        self.assertContains(page, 'id="medical-information-heading"')

        for removed in ('Save now, come back later', 'Your health and daily life', 'Save my profile', 'name="clinical_context"'):
            self.assertNotContains(page, removed)
        # Nothing the patient posts changes it.
        self.assertEqual(self.client.post(self.url('patient-medical-profile'), {'allergies': 'None'}).status_code, 405)
        self.assertEqual(PatientMedicalProfile.objects.get().answers['allergies'], 'Bees')
        self.assertEqual(before, self.counts())

    def test_medical_information_scopes_other_practice_and_patient(self):
        PatientMedicalProfile.objects.create(company=self.company, patient=self.patient, revision=1, saved_by=self.user,
                                             answers={'medications': 'Alpha private answer'})
        self.login()
        self.assertContains(self.client.get(self.url('patient-medical-profile')), 'Alpha private answer')
        self.login(company=self.beta)
        self.assertNotContains(self.client.get(self.url('patient-medical-profile')), 'Alpha private answer')
        self.login(self.other_user)
        self.assertNotContains(self.client.get(self.url('patient-medical-profile')), 'Alpha private answer')

    def test_updates_show_only_explicitly_visible_owned_events(self):
        self.login()
        self.event('Owned event')
        self.event('Internal clinical note', is_patient_visible=False)
        self.event('Other patient event', patient=self.other_patient)
        self.event('Other practice event', company=self.beta, patient=self.beta_patient)
        response = self.client.get(self.url('patient-updates'))
        self.assertContains(response, 'Owned event')
        for text in ('Internal clinical note', 'Other patient event', 'Other practice event'):
            self.assertNotContains(response, text)

    def test_updates_support_category_sast_dates_and_sort(self):
        self.login()
        midnight = datetime.combine(self.day, time.min, tzinfo=SAST)
        first = self.event('First', occurred_at=midnight, category='message')
        second = self.event('Second', occurred_at=midnight + timedelta(hours=23, minutes=59), category='message')
        self.event('Excluded category', occurred_at=midnight)
        self.event('Excluded previous day', occurred_at=midnight - timedelta(seconds=1), category='message')
        data = {'category': 'message', 'date_from': self.day.isoformat(), 'date_to': self.day.isoformat(), 'sort': 'oldest'}
        response = self.client.get(self.url('patient-updates'), data)
        self.assertEqual([event.pk for event in response.context['events']], [first.pk, second.pk])
        response = self.client.get(self.url('patient-updates'), {**data, 'sort': 'newest'})
        self.assertEqual([event.pk for event in response.context['events']], [second.pk, first.pk])

    def test_invalid_updates_filters_never_broaden_results(self):
        self.login()
        self.event()
        for filters in ({'category': 'private'}, {'sort': 'arbitrary'}, {'date_from': 'invalid'}, {'date_from': '2026-12-01', 'date_to': '2026-01-01'}):
            response = self.client.get(self.url('patient-updates'), filters)
            self.assertTrue(response.context['filter_form'].errors)
            self.assertEqual(response.context['page_obj'].paginator.count, 0)

    def test_updates_pagination_keeps_filters(self):
        self.login()
        for index in range(23):
            self.event(f'Event {index}', category='message')
        response = self.client.get(self.url('patient-updates'), {'category': 'message', 'sort': 'oldest', 'page': 2})
        self.assertEqual(len(response.context['events']), 3)
        self.assertEqual(response.context['page_obj'].number, 2)
        self.assertIn('category=message', response.context['pagination_query'])
        self.assertIn('sort=oldest', response.context['pagination_query'])

    def test_patients_have_no_calendar_download_in_the_app(self):
        # Dr Czech, Nov 2026: Add to calendar is the file attached to the confirmation email (care.test_notifications).
        self.login()
        appointment = self.create_appointment()
        self.assertEqual(self.client.get(f'/patient/appointments/{appointment.pk}/calendar.ics').status_code, 404)

    def calendar(self, appointment):
        from care.calendar_files import patient_calendar_text

        appointment = Appointment.objects.select_related('company').get(pk=appointment.pk)
        return patient_calendar_text(appointment, 'https://app.meridian.test/patient/appointments/')

    def test_patient_calendar_file_is_utc_and_holds_nothing_private(self):
        appointment = self.create_appointment(outcome_notes='Private clinical outcome', video_link='https://example.test/private-zoom')
        text = self.calendar(appointment)
        self.assertIn('DTSTART:' + self.starts_at.astimezone(__import__('datetime').timezone.utc).strftime('%Y%m%dT%H%M%SZ'), text)
        self.assertIn('STATUS:CONFIRMED', text)
        self.assertNotIn('Private clinical outcome', text)
        self.assertNotIn('private-zoom', text)
        self.assertNotIn(self.patient.first_name, text)
        Appointment.objects.filter(pk=appointment.pk).update(status=Appointment.Status.CANCELLED)
        self.assertIn('STATUS:CANCELLED', self.calendar(appointment))

    def test_calendar_file_escapes_injection_and_folds_utf8_safely(self):
        self.company.name = 'Practice; north, south\\east\r\nATTENDEE:mailto:attacker@example.test ' + 'é' * 70
        self.company.save()
        text = self.calendar(self.create_appointment())
        lines = text.split('\r\n')
        self.assertTrue(all(len(line.encode('utf-8')) <= 75 for line in lines))
        self.assertFalse(any(line.startswith('ATTENDEE:') for line in lines))
        unfolded = text.replace('\r\n ', '')
        self.assertIn(r'Practice\; north\, south\\east\nATTENDEE', unfolded)

    def weight(self, day, weight='90.0', **changes):
        values = dict(company=self.company, patient=self.patient, recorded_on=day,
                      weight_kg=weight, recorded_by=self.user)
        values.update(changes)
        return WeightEntry.objects.create(**values)

    def test_progress_chart_contains_only_owned_actual_weights(self):
        self.login()
        day = timezone.localdate()
        self.weight(day - timedelta(days=2), '94.0')
        self.weight(day, '90.0')
        self.weight(day, '130.0', company=self.beta, patient=self.beta_patient)
        self.weight(day, '150.0', patient=self.other_patient)
        response = self.client.get(self.url('patient-progress'))
        chart = response.context['weight_chart']
        self.assertEqual(chart['count'], 2)
        self.assertEqual([str(point['weight']) for point in chart['points']], ['94.00', '90.00'])
        self.assertContains(response, 'weight-chart-description')
        self.assertContains(response, 'Recorded measurements only')

    def test_progress_date_range_filters_chart_history_but_not_overall_summary(self):
        self.login()
        day = timezone.localdate()
        oldest = self.weight(day - timedelta(days=30), '94.0')
        latest = self.weight(day, '90.0')
        response = self.client.get(self.url('patient-progress'), {'date_from': day.isoformat(), 'date_to': day.isoformat()})
        self.assertEqual(response.context['page_obj'].paginator.count, 1)
        self.assertEqual(response.context['weight_chart']['count'], 1)
        self.assertEqual(response.context['first_weight'].pk, oldest.pk)
        self.assertEqual(response.context['latest_weight'].pk, latest.pk)
        self.assertEqual(str(response.context['weight_change']), '-4.00')

    def test_invalid_progress_range_has_no_chart_or_history(self):
        self.login()
        self.weight(timezone.localdate())
        response = self.client.get(self.url('patient-progress'), {'date_from': '2026-12-01', 'date_to': '2026-01-01'})
        self.assertTrue(response.context['weight_filter_form'].errors)
        self.assertIsNone(response.context['weight_chart'])
        self.assertEqual(response.context['page_obj'].paginator.count, 0)

    def test_progress_chart_is_bounded_and_paginated_history_remains_complete(self):
        self.login()
        day = timezone.localdate()
        WeightEntry.objects.bulk_create([
            WeightEntry(company=self.company, patient=self.patient, recorded_on=day - timedelta(days=index), weight_kg='90.00')
            for index in range(305)
        ])
        response = self.client.get(self.url('patient-progress'), {'page': 16, 'date_to': day.isoformat()})
        self.assertEqual(response.context['weight_chart']['count'], 300)
        self.assertTrue(response.context['chart_is_limited'])
        self.assertEqual(response.context['page_obj'].paginator.count, 305)
        self.assertEqual(len(response.context['weights']), 5)
        self.assertIn('date_to=', response.context['pagination_query'])
