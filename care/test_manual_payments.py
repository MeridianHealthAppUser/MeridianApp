"""Legacy patients' prescriptions and manual payments (care.manual_payments; Dr Czech and James, 10 Dec 2026): one dose to
an end date the doctor picks, parcels that wait on Shipping > Manual Payments until the practice confirms the payment (EFT
or another way), and the card taking over when the patient adds one."""

import re
from datetime import timedelta
from io import BytesIO
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY

from .billing import approve_mandate, parcel_payment, payment_day_for, start_debit_order
from .manual_payments import WAITING, awaiting_payment, confirm_manual_payment, pays_manually, ship_days
from .models import (
    AuditEvent, DebitMandate, DeliveryAddress, MedicationDose, MedicationProduct, Payment, PracticeSettings, Shipment,
    SubscriptionCycle, TreatmentAuthorization,
)
from .operations import lock_reasons, prepare_shipment, prepare_week
from .parcels import first_shipping_day
from .prescriptions import PAID_PAST_END, PAST_END, change_prescription, renew_prescription
from .review_automation import run_daily_review_tasks
from .treatment import enroll_local_subscription

WEEK = timedelta(weeks=1)


@override_settings(MULTI_PRACTICE_ENABLED=True, PAYMENT_PROVIDER='sandbox')
class ManualPaymentFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.company = Company.objects.create(name='EFT Practice', slug='eft-practice')
        cls.doctor = users.create_user(email='eft-doctor@example.test', first_name='Joshua', last_name='Czech')
        cls.admin = users.create_user(email='eft-admin@example.test', first_name='Jackie', last_name='Holton')
        CompanyMembership.objects.create(company=cls.company, user=cls.doctor, role='doctor', clinician_type='doctor')
        CompanyMembership.objects.create(company=cls.company, user=cls.admin, role='practice_admin')
        PracticeSettings.objects.create(company=cls.company, doctors_ship=False)
        pen = MedicationProduct.objects.create(company=cls.company, name='Tirzepatide', strength='5 mg', price='100.00',
                                               category=MedicationProduct.Category.WEIGHT_MANAGEMENT)
        cls.dose = MedicationDose.objects.create(company=cls.company, pen=pen, amount_mg='5', pens_per_dispatch=4,
                                                 dispatch_weeks=4, billing_weeks=4, price='3295')
        cls.patient = Patient.objects.create(company=cls.company, first_name='Lerato', last_name='Dlamini', is_legacy=True,
                                             contact_email='lerato@example.test', assigned_doctor=cls.doctor)
        cls.newcomer = Patient.objects.create(company=cls.company, first_name='Sam', last_name='Newman',
                                              user=users.create_user(email='sam@example.test'), assigned_doctor=cls.doctor)
        for person in (cls.patient, cls.newcomer):
            DeliveryAddress.objects.create(company=cls.company, patient=person, street='1 Long Street', suburb='Gardens',
                                           city='Cape Town', province='WC', postal_code='8001', phone='082 555 0114')

    def setUp(self):
        self.today = timezone.localdate()
        self.first_pens = first_shipping_day(self.today, self.company)

    def prescribe(self, patient=None, *, weeks=12):
        return change_prescription(company=self.company, patient=patient or self.patient, actor=self.doctor, current=None,
                                   dose=self.dose, ends_on=self.first_pens + weeks * WEEK)

    def parcels(self, patient=None):
        return list(Shipment.objects.filter(patient=patient or self.patient).exclude(
            status=Shipment.Status.CANCELLED).order_by('scheduled_for'))

    def login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session.save()


