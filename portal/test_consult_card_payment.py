"""The initial-consultation fee paid by card on Peach's form after the screening (4 Dec 2026). The time is held while
they pay; Peach's answer books it, even when the return from Peach comes without the session, or only by webhook; a
declined card books nothing and says why; a time taken meanwhile waits for another, with no second payment. Peach's
HTTP calls are stood in for (care.test_payment_providers.FakePeach)."""

import json
from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care.checkout import HOLD_MINUTES
from care.followups import waiting_calls
from care.models import (
    Appointment, AuditEvent, CallbackRequest, ClinicalTask, ConsentDocument, ConsultCheckout, DoctorWorkingPattern, Lead, Payment, PracticeSettings,
)
from care.test_payment_providers import FakePeach
from practices.models import Company, CompanyMembership, Patient


PASSWORD = 'Checkout-Test-2026!'
EMAIL = 'thandi@checkout.test'
SECRET = '00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff'
PEACH = dict(PAYMENT_PROVIDER='peach', PEACH_API_URL='https://peach.test', PEACH_ENTITY_ID='entity-3ds',
             PEACH_ACCESS_TOKEN='token-3ds', PEACH_RECURRING_ENTITY_ID='entity-3ds', PEACH_RECURRING_ACCESS_TOKEN='token-3ds',
             SITE_URL='https://meridian.test', PAYMENT_WEBHOOK_SECRET=SECRET)
CARD_FORM = (200, {'id': 'CHK1', 'integrity': 'sha384-abc', 'result': {'code': '000.200.100', 'description': 'created checkout'}})
PAID = (200, {'id': 'pay-1', 'result': {'code': '000.100.110', 'description': 'Request successfully processed'}})


@override_settings(DEBUG=True, MULTI_PRACTICE_ENABLED=False, SINGLE_PRACTICE_SLUG='meridian-health', CHECKOUT_TEST_CODE='devtest',
                   **PEACH)
class ConsultCardPaymentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Meridian Health', slug='meridian-health')
        PracticeSettings.objects.create(company=cls.company)
        for kind in (ConsentDocument.Kind.SERVICE, ConsentDocument.Kind.TELEHEALTH):
            ConsentDocument.objects.create(
                company=cls.company, kind=kind, version=f'{kind}-v1', title=f'{kind} notice',
                body=f'Current {kind} notice.', effective_from=timezone.localdate() - timedelta(days=1),
            )
        cls.doctor = get_user_model().objects.create_user(email='doctor@checkout.test', password=PASSWORD,
                                                          first_name='Sam', last_name='Doctor')
        CompanyMembership.objects.create(company=cls.company, user=cls.doctor, role=CompanyMembership.Role.DOCTOR)
        for weekday in range(7):
            DoctorWorkingPattern.objects.create(company=cls.company, clinician=cls.doctor, weekday=weekday,
                                                is_working=True, starts_at=time(9), ends_at=time(12))
        cls.day = timezone.localdate() + timedelta(days=1)
        cls.url = reverse('portal:questionnaire-checkout')

    def submit_enquiry(self, client=None, **changes):
        client = client or self.client
        page = client.get(reverse('portal:questionnaire'))
        data = {
            'practice': self.company.pk, 'submission_token': page.context['form']['submission_token'].value(),
            'first_name': 'Thandi', 'last_name': 'Checkout', 'email': EMAIL, 'phone': '082 000 0000',
            'id_number': '9001015009087', 'height_cm': '168', 'weight_kg': '94', 'age': '34', 'goal_weight_kg': '75',
            'gender': 'female', 'adult': 'yes', 'weight_related_condition': 'no', 'pregnancy': 'no', 'thyroid_history': 'no',
            'pancreatitis': 'no', 'health_context': 'None', 'service_consent': 'on',
        }
        data.update(changes)
        response = client.post(reverse('portal:questionnaire'), data)
        self.assertRedirects(response, reverse('portal:questionnaire-result'), fetch_redirect_response=False)
        return Lead.objects.get(email=data['email'])

    def times(self, client=None):
        return (client or self.client).get(self.url, {'date': self.day.isoformat()})

    def continue_to_payment(self, client=None, slot=0):
        client = client or self.client
        page = self.times(client)
        response = client.post(self.url, {'action': 'pay', 'date': self.day.isoformat(),
                                          'slot': page.context['slots'][slot]['token'], 'discount_code': ''})
        self.assertRedirects(response, reverse('portal:questionnaire-checkout-pay'), fetch_redirect_response=False)
        return page.context['slots'][slot]

    def open_card_form(self, client=None):
        fake = FakePeach(checkouts=CARD_FORM)
        with patch('care.peach.http_call', fake):
            page = (client or self.client).get(reverse('portal:questionnaire-checkout-pay'))
        return page, fake

    def return_url(self, checkout):
        return reverse('portal:questionnaire-checkout-return', args=[checkout.pk, checkout.return_key])

    def done_url(self, checkout):
        return reverse('portal:questionnaire-checkout-done', args=[checkout.pk, checkout.return_key])

    def come_back(self, checkout, answer, client=None):
        """Peach sends them back. A fresh client: the browser may not send the session cookie on the way back."""
        with patch('care.peach.http_call', FakePeach(checkouts_CHK1_payment=answer)):
            return (client or Client()).get(self.return_url(checkout), {'id': 'CHK1', 'resourcePath': '/v1/checkouts/CHK1/payment'})

    def assert_callback_actionable(self, callback):
        callback.refresh_from_db()
        callback.lead.refresh_from_db()
        self.assertEqual((callback.status, callback.task_id, callback.lead.converted_patient_id),
                         (CallbackRequest.Status.OPEN, None, None))
        self.assertTrue(waiting_calls(self.company).filter(pk=callback.pk).exists())
        self.assertFalse(AuditEvent.objects.filter(action='callback.task_raised').exists())

    def assert_callback_booked(self, callback):
        callback.refresh_from_db()
        callback.lead.refresh_from_db()
        self.assertEqual((callback.status, callback.task_id), (CallbackRequest.Status.BOOKED, None))
        self.assertIsNotNone(callback.lead.converted_patient_id)
        self.assertFalse(waiting_calls(self.company).filter(pk=callback.pk).exists())
        self.assertFalse(ClinicalTask.objects.filter(title__contains='Please Call Me').exists())
        self.assertFalse(AuditEvent.objects.filter(action='callback.task_raised').exists())

    def test_a_card_payment_holds_the_time_then_books_and_signs_in(self):
        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.assert_callback_actionable(callback)
        page = self.times()
        self.assertTrue(page.context['card_ready'])
        self.assertTrue(page.context['pay_enabled'])
        self.assertContains(page, 'Continue to Payment')
        self.assertContains(page, 'Peach Payments’ secure form')
        self.assertNotContains(page, 'Online payment is not connected yet')
        self.assertNotContains(page, 'id="checkout-card-number"')

        chosen = self.continue_to_payment()
        checkout = ConsultCheckout.objects.get(lead=lead)
        self.assertEqual((checkout.status, checkout.amount, checkout.clinician, checkout.starts_at, checkout.user, checkout.provider),
                         (ConsultCheckout.Status.PENDING, Decimal('630'), self.doctor, chosen['starts_at'], None, 'peach'))
        self.assertFalse(Patient.objects.exists())
        self.assert_callback_actionable(callback)

        # Another enquiry can't take the time while it's held.
        other = Client()
        self.submit_enquiry(other, email='other@checkout.test', id_number='8001015009087')
        self.assertNotIn(chosen['starts_at'], [slot['starts_at'] for slot in self.times(other).context['slots']])

        # Peach's card form for the fee, sending them back to the screening's own return page.
        form_page, fake = self.open_card_form()
        self.assertContains(form_page, 'https://peach.test/v1/paymentWidgets.js?checkoutId=CHK1')
        self.assertContains(form_page, f'action="https://meridian.test{self.return_url(checkout)}"')
        self.assertContains(form_page, 'Pay R630.00')
        self.assertContains(form_page, 'Choose Another Time')
        sent = fake.calls[0]['form']
        self.assertEqual((sent['amount'], sent['currency'], sent['paymentType'], sent['merchantTransactionId']),
                         ('630.00', 'ZAR', 'DB', f'MHC{checkout.pk:07d}'))
        self.assertNotIn('createRegistration', sent)
        checkout.refresh_from_db()
        self.assertEqual(checkout.provider_reference, 'checkout:CHK1')

        # Back from Peach without the session: Peach is asked, and paid books it here.
        back = self.come_back(checkout, PAID)
        self.assertContains(back, self.done_url(checkout))
        self.assertIn('frame-ancestors', back['Content-Security-Policy'])
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, ConsultCheckout.Status.BOOKED)
        patient = Patient.objects.get(user__email=EMAIL)
        appointment = Appointment.objects.get(patient=patient)
        self.assertEqual((appointment.clinician, appointment.starts_at, appointment.appointment_type),
                         (self.doctor, chosen['starts_at'], Appointment.Type.INITIAL))
        payment = checkout.payment
        self.assertEqual(
            (payment.patient, payment.appointment, payment.status, payment.amount, payment.kind, payment.method,
             payment.provider, payment.provider_reference, payment.checkout),
            (patient, appointment, Payment.Status.PAID, Decimal('630.00'), Payment.Kind.CONSULTATION, Payment.Method.CARD,
             'peach', 'pay-1', True))
        self.assertEqual((payment.invoice.status, payment.invoice.total), ('paid', Decimal('630.00')))
        self.assertEqual(list(payment.invoice.lines.values_list('line_total', flat=True)), [Decimal('630.00')])
        lead.refresh_from_db()
        self.assertEqual(lead.converted_patient, patient)
        self.assert_callback_booked(callback)
        self.assertNotIn('_auth_user_id', self.client.session)

        # Then the browser that paid is signed in and chooses its password, as with the test code.
        response = self.client.get(self.done_url(checkout))
        self.assertRedirects(response, reverse('accounts:password-set'), fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), patient.user_id)
        create = self.client.get(reverse('accounts:password-set'))
        self.assertContains(create, 'Your initial consultation with Sam Doctor is booked')
        self.assertContains(create, 'Your R630.00 payment went through.')

        # Peach may post back instead, with no CSRF token; telling it again changes nothing.
        with patch('care.peach.http_call', FakePeach(checkouts_CHK1_payment=PAID)):
            again = Client(enforce_csrf_checks=True).post(self.return_url(checkout))
        self.assertEqual(again.status_code, 200)
        self.assertEqual((Payment.objects.count(), Appointment.objects.count()), (1, 1))
        self.assert_callback_booked(callback)
        # The address only works with its key.
        self.assertEqual(Client().get(reverse('portal:questionnaire-checkout-return', args=[checkout.pk, 'wrong'])).status_code, 404)

    def test_a_declined_card_books_nothing_and_says_why(self):
        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        chosen = self.continue_to_payment()
        checkout = ConsultCheckout.objects.get(lead=lead)
        self.open_card_form()
        declined = (400, {'id': 'pay-2', 'result': {'code': '800.100.155', 'description': 'transaction declined (amount exceeds credit)'}})
        with self.assertLogs('care.peach', 'WARNING'):
            self.come_back(checkout, declined)
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, ConsultCheckout.Status.FAILED)
        self.assertIn('amount exceeds credit', checkout.failure_reason)
        self.assertFalse(Patient.objects.exists())
        self.assert_callback_actionable(callback)

        response = self.client.get(self.done_url(checkout))
        self.assertRedirects(response, f'{self.url}?date={self.day.isoformat()}', fetch_redirect_response=False)
        retry = self.times()
        self.assertContains(retry, 'The card payment didn’t go through')
        self.assertContains(retry, 'may not have enough funds')
        # The same time stays chosen, to try again.
        self.assertTrue(next(slot for slot in retry.context['slots'] if slot['starts_at'] == chosen['starts_at'])['selected'])
        self.continue_to_payment()
        self.assertEqual(ConsultCheckout.objects.filter(lead=lead).count(), 2)
        self.assert_callback_actionable(callback)

    def test_a_time_taken_while_paying_waits_for_another_with_no_second_payment(self):
        lead = self.submit_enquiry()
        self.assertFalse(CallbackRequest.objects.filter(lead=lead).exists())
        chosen = self.continue_to_payment()
        checkout = ConsultCheckout.objects.get(lead=lead)
        self.open_card_form()
        # The practice books someone else into that time while they pay.
        someone = Patient.objects.create(company=self.company, first_name='Other', last_name='Patient')
        Appointment.objects.create(company=self.company, patient=someone, clinician=self.doctor, starts_at=chosen['starts_at'],
                                   duration_minutes=30, appointment_type=Appointment.Type.FOLLOW_UP)
        with self.assertLogs('care.checkout', 'WARNING'):
            self.come_back(checkout, PAID)
        checkout.refresh_from_db()
        self.assertEqual((checkout.status, checkout.payment), (ConsultCheckout.Status.PAID, None))
        self.assertFalse(Patient.objects.filter(user__email=EMAIL).exists())
        # In case they don't come back: on the Please call list.
        call = CallbackRequest.objects.get(lead=lead, status=CallbackRequest.Status.OPEN)
        self.assert_callback_actionable(call)
        self.assertIn(f'Paid R630.00 by card (MHC{checkout.pk:07d})', call.note)

        self.assertRedirects(self.client.get(self.done_url(checkout)), self.url, fetch_redirect_response=False)
        page = self.times()
        self.assertContains(page, 'Your R630.00 payment went through')
        self.assertContains(page, 'Book This Time')
        self.assertNotContains(page, 'Have a code?')
        self.assertNotIn(chosen['starts_at'], [slot['starts_at'] for slot in page.context['slots']])
        response = self.client.post(self.url, {'action': 'pay', 'date': self.day.isoformat(),
                                               'slot': page.context['slots'][0]['token']})
        self.assertRedirects(response, reverse('accounts:password-set'), fetch_redirect_response=False)
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, ConsultCheckout.Status.BOOKED)
        appointment = Appointment.objects.get(patient__user__email=EMAIL)
        self.assertEqual((appointment.starts_at, checkout.starts_at), (page.context['slots'][0]['starts_at'],) * 2)
        self.assertEqual(list(Payment.objects.filter(patient=appointment.patient).values_list('amount', 'provider_reference')),
                         [(Decimal('630.00'), 'pay-1')])
        self.assert_callback_booked(call)
        self.assertContains(self.client.get(reverse('accounts:password-set')), 'Your R630.00 payment went through.')

    def test_peachs_webhook_books_it_when_they_never_came_back(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.continue_to_payment()
        self.open_card_form()
        checkout = ConsultCheckout.objects.get(lead=lead)
        event = json.dumps({'type': 'PAYMENT', 'payload': {'id': 'pay-9', 'merchantTransactionId': f'MHC{checkout.pk:07d}',
                                                           'result': {'code': '000.000.000'}}}).encode()
        sealed = AESGCM(bytes.fromhex(SECRET)).encrypt(bytes(12), event, None)
        response = Client().post(reverse('portal:payment-webhook', args=['peach']),
                                 data=json.dumps({'encryptedBody': sealed[:-16].hex()}), content_type='application/json',
                                 HTTP_X_INITIALIZATION_VECTOR='00' * 12, HTTP_X_AUTHENTICATION_TAG=sealed[-16:].hex())
        self.assertEqual(response.json(), {'received': 1})
        checkout.refresh_from_db()
        self.assertEqual((checkout.status, checkout.payment.provider_reference), (ConsultCheckout.Status.BOOKED, 'pay-9'))
        self.assertTrue(Appointment.objects.filter(patient__user__email=EMAIL).exists())
        self.assert_callback_booked(callback)

    def test_back_on_the_booking_page_peach_is_asked_again(self):
        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.continue_to_payment()
        self.open_card_form()
        checkout = ConsultCheckout.objects.get(lead=lead)
        # Nothing paid yet: they may still be on the form, so nothing changes.
        with patch('care.peach.http_call', FakePeach(v3_query=(200, {'result': {'code': '000.000.100'}, 'records': []}))):
            self.assertEqual(self.client.get(self.url).status_code, 200)
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, ConsultCheckout.Status.PENDING)
        self.assert_callback_actionable(callback)
        # Paid in the form (its answer never came back): booked, and on to signing in.
        found = {'result': {'code': '000.000.100'}, 'records': [{'id': 'pay-5', 'paymentType': 'DB', 'result': {'code': '000.100.110'}}]}
        with patch('care.peach.http_call', FakePeach(v3_query=(200, found))):
            response = self.client.get(self.url)
        self.assertRedirects(response, self.done_url(checkout), fetch_redirect_response=False)
        checkout.refresh_from_db()
        self.assertEqual((checkout.status, checkout.payment.provider_reference), (ConsultCheckout.Status.BOOKED, 'pay-5'))
        self.assert_callback_booked(callback)

    def test_the_hold_ends_after_its_minutes(self):
        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        chosen = self.continue_to_payment()
        ConsultCheckout.objects.filter(lead=lead).update(created_at=timezone.now() - timedelta(minutes=HOLD_MINUTES + 1))
        self.assertRedirects(self.client.get(reverse('portal:questionnaire-checkout-pay')), self.url, fetch_redirect_response=False)
        other = Client()
        self.submit_enquiry(other, email='other@checkout.test', id_number='8001015009087')
        self.assertIn(chosen['starts_at'], [slot['starts_at'] for slot in self.times(other).context['slots']])
        self.assert_callback_actionable(callback)

    def test_the_test_code_still_books_at_r0_with_no_card(self):
        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.assert_callback_actionable(callback)
        page = self.times()
        fake = FakePeach()
        with patch('care.peach.http_call', fake):
            response = self.client.post(self.url, {'action': 'pay', 'date': self.day.isoformat(),
                                                   'slot': page.context['slots'][0]['token'], 'discount_code': 'devtest'})
        self.assertRedirects(response, reverse('accounts:password-set'), fetch_redirect_response=False)
        self.assertEqual(fake.calls, [])
        self.assertFalse(ConsultCheckout.objects.exists())
        self.assertEqual(Payment.objects.get().provider_reference, 'test-code:devtest')
        self.assert_callback_booked(callback)

    def test_late_paid_but_unbooked_handler_cannot_reopen_a_successfully_booked_callback(self):
        from care.checkout import _ask_for_a_call

        lead = self.submit_enquiry(wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.continue_to_payment()
        stale_checkout = ConsultCheckout.objects.get(lead=lead)
        # Keep both the pre-booking checkout status and its unconverted lead cached,
        # as a losing payment-return worker could after another worker booked it.
        stale_checkout.lead = lead
        self.open_card_form()
        self.come_back(stale_checkout, PAID)
        self.assert_callback_booked(callback)
        self.assertIsNone(stale_checkout.lead.converted_patient_id)
        _ask_for_a_call(stale_checkout, 'This worker saw the old slot as unavailable.')
        self.assert_callback_booked(callback)
        self.assertFalse(CallbackRequest.objects.filter(lead=lead, status=CallbackRequest.Status.OPEN).exists())
        self.assertEqual((Payment.objects.count(), Appointment.objects.count()), (1, 1))

    @override_settings(PEACH_ENTITY_ID='')
    def test_without_peachs_keys_it_is_the_test_code_only(self):
        self.submit_enquiry()
        page = self.times()
        self.assertFalse(page.context['card_ready'])
        self.assertContains(page, 'Online payment is not connected yet')
        self.assertContains(page, 'value="pay" disabled')
