"""Adversarial patient-workspace reads keep existing role and tenant boundaries."""

from django.test import override_settings
from django.test import TestCase
from django.urls import reverse

from care.messaging import add_participant
from care.models import (AuditEvent, ClinicalEncounter,
    ClinicalNote, ClinicalNoteTagAssignment, ClinicalTask, MessageThread, PatientMessage,
    RecordTag, TaskTagAssignment)
from practices.models import CompanyMembership, Patient
from . import test_records

# The tabs a doctor in the Clinician role sees on their own patient's record.
# James, 29 Nov 2026: doctors see Appointments and Consultations too.
DOCTOR_TABS = ('overview', 'appointments', 'consultations', 'blood-tests', 'messages', 'treatment')


@override_settings(MULTI_PRACTICE_ENABLED=True)
class PatientWorkspaceSecurityTests(TestCase):
    setUpTestData = classmethod(test_records.ClinicalRecordTests.setUpTestData.__func__)
    event = classmethod(test_records.ClinicalRecordTests.event.__func__)
    login = test_records.ClinicalRecordTests.login

    def setUp(self):
        self.login()
        self.path = reverse('portal:patient-detail', args=[self.patient.pk])
        self.thread = MessageThread.objects.create(company=self.alpha, patient=self.patient, subject='Owned conversation')
        self.message = PatientMessage.objects.create(company=self.alpha, thread=self.thread, sender=self.user, body='Owned unread patient message')
        self.foreign_thread = MessageThread.objects.create(company=self.beta, patient=self.beta_patient, subject='FOREIGN_THREAD_SECRET')
        add_participant(self.thread, self.doctor)
        add_participant(self.foreign_thread, self.doctor)
        self.foreign_message = PatientMessage.objects.create(company=self.beta, thread=self.foreign_thread, sender=self.user, body='FOREIGN_MESSAGE_SECRET')

    def get(self, tab='overview', **query):
        return self.client.get(self.path, {'tab': tab, **query})

    def promote_doctor(self):
        # As a Super Admin who is also a doctor they keep every tab, with a clinician's view of their own notes and drafts.
        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(role='super_admin', clinician_type='doctor')

    def test_unknown_tabs_are_404_without_patient_content_or_new_read_audit(self):
        before = AuditEvent.objects.count()
        for tab in ('../history', '<script>', 'all', 'private', '', 'Notes'):
            response = self.get(tab)
            self.assertEqual(response.status_code, 404)
            self.assertNotContains(response, 'Shared clinician note', status_code=404)
        self.assertEqual(AuditEvent.objects.count(), before)

    def test_query_patient_and_company_ids_cannot_replace_the_url_record(self):
        for promoted in (False, True):
            if promoted:
                self.promote_doctor()
            for tab in ('overview', 'appointments', 'consultations', 'blood-tests', 'notes', 'messages', 'tasks', 'payments', 'treatment', 'deliveries'):
                with self.subTest(promoted=promoted, tab=tab):
                    response = self.get(tab, patient=self.beta_patient.pk, patient_id=self.beta_patient.pk,
                                        company=self.beta.pk, company_id=self.beta.pk, scope='all')
                    if not promoted and tab not in DOCTOR_TABS:
                        # A tab the doctor doesn't see sends them to the Overview of the record in the URL.
                        self.assertRedirects(response, f'{self.path}?tab=overview', fetch_redirect_response=False)
                        continue
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.context['patient'].pk, self.patient.pk)
                    self.assertEqual(response.context['company'].pk, self.alpha.pk)
                    self.assertNotContains(response, 'FOREIGN_THREAD_SECRET')
                    self.assertNotContains(response, 'FOREIGN_MESSAGE_SECRET')
        wrong = reverse('portal:patient-detail', args=[self.beta_patient.pk])
        self.assertEqual(self.client.get(wrong, {'tab': 'messages'}).status_code, 404)

    def test_doctor_own_private_notes_are_visible_but_other_private_notes_are_not(self):
        # A doctor reads notes in the Overview's log; as a Super Admin they also have the Notes tab.
        pages = [self.get()]
        self.promote_doctor()
        pages += [self.get(), self.get('notes')]
        for response in pages:
            self.assertContains(response, 'OWN_PRIVATE_NOTE_SECRET')
            self.assertNotContains(response, 'OTHER_PRIVATE_NOTE_SECRET')
            self.assertContains(response, 'Shared clinician note')

    def test_super_admin_cannot_view_own_private_note_from_a_previous_doctor_role(self):
        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(role='super_admin', clinician_type='')
        response = self.get('notes')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'OWN_PRIVATE_NOTE_SECRET')
        self.assertNotContains(response, 'OTHER_PRIVATE_NOTE_SECRET')
        self.assertContains(response, 'Shared clinician note')
        self.assertIsNone(response.context['note_form'])

    def test_practice_admin_cannot_open_any_tab_by_direct_query(self):
        # Practice administrators don't open patient records at all (22 Oct 2026).
        self.login(self.admin)
        for tab in ('notes', 'consultations', 'blood-tests', 'treatment', 'history', 'overview'):
            with self.subTest(tab=tab):
                response = self.get(tab)
                self.assertRedirects(response, reverse('portal:desktop-dashboard'), fetch_redirect_response=False)

    def test_consultations_only_include_current_doctor_drafts_or_signed_entries(self):
        own = ClinicalEncounter.objects.get(company=self.alpha, clinical_summary='OWN_DRAFT_SECRET')
        other = ClinicalEncounter.objects.get(company=self.alpha, clinical_summary='OTHER_DRAFT_SECRET')
        # Doctors have the Consultations tab (29 Nov 2026): their own drafts and signed entries, never a colleague's draft.
        response = self.get('consultations')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'OTHER_DRAFT_SECRET')
        self.promote_doctor()
        response = self.get('consultations')
        self.assertIn(own.pk, {row.pk for row in response.context['rows']})
        self.assertNotIn(other.pk, {row.pk for row in response.context['rows']})
        self.assertIn(self.signed.pk, {row.pk for row in response.context['rows']})
        self.login(self.super_admin)
        response = self.get('consultations')
        self.assertEqual({row.pk for row in response.context['rows']}, {self.signed.pk})

    def test_general_notes_do_not_expose_a_snapshot_linked_to_an_unsigned_consultation(self):
        note = ClinicalNote.objects.create(company=self.alpha, patient=self.patient, author=self.colleague,
                                           body='MALFORMED_UNSIGNED_SNAPSHOT_SECRET')
        draft = ClinicalEncounter.objects.get(company=self.alpha, clinical_summary='OTHER_DRAFT_SECRET')
        ClinicalEncounter.objects.filter(pk=draft.pk).update(signed_note=note)
        # The doctor's Overview log lists general notes too; the Notes tab isn't theirs, so it's checked as a Super Admin.
        pages = [self.get()]
        self.promote_doctor()
        for actor in (self.doctor, self.super_admin):
            self.login(actor)
            pages += [self.get(), self.get('notes')]
        for response in pages:
            self.assertNotContains(response, note.body)
            self.assertNotContains(response, 'Signed duplicate must not appear twice')

    def test_malformed_message_company_or_thread_links_cannot_enter_conversation(self):
        PatientMessage.objects.create(company=self.beta, thread=self.thread, sender=self.user, body='MALFORMED_MESSAGE_COMPANY_SECRET')
        malformed = MessageThread.objects.create(company=self.alpha, patient=self.beta_patient, subject='MALFORMED_THREAD_PATIENT_SECRET')
        PatientMessage.objects.create(company=self.alpha, thread=malformed, sender=self.user, body='MALFORMED_THREAD_BODY_SECRET')
        response = self.get('messages', thread=self.thread.pk)
        self.assertContains(response, self.message.body)
        for secret in ('FOREIGN_MESSAGE_SECRET', 'MALFORMED_MESSAGE_COMPANY_SECRET', 'MALFORMED_THREAD_PATIENT_SECRET', 'MALFORMED_THREAD_BODY_SECRET'):
            self.assertNotContains(response, secret)
        self.assertEqual(self.get('messages', thread=self.foreign_thread.pk).status_code, 404)
        self.assertEqual(self.get('messages', thread=malformed.pk).status_code, 404)

    def test_invalid_or_oversized_thread_ids_are_404_not_server_errors(self):
        for value in ('-1', '0', 'garbage', '９９', '9999999999999999999', str(2**63)):
            with self.subTest(value=value):
                self.assertEqual(self.get('messages', thread=value).status_code, 404)

    def test_other_tabs_head_and_a_plain_overview_do_not_mark_messages_read_but_opening_the_conversation_does(self):
        # A doctor sees Appointments and Blood Results; the other tabs send them to the Overview.
        for tab in ('appointments', 'blood-tests', 'notes', 'tasks', 'weights'):
            self.assertEqual(self.get(tab).status_code, 200 if tab in ('appointments', 'blood-tests') else 302)
        self.assertEqual(self.client.head(self.path, {'tab': 'messages'}).status_code, 200)
        before = AuditEvent.objects.count()
        self.assertEqual(self.client.head(self.path, {'tab': 'overview'}).status_code, 200)
        self.assertEqual(AuditEvent.objects.count(), before)
        self.message.refresh_from_db()
        self.assertIsNone(self.message.staff_read_at)
        # The Messages tab lists the conversation; it opens, and is marked read, only when chosen.
        self.assertEqual(self.get('overview').status_code, 200)
        self.assertEqual(self.get('messages').status_code, 200)
        self.message.refresh_from_db()
        self.assertIsNone(self.message.staff_read_at)
        self.assertEqual(self.get('messages', thread=self.thread.pk).status_code, 200)
        self.message.refresh_from_db()
        self.assertEqual(self.message.staff_read_by_id, self.doctor.pk)

    def test_opening_a_conversation_shows_and_marks_read_only_its_own_messages(self):
        for number in range(60):
            PatientMessage.objects.create(company=self.alpha, thread=self.thread, sender=self.user, body=f'Owned history message {number}')
        response = self.get('messages', thread=self.thread.pk)
        # The whole conversation scrolls in one pane, so all of it is on screen and read.
        self.assertEqual(len(response.context['record_thread'].conversation_messages), 61)
        self.assertEqual(PatientMessage.objects.filter(thread=self.thread, read_at__isnull=False).count(), 61)
        self.foreign_message.refresh_from_db()
        self.assertIsNone(self.foreign_message.read_at)

    def test_invalid_reply_preserves_draft_without_read_receipts_or_extra_audit(self):
        before = AuditEvent.objects.count()
        response = self.client.post(reverse('portal:staff-message-create', args=[self.thread.pk]), {'body': 'x' * 5001})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['workspace_tab'], 'messages')
        self.assertEqual(response.context['message_form']['body'].value(), 'x' * 5001)
        self.message.refresh_from_db()
        self.assertIsNone(self.message.read_at)
        self.assertEqual(AuditEvent.objects.count(), before)

    def test_current_membership_and_patient_activation_are_rechecked_on_every_tab(self):
        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(is_active=False)
        for tab in ('overview', 'messages', 'notes'):
            self.assertIn(self.get(tab).status_code, (403, 404))
        CompanyMembership.objects.filter(company=self.alpha, user=self.doctor).update(is_active=True)
        self.login()
        Patient.objects.filter(pk=self.patient.pk).update(is_active=False)
        for tab in ('overview', 'messages', 'notes'):
            self.assertEqual(self.get(tab).status_code, 404)

    def test_mixed_patient_staff_identity_does_not_switch_record_or_portal_role(self):
        own_patient = Patient.objects.create(company=self.beta, user=self.doctor, first_name='Staff own', last_name='Care record')
        self.login()
        response = self.get('messages')
        self.assertEqual(response.context['patient'].pk, self.patient.pk)
        self.assertNotEqual(response.context['patient'].pk, own_patient.pk)
        self.assertFalse(response.context.get('is_patient_portal', False))
        self.assertEqual(response.context['active_membership'].role, 'doctor')

    def test_bad_status_filter_never_broadens_an_existing_tab(self):
        self.promote_doctor()
        # Treatment lists the patient's own orders, unfiltered (James, 26 Nov 2026): a status can't widen it.
        treatment = self.get('treatment', status='PRIVATE_INVALID_STATUS')
        self.assertEqual(treatment.status_code, 200)
        self.assertEqual({plan.patient_id for plan in treatment.context['treatment_plans']} - {self.patient.pk}, set())
        self.assertEqual({order.patient_id for order in treatment.context['treatment_requests']} - {self.patient.pk}, set())
        for tab in ('appointments', 'consultations', 'blood-tests', 'tasks', 'payments', 'deliveries'):
            response = self.get(tab, status='PRIVATE_INVALID_STATUS')
            self.assertEqual(response.status_code, 200)
            if tab == 'appointments':
                # The list Calendar shares (portal/staff_appointments.py), on Upcoming and Past alike.
                self.assertTrue(response.context['filter_menu']['invalid'])
                self.assertEqual(response.context['appointments'], [])
                past = self.get(tab, status='PRIVATE_INVALID_STATUS', list='past')
                self.assertTrue(past.context['filter_menu']['invalid'])
                self.assertEqual(past.context['appointments'], [])
                continue
            self.assertTrue(response.context['workspace_filter'].errors)
            self.assertEqual(response.context['rows'], [])

    def test_foreign_note_and_task_tags_are_not_exposed_through_corrupt_assignments(self):
        tag = RecordTag.objects.create(company=self.beta, name='FOREIGN_PRIVATE_TAG_SECRET')
        ClinicalNoteTagAssignment.objects.create(company=self.alpha, note=self.shared_note, tag=tag)
        task = ClinicalTask.objects.create(company=self.alpha, patient=self.patient, title='Local task', assigned_to=self.doctor, created_by=self.doctor)
        TaskTagAssignment.objects.create(company=self.alpha, task=task, tag=tag)
        # The doctor's Overview log lists notes; the Notes and Tasks tabs aren't theirs, so they're checked as a Super Admin.
        self.assertNotContains(self.get(), tag.name)
        self.promote_doctor()
        self.assertNotContains(self.get('notes'), tag.name)
        self.assertNotContains(self.get('tasks'), tag.name)

    def test_invalid_tags_for_an_older_note_keep_the_target_and_bound_draft_visible(self):
        self.promote_doctor()
        note = ClinicalNote.objects.create(company=self.alpha, patient=self.patient, author=self.doctor, body='Older edited note')
        for number in range(25):
            ClinicalNote.objects.create(company=self.alpha, patient=self.patient, author=self.doctor, body=f'Newer note {number}')
        self.assertNotIn(note.pk, {row.pk for row in self.get('notes').context['rows']})
        before = AuditEvent.objects.count()
        response = self.client.post(reverse('portal:patient-note-tags', args=[self.patient.pk, note.pk]), {'new_tag': 'x' * 65})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['workspace_tab'], 'notes')
        target = next((row for row in response.context['notes'] if row.pk == note.pk), None)
        self.assertIsNotNone(target, 'The invalid edited note must remain visible even when it is older than page one.')
        self.assertTrue(target.tags_form.errors)
        self.assertEqual(target.tags_form['new_tag'].value(), 'x' * 65)
        self.assertEqual(AuditEvent.objects.count(), before)
