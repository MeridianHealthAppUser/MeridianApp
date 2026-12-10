"""Inviting legacy patients to the app (care.legacy_invites, James and Dr Czech, 9 Dec 2026): who sends invites and
from where, what blocks one, and joining from the emailed link."""

import re
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from care import courier
from care.legacy_invites import INVITE_DAYS, invite_token, invite_url, join_app
from care.pathcare import request_blood_tests
from care.models import AuditEvent, ConsentDocument, ConsentRecord, DeliveryAddress, EmailDelivery
from care.test_legacy_import import LegacyImportFixture
from practices.models import Patient


class LegacyInviteFixture(LegacyImportFixture):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for kind in ConsentDocument.QUESTIONNAIRE_KINDS:
            ConsentDocument.objects.create(company=cls.company, kind=kind, version='1', title=ConsentDocument.Kind(kind).label,
                                           body=f'The practice’s {ConsentDocument.Kind(kind).label}.',
                                           effective_from=timezone.localdate() - timedelta(days=1))

    def setUp(self):
        super().setUp()
        self.run_import('--dry-run=false')
        self.ann = self.legacy('MH-L0001')  # On medication, with a delivery address from Zoho.
        self.ref2 = self.legacy('MH-L0002')  # Consulted elsewhere, no address.

    def send(self, patient, email=None, *, actor=None):
        self.login(actor or self.admin)
        page = self.client.get(reverse('portal:legacy-patients'))
        token = re.search(rf'action="{reverse("portal:legacy-invite-send", args=[patient.pk])}">.*?name="workflow_context" '
                          r'value="([^"]+)"', page.content.decode(), re.S).group(1)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse('portal:legacy-invite-send', args=[patient.pk]), {
                'email': email or patient.contact_email, 'workflow_context': token, 'next': reverse('portal:legacy-patients'),
            }, follow=True)


