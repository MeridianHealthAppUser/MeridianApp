"""Archives retain history and reject unfinished work within the selected practice."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from care.models import (
    AdministrativeFollowUp, Appointment, AuditEvent, ClinicalEncounter, ClinicalNote, ClinicalTask,
    CompoundingRecord, DebitMandate, DosePriceChange, HelpRequest, Invoice, LabRequest, MedicationDose,
    MedicationProduct, PatientDataRequest, PatientSubscription, Payment, PharmacyOrder, PharmacyOrderItem,
    PurchaseOrder, PurchaseOrderItem, Shipment, ShipmentItem, StartingPlan, StartingPlanStep, StockMovement,
    SubscriptionCycle, TreatmentAuthorization,
)
from .archiving import ARCHIVE_KINDS, archive_blockers, archive_queryset, restore_blockers, set_record_archived
from .models import Company, CompanyMembership, Patient


@override_settings(MULTI_PRACTICE_ENABLED=True)
class ArchivingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.company = Company.objects.create(name='Archive Alpha', slug='archive-alpha')
        cls.beta = Company.objects.create(name='Archive Beta', slug='archive-beta')
        users = get_user_model().objects
        cls.actor = users.create_user('archive-super@example.test')
        cls.doctor = users.create_user('archive-doctor@example.test')
        cls.admin = users.create_user('archive-admin@example.test')
        cls.patient_user = users.create_user('archive-patient@example.test')
        cls.super_membership = CompanyMembership.objects.create(company=cls.company, user=cls.actor,
            role=CompanyMembership.Role.SUPER_ADMIN, clinician_type=CompanyMembership.ClinicianType.DOCTOR)
        cls.doctor_membership = CompanyMembership.objects.create(company=cls.company, user=cls.doctor,
            role=CompanyMembership.Role.DOCTOR)
        cls.admin_membership = CompanyMembership.objects.create(company=cls.company, user=cls.admin,
            role=CompanyMembership.Role.PRACTICE_ADMIN)
        cls.patient = Patient.objects.create(company=cls.company, user=cls.patient_user,
            first_name='Archive', last_name='Patient', assigned_doctor=cls.doctor)
        cls.beta_patient = Patient.objects.create(company=cls.beta, first_name='Private', last_name='Patient')
        cls.product = MedicationProduct.objects.create(company=cls.company, name='Archive medicine', price=100)
        cls.beta_product = MedicationProduct.objects.create(company=cls.beta, name='Other medicine', price=200)
        cls.dose = MedicationDose.objects.create(company=cls.company, pen=cls.product, amount_mg=Decimal('0.25'), price=100)
        cls.final_dose = MedicationDose.objects.create(company=cls.company, pen=cls.product,
                                                       amount_mg=Decimal('0.5'), price=150)
        cls.plan = StartingPlan.objects.create(company=cls.company, medicine=cls.product.name,
                                               name='Archive plan', then_dose=cls.final_dose)
        cls.step = StartingPlanStep.objects.create(company=cls.company, plan=cls.plan,
                                                    position=1, dose=cls.dose, weeks=4)

    def set_archived(self, kind='patients', record=None, archived=True, **extra):
        return set_record_archived(company=self.company, actor=self.actor, kind=kind,
                                   record=record or self.patient, archived=archived, **extra)

    def reasons(self, kind='patients', record=None):
        return archive_blockers(self.company, kind, record or self.patient)

    def authorization(self, **extra):
        values = dict(company=self.company, patient=self.patient, product=self.product, dose=self.dose,
            prescribed_by=self.doctor, max_dose='0.25 mg weekly', starts_on=self.today-timedelta(days=60),
            expires_on=self.today-timedelta(days=30), status=TreatmentAuthorization.Status.EXPIRED)
        values.update(extra)
        return TreatmentAuthorization.objects.create(**values)

    def subscription(self, **extra):
        values = dict(company=self.company, patient=self.patient, authorization=self.authorization(),
                      plan_name='Historical treatment', status=PatientSubscription.Status.CANCELLED)
        values.update(extra)
        return PatientSubscription.objects.create(**values)

    def cycle(self, **extra):
        values = dict(company=self.company, patient=self.patient, subscription=self.subscription(),
            cycle_number=1, starts_on=self.today-timedelta(days=60), ends_on=self.today-timedelta(days=33),
            due_on=self.today-timedelta(days=60), amount=100, status=SubscriptionCycle.Status.PAID)
        values.update(extra)
        return SubscriptionCycle.objects.create(**values)

    def shipment(self, **extra):
        values = dict(company=self.company, patient=self.patient, scheduled_for=self.today,
                      status=Shipment.Status.DELIVERED)
        values.update(extra)
        return Shipment.objects.create(**values)

    def test_querysets_include_active_and_archived_scoped_records_but_never_super_admins(self):
        self.assertEqual(set(ARCHIVE_KINDS), {'patients', 'products', 'doses', 'plans', 'doctors', 'practice-admins'})
        self.assertEqual(list(archive_queryset(self.company, 'patients')), [self.patient])
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        self.assertEqual(list(archive_queryset(self.company, 'patients').values_list('pk', flat=True)), [self.patient.pk])
        self.assertEqual(list(archive_queryset(self.company, 'doctors')), [self.doctor_membership])
        self.assertEqual(list(archive_queryset(self.company, 'practice-admins')), [self.admin_membership])
        for kind in ('unknown', None):
            with self.subTest(kind=kind), self.assertRaises(ValidationError):
                archive_queryset(self.company, kind)

    def test_archive_restore_and_noop_are_audited_without_changing_identity(self):
        initial = self.patient.updated_at
        archived = self.set_archived(expected_updated_at=initial.isoformat())
        self.assertFalse(archived.is_active)
        self.assertEqual((archived.pk, archived.user_id, archived.assigned_doctor_id),
                         (self.patient.pk, self.patient_user.pk, self.doctor.pk))
        no_op = self.set_archived(expected_updated_at=archived.updated_at)
        self.assertEqual(no_op.updated_at, archived.updated_at)
        restored = self.set_archived(archived=False, expected_updated_at=archived.updated_at.isoformat())
        self.assertTrue(restored.is_active)
        audits = list(AuditEvent.objects.filter(action__in=('record.archived', 'record.restored')).order_by('pk'))
        self.assertEqual([audit.action for audit in audits], ['record.archived', 'record.restored'])
        self.assertEqual([audit.metadata for audit in audits], [
            {'kind': 'patients', 'previous_active': True, 'is_active': False},
            {'kind': 'patients', 'previous_active': False, 'is_active': True}])
        self.assertTrue(all(audit.actor_id == self.actor.pk and audit.target_id == str(self.patient.pk) for audit in audits))

    def test_current_super_admin_permission_is_rechecked_and_cross_practice_records_rejected(self):
        for actor in (self.admin, self.doctor, self.patient_user):
            with self.subTest(actor=actor.pk), self.assertRaises(PermissionDenied):
                set_record_archived(company=self.company, actor=actor, kind='patients', record=self.patient, archived=True)
        with self.assertRaises(ValidationError):
            self.set_archived(record=self.beta_patient)
        with self.assertRaises(ValidationError):
            self.set_archived(record=self.product)
        with self.assertRaises(ValidationError):
            self.set_archived('doctors', self.super_membership)
        with self.assertRaises(ValidationError):
            self.set_archived('practice-admins', self.doctor_membership)
        CompanyMembership.objects.filter(pk=self.super_membership.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.set_archived()
        self.patient.refresh_from_db()
        self.assertTrue(self.patient.is_active)
        self.assertFalse(AuditEvent.objects.filter(action='record.archived').exists())

    def test_disabled_practice_or_globally_disabled_actor_cannot_archive(self):
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.set_archived()
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=True)
        Company.objects.filter(pk=self.company.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.set_archived()

    def test_stale_version_and_non_boolean_archive_flag_are_rejected(self):
        original = self.patient.updated_at.isoformat()
        self.patient.phone = '0123456789'
        self.patient.save()
        with self.assertRaisesMessage(ValidationError, 'changed in another tab'):
            self.set_archived(expected_updated_at=original)
        for archived in ('false', 1, 0, None):
            with self.subTest(archived=archived), self.assertRaises(ValidationError):
                self.set_archived(archived=archived)
        self.patient.refresh_from_db()
        self.assertTrue(self.patient.is_active)

    def test_all_non_cancelled_subscription_states_block_patients_even_when_prescription_expired(self):
        subscription = self.subscription()
        for status in (PatientSubscription.Status.ACTIVE, PatientSubscription.Status.PAYMENT_RETRY,
                       PatientSubscription.Status.PAUSED):
            subscription.status = status
            subscription.save()
            with self.subTest(status=status):
                self.assertTrue(any('subscriptions' in reason for reason in self.reasons()))
                with self.assertRaises(ValidationError):
                    self.set_archived()
        subscription.status = PatientSubscription.Status.CANCELLED
        subscription.save()
        self.assertEqual(self.reasons(), [])

    def test_pending_failed_and_current_or_future_paid_cycles_block_but_ended_cycles_do_not(self):
        cycle = self.cycle()
        for status in (SubscriptionCycle.Status.PENDING, SubscriptionCycle.Status.FAILED):
            cycle.status = status
            cycle.save()
            with self.subTest(status=status):
                self.assertTrue(any('billing periods' in reason for reason in self.reasons()))
        cycle.status = SubscriptionCycle.Status.PAID
        for starts, ends, blocked in ((self.today-timedelta(days=27), self.today, True),
                                      (self.today+timedelta(days=5), self.today+timedelta(days=32), True),
                                      (self.today-timedelta(days=27), None, True),
                                      (self.today-timedelta(days=28), None, False),
                                      (self.today-timedelta(days=40), self.today-timedelta(days=1), False)):
            cycle.starts_on, cycle.ends_on = starts, ends
            cycle.save()
            with self.subTest(starts=starts, ends=ends):
                self.assertEqual(any('paid billing' in reason for reason in self.reasons()), blocked)

    def test_pending_payments_unpaid_invoices_and_payment_approvals_block(self):
        invoice = Invoice.objects.create(company=self.company, patient=self.patient, invoice_number='ARCHIVE-1',
            due_on=self.today, subtotal=100, total=100, status=Invoice.Status.ISSUED)
        payment = Payment.objects.create(company=self.company, patient=self.patient, invoice=invoice,
                                         due_on=self.today, amount=100, status=Payment.Status.PENDING)
        mandate = DebitMandate.objects.create(company=self.company, patient=self.patient,
            amount=100, provider='sandbox', status=DebitMandate.Status.PENDING)
        reasons = self.reasons()
        for text in ('pending payments', 'unpaid invoices', 'payment approvals'):
            self.assertTrue(any(text in reason for reason in reasons))
        invoice.status, payment.status, mandate.status = Invoice.Status.PAID, Payment.Status.FAILED, DebitMandate.Status.CANCELLED
        invoice.save()
        payment.save()
        mandate.save()
        self.assertEqual(self.reasons(), [])  # A failed historical attempt alone is not an open debt.

    def test_open_shipments_and_nonempty_baskets_block_but_completed_orders_and_empty_baskets_do_not(self):
        parcel = self.shipment(status=Shipment.Status.DISPATCHED)
        order = PharmacyOrder.objects.create(company=self.company, patient=self.patient)
        self.assertTrue(any('shipments' in reason for reason in self.reasons()))
        parcel.status = Shipment.Status.DELIVERED
        parcel.save()
        self.assertEqual(self.reasons(), [])
        PharmacyOrderItem.objects.create(company=self.company, order=order, product=self.product,
                                         unit_price=100, product_name=self.product.name)
        self.assertTrue(any('pharmacy requests' in reason for reason in self.reasons()))
        order.status, order.shipment = PharmacyOrder.Status.ACCEPTED, parcel
        order.save()
        self.assertEqual(self.reasons(), [])

    def test_future_and_in_progress_bookings_block_while_historical_and_cancelled_bookings_do_not(self):
        now = timezone.now()
        appointment = Appointment.objects.create(company=self.company, patient=self.patient,
            clinician=self.doctor, starts_at=now+timedelta(days=1))
        self.assertTrue(any('booked appointments' in reason for reason in self.reasons()))
        appointment.starts_at = now-timedelta(minutes=5)
        appointment.save()
        self.assertTrue(any('booked appointments' in reason for reason in self.reasons()))
        appointment.starts_at = now-timedelta(days=1)
        appointment.save()
        self.assertEqual(self.reasons(), [])
        appointment.starts_at, appointment.status = now+timedelta(days=1), Appointment.Status.CANCELLED
        appointment.save()
        self.assertEqual(self.reasons(), [])

    def test_unfinished_clinical_tasks_tests_prescriptions_and_requests_block_patients(self):
        encounter = ClinicalEncounter.objects.create(company=self.company, patient=self.patient, clinician=self.doctor)
        lab = LabRequest.objects.create(company=self.company, patient=self.patient, requested_by=self.doctor,
                                         panel_name='Review tests')
        task = ClinicalTask.objects.create(company=self.company, patient=self.patient, assigned_to=self.doctor,
                                            title='Complete review')
        auth = self.authorization(status=TreatmentAuthorization.Status.ACTIVE, expires_on=self.today+timedelta(days=10))
        compound = CompoundingRecord.objects.create(company=self.company, patient=self.patient,
            authorization=auth, clinician=self.doctor)
        help_request = HelpRequest.objects.create(company=self.company, patient=self.patient, reason='Please help')
        data_request = PatientDataRequest.objects.create(company=self.company, patient=self.patient,
            kind=PatientDataRequest.Kind.ACCESS, description='A copy', submission_key=uuid4())
        reasons = self.reasons()
        for text in ('consultations', 'blood tests', 'open tasks', 'prescriptions', 'compounding', 'help requests',
                     'information requests'):
            self.assertTrue(any(text in reason for reason in reasons), text)
        for obj, status in ((encounter, ClinicalEncounter.Status.SIGNED), (lab, LabRequest.Status.REVIEWED),
                            (task, ClinicalTask.Status.DONE), (auth, TreatmentAuthorization.Status.CANCELLED),
                            (compound, CompoundingRecord.Status.CANCELLED), (help_request, HelpRequest.Status.RESOLVED),
                            (data_request, PatientDataRequest.Status.RESOLVED)):
            obj.status = status
            obj.save()
        self.assertEqual(self.reasons(), [])

    def test_historical_records_remain_exactly_intact_across_archive_and_restore(self):
        cycle = self.cycle()
        parcel = self.shipment(subscription=cycle.subscription)
        ShipmentItem.objects.create(company=self.company, shipment=parcel, product=self.product, dose='0.25', quantity=1)
        ClinicalNote.objects.create(company=self.company, patient=self.patient, author=self.doctor, body='Retained clinical note')
        ClinicalEncounter.objects.create(company=self.company, patient=self.patient, clinician=self.doctor,
                                         status=ClinicalEncounter.Status.SIGNED)
        LabRequest.objects.create(company=self.company, patient=self.patient, requested_by=self.doctor,
                                   panel_name='Historical panel', status=LabRequest.Status.REVIEWED)
        ClinicalTask.objects.create(company=self.company, patient=self.patient, assigned_to=self.doctor,
                                     title='Completed task', status=ClinicalTask.Status.DONE)
        models = (TreatmentAuthorization, PatientSubscription, SubscriptionCycle, Shipment, ShipmentItem,
                  ClinicalNote, ClinicalEncounter, LabRequest, ClinicalTask)
        before = {model: list(model.objects.order_by('pk').values()) for model in models}
        self.assertFalse(self.set_archived().is_active)
        self.assertTrue(self.set_archived(archived=False).is_active)
        self.assertEqual({model: list(model.objects.order_by('pk').values()) for model in models}, before)

    def test_product_requires_no_active_doses_and_zero_stock_including_negative_balances(self):
        self.assertTrue(any('active doses' in reason for reason in self.reasons('products', self.product)))
        MedicationDose.objects.filter(company=self.company).update(is_active=False)
        movement = StockMovement.objects.create(company=self.company, product=self.product, actor=self.actor, quantity=-2)
        self.assertTrue(any('currently -2' in reason for reason in self.reasons('products', self.product)))
        StockMovement.objects.create(company=self.company, product=self.product, actor=self.actor, quantity=2)
        self.assertEqual(self.reasons('products', self.product), [])
        self.assertFalse(self.set_archived('products', self.product).is_active)
        movement.refresh_from_db()
        self.assertEqual(movement.quantity, -2)

    def test_product_open_purchase_orders_pharmacy_requests_and_shipments_block(self):
        MedicationDose.objects.filter(company=self.company).update(is_active=False)
        purchase = PurchaseOrder.objects.create(company=self.company, number=1, submission_key=uuid4(), created_by=self.actor)
        line = PurchaseOrderItem.objects.create(company=self.company, purchase_order=purchase, product=self.product,
            quantity=5, product_name=self.product.name, category=self.product.category)
        parcel = self.shipment(status=Shipment.Status.HELD)
        ShipmentItem.objects.create(company=self.company, shipment=parcel, product=self.product, dose='0.25', quantity=1)
        order = PharmacyOrder.objects.create(company=self.company, patient=self.patient, status=PharmacyOrder.Status.SUBMITTED)
        PharmacyOrderItem.objects.create(company=self.company, order=order, product=self.product,
                                         unit_price=100, product_name=self.product.name)
        for text in ('purchase orders', 'open shipments', 'pharmacy requests'):
            self.assertTrue(any(text in reason for reason in self.reasons('products', self.product)), text)
        line.quantity_received = 5
        line.save()
        parcel.status, order.status = Shipment.Status.CANCELLED, PharmacyOrder.Status.CANCELLED
        parcel.save()
        order.save()
        self.assertEqual(self.reasons('products', self.product), [])

    def test_doses_require_no_active_plan_or_scheduled_price_change(self):
        self.assertTrue(any('active starting plans' in reason for reason in self.reasons('doses', self.dose)))
        self.set_archived('plans', self.plan)
        price = DosePriceChange.objects.create(company=self.company, dose=self.dose, price=120,
            effective_on=self.today+timedelta(days=1), created_by=self.actor)
        self.assertTrue(any('price changes' in reason for reason in self.reasons('doses', self.dose)))
        price.cancelled_at = timezone.now()
        price.save()
        self.assertFalse(self.set_archived('doses', self.dose).is_active)

    def test_current_prescriptions_and_paused_subscriptions_block_product_and_dose(self):
        self.set_archived('plans', self.plan)
        MedicationDose.objects.filter(company=self.company).update(is_active=False)
        auth = self.authorization(status=TreatmentAuthorization.Status.ACTIVE, expires_on=self.today+timedelta(days=10))
        for kind, record in (('products', self.product), ('doses', self.dose)):
            with self.subTest(kind=kind):
                self.assertTrue(any('prescriptions' in reason for reason in self.reasons(kind, record)))
        auth.status = TreatmentAuthorization.Status.EXPIRED
        auth.save()
        subscription = self.subscription(authorization=auth, status=PatientSubscription.Status.PAUSED)
        for kind, record in (('products', self.product), ('doses', self.dose)):
            with self.subTest(kind=kind):
                self.assertTrue(any('subscriptions' in reason for reason in self.reasons(kind, record)))
        subscription.status = PatientSubscription.Status.CANCELLED
        subscription.save()
        self.assertEqual(self.reasons('products', self.product), [])
        self.assertEqual(self.reasons('doses', self.dose), [])

    def test_paid_period_blocks_catalogue_even_after_subscription_cancelled(self):
        self.set_archived('plans', self.plan)
        MedicationDose.objects.filter(company=self.company).update(is_active=False)
        self.cycle(starts_on=self.today, ends_on=self.today+timedelta(days=27))
        for kind, record in (('products', self.product), ('doses', self.dose)):
            self.assertTrue(any('paid billing' in reason for reason in self.reasons(kind, record)))

    def test_starting_plan_uses_its_own_initiation_audit_and_does_not_block_for_shared_dose_alone(self):
        auth = self.authorization(status=TreatmentAuthorization.Status.ACTIVE, expires_on=self.today+timedelta(days=10),
                                   plan_key=uuid4(), plan_step=1)
        self.assertEqual(self.reasons('plans', self.plan), [])
        AuditEvent.objects.create(company=self.company, actor=self.doctor, patient=self.patient,
            action='prescription.initiated', target_type='care.treatmentauthorization', target_id=str(auth.pk),
            metadata={'starting_plan_id': self.plan.pk, 'steps': [auth.pk]})
        self.assertTrue(any('prescriptions' in reason for reason in self.reasons('plans', self.plan)))
        auth.status = TreatmentAuthorization.Status.CANCELLED
        auth.save()
        self.assertEqual(self.reasons('plans', self.plan), [])

    def test_future_plan_step_stays_protected_by_subscription_on_first_step(self):
        key = uuid4()
        first = self.authorization(plan_key=key, plan_step=1)
        self.authorization(dose=self.final_dose, plan_key=key, plan_step=2)
        self.subscription(authorization=first, status=PatientSubscription.Status.PAUSED)
        self.set_archived('plans', self.plan)
        self.assertTrue(any('subscriptions' in reason for reason in self.reasons('doses', self.final_dose)))

    def test_doctor_must_transfer_active_patients_prescriptions_bookings_and_unfinished_work(self):
        auth = self.authorization(status=TreatmentAuthorization.Status.PAUSED, expires_on=self.today+timedelta(days=10))
        appointment = Appointment.objects.create(company=self.company, patient=self.patient, clinician=self.doctor,
                                                  starts_at=timezone.now()+timedelta(days=1))
        task = ClinicalTask.objects.create(company=self.company, assigned_to=self.doctor, title='General task')
        reasons = self.reasons('doctors', self.doctor_membership)
        for text in ('active patients', 'prescriptions', 'booked appointments', 'open tasks'):
            self.assertTrue(any(text in reason for reason in reasons), text)
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        auth.status, appointment.status, task.status = TreatmentAuthorization.Status.EXPIRED, Appointment.Status.COMPLETED, ClinicalTask.Status.DONE
        auth.save()
        appointment.save()
        task.save()
        self.assertFalse(self.set_archived('doctors', self.doctor_membership).is_active)
        self.doctor.refresh_from_db()
        self.assertTrue(self.doctor.is_active)  # The global identity is preserved.

    def test_practice_admin_open_tasks_and_assigned_followups_block_but_authored_history_does_not(self):
        subscription = self.subscription()
        followup = AdministrativeFollowUp.objects.create(company=self.company, subscription=subscription,
            author=self.admin, assigned_to=self.admin, note='Call patient', submission_key=uuid4())
        task = ClinicalTask.objects.create(company=self.company, assigned_to=self.admin,
                                            created_by=self.admin, title='Administrative work')
        self.assertEqual(len(self.reasons('practice-admins', self.admin_membership)), 2)
        followup.status, task.status = AdministrativeFollowUp.Status.DONE, ClinicalTask.Status.CANCELLED
        followup.save()
        task.save()
        self.assertFalse(self.set_archived('practice-admins', self.admin_membership).is_active)

    def test_restore_staff_requires_active_global_account_and_patient_requires_restored_assigned_clinician(self):
        self.set_archived()
        self.set_archived('doctors', self.doctor_membership)
        with self.assertRaisesMessage(ValidationError, 'assigned clinician'):
            self.set_archived(archived=False)
        get_user_model().objects.filter(pk=self.doctor.pk).update(is_active=False)
        with self.assertRaisesMessage(ValidationError, 'globally inactive'):
            self.set_archived('doctors', self.doctor_membership, archived=False)
        get_user_model().objects.filter(pk=self.doctor.pk).update(is_active=True)
        self.assertTrue(self.set_archived('doctors', self.doctor_membership, archived=False).is_active)
        self.assertTrue(self.set_archived(archived=False).is_active)

    def test_restore_catalogue_in_dependency_order_and_validate_plan_steps(self):
        self.set_archived('plans', self.plan)
        self.set_archived('doses', self.dose)
        self.set_archived('doses', self.final_dose)
        self.set_archived('products', self.product)
        with self.assertRaisesMessage(ValidationError, 'product before'):
            self.set_archived('doses', self.dose, archived=False)
        with self.assertRaisesMessage(ValidationError, 'doses and products'):
            self.set_archived('plans', self.plan, archived=False)
        self.set_archived('products', self.product, archived=False)
        self.set_archived('doses', self.dose, archived=False)
        self.set_archived('doses', self.final_dose, archived=False)
        self.assertTrue(self.set_archived('plans', self.plan, archived=False).is_active)

    def test_restore_dose_rejects_active_replacement_even_when_it_uses_another_pen(self):
        self.set_archived('plans', self.plan)
        self.set_archived('doses', self.dose)
        pen = MedicationProduct.objects.create(company=self.company, name=self.product.name,
                                                strength='Replacement pen', price=120)
        replacement = MedicationDose.objects.create(company=self.company, pen=pen,
            amount_mg=self.dose.amount_mg, frequency=self.dose.frequency, price=120)
        self.assertTrue(any('same amount and frequency' in reason
            for reason in restore_blockers(self.company, 'doses', self.dose)))
        with self.assertRaisesMessage(ValidationError, 'replacement dose'):
            self.set_archived('doses', self.dose, archived=False)
        self.set_archived('doses', replacement)
        self.assertTrue(self.set_archived('doses', self.dose, archived=False).is_active)

    def test_public_restore_blockers_are_scoped_and_detect_invalid_plan_steps(self):
        with self.assertRaises(ValidationError):
            restore_blockers(self.company, 'patients', self.beta_patient)
        self.set_archived('plans', self.plan)
        StartingPlanStep.objects.filter(pk=self.step.pk).update(company=self.beta)
        self.assertTrue(any('step must belong' in reason for reason in restore_blockers(self.company, 'plans', self.plan)))
        with self.assertRaises(ValidationError):
            self.set_archived('plans', self.plan, archived=False)

    def test_doctor_unsigned_consultations_unreviewed_labs_and_compounding_block_even_without_assigned_patients(self):
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        auth = self.authorization()
        encounter = ClinicalEncounter.objects.create(company=self.company, patient=self.patient, clinician=self.doctor)
        lab = LabRequest.objects.create(company=self.company, patient=self.patient,
            requested_by=self.doctor, panel_name='Unfinished doctor review')
        compound = CompoundingRecord.objects.create(company=self.company, patient=self.patient,
            authorization=auth, clinician=self.doctor)
        for text in ('consultations', 'blood tests', 'compounding'):
            self.assertTrue(any(text in reason for reason in self.reasons('doctors', self.doctor_membership)), text)
        for obj, status in ((encounter, ClinicalEncounter.Status.SIGNED), (lab, LabRequest.Status.REVIEWED),
                            (compound, CompoundingRecord.Status.CANCELLED)):
            obj.status = status
            obj.save()
        self.assertEqual(self.reasons('doctors', self.doctor_membership), [])

    def test_starting_plan_paid_cycles_and_shipments_block_after_the_prescriptions_end(self):
        auth = self.authorization(plan_key=uuid4(), plan_step=1)
        AuditEvent.objects.create(company=self.company, actor=self.doctor, patient=self.patient,
            action='prescription.initiated', target_type='care.treatmentauthorization', target_id=str(auth.pk),
            metadata={'starting_plan_id': self.plan.pk, 'steps': [auth.pk]})
        subscription = self.subscription(authorization=auth)
        cycle = self.cycle(subscription=subscription, starts_on=self.today, ends_on=self.today+timedelta(days=27))
        parcel = self.shipment(subscription=subscription, authorization=auth, status=Shipment.Status.DISPATCHED)
        reasons = self.reasons('plans', self.plan)
        self.assertTrue(any('paid billing' in reason for reason in reasons))
        self.assertTrue(any('open shipments' in reason for reason in reasons))
        cycle.ends_on = self.today-timedelta(days=1)
        cycle.save()
        parcel.status = Shipment.Status.DELIVERED
        parcel.save()
        self.assertEqual(self.reasons('plans', self.plan), [])

    def test_other_practice_unfinished_work_cannot_block_this_patient_or_staff(self):
        PatientSubscription.objects.create(company=self.beta, patient=self.beta_patient,
            plan_name='Other practice', status=PatientSubscription.Status.ACTIVE)
        ClinicalTask.objects.create(company=self.beta, assigned_to=self.admin, title='Other practice task')
        Appointment.objects.create(company=self.beta, patient=self.beta_patient, clinician=self.doctor,
                                     starts_at=timezone.now()+timedelta(days=1))
        self.assertEqual(self.reasons(), [])
        self.assertEqual(self.reasons('practice-admins', self.admin_membership), [])
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        self.assertEqual(self.reasons('doctors', self.doctor_membership), [])

    def test_archive_checks_current_work_and_rolls_back_if_audit_cannot_be_saved(self):
        with patch('practices.archiving.record_audit', side_effect=RuntimeError('Audit unavailable')):
            with self.assertRaisesMessage(RuntimeError, 'Audit unavailable'):
                self.set_archived()
        self.patient.refresh_from_db()
        self.assertTrue(self.patient.is_active)
        self.assertFalse(AuditEvent.objects.filter(action='record.archived').exists())
        self.subscription(status=PatientSubscription.Status.PAUSED)
        with self.assertRaises(ValidationError):
            self.set_archived(expected_updated_at=self.patient.updated_at.isoformat())
        self.patient.refresh_from_db()
        self.assertTrue(self.patient.is_active)
