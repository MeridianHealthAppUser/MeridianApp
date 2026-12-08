"""Privacy writes preserve consent/history and tenant/account boundaries."""

from django.test import override_settings
import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from care.models import (
    AuditEvent, ConsentDocument, ConsentRecord, MessageThread, PatientCommunicationPreference, PatientDataRequest,
    PatientDataRequestReply, PatientMessage, PracticeSettings, WeightEntry,
)
from care.messaging import staff_threads
from care.privacy import create_data_request, publish_policy_version, request_details_change, respond_to_data_request, withdraw_marketing_preference
from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY, ACTIVE_PATIENT_COMPANY_SESSION_KEY
from .privacy_forms import privacy_context


@override_settings(MULTI_PRACTICE_ENABLED=True)
class PrivacyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alpha = Company.objects.create(name='Privacy Alpha', slug='privacy-alpha')
        cls.beta = Company.objects.create(name='Privacy Beta', slug='privacy-beta')
        cls.hidden = Company.objects.create(name='Privacy Hidden', slug='privacy-hidden', is_active=False)
        cls.user = get_user_model().objects.create_user(email='privacy-patient@example.test', first_name='Private', last_name='Person')
        cls.other = get_user_model().objects.create_user(email='privacy-other@example.test')
        cls.doctor = get_user_model().objects.create_user(email='privacy-doctor@example.test')
        cls.admin = get_user_model().objects.create_user(email='privacy-admin@example.test', first_name='Practice', last_name='Administrator')
        cls.super_admin = get_user_model().objects.create_user(email='privacy-super@example.test')
        for company in (cls.alpha, cls.beta):
            for user, role in ((cls.doctor, 'doctor'), (cls.admin, 'practice_admin'), (cls.super_admin, 'super_admin')):
                CompanyMembership.objects.create(company=company, user=user, role=role)
        cls.patient = Patient.objects.create(company=cls.alpha, user=cls.user, first_name='Private', last_name='Person')
        cls.beta_patient = Patient.objects.create(company=cls.beta, user=cls.user, first_name='Linked', last_name='Person')
        cls.other_patient = Patient.objects.create(company=cls.alpha, user=cls.other, first_name='Other', last_name='Person')
        cls.document = ConsentDocument.objects.create(company=cls.alpha, kind='service', version='v1', title='Approved combined notice',
            body='Alpha actual policy text. <script>alert(1)</script>', effective_from=timezone.localdate() - timedelta(days=2))
        cls.consent = ConsentRecord.objects.create(company=cls.alpha, patient=cls.patient, user=cls.user, document=cls.document,
            consent_type='service', document_version='v1', accepted=True, accepted_at=timezone.now(), ip_address='192.0.2.45')
        cls.request_record = PatientDataRequest.objects.create(company=cls.alpha, patient=cls.patient, kind='correction',
            description='Please review my recorded contact details.', submission_key=uuid.uuid4())
        cls.foreign_request = PatientDataRequest.objects.create(company=cls.beta, patient=cls.beta_patient, kind='question',
            description='FOREIGN_REQUEST_SECRET', submission_key=uuid.uuid4())
        cls.other_request = PatientDataRequest.objects.create(company=cls.alpha, patient=cls.other_patient, kind='access',
            description='OTHER_PATIENT_REQUEST_SECRET', submission_key=uuid.uuid4())
        cls.weight = WeightEntry.objects.create(company=cls.alpha, patient=cls.patient, weight_kg='94.00')
        PracticeSettings.objects.create(company=cls.alpha, support_email='support@example.test')

    def login(self, actor=None, company=None):
        self.client.force_login(actor or self.user)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = (company or self.alpha).pk
        session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = (company or self.alpha).pk
        session.save()

    def url(self, name, pk=None):
        return reverse(f'portal:{name}', args=[pk] if pk else None)

    def get(self, name, pk=None, **query):
        return self.client.get(self.url(name, pk), query)

    def form_data(self, name, pk=None, **fields):
        response = self.get(name, pk)
        self.assertEqual(response.status_code, 200)
        return {'privacy_context': response.context['privacy_context'], **fields}

    def request_data(self, **fields):
        """What the New request dialog on My profile sends."""
        response = self.get('patient-profile')
        self.assertEqual(response.status_code, 200)
        return {'privacy_context': response.context['request_context'], **fields}

    def change_data(self, **fields):
        response = self.get('patient-profile')
        self.assertEqual(response.status_code, 200)
        return {'section': 'details-change', 'privacy_context': response.context['change_context'],
                'description': 'Please correct my contact number.', **fields}

    def post(self, name, data, pk=None):
        return self.client.post(self.url(name, pk), data)

    def privacy_counts(self):
        return {model.__name__: model.objects.count() for model in (
            PatientCommunicationPreference, PatientDataRequest, PatientDataRequestReply, ConsentRecord, AuditEvent,
            MessageThread, PatientMessage,
        )}

    def test_patient_privacy_pages_require_owned_active_patient(self):
        names = ('patient-profile', 'patient-data-request-create')
        for name in names:
            self.assertEqual(self.get(name).status_code, 302)
        self.login(self.doctor)
        for name in names:
            self.assertEqual(self.get(name).status_code, 403)

    def test_patient_can_only_view_own_current_practice_requests(self):
        self.login()
        self.assertEqual(self.get('patient-data-request-detail', self.request_record.pk).status_code, 200)
        for record in (self.foreign_request, self.other_request):
            self.assertEqual(self.get('patient-data-request-detail', record.pk).status_code, 404)

    def test_patient_get_and_head_are_read_only(self):
        self.login()
        before = self.privacy_counts()
        for name, pk in (('patient-profile', None), ('patient-data-request-detail', self.request_record.pk)):
            for method in ('get', 'head'):
                response = getattr(self.client, method)(self.url(name, pk))
                self.assertEqual(response.status_code, 200)
                self.assertIn('no-store', response.headers['Cache-Control'])
        # The old New request page opens My profile with its dialog open.
        self.assertRedirects(self.get('patient-data-request-create'), f"{self.url('patient-profile')}?request=1#new-data-request",
                             fetch_redirect_response=False)
        self.assertTrue(self.get('patient-profile', request=1).context['request_dialog_open'])
        self.assertFalse(self.get('patient-profile').context['request_dialog_open'])
        self.assertEqual(self.privacy_counts(), before)

    def test_profile_hides_marketing_controls_without_creating_preference(self):
        self.login()
        response = self.get('patient-profile')
        self.assertNotContains(response, 'name="marketing_enabled"')
        self.assertNotContains(response, 'Optional marketing communications')
        self.assertFalse(PatientCommunicationPreference.objects.exists())

    def test_stale_marketing_submissions_preserve_preferences_and_consent_history(self):
        self.login()
        preference = PatientCommunicationPreference.objects.create(company=self.alpha, patient=self.patient, marketing_enabled=True)
        factory_request = RequestFactory().get('/')
        factory_request.user = self.user
        token = privacy_context(factory_request, self.alpha, 'preference', record_id=self.patient.pk,
                                version=preference.updated_at.isoformat())
        consents = list(ConsentRecord.objects.values())
        preferences = list(PatientCommunicationPreference.objects.values())
        before = self.privacy_counts()
        for fields in ({'marketing_enabled': 'on'}, {'section': 'journeys', 'marketing_enabled': 'on'}):
            self.assertEqual(self.post('patient-profile', {'privacy_context': token, **fields}).status_code, 410)
        self.assertEqual(self.privacy_counts(), before)
        self.assertEqual(list(PatientCommunicationPreference.objects.values()), preferences)
        self.assertEqual(list(ConsentRecord.objects.values()), consents)

    def test_existing_marketing_preference_can_only_be_withdrawn_without_changing_care_emails(self):
        self.login()
        stopped_at = timezone.now()
        preference = PatientCommunicationPreference.objects.create(company=self.alpha, patient=self.patient,
            marketing_enabled=True, journey_emails_off_at=stopped_at)
        consents = list(ConsentRecord.objects.values())
        page = self.get('patient-profile')
        self.assertContains(page, 'Withdraw Marketing Consent')
        self.assertNotContains(page, 'name="marketing_enabled"')
        data = {'section': 'withdraw-marketing', 'privacy_context': page.context['withdrawal_context']}
        self.assertEqual(self.post('patient-profile', data).status_code, 302)
        preference.refresh_from_db()
        self.assertFalse(preference.marketing_enabled)
        self.assertEqual(preference.journey_emails_off_at, stopped_at)
        self.assertEqual(list(ConsentRecord.objects.values()), consents)
        before = self.privacy_counts()
        # A repeated or tampered submission can never turn marketing back on.
        self.assertEqual(self.post('patient-profile', {**data, 'marketing_enabled': 'on'}).status_code, 302)
        self.assertEqual(self.privacy_counts(), before)
        self.assertNotContains(self.get('patient-profile'), 'Withdraw marketing consent')
        event = AuditEvent.objects.get(action='privacy.preference_updated')
        self.assertEqual(event.metadata, {'marketing_enabled': False})

    def test_legacy_unchecked_preference_token_still_withdraws_after_a_care_email_change(self):
        self.login()
        preference = PatientCommunicationPreference.objects.create(company=self.alpha, patient=self.patient, marketing_enabled=True)
        factory_request = RequestFactory().get('/')
        factory_request.user = self.user
        token = privacy_context(factory_request, self.alpha, 'preference', record_id=self.patient.pk,
                                version=preference.updated_at.isoformat())
        self.post('patient-profile', {'section': 'journeys'})
        preference.refresh_from_db()
        care_email_choice = preference.journey_emails_off_at
        self.assertIsNotNone(care_email_choice)
        self.assertEqual(self.post('patient-profile', {'privacy_context': token}).status_code, 302)
        preference.refresh_from_db()
        self.assertFalse(preference.marketing_enabled)
        self.assertEqual(preference.journey_emails_off_at, care_email_choice)
        before = self.privacy_counts()
        self.assertEqual(self.post('patient-profile', {'privacy_context': token}).status_code, 302)
        self.assertEqual(self.privacy_counts(), before)

    def test_marketing_withdrawal_requires_current_actor_patient_practice_and_unexpired_context(self):
        self.login()
        preference = PatientCommunicationPreference.objects.create(company=self.alpha, patient=self.patient, marketing_enabled=True)
        data = {'section': 'withdraw-marketing', 'privacy_context': self.get('patient-profile').context['withdrawal_context']}
        before = self.privacy_counts()
        for token in ('', 'invalid'):
            response = self.post('patient-profile', {**data, 'privacy_context': token})
            self.assertTrue(response.context['withdrawal_errors'])
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 13 * 60 * 60):
            self.assertTrue(self.post('patient-profile', data).context['withdrawal_errors'])
        for actor, company in ((self.other, self.alpha), (self.user, self.beta)):
            self.login(actor, company)
            self.assertTrue(self.post('patient-profile', data).context['withdrawal_errors'])
        preference.refresh_from_db()
        self.assertTrue(preference.marketing_enabled)
        self.assertEqual(self.privacy_counts(), before)

    def test_withdrawal_with_no_existing_preference_never_creates_one(self):
        self.login()
        page = self.get('patient-profile')
        self.assertNotContains(page, 'Withdraw marketing consent')
        self.assertEqual(self.post('patient-profile', {'section': 'withdraw-marketing',
            'privacy_context': page.context['withdrawal_context']}).status_code, 302)
        self.assertFalse(PatientCommunicationPreference.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action='privacy.preference_updated').exists())
        with self.assertRaises(PermissionDenied):
            withdraw_marketing_preference(actor=self.other, company=self.alpha, patient=self.patient)

    def test_detail_change_dialog_opens_without_creating_a_message(self):
        self.login()
        before = self.privacy_counts()
        page = self.get('patient-profile', change=1)
        self.assertTrue(page.context['change_dialog_open'])
        self.assertContains(page, 'aria-labelledby="request-details-change-title" open')
        self.assertContains(page, 'data-modal-open="request-details-change" aria-haspopup="dialog"')
        self.assertFalse(self.get('patient-profile').context['change_dialog_open'])
        self.assertEqual(self.privacy_counts(), before)

    def test_detail_change_goes_to_active_practice_administrators_in_app_only(self):
        self.login()
        User = get_user_model()
        second_admin = User.objects.create_user(email='second-admin@example.test')
        inactive = User.objects.create_user(email='inactive-admin@example.test', is_active=False)
        foreign = User.objects.create_user(email='foreign-admin@example.test')
        for user, company in ((second_admin, self.alpha), (inactive, self.alpha), (foreign, self.beta)):
            CompanyMembership.objects.create(company=company, user=user, role='practice_admin')
        before = list(Patient.objects.values())
        data = self.change_data(description='PRIVATE_CHANGE: please fix my phone.',
                                recipient=self.doctor.pk, patient=self.other_patient.pk, company=self.beta.pk)
        with self.captureOnCommitCallbacks(execute=True), patch('care.tasks.send_notification.delay') as send_email:
            response = self.post('patient-profile', data)
        thread = MessageThread.objects.get()
        self.assertRedirects(response, f"{self.url('patient-messages')}?thread={thread.pk}#patient-conversation",
                             fetch_redirect_response=False)
        self.assertEqual((thread.company_id, thread.patient_id, thread.opened_by_id),
                         (self.alpha.pk, self.patient.pk, self.user.pk))
        self.assertEqual(set(thread.participants.all()), {self.admin, second_admin})
        self.assertEqual(thread.messages.get().body, data['description'])
        for administrator in (self.admin, second_admin):
            self.assertTrue(staff_threads(self.alpha, administrator).filter(pk=thread.pk).exists())
        self.assertFalse(staff_threads(self.alpha, self.doctor).filter(pk=thread.pk).exists())
        self.assertFalse(staff_threads(self.beta, foreign).filter(pk=thread.pk).exists())
        self.assertEqual(list(Patient.objects.values()), before)
        self.assertNotIn('PRIVATE_CHANGE', str(list(AuditEvent.objects.values('metadata'))))
        self.assertEqual(len(mail.outbox), 0)
        send_email.assert_not_called()

    def test_detail_change_retry_is_idempotent_and_cannot_replace_the_sent_request(self):
        self.login()
        data = self.change_data()
        first = self.post('patient-profile', data)
        before = self.privacy_counts()
        self.assertEqual(self.post('patient-profile', data).url, first.url)
        changed = self.post('patient-profile', {**data, 'description': 'Different request'})
        self.assertTrue(changed.context['change_form'].non_field_errors())
        self.assertTrue(changed.context['change_dialog_open'])
        self.assertContains(changed, 'Different request')
        self.assertEqual(self.privacy_counts(), before)

    def test_detail_change_falls_back_to_active_super_admins_without_adding_clinicians(self):
        self.login()
        CompanyMembership.objects.filter(company=self.alpha, role='practice_admin').update(is_active=False)
        inactive_super = get_user_model().objects.create_user(email='inactive-super@example.test', is_active=False)
        CompanyMembership.objects.create(company=self.alpha, user=inactive_super, role='super_admin')
        data = self.change_data()
        with self.captureOnCommitCallbacks(execute=True), patch('care.tasks.send_notification.delay') as send_email:
            response = self.post('patient-profile', data)
        self.assertEqual(response.status_code, 302)
        thread = MessageThread.objects.get()
        self.assertEqual(list(thread.participants.all()), [self.super_admin])
        self.assertEqual(thread.messages.get().sender, self.user)
        self.assertFalse(staff_threads(self.alpha, self.doctor).filter(pk=thread.pk).exists())
        send_email.assert_not_called()

    def test_detail_change_invalid_body_or_unavailable_administrators_preserves_draft(self):
        self.login()
        data = self.change_data()
        before = self.privacy_counts()
        for description in ('', 'x' * 5001):
            response = self.post('patient-profile', {**data, 'description': description})
            self.assertTrue(response.context['change_form'].errors)
            self.assertTrue(response.context['change_dialog_open'])
        CompanyMembership.objects.filter(company=self.alpha, role__in=('practice_admin', 'super_admin')).update(is_active=False)
        response = self.post('patient-profile', data)
        self.assertTrue(response.context['change_form'].non_field_errors())
        self.assertContains(response, data['description'])
        self.assertEqual(self.privacy_counts(), before)

    def test_detail_change_missing_tampered_expired_and_foreign_patient_tokens_write_nothing(self):
        self.login()
        data = self.change_data()
        before = self.privacy_counts()
        for token in ('', 'invalid'):
            response = self.post('patient-profile', {**data, 'privacy_context': token})
            self.assertTrue(response.context['change_form'].non_field_errors())
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 13 * 60 * 60):
            response = self.post('patient-profile', data)
            self.assertTrue(response.context['change_form'].non_field_errors())
        self.login(self.other)
        response = self.post('patient-profile', data)
        self.assertTrue(response.context['change_form'].non_field_errors())
        self.assertEqual(self.privacy_counts(), before)

    def test_detail_change_service_rechecks_patient_and_practice_ownership(self):
        for actor, company, patient in ((self.doctor, self.alpha, self.patient),
                                        (self.other, self.alpha, self.patient),
                                        (self.user, self.beta, self.patient)):
            with self.assertRaises(PermissionDenied):
                request_details_change(actor=actor, company=company, patient=patient,
                    description='Forbidden request', submission_key=uuid.uuid4())
        self.assertFalse(MessageThread.objects.exists())

    def test_patient_forms_detect_changed_practice_and_preserve_draft(self):
        self.login()
        for name, form_name, fields in (('patient-profile', 'change_form', {'description': 'Keep my contact draft'}),
                                        ('patient-data-request-create', 'request_form', {'kind': 'question', 'description': 'Keep my draft'})):
            self.login()
            data = self.change_data(**fields) if name == 'patient-profile' else self.request_data(**fields)
            self.login(company=self.beta)
            before = self.privacy_counts()
            response = self.post(name, data)
            self.assertTrue(response.context[form_name].non_field_errors())
            self.assertEqual(self.privacy_counts(), before)
            if 'description' in fields:
                # My profile again, with the dialog open on the draft.
                self.assertTemplateUsed(response, 'portal/patient_profile.html')
                self.assertTrue(response.context['change_dialog_open' if name == 'patient-profile' else 'request_dialog_open'])
                self.assertContains(response, fields['description'])

    def test_missing_tampered_and_expired_tokens_write_nothing(self):
        self.login()
        data = self.request_data(kind='question', description='Token test')
        before = self.privacy_counts()
        for token in ('', 'invalid'):
            response = self.post('patient-data-request-create', {**data, 'privacy_context': token})
            self.assertTrue(response.context['request_form'].non_field_errors())
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 13 * 60 * 60):
            response = self.post('patient-data-request-create', data)
            self.assertTrue(response.context['request_form'].non_field_errors())
        self.assertEqual(self.privacy_counts(), before)

    def test_create_request_is_owned_idempotent_and_does_not_delete_records(self):
        self.login()
        data = self.request_data(kind='deletion', description='Please review deletion. PRIVATE_DESCRIPTION')
        response = self.post('patient-data-request-create', data)
        self.assertRedirects(response, self.url('patient-profile'), fetch_redirect_response=False)
        record = PatientDataRequest.objects.get(description=data['description'])
        self.assertEqual((record.company_id, record.patient_id, record.status), (self.alpha.pk, self.patient.pk, 'open'))
        before = self.privacy_counts()
        self.post('patient-data-request-create', data)
        self.assertEqual(self.privacy_counts(), before)
        self.assertTrue(WeightEntry.objects.filter(pk=self.weight.pk).exists())
        self.assertTrue(ConsentRecord.objects.filter(pk=self.consent.pk).exists())
        self.assertTrue(get_user_model().objects.get(pk=self.user.pk).is_active)
        self.assertNotIn('PRIVATE_DESCRIPTION', str(list(AuditEvent.objects.values('metadata'))))

    def test_request_duplicate_key_cannot_be_reused_for_different_content(self):
        self.login()
        data = self.request_data(kind='question', description='First question')
        self.post('patient-data-request-create', data)
        response = self.post('patient-data-request-create', {**data, 'description': 'Different question'})
        self.assertTrue(response.context['request_form'].non_field_errors())

    def test_required_and_oversized_request_details_validated(self):
        self.login()
        for kind, description in (('question', ''), ('invalid', 'Hello'), ('question', 'x' * 5001)):
            data = self.request_data(kind=kind, description=description)
            before = PatientDataRequest.objects.count()
            response = self.post('patient-data-request-create', data)
            self.assertTrue(response.context['request_form'].errors)
            self.assertEqual(PatientDataRequest.objects.count(), before)

    def test_staff_requests_only_for_practice_admin_and_super_admin(self):
        self.login(self.doctor)
        self.assertEqual(self.get('staff-data-requests').status_code, 403)
        self.assertEqual(self.get('staff-data-request-detail', self.request_record.pk).status_code, 403)
        for actor in (self.admin, self.super_admin):
            self.login(actor)
            response = self.get('staff-data-requests')
            self.assertEqual({record.pk for record in response.context['page_obj']}, {self.request_record.pk, self.other_request.pk})
            self.assertEqual(self.get('staff-data-request-detail', self.foreign_request.pk).status_code, 404)

    def test_staff_response_append_only_patient_visible_and_idempotent(self):
        self.login(self.admin)
        data = self.form_data('staff-data-request-detail', self.request_record.pk, status='in_review', body='Your request is being reviewed.')
        self.assertEqual(self.post('staff-data-request-detail', data, self.request_record.pk).status_code, 302)
        before = self.privacy_counts()
        self.assertEqual(self.post('staff-data-request-detail', data, self.request_record.pk).status_code, 302)
        self.assertEqual(self.privacy_counts(), before)
        next_data = self.form_data('staff-data-request-detail', self.request_record.pk, status='resolved', body='Here is our recorded response.')
        self.post('staff-data-request-detail', next_data, self.request_record.pk)
        self.assertEqual(PatientDataRequestReply.objects.filter(data_request=self.request_record).count(), 2)
        self.request_record.refresh_from_db()
        self.assertEqual(self.request_record.status, 'resolved')
        self.login()
        response = self.get('patient-data-request-detail', self.request_record.pk)
        self.assertContains(response, 'Your request is being reviewed.')
        self.assertContains(response, 'Here is our recorded response.')
        self.assertNotContains(response, '<textarea')

    def test_staff_status_change_requires_patient_visible_explanation(self):
        self.login(self.admin)
        data = self.form_data('staff-data-request-detail', self.request_record.pk, status='declined', body='')
        response = self.post('staff-data-request-detail', data, self.request_record.pk)
        self.assertIn('body', response.context['form'].errors)
        self.request_record.refresh_from_db()
        self.assertEqual(self.request_record.status, 'open')

    def test_staff_reply_stale_version_cannot_overwrite_another_response(self):
        self.login(self.admin)
        old = self.form_data('staff-data-request-detail', self.request_record.pk, status='resolved', body='Old version')
        new = self.form_data('staff-data-request-detail', self.request_record.pk, status='in_review', body='New response')
        self.post('staff-data-request-detail', new, self.request_record.pk)
        response = self.post('staff-data-request-detail', old, self.request_record.pk)
        self.assertTrue(response.context['form'].non_field_errors())
        self.assertEqual(PatientDataRequestReply.objects.count(), 1)

    def test_staff_reply_changed_practice_rejected(self):
        self.login(self.admin)
        data = self.form_data('staff-data-request-detail', self.request_record.pk, status='resolved', body='Wrong practice')
        self.login(self.admin, self.beta)
        before = PatientDataRequestReply.objects.count()
        response = self.post('staff-data-request-detail', data, self.foreign_request.pk)
        self.assertTrue(response.context['form'].non_field_errors())
        self.assertEqual(PatientDataRequestReply.objects.count(), before)

    def test_new_request_raises_a_task_a_super_admin_opens_it_from(self):
        self.login()
        self.post('patient-data-request-create', self.request_data(kind='question', description='Who can see my notes?'))
        record = PatientDataRequest.objects.get(description='Who can see my notes?')
        task = record.task
        self.assertEqual((task.company_id, task.patient_id, task.title, task.status, task.assigned_to),
                         (self.alpha.pk, self.patient.pk, 'Data request: privacy question', 'open', None))
        self.assertIn('Who can see my notes?', task.description)
        self.assertNotIn('Summary data', task.description)
        self.login(self.super_admin)
        listed = {row.pk: row for row in self.get('staff-tasks').context['tasks']}
        self.assertEqual(listed[task.pk].workflow_url, self.url('staff-data-request-detail', record.pk))
        self.assertEqual(listed[task.pk].workflow_label, 'Open data request')
        self.assertTrue(listed[task.pk].is_actionable)
        # Practice administrators don't get it; the practice handles requests in Messages (4 Nov 2026).
        self.login(self.admin)
        self.assertNotIn(task.pk, [row.pk for row in self.get('staff-tasks').context['tasks']])
        self.assertEqual(self.client.post(reverse('portal:task-complete', args=[task.pk])).status_code, 404)
        task.refresh_from_db()
        self.assertEqual(task.status, 'open')
        # This patient has no clinician, so no clinician has it.
        self.login(self.doctor)
        self.assertNotIn(task.pk, [row.pk for row in self.get('staff-tasks').context['tasks']])

    def test_every_request_goes_to_the_patients_clinician_and_completing_it_resolves_it_for_everyone(self):
        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(clinician_type='doctor')
        Patient.objects.filter(pk=self.patient.pk).update(assigned_doctor=self.doctor)
        get_user_model().objects.filter(pk=self.doctor.pk).update(title='DR', first_name='Sam', last_name='Marchant')
        self.login()
        for kind, description in (('correction', 'My height is 164 cm.'), ('question', 'Who reads my notes?')):
            self.post('patient-data-request-create', self.request_data(kind=kind, description=description))
        record = PatientDataRequest.objects.get(description='My height is 164 cm.')
        question = PatientDataRequest.objects.get(description='Who reads my notes?')
        self.assertEqual((record.task.assigned_to, question.task.assigned_to), (self.doctor, self.doctor))
        self.assertIn('Summary data', record.task.description)
        self.login(self.doctor)
        listed = {row.pk: row for row in self.get('staff-tasks').context['tasks']}
        # Clinicians can't open Data requests, so they get the task itself.
        self.assertEqual(listed[record.task.pk].workflow_url, '')
        self.assertTrue(listed[record.task.pk].is_actionable)
        response = self.client.post(reverse('portal:task-complete', args=[record.task.pk]), follow=True)
        self.assertContains(response, 'The data request is resolved and the patient can see it.')
        record.refresh_from_db()
        record.task.refresh_from_db()
        self.assertEqual((record.task.status, record.status), ('done', 'resolved'))
        reply = record.replies.get()
        self.assertEqual((reply.author, reply.status, reply.body), (self.doctor, 'resolved', 'Dr Marchant has marked your request as complete.'))
        # Gone from everyone's open tasks.
        for actor in (self.doctor, self.admin, self.super_admin):
            self.login(actor)
            self.assertNotIn(record.task.pk, [row.pk for row in self.get('staff-tasks').context['tasks']])
        self.login()
        self.assertContains(self.get('patient-data-request-detail', record.pk), 'Dr Marchant has marked your request as complete.')

    def test_only_the_clinician_or_a_super_admin_edits_a_data_request_task(self):
        from care.task_services import save_task
        from .task_forms import TaskEditorForm

        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(clinician_type='doctor')
        Patient.objects.filter(pk=self.patient.pk).update(assigned_doctor=self.doctor)
        self.login()
        self.post('patient-data-request-create', self.request_data(kind='access', description='A copy please.'))
        record = PatientDataRequest.objects.get(description='A copy please.')
        task = record.task
        edit = reverse('portal:task-edit', args=[task.pk])
        # A practice administrator doesn't get data request tasks at all.
        self.login(self.admin)
        self.assertEqual(self.client.get(edit).status_code, 404)
        self.assertNotContains(self.get('staff-tasks'), f'href="{edit}"')
        data = dict(title=task.title, description=task.description, patient=self.patient.pk, assigned_to=self.super_admin.pk,
                    status='open', priority='normal', due_at='')
        with self.assertRaises(PermissionDenied):
            save_task(company=self.alpha, actor=self.admin, form=TaskEditorForm(data, company=self.alpha, instance=task))
        self.login(self.super_admin)
        self.assertEqual(self.client.get(edit).status_code, 200)
        self.assertContains(self.get('staff-tasks'), f'href="{edit}"')
        save_task(company=self.alpha, actor=self.super_admin, form=TaskEditorForm(data, company=self.alpha, instance=task))
        task.refresh_from_db()
        self.assertEqual(task.assigned_to, self.super_admin)
        # Setting it Done in the editor resolves the request too.
        save_task(company=self.alpha, actor=self.super_admin,
                  form=TaskEditorForm({**data, 'status': 'done'}, company=self.alpha, instance=task))
        record.refresh_from_db()
        self.assertEqual(record.status, 'resolved')

    def test_resolving_or_declining_a_request_completes_its_task(self):
        self.login()
        for kind, description in (('access', 'A copy please.'), ('deletion', 'Delete my account please.')):
            self.post('patient-data-request-create', self.request_data(kind=kind, description=description))
        self.login(self.admin)
        for description, status in (('A copy please.', 'resolved'), ('Delete my account please.', 'declined')):
            record = PatientDataRequest.objects.get(description=description)
            data = self.form_data('staff-data-request-detail', record.pk, status='in_review', body='Looking into it.')
            self.post('staff-data-request-detail', data, record.pk)
            record.task.refresh_from_db()
            self.assertEqual(record.task.status, 'open')
            data = self.form_data('staff-data-request-detail', record.pk, status=status, body='Done.')
            self.post('staff-data-request-detail', data, record.pk)
            record.task.refresh_from_db()
            self.assertEqual(record.task.status, 'done')
            self.assertTrue(AuditEvent.objects.filter(action='task.completed', target_id=str(record.task.pk), actor=self.admin).exists())

    def test_staff_data_requests_have_a_search_with_status_and_type_filters_before_it(self):
        self.login(self.admin)
        response = self.get('staff-data-requests')
        self.assertNotContains(response, 'Apply filters')
        self.assertEqual([section['label'] for section in response.context['filter_menu']['sections']], ['Status', 'Type'])
        self.assertContains(response, 'data-conversation-search')
        listed = lambda **query: {item.pk for item in self.get('staff-data-requests', **query).context['page_obj']}
        self.assertEqual(listed(kind=['correction', 'access']), {self.request_record.pk, self.other_request.pk})
        self.assertEqual(listed(kind='correction'), {self.request_record.pk})
        self.assertEqual(listed(q='Other'), {self.other_request.pk})
        # A bad value shows nothing, and never another practice's requests.
        self.assertEqual(listed(status='nonsense'), set())
        self.assertEqual(listed(q='Linked'), set())

    def test_reply_status_starts_on_resolved_and_never_offers_submitted(self):
        self.login(self.admin)
        field = self.get('staff-data-request-detail', self.request_record.pk).context['form']['status']
        self.assertEqual([value for value, _ in field.field.choices], ['resolved', 'in_review', 'declined'])
        self.assertEqual(field.value(), 'resolved')
        data = self.form_data('staff-data-request-detail', self.request_record.pk, status='open', body='Still waiting.')
        self.assertTrue(self.post('staff-data-request-detail', data, self.request_record.pk).context['form'].errors)

    def test_no_data_requests_tab_or_count(self):
        # Dr Czech, 26 Nov 2026: no Data requests tab under Administration, for anyone, and no count of open requests
        # on the menu. Earlier requests stay at their address for a Super Admin.
        for user in (self.super_admin, self.admin, self.doctor):
            self.login(user)
            page = self.get('staff-tasks')
            self.assertNotContains(page, 'open data request')
            self.assertNotContains(page, f'href="{self.url("staff-data-requests")}"')
        self.login(self.super_admin)
        self.assertNotContains(self.get('staff-leads'), '>Data requests<')
        self.assertNotContains(self.client.get(reverse('portal:staff-menu-section', args=['administration'])), 'open data request')
        self.assertEqual(self.get('staff-data-requests').status_code, 200)

    def test_staff_request_head_does_not_audit_and_get_does(self):
        PracticeSettings.objects.update_or_create(company=self.alpha, defaults={'store_view_log': True})
        self.login(self.admin)
        before = AuditEvent.objects.filter(action='privacy.request_viewed').count()
        self.client.head(self.url('staff-data-request-detail', self.request_record.pk))
        self.assertEqual(AuditEvent.objects.filter(action='privacy.request_viewed').count(), before)
        response = self.get('staff-data-request-detail', self.request_record.pk)
        self.assertEqual(AuditEvent.objects.filter(action='privacy.request_viewed').count(), before + 1)
        self.assertIn('no-store', response.headers['Cache-Control'])

    def test_response_list_paginates_without_leaks(self):
        self.login()
        for index in range(21):
            PatientDataRequestReply.objects.create(company=self.alpha, data_request=self.request_record, author=self.admin,
                body=f'Response {index}', status='in_review', submission_key=uuid.uuid4())
        self.assertEqual(len(self.get('patient-data-request-detail', self.request_record.pk, page=2).context['page_obj']), 1)

    def test_profile_hides_the_request_list_but_keeps_the_dialog(self):
        self.login()
        response = self.get('patient-profile')
        self.assertNotContains(response, 'My data requests')
        self.assertNotContains(response, 'id="profile-requests"')
        self.assertNotIn('page_obj', response.context)
        self.assertContains(response, 'id="new-data-request"')
        self.assertContains(response, f'action="{self.url("patient-data-request-create")}"')

    def test_data_requests_cannot_be_edited_or_deleted_by_patient_post(self):
        self.login()
        self.assertEqual(self.post('patient-data-request-detail', {'description': 'overwrite'}, self.request_record.pk).status_code, 405)
        self.assertEqual(self.client.delete(self.url('patient-data-request-detail', self.request_record.pk)).status_code, 405)

    def test_access_history_only_actor_permitted_practices_and_sanitized_fields(self):
        AuditEvent.objects.create(company=self.alpha, actor=self.super_admin, patient=self.patient, action='privacy.request_viewed',
            target_type='care.patientdatarequest', target_id='PATIENT_IDENTIFIER_SECRET', metadata={'body': 'METADATA_SECRET'}, ip_address='192.0.2.90')
        AuditEvent.objects.create(company=self.beta, actor=self.super_admin, action='privacy.preference_updated')
        AuditEvent.objects.create(company=self.alpha, actor=self.doctor, action='OTHER_ACTOR_ACTION_SECRET')
        AuditEvent.objects.create(company=self.hidden, actor=self.super_admin, action='INACTIVE_PRACTICE_ACTION_SECRET')
        AuditEvent.objects.create(company=self.alpha, actor=self.super_admin, action='UNKNOWN_ACTION_SECRET', target_type='UNKNOWN_TARGET_SECRET')
        self.login(self.super_admin)
        response = self.get('account-access-history', scope='all')
        # View events are never listed, even when stored.
        self.assertEqual(len(response.context['access_rows']), 2)
        for secret in ('METADATA_SECRET', '192.0.2.90', 'PATIENT_IDENTIFIER_SECRET', 'OTHER_ACTOR_ACTION_SECRET',
                       'INACTIVE_PRACTICE_ACTION_SECRET', 'UNKNOWN_ACTION_SECRET', 'UNKNOWN_TARGET_SECRET', 'Private Person'):
            self.assertNotContains(response, secret)
        self.assertNotContains(response, 'Privacy request viewed')
        self.assertEqual(len(self.get('account-access-history').context['access_rows']), 1)
        # Only Super Admins have it (22 Oct 2026).
        for actor in (self.admin, self.doctor):
            self.login(actor)
            self.assertEqual(self.client.get(self.url('account-access-history')).status_code, 403)

    def test_access_history_invalid_scope_no_data_and_no_incidental_writes(self):
        self.login(self.super_admin)
        before = AuditEvent.objects.count()
        response = self.get('account-access-history', scope='everyone')
        self.assertTrue(response.context['filter_form'].errors)
        self.assertEqual(response.context['access_rows'], [])
        self.assertEqual(AuditEvent.objects.count(), before)

    def test_my_profile_no_longer_lists_recorded_consents(self):
        # Dr Czech, 29 Nov 2026: the Recorded Consent card and its Read dialogs are gone; the records stay for staff.
        telehealth = ConsentRecord.objects.create(company=self.alpha, patient=self.patient, user=self.user, consent_type='telehealth',
                                                  document_version='t1', accepted=True, accepted_at=timezone.now())
        AuditEvent.objects.create(company=self.alpha, actor=self.user, patient=self.patient, action='privacy.preference_updated')
        self.login()
        response = self.get('patient-profile')
        for removed in ('Recorded Consent', 'profile-consents', f'consent-text-{self.consent.pk}', f'consent-text-{telehealth.pk}',
                        'Approved combined notice', 'Withdraw Marketing Consent'):
            self.assertNotContains(response, removed)
        self.assertNotIn('consents', response.context)
        self.assertEqual(ConsentRecord.objects.filter(pk__in=(self.consent.pk, telehealth.pk)).count(), 2)
        # The old text links and the recent activity log are gone.
        for removed in ('Published terms', 'Published privacy notice', 'Your recent account activity', 'Communication preferences updated'):
            self.assertNotContains(response, removed)
        self.assertNotContains(response, '192.0.2.45')

    def policy_data(self, **changes):
        values = dict(kind='service', body='Actual approved updated text.',
                      effective_from=timezone.localdate().isoformat())
        values.update(changes)
        return self.form_data('policy-create', **values)

    def test_policy_management_super_admin_only(self):
        for actor in (self.user, self.doctor, self.admin):
            self.login(actor)
            for name in ('policy-list', 'policy-create'):
                self.assertEqual(self.get(name).status_code, 403)
        self.login(self.super_admin)
        self.assertEqual(self.get('policy-list').status_code, 200)

    def test_policy_publishing_creates_version_with_hash_without_changing_consent(self):
        self.login(self.super_admin)
        before = list(ConsentRecord.objects.values())
        data = self.policy_data()
        response = self.post('policy-create', data)
        self.assertEqual(response.status_code, 302)
        # Numbered after the kind's last version and titled as its kind (Dr Czech, 26 Nov 2026).
        document = ConsentDocument.objects.get(company=self.alpha, kind='service', version='2')
        self.assertEqual(document.title, 'Privacy Policy')
        self.assertEqual(document.content_hash, hashlib.sha256(data['body'].encode()).hexdigest())
        self.assertEqual(list(ConsentRecord.objects.values()), before)
        self.document.refresh_from_db()
        self.assertIn('Alpha actual policy text', self.document.body)
        # The list: the new version is Active and the first Replaced; Read version opens each one's text.
        page = self.get('policy-list')
        self.assertEqual({row.pk: row.status for row in page.context['page_obj']}, {document.pk: 'Active', self.document.pk: 'Replaced'})
        self.assertContains(page, f'data-modal-open="policy-text-{document.pk}"', html=False)
        self.assertContains(page, '<div class="privacy-document" tabindex="0" role="region" aria-label="Privacy Policy, version 2">Actual approved updated text.</div>', html=False)
        self.assertNotContains(page, 'View the current public notice')
        self.assertNotContains(page, 'Public pages use the most recent')
        # The next is version 3, of the Terms and Conditions too only once it has one.
        self.post('policy-create', self.policy_data(kind='telehealth', body='Approved terms.'))
        self.assertEqual(ConsentDocument.objects.get(company=self.alpha, kind='telehealth', body='Approved terms.').version, '1')

    def test_policy_types_are_the_terms_and_the_privacy_policy(self):
        self.login(self.super_admin)
        form = self.get('policy-create').context['form']
        self.assertEqual(list(form.fields), ['kind', 'body', 'effective_from'])
        self.assertEqual(form.fields['kind'].choices, [('telehealth', 'Terms and Conditions'), ('service', 'Privacy Policy')])
        response = self.post('policy-create', self.policy_data(kind='marketing'))
        self.assertTrue(response.context['form'].errors)
        self.assertFalse(ConsentDocument.objects.filter(kind='marketing').exists())

    def test_policy_repeat_is_idempotent(self):
        self.login(self.super_admin)
        data = self.policy_data()
        self.post('policy-create', data)
        before = (ConsentDocument.objects.count(), AuditEvent.objects.count())
        self.post('policy-create', data)
        self.assertEqual((ConsentDocument.objects.count(), AuditEvent.objects.count()), before)
        # New wording is the next version; the earlier ones never change.
        self.post('policy-create', {**data, 'body': 'Newer wording'})
        self.assertEqual(ConsentDocument.objects.get(company=self.alpha, kind='service', version='2').body, data['body'])
        self.assertEqual(ConsentDocument.objects.get(company=self.alpha, kind='service', version='3').body, 'Newer wording')

    def test_policy_publish_has_no_confirm_tick_and_requires_a_valid_date(self):
        # Publish Version is the confirmation; there's no "approved for publication" tick (Dr Czech, 30 Nov 2026).
        self.login(self.super_admin)
        page = self.get('policy-create')
        self.assertNotContains(page, 'approved for publication')
        self.assertNotContains(page, 'confirm_publication')
        response = self.post('policy-create', self.policy_data(effective_from='9999-12-31'))
        self.assertTrue(response.context['form'].errors)
        self.assertFalse(ConsentDocument.objects.filter(version='2').exists())

    def test_policy_stale_practice_does_not_publish_elsewhere(self):
        self.login(self.super_admin)
        data = self.policy_data()
        self.login(self.super_admin, self.beta)
        response = self.post('policy-create', data)
        self.assertTrue(response.context['form'].non_field_errors())
        self.assertFalse(ConsentDocument.objects.filter(version='2').exists())

    def test_public_policy_displays_actual_escaped_current_practice_document(self):
        for name in ('public-terms', 'public-privacy'):
            response = self.get(name, practice=self.alpha.pk)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Alpha actual policy text.')
            self.assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
            self.assertNotContains(response, '<script>alert(1)</script>')
            self.assertContains(response, 'Version v1')
            self.assertIn('no-store', response.headers['Cache-Control'])

    def test_future_and_inactive_policies_are_not_current_public_documents(self):
        ConsentDocument.objects.create(company=self.alpha, kind='service', version='future', title='Future', body='FUTURE_POLICY_SECRET',
            effective_from=timezone.localdate() + timedelta(days=1))
        ConsentDocument.objects.create(company=self.alpha, kind='service', version='inactive', title='Inactive', body='INACTIVE_POLICY_SECRET', is_active=False)
        response = self.get('public-terms', practice=self.alpha.pk)
        self.assertContains(response, 'Alpha actual policy text.')
        self.assertNotContains(response, 'FUTURE_POLICY_SECRET')
        self.assertNotContains(response, 'INACTIVE_POLICY_SECRET')

    def test_unpublished_practice_has_explicit_not_ready_state_not_invented_copy(self):
        response = self.get('public-privacy', practice=self.beta.pk)
        self.assertContains(response, 'No Current Notice Published')
        self.assertContains(response, 'Clinical onboarding is not ready')
        self.assertNotContains(response, 'Alpha actual policy text.')

    def test_public_invalid_or_inactive_practice_does_not_fallback_to_other_documents(self):
        for practice in ('invalid', self.hidden.pk, 999999):
            response = self.get('public-terms', practice=practice)
            self.assertTrue(response.context['practice_form'].errors)
            self.assertNotContains(response, 'Alpha actual policy text.')

    def test_public_contact_uses_configured_email_and_does_not_send_messages(self):
        before = AuditEvent.objects.count()
        response = self.get('public-contact', practice=self.alpha.pk)
        self.assertContains(response, 'support@example.test')
        self.assertContains(response, 'does not send a message or an email')
        self.assertEqual(AuditEvent.objects.count(), before)
        self.assertEqual(self.post('public-contact', {'message': 'Do not send'}).status_code, 405)

    def test_service_rechecks_deactivated_patient_account(self):
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            create_data_request(actor=self.user, company=self.alpha, patient=self.patient, kind='question',
                description='Not permitted', submission_key=uuid.uuid4())

    def test_service_rechecks_admin_membership_and_cross_tenant_request(self):
        with self.assertRaises(PermissionDenied):
            respond_to_data_request(actor=self.admin, company=self.alpha, data_request=self.foreign_request,
                body='Cross tenant', status='resolved', submission_key=uuid.uuid4(), expected_updated_at=self.foreign_request.updated_at.isoformat())
        CompanyMembership.objects.filter(company=self.alpha, user=self.admin).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            respond_to_data_request(actor=self.admin, company=self.alpha, data_request=self.request_record,
                body='Not permitted', status='resolved', submission_key=uuid.uuid4(), expected_updated_at=self.request_record.updated_at.isoformat())

    def test_policy_service_rechecks_role_and_cannot_replace_accepted_document(self):
        with self.assertRaises(PermissionDenied):
            publish_policy_version(actor=self.admin, company=self.alpha, kind='service', body='No',
                effective_from=timezone.localdate())
        with self.assertRaises(ValidationError):
            publish_policy_version(actor=self.super_admin, company=self.alpha, kind='service', body='   ',
                effective_from=timezone.localdate())
        publish_policy_version(actor=self.super_admin, company=self.alpha, kind='service', body='Overwrite',
            effective_from=timezone.localdate())
        self.document.refresh_from_db()
        self.assertEqual(self.document.version, 'v1')
        self.assertIn('Alpha actual policy text.', self.document.body)
        self.assertEqual(ConsentRecord.objects.get(pk=self.consent.pk).document_id, self.document.pk)

    def test_csrf_required_for_all_mutating_privacy_forms(self):
        client = Client(enforce_csrf_checks=True)
        for actor, names in ((self.user, ('patient-profile', 'patient-data-request-create')),
                             (self.super_admin, ('policy-create',))):
            client.force_login(actor)
            for name in names:
                self.assertEqual(client.post(self.url(name), {}).status_code, 403)

    def test_django_admin_cannot_overwrite_or_delete_policy_and_consent_history(self):
        from django.contrib import admin

        request = RequestFactory().get('/admin/')
        request.user = self.super_admin
        request.user.is_superuser = True
        request.user.is_staff = True
        for model, record in ((ConsentDocument, self.document), (ConsentRecord, self.consent)):
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request, record))
            self.assertFalse(model_admin.has_delete_permission(request, record))
            with self.assertRaises(PermissionDenied):
                model_admin.save_model(request, record, None, True)
            with self.assertRaises(PermissionDenied):
                model_admin.delete_model(request, record)
            with self.assertRaises(PermissionDenied):
                model_admin.delete_queryset(request, model.objects.all())
        self.assertTrue(ConsentRecord.objects.filter(pk=self.consent.pk).exists())
        self.assertTrue(ConsentDocument.objects.filter(pk=self.document.pk).exists())


