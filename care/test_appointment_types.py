"""Appointments are initial consultations or follow-ups only (Dr Czech, 29 Nov 2026)."""

import importlib
from datetime import timedelta

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from care.models import Appointment
from practices.models import Company, Patient


class AppointmentTypeTests(TestCase):
    def test_only_initial_consultations_and_follow_ups(self):
        self.assertEqual(Appointment.Type.choices, [('initial', 'Initial consultation'), ('follow_up', 'Follow-up')])

    def test_migration_makes_six_month_reviews_and_ad_hoc_appointments_follow_ups(self):
        migration = importlib.import_module('care.migrations.0074_appointment_types_initial_and_follow_up')
        company = Company.objects.create(name='Types Practice', slug='types-practice')
        patient = Patient.objects.create(company=company, first_name='Pat', last_name='Types')
        doctor = get_user_model().objects.create_user(email='types-doctor@example.com')
        made = {kind: Appointment.objects.create(company=company, patient=patient, clinician=doctor, appointment_type=kind,
                                                 starts_at=timezone.now() + timedelta(days=n + 1))
                for n, kind in enumerate(('initial', 'follow_up', 'review', 'ad_hoc'))}
        migration.to_follow_ups(django_apps, None)
        self.assertEqual({kind: Appointment.objects.get(pk=appointment.pk).appointment_type for kind, appointment in made.items()},
                         {'initial': 'initial', 'follow_up': 'follow_up', 'review': 'follow_up', 'ad_hoc': 'follow_up'})
