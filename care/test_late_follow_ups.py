"""A follow-up the patient cancels, or asks to move, less than 24 hours before it uses that month's follow-up, and
another one that month is charged (James, 3 Dec 2026). The practice cancelling or moving it doesn't count."""

from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from care.appointment_lifecycle import change_appointment_status, reschedule_appointment
from care.models import Appointment, AuditEvent, LateFollowUpChange, PatientEvent, PatientSubscription
from care.patient_care import book_patient_appointment, patient_follow_up_notice, staff_follow_up_warning
from care.test_appointment_lifecycle import AppointmentLifecycleFixture
from practices.services import ACTIVE_COMPANY_SESSION_KEY, ACTIVE_PATIENT_COMPANY_SESSION_KEY


class LateFollowUpChangeTests(AppointmentLifecycleFixture):
    def setUp(self):
        super().setUp()
        PatientSubscription.objects.create(company=self.company, patient=self.patient, plan_name='Care plan')
        self.day = timezone.localtime(self.starts_at).date()
        self.month = f'{timezone.localtime(self.starts_at):%B}'
        self.late = self.starts_at - timedelta(hours=2)  # "Now", for a change less than 24 hours before.
        self.early = self.starts_at - timedelta(days=2)

    def follow_up(self, **overrides):
        return self.appointment(**{'appointment_type': Appointment.Type.FOLLOW_UP, 'duration_minutes': 15, **overrides})

    def cancel(self, appointment, actor, *, now, patient_portal=False):
        with patch('django.utils.timezone.now', return_value=now):
            return change_appointment_status(appointment=appointment, actor=actor, status='cancelled', confirm=True,
                                             expected_updated=appointment.updated_at.isoformat(), reason='Something came up',
                                             patient_portal=patient_portal)

    def move(self, appointment, *, now, **kwargs):
        appointment.refresh_from_db()
        with patch('django.utils.timezone.now', return_value=now):
            return reschedule_appointment(appointment=appointment, actor=self.admin, starts_at=self.starts_at + timedelta(hours=1),
                                          expected_updated=appointment.updated_at.isoformat(), **kwargs)

    def login(self, user, client=None):
        client = client or self.client
        client.force_login(user)
        session = client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = self.company.pk
        session.save()

    def test_a_patients_late_cancellation_uses_that_months_follow_up(self):
        follow_up = self.follow_up()
        self.cancel(follow_up, self.patient_user, now=self.late, patient_portal=True)

        late = LateFollowUpChange.objects.get()
        self.assertEqual((late.appointment, late.kind, late.starts_at, late.recorded_by, late.patient),
                         (follow_up, LateFollowUpChange.Kind.CANCELLED, self.starts_at, self.patient_user, self.patient))
        notice = patient_follow_up_notice(self.patient, self.day)
        self.assertIn(f'was cancelled less than 24 hours before it, so it counts as your {self.month} follow-up.', notice)
        self.assertIn(f'Another follow-up in {self.month} is charged: message the practice', notice)
        # The patient can't book another follow-up that month themselves.
        with self.assertRaisesMessage(ValidationError, 'so it counts as your'):
            book_patient_appointment(company=self.company, patient=self.patient, actor=self.patient_user, clinician_id=self.doctor.pk,
                                     starts_at=self.starts_at + timedelta(hours=3), appointment_type=Appointment.Type.FOLLOW_UP)
        # Staff are told, and can still book one.
        warning = staff_follow_up_warning(self.patient, self.day)
        self.assertIn('Alpha Patient cancelled their follow-up on', warning)
        self.assertIn(f'counts as their {self.month} follow-up and another one that month is charged. You can still book this one.', warning)
        # Next month is untouched.
        self.assertEqual(patient_follow_up_notice(self.patient, (self.day.replace(day=1) + timedelta(days=32))), '')
        # The record says why.
        event = PatientEvent.objects.filter(patient=self.patient, title='Appointment cancelled').latest('pk')
        self.assertIn(f'Something came up. Cancelled by the patient less than 24 hours before it, so it counts as the {self.month} '
                      'follow-up', event.detail)
        audit = AuditEvent.objects.filter(action='appointment.status_changed', target_id=str(follow_up.pk)).latest('pk')
        self.assertTrue(audit.metadata['late_follow_up'])

    def test_cancelling_in_time_by_the_practice_or_an_initial_consultation_doesnt_count(self):
        # The patient with at least 24 hours' notice.
        self.cancel(self.follow_up(), self.patient_user, now=self.early, patient_portal=True)
        # The practice, late: a practice administrator, and the booked doctor.
        self.cancel(self.follow_up(), self.admin, now=self.late)
        self.cancel(self.follow_up(), self.doctor, now=self.late)
        # The patient's own initial consultation, late: it has its own fee, not the month's follow-up.
        self.cancel(self.appointment(appointment_type=Appointment.Type.INITIAL), self.patient_user, now=self.late, patient_portal=True)

        self.assertFalse(LateFollowUpChange.objects.exists())
        self.assertEqual(patient_follow_up_notice(self.patient, self.day), '')
        self.assertEqual(staff_follow_up_warning(self.patient, self.day), '')

    def test_staff_moving_a_follow_up_less_than_24_hours_before_say_who_asked(self):
        follow_up = self.follow_up()
        with self.assertRaisesMessage(ValidationError, 'say who asked for the change'):
            self.move(follow_up, now=self.late)
        # The practice needed it: nothing counts.
        self.move(follow_up, now=self.late, asked_by_patient=False)
        self.assertFalse(LateFollowUpChange.objects.exists())
        self.assertEqual(AuditEvent.objects.filter(action='appointment.time_changed').latest('pk').metadata['asked_by'], 'practice')
        # The patient asked: the month's follow-up is used, at the time it was.
        follow_up.refresh_from_db()
        moved_from = follow_up.starts_at
        with patch('django.utils.timezone.now', return_value=self.late):
            reschedule_appointment(appointment=follow_up, actor=self.admin, starts_at=self.starts_at + timedelta(hours=2),
                                   expected_updated=follow_up.updated_at.isoformat(), asked_by_patient=True)
        late = LateFollowUpChange.objects.get()
        self.assertEqual((late.kind, late.starts_at, late.recorded_by), (LateFollowUpChange.Kind.MOVED, moved_from, self.admin))
        self.assertEqual(AuditEvent.objects.filter(action='appointment.time_changed').latest('pk').metadata['asked_by'], 'patient')
        self.assertIn('Moved at the patient’s request less than 24 hours before it',
                      PatientEvent.objects.filter(patient=self.patient, title='Appointment moved').latest('pk').detail)
        # It still counts if the moved one is later cancelled in good time.
        follow_up.refresh_from_db()
        self.cancel(follow_up, self.patient_user, now=self.early, patient_portal=True)
        self.assertIn('was moved at your request less than 24 hours before it', patient_follow_up_notice(self.patient, self.day))
        self.assertIn('Alpha Patient asked to move their follow-up on', staff_follow_up_warning(self.patient, self.day))

    def test_moving_in_good_time_or_changing_only_the_length_needs_no_answer(self):
        follow_up = self.follow_up()
        self.move(follow_up, now=self.early)
        follow_up.refresh_from_db()
        with patch('django.utils.timezone.now', return_value=follow_up.starts_at - timedelta(hours=2)):
            reschedule_appointment(appointment=follow_up, actor=self.admin, starts_at=follow_up.starts_at, duration_minutes=30,
                                   expected_updated=follow_up.updated_at.isoformat())
        self.assertFalse(LateFollowUpChange.objects.exists())

    def test_edit_appointment_asks_who_asked_only_less_than_24_hours_before_a_follow_up(self):
        follow_up = self.follow_up()
        self.login(self.admin)
        detail = reverse('portal:appointment-detail', args=[follow_up.pk])
        self.assertNotContains(self.client.get(detail), 'Who asked for this change?')
        with patch('django.utils.timezone.now', return_value=self.late):
            page = self.client.get(detail)
            self.assertContains(page, 'Who asked for this change?')
            self.assertContains(page, f'The patient: it counts as their {self.month} follow-up, and another one that month is charged')
            new = timezone.localtime(self.starts_at + timedelta(hours=1))
            data = {'workflow_context': page.context['time_context'], 'date': new.date().isoformat(), 'time': f'{new:%H:%M}'}
            response = self.client.post(reverse('portal:appointment-change-time', args=[follow_up.pk]), data)
            self.assertContains(response, 'Say who asked for this change.', status_code=400)
            response = self.client.post(reverse('portal:appointment-change-time', args=[follow_up.pk]), {**data, 'asked_by': 'patient'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(LateFollowUpChange.objects.get().kind, LateFollowUpChange.Kind.MOVED)
        # An initial consultation never asks.
        initial = self.appointment(appointment_type=Appointment.Type.INITIAL, starts_at=self.starts_at + timedelta(hours=4))
        with patch('django.utils.timezone.now', return_value=self.late):
            self.assertNotContains(self.client.get(reverse('portal:appointment-detail', args=[initial.pk])), 'Who asked for this change?')

    def test_the_patients_dialogs_say_what_a_late_change_to_a_follow_up_costs(self):
        self.follow_up()
        self.appointment(appointment_type=Appointment.Type.INITIAL, starts_at=self.starts_at + timedelta(hours=4))
        self.login(self.patient_user)
        with patch('django.utils.timezone.now', return_value=self.late):
            page = self.client.get(reverse('portal:patient-appointments'))
        self.assertContains(page, f'Your follow-up is in less than 24 hours, so if you cancel now it counts as your {self.month} '
                                  f'follow-up, and another follow-up in {self.month} is charged.')
        self.assertContains(page, 'Your follow-up is in less than 24 hours, so if you change it now it counts as your')
        # The initial consultation keeps its own wording.
        self.assertContains(page, 'so if you cancel now it will be billed in full and not refunded.')