class LegacyInviteStaffTests(LegacyInviteFixture):
    def test_practice_admins_and_super_admins_see_legacy_patients_and_doctors_dont(self):
        for actor in (self.admin, self.super_admin):
            self.login(actor)
            page = self.client.get(reverse('portal:legacy-patients'))
            self.assertContains(page, 'MH-L0001')
            self.assertContains(page, 'Send Invites to Selected')
            self.assertContains(page, 'Not Invited <strong>4</strong>', html=False)
        # Practice administrators don't open records, so only a Super Admin's names link to them.
        self.assertContains(page, reverse('portal:patient-detail', args=[self.ann.pk]))
        self.login(self.admin)
        self.assertNotContains(self.client.get(reverse('portal:legacy-patients')),
                               reverse('portal:patient-detail', args=[self.ann.pk]))
        self.login(self.doctor)
        self.assertEqual(self.client.get(reverse('portal:legacy-patients')).status_code, 403)
        response = self.client.post(reverse('portal:legacy-invites-send'), {'patients': [self.ann.pk]})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(EmailDelivery.objects.filter(kind='legacy_invite').exists())

    def test_jackie_sends_an_invite_to_a_corrected_email(self):
        response = self.send(self.ann, 'Ann.New@Example.test')
        self.assertContains(response, f'Invite sent to {self.ann} at ann.new@example.test')
        self.ann.refresh_from_db()
        record = self.ann.legacy_record
        self.assertEqual(self.ann.contact_email, 'ann.new@example.test')
        self.assertEqual(record.invited_by, self.admin)
        self.assertIsNotNone(record.invited_at)
        delivery = EmailDelivery.objects.get(kind='legacy_invite')
        self.assertEqual((delivery.patient, delivery.recipient_email, delivery.status), (self.ann, 'ann.new@example.test', 'sent'))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['ann.new@example.test'])
        self.assertIn(f'/join/{self.ann.pk}/', mail.outbox[0].body)
        self.assertEqual(set(AuditEvent.objects.filter(patient=self.ann).values_list('action', flat=True))
                         & {'patient.contact_updated', 'patient.invited'}, {'patient.contact_updated', 'patient.invited'})
        # The tab shows it, and the button now resends.
        page = self.client.get(reverse('portal:legacy-patients'), {'access': 'invited'})
        self.assertContains(page, 'MH-L0001')
        self.assertNotContains(page, 'MH-L0002')
        self.assertContains(page, 'Resend Invite')

    def test_an_email_someone_signs_in_with_or_another_patient_has_is_not_used(self):
        response = self.send(self.ann, self.patient_user.email)
        self.assertContains(response, 'Someone already signs in with this email')
        Patient.objects.filter(pk=self.ref2.pk).update(contact_email='family@example.test')
        response = self.send(self.ann, 'family@example.test')
        self.assertContains(response, f'{self.ref2} has this email too')
        self.ann.refresh_from_db()
        self.assertEqual(self.ann.contact_email, 'mh-l0001@example.test')
        self.assertFalse(EmailDelivery.objects.filter(kind='legacy_invite').exists())
        self.assertEqual(mail.outbox, [])

    def test_send_invites_to_selected_sends_each_and_lists_those_it_cant(self):
        Patient.objects.filter(pk=self.ref2.pk).update(contact_email='')
        mh3 = self.legacy('MH-L0003')
        self.login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('portal:legacy-invites-send'), {
                'patients': [self.ann.pk, self.ref2.pk, mh3.pk, self.patient.pk]}, follow=True)
        self.assertContains(response, 'Invites sent to 2 patients')
        self.assertContains(response, f'Not sent to 1: {self.ref2}: There’s no email address for them')
        self.assertEqual(sorted(message.to[0] for message in mail.outbox), ['mh-l0001@example.test', 'mh-l0003@example.test'])

    def test_a_super_admin_invites_from_the_legacy_record_card(self):
        self.login(self.super_admin)
        page = self.client.get(reverse('portal:patient-detail', args=[self.ann.pk]))
        self.assertContains(page, 'App access')
        self.assertContains(page, f'data-modal-open="invite-{self.ann.pk}"')
        self.assertContains(page, 'css/dialogs.css')
        # A doctor reads the card but doesn't invite.
        Patient.objects.filter(pk=self.ann.pk).update(assigned_doctor=self.doctor)
        self.login(self.doctor)
        page = self.client.get(reverse('portal:patient-detail', args=[self.ann.pk]))
        self.assertContains(page, 'Not Invited')
        self.assertNotContains(page, f'data-modal-open="invite-{self.ann.pk}"')


    def test_an_invite_that_couldnt_be_emailed_shows_email_failed_until_its_sent_again(self):
        self.send(self.ann)
        # The mail server refused it after the task's retries (care.tasks.send_legacy_invite_email).
        EmailDelivery.objects.filter(kind='legacy_invite').update(status='failed', sent_at=None)
        page = self.client.get(reverse('portal:legacy-patients'))
        self.assertContains(page, 'legacy-invite-status--email_failed')
        self.assertContains(page, 'Email Failed <strong>1</strong>', html=False)
        self.assertContains(page, 'Invited <strong>0</strong>', html=False)
        self.assertContains(page, 'couldn’t be emailed. Check the email address, then send it again.')
        failed = self.client.get(reverse('portal:legacy-patients'), {'access': 'email_failed'})
        self.assertContains(failed, 'MH-L0001')
        self.assertNotContains(failed, 'MH-L0002')
        self.assertNotContains(self.client.get(reverse('portal:legacy-patients'), {'access': 'invited'}), 'MH-L0001')
        # Sent again, it's Invited.
        self.send(self.ann)
        page = self.client.get(reverse('portal:legacy-patients'), {'access': 'invited'})
        self.assertContains(page, 'MH-L0001')
        self.assertContains(page, 'Email Failed <strong>0</strong>', html=False)

    def test_an_invite_the_queue_cant_take_is_marked_failed(self):
        with mock.patch('care.tasks.send_legacy_invite_email.delay', side_effect=RuntimeError('No broker')), \
                self.assertLogs('care.legacy_invites', 'ERROR'):
            self.send(self.ann)
        self.assertEqual(EmailDelivery.objects.get(kind='legacy_invite').status, 'failed')
        self.assertContains(self.client.get(reverse('portal:legacy-patients'), {'access': 'email_failed'}), 'MH-L0001')

    def test_blood_test_forms_wait_until_they_have_joined(self):
        # A patient restarting treatment is invited first (James, 10 Dec 2026); then forms go to them as anyone's do.
        get_user_model().objects.filter(pk=self.doctor.pk).update(pathcare_name='Doctor,Dr A', pathcare_code='DOC0')
        self.doctor.refresh_from_db()
        Patient.objects.filter(pk=self.ann.pk).update(assigned_doctor=self.doctor)
        with self.assertRaisesMessage(ValidationError, 'hasn’t joined the app yet, so blood test forms can’t be sent to '
                                                       'them. Ask the practice to send their invite'):
            request_blood_tests(company=self.company, patient=self.ann, actor=self.doctor, tests='FBC')
        self.login(self.doctor)
        page = self.client.get(reverse('portal:patient-detail', args=[self.ann.pk]))
        self.assertContains(page, f'{self.ann.first_name} hasn’t joined the app yet')
        self.assertNotContains(page, 'id="record-bloods-dialog"')
        # Once they've joined, the form is emailed to their login.
        user = get_user_model().objects.create_user(email='mh-l0001@example.test', password='a-Long-safe-phrase-42')
        Patient.objects.filter(pk=self.ann.pk).update(user=user)
        self.ann.refresh_from_db()
        form = request_blood_tests(company=self.company, patient=self.ann, actor=self.doctor, tests='FBC')
        self.assertEqual(form.email_to, 'mh-l0001@example.test')


