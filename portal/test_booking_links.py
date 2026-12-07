"""Send Booking Link & Confirm Call, from Please Call Me (James, 6 Dec 2026).

The lead is emailed a link to the booking step of their screening. The link carries their id and a signature; opened in
any browser it shows the calendar, the times and payment, and booking makes them a patient from their answers.
"""

import re
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from django.core import mail
from django.test import Client
from django.urls import reverse

from care.booking_links import BOOKING_LINK_DAYS, booking_link_token
from care.models import AuditEvent, CallbackRequest, EmailDelivery, Lead
from portal.intake_views import LEAD_KEY

from .test_please_call_tasks import CallTaskFixture


class BookingLinkTests(CallTaskFixture):
    def asked(self, **changes):
        lead = self.submit_enquiry(Client(), wants_call='yes', **changes)
        return lead, CallbackRequest.objects.get(lead=lead)

    def leads_item(self, client, callback):
        page = client.get(reverse('portal:staff-leads'))
        return page, next(item for item in page.context['call_page'] if item.pk == callback.pk)

    def confirm(self, client, item, action, note=''):
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(reverse('portal:callback-called', args=[item.pk]),
                               {'workflow_context': item.called_context, 'note': note, 'action': action})

    def link_in(self, message):
        return re.search(r'https?://\S+/screening/book/\S+/', message.body).group(0)

    def test_the_link_is_emailed_and_books_the_lead_as_a_patient_in_another_browser(self):
        lead, callback = self.asked()
        staff = self.staff(self.admin)
        page, item = self.leads_item(staff, callback)
        self.assertIsNone(item.booking_link_problem)
        self.assertContains(page, 'Send Booking Link &amp; Confirm Call')
        self.assertContains(page, 'Confirm Call Only')
        response = self.confirm(staff, item, 'send_link', note='Explained the prices.')
        self.assertRedirects(response, f"{reverse('portal:staff-leads')}#please-call-heading", fetch_redirect_response=False)
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.staff_note, callback.called_by_id),
                         (CallbackRequest.Status.CALLED, 'Explained the prices.', self.admin.pk))
        self.assertTrue(AuditEvent.objects.get(action='callback.called').metadata['booking_link'])
        # One email to the lead, logged against them.
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual((message.to, message.subject), (['thandi@calls.test'], 'Book Your Meridian Health Consultation'))
        self.assertIn('Thank you for allowing us to follow up regarding Meridian Health. Please find a link below to become '
                      'a patient.', message.body)
        delivery = EmailDelivery.objects.get(lead=lead)
        self.assertEqual((delivery.kind, delivery.status, delivery.recipient_email), ('booking_link', 'sent', 'thandi@calls.test'))
        link = self.link_in(message)
        self.assertIn(f'/screening/book/{lead.pk}/', link)
        follow = staff.get(reverse('portal:staff-leads'))
        self.assertContains(follow, 'A booking link is on its way to thandi@calls.test.')
        self.assertNotIn(callback, follow.context['call_page'].object_list)
        # Their phone, not the browser that did the screening: the booking step, then booked as a patient.
        phone = Client()
        response = phone.get(urlsplit(link).path)
        self.assertRedirects(response, reverse('portal:questionnaire-checkout'), fetch_redirect_response=False)
        self.assertEqual(phone.session[LEAD_KEY], lead.pk)
        checkout = phone.get(reverse('portal:questionnaire-checkout'), {'date': self.day.isoformat()})
        self.assertContains(checkout, 'Thandi')
        self.assertTrue(checkout.context['slots'])
        self.book(phone)
        lead.refresh_from_db()
        self.assertIsNotNone(lead.converted_patient_id)
        self.assertEqual(lead.converted_patient.user.email, 'thandi@calls.test')
        # Booked, the link sends them to sign in.
        again = Client().get(reverse('portal:questionnaire-booking-link', args=[lead.pk, booking_link_token(lead)]))
        self.assertRedirects(again, reverse('accounts:login'), fetch_redirect_response=False)

    def test_wrong_changed_or_expired_links_dont_open_anyones_screening(self):
        lead, _ = self.asked()
        other, _ = self.asked(email='other@calls.test')
        token = booking_link_token(lead)
        for lead_id, value in ((other.pk, token), (lead.pk, token[:-2] + 'xx'), (lead.pk, 'nonsense'), (999999, token)):
            with self.subTest(lead_id=lead_id, token=value):
                client = Client()
                response = client.get(reverse('portal:questionnaire-booking-link', args=[lead_id, value]))
                self.assertEqual(response.status_code, 404)
                self.assertContains(response, 'This Booking Link Isn’t Valid', status_code=404)
                self.assertNotIn(LEAD_KEY, client.session)
        # Their address was corrected since: the old link goes nowhere.
        Lead.objects.filter(pk=lead.pk).update(email='thandi.new@calls.test')
        self.assertEqual(Client().get(reverse('portal:questionnaire-booking-link', args=[lead.pk, token])).status_code, 404)
        lead.refresh_from_db()
        with patch('django.core.signing.time.time', return_value=time.time() - (BOOKING_LINK_DAYS + 1) * 86400):
            old = booking_link_token(lead)
        client = Client()
        response = client.get(reverse('portal:questionnaire-booking-link', args=[lead.pk, old]))
        self.assertContains(response, 'This Booking Link Has Expired', status_code=410)
        self.assertNotIn(LEAD_KEY, client.session)

    def test_a_lead_who_failed_the_screening_is_confirmed_without_a_link(self):
        lead, callback = self.asked(email='failed@calls.test', weight_kg='60')
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.DECLINED)
        staff = self.staff(self.super_admin)
        page, item = self.leads_item(staff, callback)
        self.assertIn('didn’t pass the screening', item.booking_link_problem)
        self.assertNotContains(page, 'Send Booking Link &amp; Confirm Call')
        self.assertContains(page, 'didn’t pass the screening')
        # A forced send changes nothing and says why.
        response = self.confirm(staff, item, 'send_link')
        callback.refresh_from_db()
        self.assertEqual(callback.status, CallbackRequest.Status.OPEN)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(staff.get(response.url), 'didn’t pass the screening')
        self.confirm(staff, item, 'called', note='Explained why.')
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.staff_note), (CallbackRequest.Status.CALLED, 'Explained why.'))
        self.assertEqual(len(mail.outbox), 0)

    def test_confirm_call_only_sends_nothing(self):
        lead, callback = self.asked()
        staff = self.staff(self.admin)
        _, item = self.leads_item(staff, callback)
        self.confirm(staff, item, 'called')
        callback.refresh_from_db()
        self.assertEqual(callback.status, CallbackRequest.Status.CALLED)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EmailDelivery.objects.filter(lead=lead).exists())
        self.assertFalse(AuditEvent.objects.get(action='callback.called').metadata['booking_link'])

    def test_the_overviews_offer_the_link_and_come_back(self):
        lead, callback = self.asked()
        staff = self.staff(self.super_admin)
        for name in ('portal:desktop-dashboard', 'portal:mobile-dashboard'):
            with self.subTest(page=name):
                page = staff.get(reverse(name))
                self.assertContains(page, 'Send Booking Link &amp; Confirm Call')
                self.assertContains(page, f'name="next" value="{reverse(name)}#please-call"')
        page = staff.get(reverse('portal:desktop-dashboard'))
        item = next(item for item in page.context['please_calls'] if item.pk == callback.pk)
        with self.captureOnCommitCallbacks(execute=True):
            response = staff.post(reverse('portal:callback-called', args=[callback.pk]), {
                'workflow_context': item.called_context, 'action': 'send_link',
                'next': reverse('portal:desktop-dashboard') + '#please-call'})
        self.assertRedirects(response, reverse('portal:desktop-dashboard') + '#please-call', fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
