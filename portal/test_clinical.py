"""Clinical pages retain signed ownership boundaries and private PDF delivery."""

from django.test import override_settings
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from care.clinical import create_lab_request, mark_lab_done, review_lab_request, save_consultation, submit_lab_result, undo_lab_done
from care.models import Appointment, AuditEvent, ClinicalEncounter, ClinicalNote, ClinicalTask, ClinicianAssignment, LabRequest, LabResult
from care.widgets import floor_quarter_hour
from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY, ACTIVE_PATIENT_COMPANY_SESSION_KEY

from .patient_workspace import workspace_url


PDF = b'%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF'


@override_settings(MULTI_PRACTICE_ENABLED=True)
class ClinicalPortalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Alpha Clinical Pages', slug='alpha-clinical-pages')
        cls.beta = Company.objects.create(name='Beta Clinical Pages', slug='beta-clinical-pages')
        users = get_user_model().objects
        cls.doctor = users.create_user(email='clinical-pages-doctor@example.test')
        cls.colleague = users.create_user(email='clinical-pages-colleague@example.test')
        cls.admin = users.create_user(email='clinical-pages-admin@example.test')
        cls.super_admin = users.create_user(email='clinical-pages-super@example.test')
        cls.patient_user = users.create_user(email='clinical-pages-patient@example.test')
        cls.other_user = users.create_user(email='clinical-pages-other@example.test')
        for user, role in ((cls.doctor, 'doctor'), (cls.colleague, 'doctor'), (cls.admin, 'practice_admin'), (cls.super_admin, 'super_admin')):
            CompanyMembership.objects.create(company=cls.company, user=user, role=role)
        CompanyMembership.objects.create(company=cls.beta, user=cls.doctor, role='doctor')
        cls.patient = Patient.objects.create(company=cls.company, user=cls.patient_user, first_name='Alice', last_name='Clinical Patient',
                                             assigned_doctor=cls.doctor)
        cls.other_patient = Patient.objects.create(company=cls.company, user=cls.other_user, first_name='Beth', last_name='Other Patient',
                                                   assigned_doctor=cls.doctor)
        cls.beta_patient = Patient.objects.create(company=cls.beta, user=cls.patient_user, first_name='Alice', last_name='Beta Patient',
                                                  assigned_doctor=cls.doctor)
        # The colleague was Alice's clinician before: they read her record but no longer change it.
        ClinicianAssignment.objects.create(company=cls.company, patient=cls.patient, clinician=cls.colleague, ended_at=timezone.now())
        cls.occurred_at = floor_quarter_hour(timezone.now() - timedelta(hours=1))

    def login(self, user=None, company=None, client=None):
        client = client or self.client
        self.actor = user or self.doctor
        client.force_login(self.actor)
        session = client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = (company or self.company).pk
        session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = (company or self.company).pk
        session.save()

    def encounter(self, **overrides):
        values = {'company': self.company, 'patient': self.patient, 'actor': self.doctor,
                  'summary': 'Author-only draft narrative.', 'occurred_at': self.occurred_at, 'submission_key': uuid.uuid4()}
        values.update(overrides)
        return save_consultation(**values)

    def lab(self, **overrides):
        values = {'company': self.company, 'patient': self.patient, 'actor': self.doctor,
                  'panel_name': 'HbA1c and lipids', 'submission_key': uuid.uuid4()}
        values.update(overrides)
        return create_lab_request(**values)

    def uploaded_lab(self, **overrides):
        lab = self.lab(**overrides)
        submit_lab_result(lab_request=lab, actor=lab.requested_by, filename='clinical-report.pdf', content=PDF)
        lab.refresh_from_db()
        return lab

    def token(self, *, kind='consultation', record=None, patient=None, actor=None):
        from .clinical_forms import make_clinical_context

        patient = patient or self.patient
        request = RequestFactory().get('/consultations/')
        request.user = actor or self.actor
        return make_clinical_context(request, patient.company, patient, kind, record=record)

    def consultation_data(self, token, **overrides):
        data = {'clinical_context': token, 'appointment': '', 'occurred_at': self.occurred_at.isoformat(),
                'summary': 'Updated author narrative.', 'action': 'save'}
        data.update(overrides)
        return data

    def test_blood_tests_have_a_search_and_filters(self):
        # James, 20 Nov 2026: the standard tools at the top right of the table: a search, and Filters for Status,
        # Patient, Doctor and a Required by range.
        today = timezone.localdate()
        soon = self.lab(panel_name='HbA1c', due_on=today + timedelta(days=3))
        later = self.lab(patient=self.other_patient, panel_name='Thyroid TSH', due_on=today + timedelta(days=30))
        self.login(self.super_admin)
        url = reverse('portal:clinical-labs')
        page = self.client.get(url)
        self.assertContains(page, 'data-conversation-search')
        self.assertContains(page, 'aria-label="Filter blood tests"')
        self.assertNotContains(page, 'Find a request')

        def shown(**query):
            return [lab.pk for lab in self.client.get(url, query).context['lab_requests']]

        self.assertEqual(shown(q='thyroid'), [later.pk])
        self.assertEqual(shown(q='Beth'), [later.pk])
        self.assertEqual(shown(patient=self.patient.pk), [soon.pk])
        self.assertEqual(set(shown(doctor=self.doctor.pk)), {soon.pk, later.pk})
        self.assertEqual(shown(doctor=self.colleague.pk), [])
        self.assertEqual(shown(due_from=(today + timedelta(days=1)).isoformat(), due_to=(today + timedelta(days=10)).isoformat()), [soon.pk])
        self.assertEqual(shown(due_from=(today + timedelta(days=10)).isoformat()), [later.pk])
        self.assertEqual(shown(status='reviewed'), [])
        self.assertEqual(set(shown(status='all')), {soon.pk, later.pk})
        # One patient picked (as the patient page's link does) offers Request blood tests for them.
        self.assertEqual(self.client.get(url, {'patient': self.patient.pk}).context['selected_patient'], self.patient)
        self.assertContains(self.client.get(url, {'due_from': (today + timedelta(days=9)).isoformat(),
                                                  'due_to': today.isoformat()}), 'The end date must be on or after the start date.')

    def test_consultations_have_a_search_and_filters(self):
        # James, 20 Nov 2026: a search, and Filters for Status, Patient, Clinician and the date (one day or a range).
        earlier = self.encounter(sign=True, occurred_at=floor_quarter_hour(timezone.now() - timedelta(days=10)))
        latest = self.encounter(patient=self.other_patient, sign=True)
        self.login(self.super_admin)
        url = reverse('portal:clinical-consultations')
        page = self.client.get(url)
        self.assertContains(page, 'data-conversation-search')
        self.assertContains(page, 'aria-label="Filter consultations"')
        self.assertContains(page, 'Leave empty for just the one day.')
        self.assertNotContains(page, 'Find a consultation')

        def shown(**query):
            return [encounter.pk for encounter in self.client.get(url, query).context['consultations']]

        day = timezone.localtime(earlier.occurred_at).date()
        # One date is that day, whichever field it's in; two are a range.
        self.assertEqual(shown(date_from=day.isoformat()), [earlier.pk])
        self.assertEqual(shown(date_to=day.isoformat()), [earlier.pk])
        self.assertEqual(shown(date_from=day.isoformat(), date_to=timezone.localdate().isoformat()), [latest.pk, earlier.pk])
        self.assertEqual(shown(patient=self.other_patient.pk), [latest.pk])
        self.assertEqual(shown(clinician=self.doctor.pk), [latest.pk, earlier.pk])
        self.assertEqual(shown(clinician=self.colleague.pk), [])
        self.assertEqual(shown(q='Beth'), [latest.pk])
        self.assertEqual(shown(status='draft'), [])

    def test_anonymous_clinical_and_patient_lab_pages_require_login(self):
        for route in ('clinical-consultations', 'clinical-labs', 'patient-labs'):
            url = reverse(f'portal:{route}')
            self.assertRedirects(self.client.get(url), f'{reverse("accounts:login")}?next={url}', fetch_redirect_response=False)

    def test_practice_admin_and_patient_accounts_cannot_open_staff_clinical_pages(self):
        encounter = self.encounter()
        lab = self.lab()
        for user in (self.admin, self.patient_user):
            self.login(user)
            for route, args in (
                ('clinical-consultations', []), ('clinical-labs', []),
                ('clinical-consultation-detail', [encounter.pk]), ('clinical-lab-detail', [lab.pk]),
            ):
                with self.subTest(user=user.email, route=route):
                    self.assertEqual(self.client.get(reverse(f'portal:{route}', args=args)).status_code, 403)

    def test_consultation_drafts_are_author_only_but_signed_records_are_clinically_readable(self):
        own = self.encounter()
        other_draft = self.encounter(actor=self.colleague, summary='Hidden colleague draft narrative.')
        other_signed = self.encounter(actor=self.colleague, summary='Shared signed narrative.', sign=True)
        foreign = self.encounter(company=self.beta, patient=self.beta_patient, summary='Foreign practice narrative.', sign=True)
        self.login()
        self.assertEqual(self.client.get(reverse('portal:clinical-consultation-detail', args=[other_draft.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('portal:clinical-consultation-detail', args=[foreign.pk])).status_code, 404)
        # The practice-wide list (Super Admins; clinicians work from the record) shows signed notes, never drafts.
        self.login(self.super_admin)
        response = self.client.get(reverse('portal:clinical-consultations'), {'status': 'all'})
        self.assertContains(response, reverse('portal:clinical-consultation-detail', args=[other_signed.pk]))
        for hidden in (own, other_draft, foreign):
            self.assertNotContains(response, reverse('portal:clinical-consultation-detail', args=[hidden.pk]))
        self.assertEqual(self.client.get(reverse('portal:clinical-consultation-detail', args=[own.pk])).status_code, 404)
        self.assertContains(self.client.get(reverse('portal:clinical-consultation-detail', args=[other_signed.pk])), 'Shared signed narrative.')

    def test_read_permission_never_grants_other_doctors_or_super_admin_edit_permission(self):
        encounter = self.encounter(sign=True)
        for actor, status in ((self.colleague, 302), (self.super_admin, 403)):
            # A past clinician is sent back to the record they can only read; a Super Admin is refused.
            self.login(actor)
            response = self.client.post(reverse('portal:clinical-consultation-detail', args=[encounter.pk]), self.consultation_data(self.token(record=encounter)))
            self.assertEqual(response.status_code, status)
        encounter.refresh_from_db()
        self.assertEqual(encounter.clinical_summary, 'Author-only draft narrative.')

    def test_doctor_creates_consultation_from_patient_page_and_replay_deduplicates(self):
        self.login()
        url = reverse('portal:clinical-consultation-create', args=[self.patient.pk])
        response = self.client.get(url)
        token = response.context['clinical_context']
        data = self.consultation_data(token)
        first = self.client.post(url, data)
        encounter = ClinicalEncounter.objects.get()
        self.assertRedirects(first, reverse('portal:clinical-consultation-detail', args=[encounter.pk]), fetch_redirect_response=False)
        self.assertEqual((encounter.company_id, encounter.patient_id, encounter.clinician_id), (self.company.pk, self.patient.pk, self.doctor.pk))
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual((ClinicalEncounter.objects.count(), ClinicalTask.objects.count()), (1, 1))

    def test_sign_action_requires_confirmation_and_creates_immutable_snapshot(self):
        encounter = self.encounter()
        self.login()
        url = reverse('portal:clinical-consultation-detail', args=[encounter.pk])
        token = self.client.get(url).context['clinical_context']
        data = self.consultation_data(token, action='sign')
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Updated author narrative.', status_code=400)
        encounter.refresh_from_db()
        self.assertEqual(encounter.status, 'draft')
        self.assertFalse(ClinicalNote.objects.exists())
        response = self.client.post(url, {**data, 'confirm_signature': 'on'})
        self.assertEqual(response.status_code, 302)
        encounter.refresh_from_db()
        self.assertEqual(encounter.status, 'signed')
        self.assertEqual(encounter.signed_note.body, 'Updated author narrative.')
        self.assertEqual(encounter.signing_task.status, 'done')

    def test_stale_consultation_revision_preserves_the_newer_draft(self):
        encounter = self.encounter()
        self.login()
        url = reverse('portal:clinical-consultation-detail', args=[encounter.pk])
        token = self.client.get(url).context['clinical_context']
        self.assertEqual(self.client.post(url, self.consultation_data(token, summary='First tab latest draft.')).status_code, 302)
        response = self.client.post(url, self.consultation_data(token, summary='Stale second tab draft.'))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Stale second tab draft.', status_code=400)
        encounter.refresh_from_db()
        self.assertEqual(encounter.clinical_summary, 'First tab latest draft.')

    def test_missing_invalid_expired_and_other_user_context_cannot_create_consultations(self):
        self.login()
        url = reverse('portal:clinical-consultation-create', args=[self.patient.pk])
        for token in ('', 'invalid-token', self.token(actor=self.colleague)):
            with self.subTest(token=token[:20]):
                response = self.client.post(url, self.consultation_data(token))
                self.assertEqual(response.status_code, 400)
                self.assertFalse(ClinicalEncounter.objects.exists())
        token = self.token()
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 12 * 3600 + 1):
            response = self.client.post(url, self.consultation_data(token))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ClinicalEncounter.objects.exists())

    def test_stale_practice_or_different_record_context_cannot_write(self):
        first = self.encounter()
        second = self.encounter()
        self.login()
        token = self.token(record=first)
        response = self.client.post(reverse('portal:clinical-consultation-detail', args=[second.pk]), self.consultation_data(token))
        self.assertEqual(response.status_code, 400)
        second.refresh_from_db()
        self.assertEqual(second.clinical_summary, 'Author-only draft narrative.')
        create_token = self.token()
        self.client.post(reverse('portal:activate-company', args=[self.beta.slug]), {'next': reverse('portal:clinical-consultations')})
        response = self.client.post(reverse('portal:clinical-consultation-create', args=[self.beta_patient.pk]), self.consultation_data(create_token))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ClinicalEncounter.objects.filter(company=self.beta).exists())

    def test_clinical_lists_are_paginated_and_filters_do_not_broaden_scope(self):
        for number in range(21):
            self.encounter(summary=f'Paged consultation {number}', sign=True)
        self.login(self.super_admin)
        first = self.client.get(reverse('portal:clinical-consultations'), {'status': 'all'})
        second = self.client.get(reverse('portal:clinical-consultations'), {'status': 'all', 'page': 2})
        self.assertEqual(len(first.context['page_obj']), 20)
        self.assertEqual(len(second.context['page_obj']), 1)
        invalid = self.client.get(reverse('portal:clinical-consultations'), {'status': 'invented'})
        self.assertEqual(list(invalid.context['page_obj']), [])
        foreign_filter = self.client.get(reverse('portal:clinical-consultations'), {'patient': self.beta_patient.pk})
        self.assertEqual(list(foreign_filter.context['page_obj']), [])

    def test_clinicians_are_sent_from_the_practice_wide_lists_to_the_overview_with_a_reason(self):
        self.login()
        for name, reason in (('clinical-consultations', 'Consultation notes are on each patient’s record'),
                             ('clinical-labs', 'Blood tests are on each patient’s record'),
                             ('compounding-list', 'Your compounding records open from My tasks.')):
            with self.subTest(page=name):
                response = self.client.get(reverse(f'portal:{name}'), follow=True)
                self.assertRedirects(response, reverse('portal:desktop-dashboard'))
                self.assertContains(response, 'class="flash-message toast error"')
                self.assertContains(response, reason)
        # Authorisations open for doctors too, with their own patients' (James, 26 Nov 2026).
        self.assertEqual(self.client.get(reverse('portal:treatment-authorisations')).status_code, 200)
        self.login(self.super_admin)
        for name in ('clinical-consultations', 'clinical-labs', 'treatment-authorisations', 'compounding-list'):
            with self.subTest(page=name, role='super_admin'):
                self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 200)

    def test_a_clinician_never_assigned_to_the_patient_is_sent_to_all_patients(self):
        stranger = get_user_model().objects.create_user(email='clinical-pages-stranger@example.test')
        CompanyMembership.objects.create(company=self.company, user=stranger, role='doctor', clinician_type='doctor')
        signed = self.encounter(sign=True)
        lab = self.uploaded_lab()
        self.login(stranger)
        for url in (reverse('portal:patient-detail', args=[self.patient.pk]),
                    reverse('portal:clinical-consultation-detail', args=[signed.pk]),
                    reverse('portal:clinical-lab-detail', args=[lab.pk]),
                    reverse('portal:clinical-lab-result-download', args=[lab.pk]),
                    reverse('portal:clinical-consultation-create', args=[self.patient.pk])):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertRedirects(response, reverse('portal:patient-list'))
                self.assertContains(response, 'You can only open the records of patients who are, or were, assigned to you.')

    def test_a_past_clinician_reads_the_record_but_cannot_change_it(self):
        signed = self.encounter(sign=True)
        self.login(self.colleague)
        record = self.client.get(reverse('portal:patient-detail', args=[self.patient.pk]))
        self.assertContains(record, 'You looked after Alice before, so you can read this record but not change it.')
        self.assertContains(self.client.get(reverse('portal:clinical-consultation-detail', args=[signed.pk])), signed.clinical_summary)
        # The Consultations tab (doctors see it since 29 Nov 2026) lists them, but a past clinician can't start one.
        consultations = self.client.get(reverse('portal:patient-detail', args=[self.patient.pk]), {'tab': 'consultations'})
        self.assertEqual(consultations.status_code, 200)
        self.assertNotContains(consultations, reverse('portal:clinical-consultation-create', args=[self.patient.pk]))
        self.assertNotContains(record, 'Create note')
        created = self.client.post(reverse('portal:patient-note-create', args=[self.patient.pk]),
                                   {'note_type': 'general', 'body': 'Not mine to add'}, follow=True)
        self.assertRedirects(created, workspace_url(self.patient))
        self.assertContains(created, 'Only Alice’s current clinician can change this record. You can still read it.')

    def test_a_clinician_covering_an_appointment_writes_notes_but_changes_nothing_else(self):
        cover = get_user_model().objects.create_user(email='clinical-pages-cover@example.test', first_name='Cee', last_name='Cover')
        CompanyMembership.objects.create(company=self.company, user=cover, role='doctor', clinician_type='doctor')
        appointment = Appointment.objects.create(company=self.company, patient=self.patient, clinician=cover,
                                                 starts_at=timezone.now() + timedelta(days=1), duration_minutes=30)
        self.login(cover)
        record = reverse('portal:patient-detail', args=[self.patient.pk])
        page = self.client.get(record)
        self.assertContains(page, f'You’re covering Alice’s appointment on {timezone.localtime(appointment.starts_at):%-d %b}')
        self.assertNotContains(page, 'Click an underlined value to edit')
        # Notes are written from the Overview's log, the Consultations tab (doctors see it since 29 Nov 2026) or a
        # consultation's own page.
        self.assertContains(page, 'Create Note')
        self.assertContains(self.client.get(record, {'tab': 'consultations'}),
                            reverse('portal:clinical-consultation-create', args=[self.patient.pk]))
        self.assertEqual(self.client.get(reverse('portal:clinical-consultation-create', args=[self.patient.pk])).status_code, 200)
        saved = self.client.post(reverse('portal:patient-note-create', args=[self.patient.pk]),
                                 {'return_to': 'overview', 'body': 'Covered the review call.'})
        note = ClinicalNote.objects.get(author=cover, patient=self.patient, body='Covered the review call.')
        self.assertRedirects(saved, f'{workspace_url(self.patient)}#log-note-{note.pk}', fetch_redirect_response=False)
        # Nothing else: a task, for example, is the patient's own clinician's to add.
        refused = self.client.post(reverse('portal:patient-task-create', args=[self.patient.pk]), {'title': 'Not mine'}, follow=True)
        self.assertRedirects(refused, workspace_url(self.patient))
        self.assertContains(refused, 'As cover for Alice’s appointment you can write notes')
        # Two weeks after the appointment the cover ends and the record is read-only.
        Appointment.objects.filter(pk=appointment.pk).update(starts_at=timezone.now() - timedelta(days=15))
        self.assertContains(self.client.get(record), 'You looked after Alice before, so you can read this record but not change it.')
        late = self.client.post(reverse('portal:patient-note-create', args=[self.patient.pk]), {'note_type': 'phone', 'body': 'Late'}, follow=True)
        self.assertContains(late, 'Only Alice’s current clinician can change this record.')
        # A cancelled booking gives no access at all.
        Appointment.objects.filter(pk=appointment.pk).update(status=Appointment.Status.CANCELLED)
        self.assertRedirects(self.client.get(record), reverse('portal:patient-list'), fetch_redirect_response=False)

    def test_a_clinicians_patient_list_marks_past_and_covered_patients(self):
        Appointment.objects.create(company=self.company, patient=self.other_patient, clinician=self.colleague,
                                   starts_at=timezone.now() + timedelta(days=2), duration_minutes=30)
        self.login(self.colleague)
        listed = {patient.first_name: patient.record_access_label
                  for patient in self.client.get(reverse('portal:patient-list')).context['patients']}
        self.assertEqual(listed, {'Alice': 'Past patient', 'Beth': 'Covering'})
        self.login()
        page = self.client.get(reverse('portal:patient-list'))
        self.assertEqual({patient.first_name: patient.record_access_label for patient in page.context['patients']},
                         {'Alice': '', 'Beth': ''})
        self.assertNotContains(page, 'console-status--past')

    def test_old_request_page_sends_doctors_to_the_overview_and_takes_no_posts(self):
        # Blood tests are requested on the record's Overview, with the PathCare form and a Required by date.
        self.login()
        url = reverse('portal:clinical-lab-create', args=[self.patient.pk])
        self.assertRedirects(self.client.get(url), f'{reverse("portal:patient-detail", args=[self.patient.pk])}?tab=overview#record-bloods',
                             fetch_redirect_response=False)
        self.assertEqual(self.client.post(url, {'panel_name': 'Requested blood panel'}).status_code, 405)
        self.assertFalse(LabRequest.objects.exists())

    def test_patient_marks_blood_tests_done_on_my_tasks_then_sees_review_pending_and_reviewed(self):
        lab = self.lab(due_on=timezone.localdate() + timedelta(days=7))
        self.login(self.patient_user)
        treatment = reverse('portal:patient-treatment')
        page = self.client.get(treatment)
        task = next(task for task in page.context['tasks'] if task['title'] == 'Get your blood tests done')
        self.assertIn('your subscription and deliveries are paused until they are', task['body'])
        done = task['actions'][0]
        self.assertEqual((done['label'], done['primary'], done['post']['action'], done['post']['next']), ('Mark as Done', True, 'done', 'tasks'))
        self.assertContains(page, '<input type="hidden" name="action" value="done">', html=True)
        open_before = page.context['open_task_count']
        self.assertRedirects(self.client.post(done['url'], done['post']), treatment, fetch_redirect_response=False)
        lab.refresh_from_db()
        self.assertEqual(lab.status, 'done')
        page = self.client.get(treatment)
        self.assertContains(page, 'Review pending')
        self.assertContains(page, 'Your blood tests are waiting for review')
        self.assertEqual(page.context['open_task_count'], open_before - 1)
        # The doctor’s review task opens the request, where Mark as reviewed is one click with an optional note.
        self.login()
        url = reverse('portal:clinical-lab-detail', args=[lab.pk])
        detail = self.client.get(url)
        self.assertContains(detail, 'marked these blood tests done')
        self.assertContains(detail, '>Mark as Reviewed</button>')
        self.client.post(url, {'clinical_context': detail.context['clinical_context'], 'action': 'review', 'review_note': ''})
        lab.refresh_from_db()
        self.assertEqual((lab.status, lab.review_task.status), ('reviewed', 'done'))
        self.login(self.patient_user)
        page = self.client.get(treatment)
        self.assertContains(page, 'Your blood tests have been reviewed')
        self.assertContains(page, '>Reviewed</span>')

    def test_patient_uploads_owned_pdf_but_cannot_address_other_records(self):
        lab = self.lab()
        other = self.lab(patient=self.other_patient)
        beta = self.lab(company=self.beta, patient=self.beta_patient)
        self.login(self.patient_user)
        for record in (other, beta):
            self.assertEqual(self.client.get(reverse('portal:patient-lab-detail', args=[record.pk])).status_code, 404)
        url = reverse('portal:patient-lab-detail', args=[lab.pk])
        token = self.client.get(url).context['clinical_context']
        response = self.client.post(url, {
            'clinical_context': token, 'action': 'upload',
            'report': SimpleUploadedFile('patient-report.pdf', PDF, content_type='application/pdf'),
        })
        self.assertEqual(response.status_code, 302)
        result = LabResult.objects.get()
        self.assertEqual((result.company_id, result.patient_id, result.uploaded_by_id), (self.company.pk, self.patient.pk, self.patient_user.pk))

    def test_invalid_pdf_upload_keeps_error_on_patient_page_without_creating_result(self):
        lab = self.lab()
        self.login(self.patient_user)
        url = reverse('portal:patient-lab-detail', args=[lab.pk])
        token = self.client.get(url).context['clinical_context']
        response = self.client.post(url, {
            'clinical_context': token, 'action': 'upload',
            'report': SimpleUploadedFile('not-a-report.pdf', b'not a PDF', content_type='application/pdf'),
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LabResult.objects.exists())
        lab.refresh_from_db()
        self.assertEqual(lab.status, 'requested')

    def test_the_requesting_doctor_or_a_super_admin_marks_done_blood_tests_as_not_done_but_the_patient_cannot(self):
        lab = self.lab()
        mark_lab_done(lab_request=lab, actor=self.patient_user)
        lab.refresh_from_db()
        review_task = lab.review_task
        url = reverse('portal:clinical-lab-detail', args=[lab.pk])
        # The patient can't: their page offers nothing, refuses the action, and the change itself refuses them.
        self.login(self.patient_user)
        patient_url = reverse('portal:patient-lab-detail', args=[lab.pk])
        patient_page = self.client.get(patient_url)
        self.assertNotContains(patient_page, 'Mark as Not Done')
        self.client.post(patient_url, {'clinical_context': patient_page.context['clinical_context'], 'action': 'undo_done'})
        lab.refresh_from_db()
        self.assertEqual(lab.status, 'done')
        # Nor can another doctor or a practice administrator.
        for user in (self.patient_user, self.colleague, self.admin):
            with self.subTest(user=user.email), self.assertRaises(PermissionDenied):
                undo_lab_done(lab_request=lab, actor=user)
        # The requesting doctor sets them back from the notice of the patient's Done.
        self.login()
        detail = self.client.get(url)
        self.assertContains(detail, 'value="undo_done">Mark as Not Done</button>')
        response = self.client.post(url, {'clinical_context': detail.context['clinical_context'], 'action': 'undo_done'})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        lab.refresh_from_db()
        review_task.refresh_from_db()
        self.assertEqual((lab.status, lab.done_at, lab.review_task_id, review_task.status), ('requested', None, None, 'cancelled'))
        self.assertTrue(AuditEvent.objects.filter(action='lab_request.done_undone', actor=self.doctor).exists())
        self.assertNotContains(self.client.get(url), 'Mark as Not Done')
        # The patient's My Tasks asks them to mark them done again.
        self.login(self.patient_user)
        page = self.client.get(reverse('portal:patient-treatment'))
        task = next(task for task in page.context['tasks'] if task['title'] == 'Get your blood tests done')
        self.assertEqual(task['actions'][0]['label'], 'Mark as Done')
        # Done again, a Super Admin who didn't ask for them can set them back too.
        mark_lab_done(lab_request=lab, actor=self.patient_user)
        self.login(self.super_admin)
        detail = self.client.get(url)
        self.assertContains(detail, 'Mark as Not Done')
        self.client.post(url, {'clinical_context': detail.context['clinical_context'], 'action': 'undo_done'})
        lab.refresh_from_db()
        self.assertEqual(lab.status, 'requested')
        # Once reviewed, they stay reviewed.
        review_lab_request(lab_request=lab, actor=self.doctor)
        with self.assertRaises(ValidationError):
            undo_lab_done(lab_request=lab, actor=self.doctor)

    def test_only_requestor_can_review_and_patient_never_sees_internal_review_text(self):
        lab = self.uploaded_lab()
        self.login(self.colleague)
        url = reverse('portal:clinical-lab-detail', args=[lab.pk])
        response = self.client.post(url, {'clinical_context': self.token(kind='lab', record=lab), 'action': 'review', 'review_note': 'Not my review'})
        self.assertRedirects(response, workspace_url(self.patient), fetch_redirect_response=False)
        self.login()
        token = self.client.get(url).context['clinical_context']
        response = self.client.post(url, {'clinical_context': token, 'action': 'review', 'review_note': 'Private interpretation not for patient display.'})
        self.assertEqual(response.status_code, 302)
        lab.refresh_from_db()
        self.assertEqual(lab.status, 'reviewed')
        self.assertEqual(lab.review_task.status, 'done')
        self.login(self.patient_user)
        for route, args in (('patient-labs', []), ('patient-lab-detail', [lab.pk]), ('patient-dashboard', [])):
            response = self.client.get(reverse(f'portal:{route}', args=args))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'Private interpretation not for patient display.')
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_pdf_download_is_owned_attachment_with_private_security_headers(self):
        lab = self.uploaded_lab()
        for user, route in (
            (self.doctor, 'clinical-lab-result-download'), (self.colleague, 'clinical-lab-result-download'),
            (self.super_admin, 'clinical-lab-result-download'), (self.patient_user, 'patient-lab-result-download'),
        ):
            with self.subTest(user=user.email):
                self.login(user)
                response = self.client.get(reverse(f'portal:{route}', args=[lab.pk]))
                self.assertEqual(response.status_code, 200)
                content = b''.join(response.streaming_content) if response.streaming else response.content
                self.assertEqual(content, PDF)
                self.assertEqual(response.headers['Content-Type'], 'application/pdf')
                self.assertTrue(response.headers['Content-Disposition'].startswith('attachment;'))
                self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
                self.assertIn('no-store', response.headers['Cache-Control'])
        self.login(self.other_user)
        self.assertEqual(self.client.get(reverse('portal:patient-lab-result-download', args=[lab.pk])).status_code, 404)
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse('portal:clinical-lab-result-download', args=[lab.pk])).status_code, 403)

    def test_cross_practice_pdf_download_is_not_found_even_with_membership_in_both(self):
        foreign = self.uploaded_lab(company=self.beta, patient=self.beta_patient)
        self.login()
        self.assertEqual(self.client.get(reverse('portal:clinical-lab-result-download', args=[foreign.pk])).status_code, 404)
        self.login(self.patient_user)
        self.assertEqual(self.client.get(reverse('portal:patient-lab-result-download', args=[foreign.pk])).status_code, 404)

    def test_every_clinical_write_requires_csrf(self):
        encounter = self.encounter()
        lab = self.lab()
        browser = Client(enforce_csrf_checks=True)
        self.login(client=browser)
        for route, args, data in (
            ('clinical-consultation-create', [self.patient.pk], self.consultation_data(self.token())),
            ('clinical-consultation-detail', [encounter.pk], self.consultation_data(self.token(record=encounter))),
            ('clinical-lab-detail', [lab.pk], {'clinical_context': self.token(kind='lab', record=lab), 'action': 'review', 'review_note': 'Blocked'}),
        ):
            with self.subTest(route=route):
                self.assertEqual(browser.post(reverse(f'portal:{route}', args=args), data).status_code, 403)
        self.login(self.patient_user, client=browser)
        self.assertEqual(browser.post(reverse('portal:patient-lab-detail', args=[lab.pk]), {
            'clinical_context': self.token(kind='lab', record=lab), 'action': 'upload',
            'report': SimpleUploadedFile('blocked.pdf', PDF, content_type='application/pdf'),
        }).status_code, 403)
        self.assertFalse(LabResult.objects.exists())

    def test_generic_task_completion_route_cannot_fake_a_clinical_signature(self):
        encounter = self.encounter()
        self.login(self.admin)
        self.client.post(reverse('portal:task-complete', args=[encounter.signing_task_id]), {})
        encounter.refresh_from_db()
        self.assertEqual(encounter.status, 'draft')
        self.assertEqual(encounter.signing_task.status, 'open')
        self.assertFalse(ClinicalNote.objects.exists())

    def test_signed_consultation_and_lab_internal_notes_are_absent_from_patient_pages(self):
        self.encounter(summary='Signed clinician narrative not for portal.', sign=True)
        lab = self.uploaded_lab()
        review_lab_request(lab_request=lab, actor=self.doctor, review_note='Internal laboratory interpretation.')
        self.login(self.patient_user)
        for route in ('patient-dashboard', 'patient-progress', 'patient-profile', 'patient-labs'):
            with self.subTest(route=route):
                response = self.client.get(reverse(f'portal:{route}'))
                self.assertNotContains(response, 'Signed clinician narrative not for portal.')
                self.assertNotContains(response, 'Internal laboratory interpretation.')

    def test_generated_tasks_link_to_clinical_workflows_without_generic_edit_or_complete(self):
        encounter = self.encounter()
        lab = self.uploaded_lab()
        self.login()
        response = self.client.get(reverse('portal:staff-tasks'))
        for task, workflow_url in (
            (encounter.signing_task, reverse('portal:clinical-consultation-detail', args=[encounter.pk])),
            (lab.review_task, reverse('portal:clinical-lab-detail', args=[lab.pk])),
        ):
            self.assertContains(response, f'href="{workflow_url}"')
            self.assertNotContains(response, f'href="{reverse("portal:task-edit", args=[task.pk])}"')
            self.assertNotContains(response, f'action="{reverse("portal:task-complete", args=[task.pk])}"')
            self.assertRedirects(self.client.get(reverse('portal:task-edit', args=[task.pk])), workflow_url, fetch_redirect_response=False)
            rendered = next(item for item in response.context['tasks'] if item.pk == task.pk)
            self.assertFalse(rendered.is_actionable)

    def test_administrators_cannot_follow_draft_task_links_or_use_generic_editor(self):
        encounter = self.encounter()
        task_url = reverse('portal:task-edit', args=[encounter.signing_task_id])
        draft_url = reverse('portal:clinical-consultation-detail', args=[encounter.pk])
        for actor in (self.admin, self.super_admin):
            self.login(actor)
            response = self.client.get(reverse('portal:staff-tasks'))
            self.assertNotContains(response, f'href="{draft_url}"')
            self.assertNotContains(response, encounter.clinical_summary)
            self.assertEqual(self.client.get(task_url).status_code, 403)
        for actor in (self.doctor, self.admin, self.super_admin):
            self.login(actor)
            self.assertEqual(self.client.post(task_url, {
                'title': 'Generic bypass', 'description': 'Generic edit', 'status': 'done',
                'priority': 'normal', 'patient': self.patient.pk, 'assigned_to': actor.pk,
            }).status_code, 403)
        encounter.refresh_from_db()
        self.assertEqual((encounter.status, encounter.signing_task.status), ('draft', 'open'))

    def test_other_doctors_patient_record_does_not_reveal_private_draft_task_links(self):
        encounter = self.encounter(summary='Private unsaved assessment details.')
        record = reverse('portal:patient-detail', args=[self.patient.pk])
        # Another doctor in the Clinician role has no Tasks tab, and their Overview doesn't show the draft either.
        self.login(self.colleague)
        overview = self.client.get(record, {'tab': 'tasks'}, follow=True)
        self.assertRedirects(overview, workspace_url(self.patient))
        self.assertNotContains(overview, 'Private unsaved assessment details.')
        self.assertNotContains(overview, f'href="{reverse("portal:clinical-consultation-detail", args=[encounter.pk])}"')
        # A Super Admin who is also a doctor, but not the draft's author, has the Tasks tab.
        super_doctor = get_user_model().objects.create_user(email='clinical-pages-super-doctor@example.test')
        CompanyMembership.objects.create(company=self.company, user=super_doctor, role='super_admin', clinician_type='doctor')
        self.login(super_doctor)
        response = self.client.get(record, {'tab': 'tasks'})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Private unsaved assessment details.')
        self.assertNotContains(response, f'href="{reverse("portal:clinical-consultation-detail", args=[encounter.pk])}"')
        task = next(item for item in response.context['tasks'] if item.pk == encounter.signing_task_id)
        self.assertTrue(task.is_clinical_workflow)
        self.assertEqual(task.workflow_url, '')

    def test_staff_practice_switch_preserves_clinical_sections_without_old_record_ids(self):
        encounter = self.encounter()
        lab = self.lab()
        for route, detail in (
            ('clinical-consultations', reverse('portal:clinical-consultation-detail', args=[encounter.pk])),
            ('clinical-labs', reverse('portal:clinical-lab-detail', args=[lab.pk])),
        ):
            for previous in (reverse(f'portal:{route}'), detail):
                with self.subTest(previous=previous):
                    self.login()
                    response = self.client.post(reverse('portal:activate-company', args=[self.beta.slug]), {
                        'next': f'{previous}?patient={self.patient.pk}&status=draft&page=3#old-record',
                    })
                    self.assertRedirects(response, reverse(f'portal:{route}'), fetch_redirect_response=False)
                    self.assertEqual(self.client.session[ACTIVE_COMPANY_SESSION_KEY], self.beta.pk)

    def test_switch_to_practice_admin_role_does_not_redirect_to_inaccessible_clinical_pages(self):
        CompanyMembership.objects.filter(company=self.beta, user=self.doctor).update(role='practice_admin', clinician_type='')
        for route in ('clinical-consultations', 'clinical-labs'):
            self.login()
            response = self.client.post(reverse('portal:activate-company', args=[self.beta.slug]), {
                'next': f'{reverse(f"portal:{route}")}?patient={self.patient.pk}',
            })
            self.assertRedirects(response, reverse('portal:desktop-dashboard'), fetch_redirect_response=False)
            self.assertEqual(self.client.get(reverse(f'portal:{route}')).status_code, 403)

    def test_patient_practice_switch_returns_to_lab_list_without_old_record_ids(self):
        lab = self.lab()
        for previous in (reverse('portal:patient-labs'), reverse('portal:patient-lab-detail', args=[lab.pk]),
                         reverse('portal:patient-lab-result-download', args=[lab.pk])):
            with self.subTest(previous=previous):
                self.login(self.patient_user)
                response = self.client.post(reverse('portal:activate-patient-company', args=[self.beta.slug]), {
                    'next': f'{previous}?status=uploaded&page=4#old-report',
                })
                self.assertRedirects(response, reverse('portal:patient-labs'), fetch_redirect_response=False)
                self.assertEqual(self.client.get(reverse('portal:patient-lab-detail', args=[lab.pk])).status_code, 404)

    def test_head_private_pdf_has_no_body_and_does_not_write_download_audit(self):
        lab = self.uploaded_lab()
        for actor, route in ((self.doctor, 'clinical-lab-result-download'), (self.patient_user, 'patient-lab-result-download')):
            with self.subTest(actor=actor.email):
                self.login(actor)
                before = AuditEvent.objects.count()
                response = self.client.head(reverse(f'portal:{route}', args=[lab.pk]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b'')
                self.assertEqual(response.headers['Content-Length'], str(len(PDF)))
                self.assertIn('no-store', response.headers['Cache-Control'])
                self.assertEqual(AuditEvent.objects.count(), before)

    def test_patient_cannot_forge_a_review_action_even_with_valid_owned_context(self):
        lab = self.uploaded_lab()
        self.login(self.patient_user)
        url = reverse('portal:patient-lab-detail', args=[lab.pk])
        token = self.client.get(url).context['clinical_context']
        before = AuditEvent.objects.count()
        response = self.client.post(url, {
            'clinical_context': token, 'action': 'review', 'review_note': 'Forged patient clinical review.',
            'report': SimpleUploadedFile('owned-report.pdf', PDF, content_type='application/pdf'),
        })
        self.assertEqual(response.status_code, 403)
        lab.refresh_from_db()
        self.assertEqual((lab.status, lab.result_summary, lab.review_task.status), ('uploaded', '', 'open'))
        self.assertIsNone(lab.reviewed_at)
        self.assertEqual(AuditEvent.objects.count(), before)