class EndDateTests(ManualPaymentFixture):
    def test_a_single_dose_runs_to_the_end_date_the_doctor_picks(self):
        prescription = change_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=None,
                                           dose=self.dose, ends_on=self.first_pens + 13 * WEEK + timedelta(days=2))
        self.assertEqual((prescription.starts_on, prescription.expires_on), (self.today, self.first_pens + 13 * WEEK + timedelta(days=2)))
        self.assertIn('13 weeks and 2 days, valid to', prescription.log_text)
        # A parcel every 4 weeks from the first pens, while the prescription runs.
        self.assertEqual([parcel.scheduled_for for parcel in self.parcels()],
                         [self.first_pens + weeks * WEEK for weeks in (0, 4, 8, 12)])

    def test_the_end_date_is_a_week_to_a_year_after_the_first_pens(self):
        for ends_on, message in ((self.first_pens + timedelta(days=6), 'at least a week after the first pens'),
                                 (self.first_pens + 52 * WEEK + timedelta(days=1), 'within a year of the first pens')):
            with self.subTest(ends_on=ends_on), self.assertRaisesMessage(ValidationError, message):
                change_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=None,
                                    dose=self.dose, ends_on=ends_on)
        self.assertFalse(TreatmentAuthorization.objects.exists())

    def test_renewing_to_an_end_date_carries_on_from_where_it_ends(self):
        current = self.prescribe(weeks=8)
        renewal = renew_prescription(company=self.company, patient=self.patient, actor=self.doctor, current=current,
                                     ends_on=current.expires_on + 10 * WEEK)
        self.assertEqual(renewal.expires_on, current.expires_on + 10 * WEEK)
        self.assertIn('renewed for 10 weeks:', renewal.log_text)

    def test_a_legacy_record_leads_with_single_dose_and_asks_for_an_end_date(self):
        self.login(self.doctor)
        page = self.client.get(reverse('portal:patient-detail', args=[self.patient.pk])).content.decode()
        # The Current Prescription card's buttons (the Weight card above it has Log Weight in its own).
        actions = re.search(r'id="record-prescription".*?<div class="record-card__actions">(.*?)</div>', page, re.S).group(1)
        self.assertLess(actions.index('Prescribe Single Dose'), actions.index('Start Dosage Plan'))
        self.assertRegex(actions, r'console-button--primary" href="[^"]*prescription=change[^>]*>Prescribe Single Dose')
        self.assertRegex(actions, r'console-button--secondary" href="[^"]*prescription=initiate[^>]*>Start Dosage Plan')
        self.assertIn('name="ends_on"', page)
        self.assertIn(f'min="{(self.first_pens + WEEK):%Y-%m-%d}"', page)
        # Anyone else's record keeps the weeks.
        page = self.client.get(reverse('portal:patient-detail', args=[self.newcomer.pk])).content.decode()
        self.assertNotIn('name="ends_on"', page)
        self.assertIn('name="weeks"', page)

    def test_the_dialog_saves_an_end_date_for_a_legacy_patient(self):
        self.login(self.doctor)
        page = self.client.get(reverse('portal:patient-detail', args=[self.patient.pk])).content.decode()
        token = re.search(r'data-change-form>.*?name="workflow_context" value="([^"]+)"', page, re.S).group(1)
        ends_on = self.first_pens + 20 * WEEK
        response = self.client.post(reverse('portal:patient-prescription-change', args=[self.patient.pk]), {
            'workflow_context': token, 'current': '', 'medicine': self.dose.medicine, 'dose': self.dose.pk,
            'ends_on': ends_on.isoformat()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TreatmentAuthorization.objects.get(patient=self.patient).expires_on, ends_on)


class ManualPaymentParcelTests(ManualPaymentFixture):
    def test_a_legacy_patients_parcels_wait_for_their_payment_and_anyone_elses_dont(self):
        self.prescribe()
        self.prescribe(self.newcomer)
        waiting = awaiting_payment(Shipment.objects.all())
        self.assertEqual({parcel.patient_id for parcel in waiting}, {self.patient.pk})
        self.assertEqual(waiting.count(), 3)
        first = self.parcels()[0]
        self.assertEqual(parcel_payment(first), ('unpaid', 'Waiting for their payment'))
        # Not marked ready, alone or with the week, and never locked.
        with self.assertRaisesMessage(ValidationError, WAITING):
            prepare_shipment(shipment=first, actor=self.admin)
        week = first.scheduled_for - timedelta(days=(first.scheduled_for.weekday() - 1) % 7)
        ready, left = prepare_week(company=self.company, actor=self.admin, week_start=week)
        self.assertIn(first.pk, [parcel.pk for parcel in left])
        self.assertIn(WAITING, lock_reasons(first))

    def test_confirming_the_payment_puts_the_parcel_on_its_day(self):
        self.prescribe()
        first = self.parcels()[0]
        # Paid by is EFT, cash, a card machine or other: never a debit order.
        with self.assertRaisesMessage(ValidationError, 'Choose how it was paid.'):
            confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'),
                                   method=Payment.Method.DEBICHECK)
        self.assertFalse(Payment.objects.exists())
        payment, moved = confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'),
                                                reference='LERATO DEC')
        self.assertIsNone(moved)
        self.assertEqual((payment.method, payment.amount, payment.provider_reference, payment.shipment_id, payment.recorded_by),
                         (Payment.Method.EFT, Decimal('3295'), 'LERATO DEC', first.pk, self.admin))
        self.assertEqual(parcel_payment(first)[0], 'paid')
        self.assertNotIn(first.pk, awaiting_payment(Shipment.objects.all()).values_list('pk', flat=True))
        self.assertEqual(lock_reasons(first), [])
        prepare_shipment(shipment=first, actor=self.admin)
        # Confirmed already: not again.
        with self.assertRaisesMessage(ValidationError, 'isn’t waiting for a payment any more'):
            confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'))

    def test_another_day_moves_the_parcels_after_it_but_never_the_end(self):
        prescription = self.prescribe()
        first, *later = self.parcels()
        day = first.scheduled_for + 2 * WEEK
        self.assertIn(day, ship_days(first))
        _, moved = confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'), ship_on=day)
        self.assertEqual((moved['weeks'], moved['parcels'], moved['dropped']), (2, len(later), []))
        self.assertEqual([parcel.scheduled_for for parcel in self.parcels()],
                         [day] + [parcel.scheduled_for + 2 * WEEK for parcel in later])
        prescription.refresh_from_db()
        self.assertEqual(prescription.expires_on, self.first_pens + 12 * WEEK)

    def test_paid_late_the_parcels_that_would_go_after_the_end_are_dropped(self):
        """James, 12 Dec 2026: nothing ships after the prescription's end, and the end never moves."""
        prescription = self.prescribe()
        first, second, third = self.parcels()
        # No shipping day after the end is offered.
        self.assertEqual(max(ship_days(first)), self.first_pens + 7 * WEEK)
        self.assertEqual(max(ship_days(third)), self.first_pens + 12 * WEEK)
        _, moved = confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'),
                                          ship_on=self.first_pens + 6 * WEEK)
        self.assertEqual(moved['dropped'], [third.scheduled_for + 6 * WEEK])
        self.assertEqual([parcel.scheduled_for for parcel in self.parcels()], [self.first_pens + 6 * WEEK, self.first_pens + 10 * WEEK])
        third.refresh_from_db()
        self.assertEqual(third.status, Shipment.Status.CANCELLED)
        self.assertTrue(third.hold_reason.startswith(PAST_END))
        self.assertNotIn(third.pk, awaiting_payment(Shipment.objects.all()).values_list('pk', flat=True))
        prescription.refresh_from_db()
        self.assertEqual(prescription.expires_on, self.first_pens + 12 * WEEK)

    def test_a_parcel_already_paid_for_is_held_not_dropped(self):
        prescription = self.prescribe()
        first, *later = self.parcels()
        confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'))
        # Its day then passed without it going out (held for an address, say), and the prescription has ended.
        TreatmentAuthorization.objects.filter(pk=prescription.pk).update(expires_on=self.today - timedelta(days=1))
        for _ in range(2):  # The next morning's run changes nothing more.
            stats = run_daily_review_tasks(self.company)
        first.refresh_from_db()
        self.assertEqual(first.status, Shipment.Status.HELD)
        self.assertTrue(first.hold_reason.startswith(PAID_PAST_END))
        self.assertIn('A doctor must renew it, or refund the patient.', first.hold_reason)
        self.assertEqual(stats['parcels_dropped'], 0)
        self.assertEqual(self.parcels(), [first])
        self.assertEqual(AuditEvent.objects.filter(action='shipment.paid_past_end').count(), 1)
        self.assertEqual(AuditEvent.objects.filter(action='shipment.dropped_past_end').count(), len(later))

    def test_once_the_prescription_has_ended_no_payment_is_confirmed_and_the_0500_check_drops_it(self):
        prescription = self.prescribe()
        first, *later = self.parcels()
        # Its last day passed before anyone paid.
        TreatmentAuthorization.objects.filter(pk=prescription.pk).update(expires_on=self.today - timedelta(days=1))
        first.refresh_from_db()
        self.assertEqual(ship_days(first), [])
        with self.assertRaisesMessage(ValidationError, 'so this parcel can’t go out any more. A doctor must renew it first.'):
            confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'))
        self.assertFalse(Payment.objects.exists())
        self.login(self.admin)
        page = self.client.get(reverse('portal:ops-manual-payments'))
        self.assertContains(page, f'Too late: the prescription ends {self.today - timedelta(days=1):%a, %-d %b}, before it could go out.')
        self.assertNotContains(page, f'action="{reverse("portal:ops-manual-payment-confirm", args=[first.pk])}"')
        stats = run_daily_review_tasks(self.company)
        self.assertEqual(stats['parcels_dropped'], 3)
        self.assertEqual(self.parcels(), [])
        self.assertFalse(awaiting_payment(Shipment.objects.all()).exists())
        self.assertEqual(AuditEvent.objects.filter(action='shipment.dropped_past_end').count(), 3)

    def test_only_a_shipping_day_offered_can_be_picked(self):
        self.prescribe()
        first = self.parcels()[0]
        with self.assertRaisesMessage(ValidationError, 'Choose one of the shipping days offered.'):
            confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'),
                        ship_on=first.scheduled_for + timedelta(days=1))
        self.assertFalse(Payment.objects.exists())

    def test_a_card_takes_over_from_the_first_parcel_the_practice_wasnt_paid_for(self):
        user = get_user_model().objects.create_user(email='lerato@example.test')
        Patient.objects.filter(pk=self.patient.pk).update(user=user)
        self.patient.refresh_from_db()
        prescription = self.prescribe()
        first, second, _ = self.parcels()
        confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'))
        plan = enroll_local_subscription(company=self.company, patient=self.patient, actor=user, authorization=prescription,
                                         confirm=True)
        self.assertTrue(pays_manually(self.patient))  # No card saved yet.
        mandate, _ = start_debit_order(subscription=plan, actor=user)
        approve_mandate(mandate=mandate, account_label='Card ···4242', actor=user)
        self.assertFalse(pays_manually(self.patient))
        self.assertFalse(awaiting_payment(Shipment.objects.all()).exists())
        plan.refresh_from_db()
        # The first card payment is a week before the second parcel, which it pays for; nothing is taken for the first.
        self.assertEqual(plan.next_debit_on, max(self.today, payment_day_for(second.scheduled_for)))
        if plan.next_debit_on > self.today:
            self.assertFalse(SubscriptionCycle.objects.exists())
        else:
            self.assertEqual(SubscriptionCycle.objects.get().starts_on, second.scheduled_for)
        # The course stays where it is: the first manual payment started it.
        prescription.refresh_from_db()
        self.assertEqual(prescription.expires_on, self.first_pens + 12 * WEEK)
        self.assertEqual(DebitMandate.objects.get().status, DebitMandate.Status.ACTIVE)


