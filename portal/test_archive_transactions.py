"""Archived records stay in history and are refused by new transaction selectors and writes."""
from datetime import timedelta
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone

from care.appointment_lifecycle import book_staff_appointment
from care.inventory import receive_stock, set_lead_time, set_safety_stock, set_starting_awc, set_stock_on_hand
from care.messaging import hand_over, post_staff_reply, recipient_choices, start_conversation
from care.models import (Appointment, MedicationDose, MedicationProduct, MessageThread, PatientMessage,
                         StartingPlan, StartingPlanStep, StockMovement, TreatmentAuthorization)
from care.prescriptions import change_prescription, current_prescription, prescription_options
from care.starting_plans import initiate_prescription, offered_plans
from care.treatment import create_authorization
from practices.models import CompanyMembership, Patient
from .inventory_exports import inventory_table
from .operations_forms import ShipmentCreateForm
from .patient_care_forms import PatientBookingForm
from .purchasing_exports import purchasing_table
from .staff_forms import practice_doctors
from .task_forms import TaskEditorForm
from .test_operations import OperationsPortalFixture


class ArchivedTransactionTests(OperationsPortalFixture):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dose = MedicationDose.objects.create(company=cls.company, pen=cls.product, amount_mg='0.25', price='100')
        cls.then_dose = MedicationDose.objects.create(company=cls.company, pen=cls.product, amount_mg='0.5', price='120')
        cls.starting_plan = StartingPlan.objects.create(company=cls.company, medicine=cls.product.name,
            name='Standard start', then_dose=cls.then_dose, default_weeks=24)
        StartingPlanStep.objects.create(company=cls.company, plan=cls.starting_plan, position=1, dose=cls.dose, weeks=4)

    def book(self, **overrides):
        values = dict(company=self.company, patient=self.patient, actor=self.admin, clinician=self.doctor,
            starts_at=(timezone.now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0),
            duration_minutes=15, appointment_type=Appointment.Type.FOLLOW_UP)
        values.update(overrides)
        return book_staff_appointment(**values)

    def authorize(self):
        return create_authorization(company=self.company, patient=self.patient, actor=self.doctor,
            product=self.product, max_dose='Doctor dose', quantity_per_cycle=1, starts_on=self.today,
            expires_on=self.today + timedelta(days=90), review_interval_days=90)

    def conversation(self):
        return start_conversation(patient=self.patient, opened_by=self.admin, subject='Existing history', body='Earlier message')

    def export_rows(self, table, query=''):
        request = SimpleNamespace(user=self.super_admin, GET=QueryDict(query))
        membership = CompanyMembership.objects.get(company=self.company, user=self.super_admin)
        return list(inventory_table(table, request, self.company, membership).rows)

    def test_archived_patient_and_product_are_not_shipment_choices_and_forged_ids_fail(self):
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        MedicationProduct.objects.filter(pk=self.product.pk).update(is_active=False)
        form = ShipmentCreateForm(self.shipment_data(), company=self.company)
        self.assertFalse(form.fields['patient'].queryset.filter(pk=self.patient.pk).exists())
        self.assertFalse(form.fields['product'].queryset.filter(pk=self.product.pk).exists())
        self.assertFalse(form.is_valid())
        self.assertIn('patient', form.errors)
        self.assertIn('product', form.errors)
        self.assertTrue(TreatmentAuthorization.objects.filter(pk=self.auth.pk).exists())
        self.assertTrue(StockMovement.objects.filter(product=self.product).exists())

    def test_stale_patient_objects_cannot_book_or_start_new_treatment(self):
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        before = Appointment.objects.count(), TreatmentAuthorization.objects.count()
        with self.assertRaises(ValidationError):
            self.book()
        with self.assertRaises(PermissionDenied):
            self.authorize()
        self.assertEqual((Appointment.objects.count(), TreatmentAuthorization.objects.count()), before)

    def test_archived_clinician_and_admin_are_removed_from_new_booking_task_and_message_choices(self):
        CompanyMembership.objects.filter(company=self.company, user__in=(self.doctor, self.admin)).update(is_active=False)
        booking = PatientBookingForm(company=self.company, patient=self.patient)
        task = TaskEditorForm(company=self.company)
        self.assertFalse(practice_doctors(self.company).filter(pk=self.doctor.pk).exists())
        self.assertFalse(booking.fields['clinician'].queryset.filter(pk=self.doctor.pk).exists())
        self.assertFalse(task.fields['assigned_to'].queryset.filter(pk__in=(self.doctor.pk, self.admin.pk)).exists())
        self.assertNotIn(self.doctor.pk, [person.pk for person in recipient_choices(self.patient)])
        self.assertNotIn(self.admin.pk, [person.pk for person in recipient_choices(self.patient)])
        forged = TaskEditorForm({'title': 'New task', 'patient': self.patient.pk, 'assigned_to': self.admin.pk,
            'description': '', 'status': 'open', 'priority': 'normal'}, company=self.company)
        self.assertFalse(forged.is_valid())
        self.assertIn('assigned_to', forged.errors)

    def test_stale_staff_objects_cannot_book_prescribe_or_receive_stock_after_archival(self):
        CompanyMembership.objects.filter(company=self.company, user=self.doctor).update(is_active=False)
        with self.assertRaises(ValidationError):
            self.book(actor=self.super_admin)
        with self.assertRaises(PermissionDenied):
            self.authorize()
        CompanyMembership.objects.filter(company=self.company, user=self.admin).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=2, reference='New receipt')

    def test_archived_product_cannot_receive_stock_or_be_selected_for_new_prescription(self):
        MedicationProduct.objects.filter(pk=self.product.pk).update(is_active=False)
        before = StockMovement.objects.count(), TreatmentAuthorization.objects.count()
        with self.assertRaises(ValidationError):
            receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=2, reference='Receipt')
        for service, values in ((set_safety_stock, {'quantity': 3}), (set_lead_time, {'weeks': 2}),
                                (set_starting_awc, {'value': 1}),
                                (set_stock_on_hand, {'quantity': 90, 'reason': 'Count', 'expected_revision': 0})):
            with self.subTest(service=service.__name__), self.assertRaisesMessage(ValidationError, 'Restore an archived product'):
                service(company=self.company, actor=self.super_admin, product=self.product, **values)
        self.assertNotIn(self.dose.pk, [dose.pk for doses in prescription_options(self.company, self.auth).values() for dose in doses])
        with self.assertRaises(ValidationError):
            change_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=self.auth,
                dose=self.dose, weeks=24)
        self.assertEqual((StockMovement.objects.count(), TreatmentAuthorization.objects.count()), before)
        self.assertEqual(current_prescription(self.company, self.patient).pk, self.auth.pk)

    def test_archived_product_leaves_inventory_editors_but_keeps_stock_history(self):
        self.login(self.super_admin)
        page = self.page('inventory')
        row = next(row for row in page.context['modal_rows'] if row['product'].pk == self.product.pk)
        MedicationProduct.objects.filter(pk=self.product.pk).update(is_active=False)
        page = self.page('inventory', **{'on-hand': self.product.pk, 'awc': self.product.pk,
            'safety-stock': self.product.pk, 'lead-time': self.product.pk})
        self.assertNotIn(self.product.pk, [row['product'].pk for row in page.context['modal_rows']])
        self.assertNotIn(self.product.pk, [row['product'].pk for row in page.context['rows']])
        self.assertFalse(page.context['formset'].forms[0].fields['product'].queryset.filter(pk=self.product.pk).exists())
        for endpoint, token_name, values in (
            ('inventory-on-hand', 'stock_context', {'quantity': 90, 'reason': 'Count'}),
            ('inventory-starting-awc', 'awc_context', {'starting_awc': 2}),
            ('inventory-safety-stock', 'safety_stock_context', {'quantity': 3}),
            ('inventory-lead-time', 'lead_time_context', {'weeks': 2}),
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(reverse(f'portal:{endpoint}', args=[self.product.pk]),
                    {'workflow_context': row[token_name], **values})
                self.assertEqual(response.status_code, 404)
        self.assertContains(self.page('inventory-movements'), self.product.name)

    def test_archived_dose_and_starting_plan_are_excluded_even_when_stale_objects_are_posted(self):
        MedicationDose.objects.filter(pk=self.dose.pk).update(is_active=False)
        before = TreatmentAuthorization.objects.count()
        self.assertFalse(offered_plans(self.company))
        with self.assertRaises(ValidationError):
            change_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=self.auth,
                dose=self.dose, weeks=24)
        with self.assertRaises(ValidationError):
            initiate_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=self.auth,
                plan=self.starting_plan, weeks=24)
        MedicationDose.objects.filter(pk=self.dose.pk).update(is_active=True)
        StartingPlan.objects.filter(pk=self.starting_plan.pk).update(is_active=False)
        self.assertFalse(offered_plans(self.company))
        with self.assertRaises(ValidationError):
            initiate_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=self.auth,
                plan=self.starting_plan, weeks=24)
        self.assertEqual(TreatmentAuthorization.objects.count(), before)

    def test_archived_patient_conversations_remain_saved_but_cannot_receive_new_threads_or_replies(self):
        thread = self.conversation()
        before = MessageThread.objects.count(), PatientMessage.objects.count()
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.conversation()
        with self.assertRaises(PermissionDenied):
            post_staff_reply(thread=thread, sender=self.admin, body='New work')
        with self.assertRaises(PermissionDenied):
            hand_over(thread=thread, actor=self.admin, clinician=self.doctor)
        self.assertEqual((MessageThread.objects.count(), PatientMessage.objects.count()), before)
        self.assertTrue(PatientMessage.objects.filter(thread=thread, body='Earlier message').exists())

    def test_archived_staff_cannot_reply_or_add_clinicians_using_old_conversation(self):
        thread = self.conversation()
        before = PatientMessage.objects.count(), thread.participants.count()
        CompanyMembership.objects.filter(company=self.company, user=self.admin).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            post_staff_reply(thread=thread, sender=self.admin, body='Stale reply')
        with self.assertRaises(PermissionDenied):
            hand_over(thread=thread, actor=self.admin, clinician=self.doctor)
        self.assertEqual((PatientMessage.objects.count(), thread.participants.count()), before)

    def test_catalogue_export_defaults_match_active_management_lists_and_explicit_product_archive_filter(self):
        MedicationProduct.objects.filter(pk=self.open_product.pk).update(is_active=False)
        MedicationDose.objects.filter(pk=self.dose.pk).update(is_active=False)
        StartingPlan.objects.filter(pk=self.starting_plan.pk).update(is_active=False)
        self.assertEqual([row[0] for row in self.export_rows('catalogue-products')], [self.product.name])
        self.assertEqual([row[0] for row in self.export_rows('inventory')], [self.product.name])
        self.assertEqual([row[0] for row in self.export_rows('catalogue-products', 'status=hidden')], [self.open_product.name])
        self.assertEqual(len(self.export_rows('catalogue-products', 'status=all')), 2)
        self.assertEqual([row[1] for row in self.export_rows('catalogue-doses')], [self.then_dose.label])
        self.assertEqual(self.export_rows('catalogue-plans'), [])
        request = SimpleNamespace(user=self.super_admin, GET=QueryDict())
        membership = CompanyMembership.objects.get(company=self.company, user=self.super_admin)
        self.assertEqual([row[0] for row in purchasing_table('to-order', request, self.company, membership).rows],
                         [self.product.name])