@override_settings(MULTI_PRACTICE_ENABLED=True)
class PolicyPublishTransactionTests(TransactionTestCase):
    """Publishing locks the practice row, so it must open its own transaction: Postgres refuses SELECT ... FOR UPDATE
    outside one, and Publish gave a Server Error (500) on the live site (8 Dec 2026). TestCase can't show this, as it
    runs every test inside a transaction, and SQLite ignores row locks, so this checks the save is inside one."""

    def test_publishing_runs_in_its_own_transaction(self):
        company = Company.objects.create(name='Policy Publish', slug='policy-publish')
        actor = get_user_model().objects.create_user(email='policy-publish@example.test')
        CompanyMembership.objects.create(company=company, user=actor, role='super_admin')
        saved_inside_transaction = []
        original_save = ConsentDocument.save

        def save(document, *args, **kwargs):
            saved_inside_transaction.append(connection.in_atomic_block)
            return original_save(document, *args, **kwargs)

        self.assertFalse(connection.in_atomic_block)
        with patch.object(ConsentDocument, 'save', save):
            document, created = publish_policy_version(actor=actor, company=company, kind='service',
                                                       body='Approved terms.', effective_from=timezone.localdate())
        self.assertTrue(created)
        self.assertEqual(document.version, '1')
        self.assertEqual(saved_inside_transaction, [True])