class LegacyJoinTests(LegacyInviteFixture):
    def setUp(self):
        super().setUp()
        self.client.logout()

    def join_url(self, patient):
        return reverse('portal:legacy-join', args=[patient.pk, invite_token(patient)])

    def details(self, **values):
        return {'title': 'MS', 'first_name': 'Ann', 'last_name': 'Example', 'date_of_birth': '1981-06-08',
                'id_number': '8106080073080', 'phone': '082 555 0100', **values}

    def address_data(self, patient):
        values = DeliveryAddress.objects.filter(patient=patient).values(
            'recipient', 'street', 'suburb', 'city', 'province', 'postal_code', 'phone').first() or {}
        return {f'address-{name}': value for name, value in values.items()}

    def to_step_two(self, patient, data):
        """Continue from step 1; returns step 2's page and the policies' fingerprint on it."""
        page = self.client.post(self.join_url(patient), {**data, 'step': 'details'})
        self.assertContains(page, 'Choose Your Password')
        return page, re.search(r'name="notices" value="([^"]+)"', page.content.decode()).group(1)

    def password(self, notices, **values):
        return {'password1': 'a-Long-safe-phrase-42', 'password2': 'a-Long-safe-phrase-42', 'accept': 'on',
                'notices': notices, 'step': 'join', **values}

    def test_step_one_shows_what_we_have_and_step_two_the_password_and_policies(self):
        page = self.client.get(self.join_url(self.ann))
        self.assertContains(page, 'Step 1 of 2')
        self.assertContains(page, 'Check Your Details')
        self.assertContains(page, 'value="8106080073080"')
        self.assertContains(page, 'value="12 Long Street"')
        self.assertNotContains(page, 'name="password1"')
        page, _ = self.to_step_two(self.ann, {**self.details(), **self.address_data(self.ann)})
        self.assertContains(page, 'Step 2 of 2')
        self.assertContains(page, 'mh-l0001@example.test')
        self.assertContains(page, '<dd>Ms Ann Example</dd>', html=True)
        self.assertContains(page, '12 Long Street, Gardens, Cape Town, 8001')
        self.assertContains(page, 'Read the Terms and Conditions')
        self.assertContains(page, 'The practice’s Privacy Policy.')
        # Back keeps what they entered.
        back = self.client.post(self.join_url(self.ann), {**self.details(first_name='Annie'), **self.address_data(self.ann),
                                                          'step': 'back'})
        self.assertContains(back, 'Check Your Details')
        self.assertContains(back, 'value="Annie"')

    def test_joining_makes_the_login_saves_the_details_and_signs_them_in(self):
        data = {**self.details(title='DR'), **self.address_data(self.ann), 'address-street': '14 Long Street'}
        _, notices = self.to_step_two(self.ann, data)
        response = self.client.post(self.join_url(self.ann), {**data, **self.password(notices)})
        self.assertRedirects(response, reverse('portal:patient-dashboard'), fetch_redirect_response=False)
        self.ann.refresh_from_db()
        user = self.ann.user
        self.assertEqual((user.email, user.first_name), ('mh-l0001@example.test', 'Ann'))
        self.assertTrue(user.check_password('a-Long-safe-phrase-42'))
        self.assertEqual((self.ann.title, self.ann.first_name, self.ann.date_of_birth), ('DR', 'Ann', date(1981, 6, 8)))
        self.assertTrue(self.ann.is_legacy)  # The Legacy tag stays.
        self.assertIsNotNone(self.ann.legacy_record.joined_at)
        self.assertEqual(DeliveryAddress.objects.get(patient=self.ann).street, '14 Long Street')
        consents = ConsentRecord.objects.filter(patient=self.ann, user=user, accepted=True, source='legacy-invite')
        self.assertEqual(sorted(consents.values_list('document_title', flat=True)), ['Privacy Policy', 'Terms and Conditions'])
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)
        self.assertTrue(AuditEvent.objects.filter(patient=self.ann, action='patient.joined_app').exists())
        # The link has done its job: it now sends them to sign in.
        self.client.logout()
        response = self.client.get(self.join_url(self.ann), follow=True)
        self.assertContains(response, 'already joined the app')

    def test_each_step_asks_for_what_is_missing(self):
        mh3 = self.legacy('MH-L0003')  # On medication, no address in Zoho.
        response = self.client.post(self.join_url(mh3), {**self.details(id_number='', date_of_birth=''), 'step': 'details'})
        self.assertContains(response, 'Check Your Details', status_code=400)
        self.assertContains(response, 'This field is required.', count=8, status_code=400)  # 2 details, 6 of the address.
        self.assertContains(response, 'Where we send your parcels', status_code=400)
        # A postal code the practice's address check refuses is caught on step 1, not after the password.
        address = {'address-street': '1 Main Road', 'address-suburb': 'Gardens', 'address-city': 'Cape Town',
                   'address-province': 'WC', 'address-postal_code': '80O1', 'address-phone': '082 555 0100'}
        response = self.client.post(self.join_url(mh3), {**self.details(id_number='7001015009081'), **address,
                                                         'step': 'details'})
        self.assertContains(response, 'Enter the four-digit postal code.', status_code=400)
        address['address-postal_code'] = '8001'
        data = {**self.details(id_number='7001015009081'), **address}
        _, notices = self.to_step_two(mh3, data)
        response = self.client.post(self.join_url(mh3), {**data, **self.password(notices, accept='',
                                                                                 password2='something-else-entirely')})
        self.assertContains(response, 'Choose Your Password', status_code=400)
        self.assertContains(response, 'The two passwords don’t match.', status_code=400)
        self.assertContains(response, 'Please accept the Terms and Conditions and Privacy Policy to join.', status_code=400)
        mh3.refresh_from_db()
        self.assertIsNone(mh3.user)
        # Someone not on our medication may leave the address out.
        data = self.details(first_name='Ref', id_number='9202020123088')
        _, notices = self.to_step_two(self.ref2, data)
        response = self.client.post(self.join_url(self.ref2), {**data, **self.password(notices)})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DeliveryAddress.objects.filter(patient=self.ref2).exists())

    def test_an_expired_or_changed_link_doesnt_work(self):
        with mock.patch('django.core.signing.time.time', return_value=time.time() - (INVITE_DAYS + 1) * 86400):
            old = reverse('portal:legacy-join', args=[self.ann.pk, invite_token(self.ann)])
        self.assertContains(self.client.get(old), 'This Invite Has Expired', status_code=410)
        url = self.join_url(self.ann)
        Patient.objects.filter(pk=self.ann.pk).update(contact_email='corrected@example.test')
        self.assertContains(self.client.get(url), 'This Invite Link Isn’t Valid', status_code=404)
        self.assertEqual(self.client.get(reverse('portal:legacy-join', args=[self.patient.pk, 'x:y'])).status_code, 404)

    def test_the_link_is_checked_again_once_their_record_is_locked(self):
        # Jackie corrects the email (sending a new invite) just as they press Join: the old link mustn't make the login.
        token = invite_token(self.ann)
        as_read = Patient.objects.get(pk=self.ann.pk)
        Patient.objects.filter(pk=self.ann.pk).update(contact_email='corrected@example.test')
        with mock.patch('care.legacy_invites.patient_from_invite', return_value=(as_read, None)), \
                self.assertRaisesMessage(ValidationError, 'This invite link isn’t valid.'):
            join_app(patient_id=self.ann.pk, token=token, details=self.details(), address=None,
                     password='a-Long-safe-phrase-42', notices='')
        self.assertFalse(get_user_model().objects.filter(email__in=['mh-l0001@example.test', 'corrected@example.test']).exists())

    def test_the_address_hint_says_why_it_is_asked_and_a_partly_filled_one_isnt_dropped(self):
        self.assertContains(self.client.get(self.join_url(self.ann)), 'Where we send your parcels.')
        self.assertContains(self.client.get(self.join_url(self.ref2)), 'Optional: leave it blank and add it later on My Profile')
        # Only the business or complex typed: asked to finish it or clear it, not saved without it.
        response = self.client.post(self.join_url(self.ref2), {**self.details(first_name='Ref', id_number='9202020123088'),
                                                               'address-business': 'Harbour View', 'step': 'details'})
        self.assertContains(response, 'Finish your delivery address, or clear what you’ve typed', status_code=400)
        self.assertContains(response, 'Check Your Details', status_code=400)
        # A patient not on our medication with an address on file checks it.
        DeliveryAddress.objects.create(company=self.company, patient=self.ref2, street='4 Main Road', suburb='Gardens',
                                       city='Cape Town', province='WC', postal_code='8001', phone='082 555 0100')
        page = self.client.get(self.join_url(self.ref2))
        self.assertContains(page, 'Check it, and correct anything that has changed.')
        self.assertNotContains(page, 'Optional:')

    def test_policies_that_change_while_reading_are_read_again(self):
        data = {**self.details(), **self.address_data(self.ann)}
        _, notices = self.to_step_two(self.ann, data)
        ConsentDocument.objects.filter(kind=ConsentDocument.Kind.SERVICE).update(body='A newer Privacy Policy.')
        response = self.client.post(self.join_url(self.ann), {**data, **self.password(notices)})
        self.assertContains(response, 'changed while you were reading', status_code=400)
        self.assertFalse(get_user_model().objects.filter(email='mh-l0001@example.test').exists())

    def test_the_email_in_an_invite_links_to_this_page(self):
        self.assertIn(f'/join/{self.ann.pk}/', invite_url(self.ann))


class LegacyParcelEmailTests(LegacyInviteFixture):
    def test_the_courier_emails_tracking_to_the_email_we_have_until_they_join(self):
        # Parcel emails before they join (James, 9 Dec 2026): The Courier Guy's tracking, at the email on file.
        address = DeliveryAddress.objects.get(patient=self.ann)
        row = SimpleNamespace(**{name: '' for name in (
            'collection_business', 'collection_street', 'collection_suburb', 'collection_city', 'collection_province',
            'collection_postal_code', 'collection_contact', 'collection_phone', 'collection_email', 'courier_service_level')},
            parcel_length_cm=1, parcel_width_cm=1, parcel_height_cm=1, parcel_weight_kg='1')
        shipment = SimpleNamespace(pk=1, patient=self.ann, scheduled_for=timezone.localdate())
        self.assertEqual(courier.shipment_payload(shipment, address, row)['delivery_contact']['email'], 'mh-l0001@example.test')
        shipment.patient = self.patient
        self.assertEqual(courier.shipment_payload(shipment, address, row)['delivery_contact']['email'], self.patient_user.email)