class ManualPaymentPageTests(ManualPaymentFixture):
    def test_the_manual_payments_list_has_one_row_per_patient_and_weekly_shipping_leaves_them_off(self):
        self.prescribe()
        self.prescribe(self.newcomer)
        self.login(self.admin)
        page = self.client.get(reverse('portal:ops-manual-payments'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Lerato Dlamini')
        self.assertNotContains(page, 'Sam Newman')
        self.assertContains(page, '2 more planned')
        self.assertContains(page, 'R3295')
        self.assertContains(page, 'Manual Payments')
        self.assertContains(page, f'<a href="{reverse("portal:ops-manual-payments")}" class="is-active" '
                                  'aria-current="page">Waiting for Payment</a>')
        self.assertContains(page, f'<a href="{reverse("portal:ops-manual-payments-confirmed")}">Confirmed</a>')
        first = self.parcels()[0]
        week = self.client.get(reverse('portal:ops-shipping'), {'week': first.scheduled_for.isoformat(), 'shipping_step': 'all'})
        self.assertEqual({parcel.patient_id for parcel in week.context['shipments']}, {self.newcomer.pk})
        # Nor are their pens ordered for the week, nor are they in its spreadsheet.
        self.assertEqual(week.context['week_order']['drafts'], 1)
        sheet = self.client.get(reverse('portal:ops-table-export', args=['shipping']),
                                {'week': first.scheduled_for.isoformat(), 'shipping_step': 'all'})
        rows = [row for row in load_workbook(BytesIO(b''.join(sheet.streaming_content))).active.iter_rows(values_only=True)]
        names = ' '.join(str(cell) for row in rows for cell in row if cell)
        self.assertIn('Sam Newman', names)
        self.assertNotIn('Lerato Dlamini', names)

    def test_confirm_manual_payment_from_the_list(self):
        self.prescribe()
        first = self.parcels()[0]
        self.login(self.admin)
        page = self.client.get(reverse('portal:ops-manual-payments')).content.decode()
        token = re.search(rf'action="{reverse("portal:ops-manual-payment-confirm", args=[first.pk])}">.*?name="workflow_context" '
                          r'value="([^"]+)"', page, re.S).group(1)
        response = self.client.post(reverse('portal:ops-manual-payment-confirm', args=[first.pk]), {
            'workflow_context': token, 'amount': '3295', 'method': 'cash', 'reference': '',
            'ship_on': first.scheduled_for.isoformat()}, follow=True)
        self.assertContains(response, 'Payment of R3 295.00 (Cash) confirmed for Lerato Dlamini.')
        # The payment is on the Confirmed sub-tab (James, 10 Dec 2026), not under the list.
        self.assertNotContains(response, 'Confirmed in the Last 30 Days')
        confirmed = self.client.get(reverse('portal:ops-manual-payments-confirmed'))
        self.assertContains(confirmed, 'Confirmed in the Last 30 Days')
        self.assertContains(confirmed, '<td data-label="Paid by">Cash</td>', html=True)
        self.assertContains(confirmed, f'<a href="{reverse("portal:ops-manual-payments-confirmed")}" class="is-active" '
                                       'aria-current="page">Confirmed</a>')
        self.assertContains(self.client.get(reverse('portal:ops-manual-payments-confirmed'), {'q': 'Newman'}),
                            'No payments confirmed in the last 30 days match “Newman”.')
        self.assertTrue(Payment.objects.filter(shipment=first, method=Payment.Method.CASH).exists())
        week = self.client.get(reverse('portal:ops-shipping'), {'week': first.scheduled_for.isoformat(), 'shipping_step': 'all'})
        self.assertEqual([parcel.pk for parcel in week.context['shipments']], [first.pk])
        self.assertEqual(week.context['shipments'][0].payment_state, 'paid')

    def test_a_mistake_reopens_the_dialog_with_what_went_wrong(self):
        self.prescribe()
        first = self.parcels()[0]
        self.login(self.admin)
        page = self.client.get(reverse('portal:ops-manual-payments')).content.decode()
        token = re.search(rf'action="{reverse("portal:ops-manual-payment-confirm", args=[first.pk])}">.*?name="workflow_context" '
                          r'value="([^"]+)"', page, re.S).group(1)
        response = self.client.post(reverse('portal:ops-manual-payment-confirm', args=[first.pk]), {
            'workflow_context': token, 'amount': '0', 'ship_on': first.scheduled_for.isoformat()})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, f'id="payment-{first.pk}" aria-labelledby="payment-{first.pk}-title" open', status_code=400)
        self.assertFalse(Payment.objects.exists())

    def test_a_joined_legacy_patient_reads_that_they_pay_the_practice_until_they_add_a_card(self):
        from practices.services import ACTIVE_PATIENT_COMPANY_SESSION_KEY

        user = get_user_model().objects.create_user(email='lerato@example.test')
        Patient.objects.filter(pk=self.patient.pk).update(user=user)
        self.prescribe()
        self.client.force_login(user)
        session = self.client.session
        session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = self.company.pk
        session.save()
        page = self.client.get(reverse('portal:patient-treatment'), follow=True)
        self.assertContains(page, 'You pay the practice directly, as before')
        self.assertContains(page, 'Pay by Card Instead')
        self.assertNotContains(page, 'starting today')

    def test_doctors_dont_have_the_manual_payments_list(self):
        self.login(self.doctor)
        self.assertEqual(self.client.get(reverse('portal:ops-manual-payments')).status_code, 403)
        self.assertEqual(self.client.get(reverse('portal:ops-manual-payments-confirmed')).status_code, 403)
