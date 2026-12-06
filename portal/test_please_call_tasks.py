"""Unconverted callback opt-ins stay actionable; booking closes them without creating patient tasks.

Existing patient callback tasks retain their visibility, notes and completion workflow.
"""

from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from care.followups import close_callbacks, confirm_called, request_callback
from care.models import (
    AuditEvent, CallbackRequest, ClinicalTask, ConsentDocument, DoctorWorkingPattern, Lead, MessageThread,
    MessageThreadParticipant, PatientMessage, PracticeSettings, TeamMessage, TeamThread, TeamThreadMember,
)
from practices.models import Company, CompanyMembership


PASSWORD = 'Call-Task-Test-2026!'


@override_settings(DEBUG=True, MULTI_PRACTICE_ENABLED=False, SINGLE_PRACTICE_SLUG='meridian-health', CHECKOUT_TEST_CODE='devtest',
                   PAYMENT_PROVIDER='')
class CallTaskFixture(TestCase):
    """A practice with a doctor taking bookings, another doctor, a practice administrator and a Super Admin."""

    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Meridian Health', slug='meridian-health')
        PracticeSettings.objects.create(company=cls.company)
        for kind in (ConsentDocument.Kind.SERVICE, ConsentDocument.Kind.TELEHEALTH):
            ConsentDocument.objects.create(
                company=cls.company, kind=kind, version=f'{kind}-v1', title=f'{kind} notice',
                body=f'Current {kind} notice.', effective_from=timezone.localdate() - timedelta(days=1),
            )
        users = get_user_model().objects
        cls.doctor = users.create_user(email='doctor@calls.test', password=PASSWORD, first_name='Sam', last_name='Doctor', title='DR')
        cls.other_doctor = users.create_user(email='other@calls.test', password=PASSWORD, first_name='Lebo', last_name='Other')
        cls.admin = users.create_user(email='admin@calls.test', password=PASSWORD, first_name='Lindiwe', last_name='Admin')
        cls.super_admin = users.create_user(email='super@calls.test', password=PASSWORD, first_name='Joshua', last_name='Super')
        for user, role in ((cls.doctor, 'doctor'), (cls.other_doctor, 'doctor'), (cls.admin, 'practice_admin'),
                           (cls.super_admin, 'super_admin')):
            CompanyMembership.objects.create(company=cls.company, user=user, role=role,
                                             clinician_type='doctor' if role == 'doctor' else '')
        for weekday in range(7):
            DoctorWorkingPattern.objects.create(company=cls.company, clinician=cls.doctor, weekday=weekday,
                                                is_working=True, starts_at=time(9), ends_at=time(12))
        cls.day = timezone.localdate() + timedelta(days=1)

    def staff(self, user):
        client = Client()
        client.force_login(user)
        return client

    def submit_enquiry(self, client, **changes):
        page = client.get(reverse('portal:questionnaire'))
        data = {
            'practice': self.company.pk, 'submission_token': page.context['form']['submission_token'].value(),
            'first_name': 'Thandi', 'last_name': 'Caller', 'email': 'thandi@calls.test', 'phone': '082 000 0000',
            'id_number': '9001015009087', 'height_cm': '168', 'weight_kg': '94', 'age': '34', 'goal_weight_kg': '75',
            'gender': 'female', 'adult': 'yes', 'weight_related_condition': 'no', 'pregnancy': 'no', 'thyroid_history': 'no',
            'pancreatitis': 'no', 'health_context': 'None', 'service_consent': 'on',
        }
        data.update(changes)
        response = client.post(reverse('portal:questionnaire'), data)
        self.assertRedirects(response, reverse('portal:questionnaire-result'), fetch_redirect_response=False)
        return Lead.objects.get(email=data['email'])

    def book(self, client):
        url = reverse('portal:questionnaire-checkout')
        page = client.get(url, {'date': self.day.isoformat()})
        response = client.post(url, {'action': 'pay', 'date': self.day.isoformat(), 'slot': page.context['slots'][0]['token'],
                                     'discount_code': 'devtest'})
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context.get('form'))

    def asked_and_booked(self):
        client = Client()
        lead = self.submit_enquiry(client, wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.book(client)
        lead.refresh_from_db()
        callback.refresh_from_db()
        return lead, callback

    def legacy_call_task(self):
        """A patient task saved by the previous booking workflow, still awaiting a call."""
        lead, callback = self.asked_and_booked()
        patient = lead.converted_patient
        task = ClinicalTask.objects.create(company=self.company, patient=patient, assigned_to=self.doctor,
            title=f'Call {patient} (Please Call Me)', priority=ClinicalTask.Priority.HIGH,
            description='Legacy request: asked for a call on the screening questionnaire.\nPhone: 082 000 0000')
        callback.task, callback.status = task, CallbackRequest.Status.OPEN
        callback.save(update_fields=('task', 'status', 'updated_at'))
        return lead, callback


class PleaseCallTaskTests(CallTaskFixture):
    def test_opt_in_is_actionable_until_booking_closes_it_without_a_patient_task(self):
        client = Client()
        lead = self.submit_enquiry(client, wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        self.assertEqual((callback.status, callback.task_id, lead.converted_patient_id),
                         (CallbackRequest.Status.OPEN, None, None))
        self.assertIn(callback, self.staff(self.admin).get(reverse('portal:staff-leads')).context['call_page'].object_list)
        overview = self.staff(self.super_admin).get(reverse('portal:desktop-dashboard'))
        self.assertIn(callback.pk, [item.pk for item in overview.context['please_calls']])
        self.book(client)
        lead.refresh_from_db()
        callback.refresh_from_db()
        self.assertIsNotNone(lead.converted_patient_id)
        self.assertEqual((callback.status, callback.task_id), (CallbackRequest.Status.BOOKED, None))
        self.assertFalse(ClinicalTask.objects.filter(title__contains='Please Call Me').exists())
        self.assertFalse(AuditEvent.objects.filter(action='callback.task_raised').exists())
        self.assertFalse(self.staff(self.admin).get(reverse('portal:staff-leads')).context['call_page'].object_list)
        overview = self.staff(self.super_admin).get(reverse('portal:desktop-dashboard'))
        self.assertNotIn(callback.pk, [item.pk for item in overview.context['please_calls']])
        directory = self.staff(self.super_admin).get(reverse('portal:patient-list'))
        self.assertFalse(next(row for row in directory.context['patients'] if row.pk == lead.converted_patient_id).wants_call)

    def test_existing_patient_call_tasks_keep_their_staff_visibility_and_directory_indicator(self):
        lead, callback = self.legacy_call_task()
        patient = lead.converted_patient
        task = callback.task
        self.assertIsNotNone(task)
        self.assertEqual(callback.status, CallbackRequest.Status.OPEN)
        self.assertEqual((task.patient, task.assigned_to, task.priority, task.status, task.title),
                         (patient, self.doctor, 'high', 'open', 'Call Thandi Caller (Please Call Me)'))
        self.assertIn('asked for a call on the screening questionnaire', task.description)
        self.assertIn('Phone: 082 000 0000', task.description)
        # Off the Please call list: they're a patient now.
        leads = self.staff(self.admin).get(reverse('portal:staff-leads'))
        self.assertFalse(leads.context['call_page'].object_list)
        # The doctor, practice administrators and Super Admins all have it.
        for user in (self.doctor, self.admin, self.super_admin):
            with self.subTest(user=user.email):
                tasks = self.staff(user).get(reverse('portal:staff-tasks'))
                self.assertIn(task, tasks.context['tasks'])
                self.assertContains(tasks, f'data-modal-open="call-task-{task.pk}"')
                self.assertContains(tasks, 'href="tel:0820000000"')
        self.assertNotIn(task, self.staff(self.other_doctor).get(reverse('portal:staff-tasks')).context['tasks'])
        # A phone beside their name in All patients until the call is made.
        for user in (self.doctor, self.super_admin):
            with self.subTest(directory=user.email):
                page = self.staff(user).get(reverse('portal:patient-list'))
                self.assertContains(page, 'Requested a call (Please Call Me)')
                self.assertTrue(next(row for row in page.context['patients'] if row.pk == patient.pk).wants_call)

    def test_confirm_called_on_the_task_keeps_the_note_and_closes_the_call(self):
        lead, callback = self.legacy_call_task()
        task = callback.task
        client = self.staff(self.admin)
        response = client.post(reverse('portal:task-complete', args=[task.pk]),
                               {'note': 'Answered questions about the first dose.', 'next': reverse('portal:staff-tasks')})
        self.assertRedirects(response, reverse('portal:staff-tasks'), fetch_redirect_response=False)
        task.refresh_from_db()
        callback.refresh_from_db()
        self.assertEqual(task.status, 'done')
        self.assertIsNotNone(task.completed_at)
        self.assertIn('Called by Lindiwe Admin on', task.description)
        self.assertTrue(task.description.endswith(': Answered questions about the first dose.'))
        self.assertEqual((callback.status, callback.called_by, callback.staff_note),
                         ('called', self.admin, 'Answered questions about the first dose.'))
        self.assertNotContains(self.staff(self.super_admin).get(reverse('portal:patient-list')), 'Requested a call (Please Call Me)')
        # Doing it twice changes nothing.
        client.post(reverse('portal:task-complete', args=[task.pk]), {'note': 'Again'})
        callback.refresh_from_db()
        self.assertEqual(callback.staff_note, 'Answered questions about the first dose.')

    def test_a_note_over_1000_characters_is_refused_and_nothing_changes(self):
        lead, callback = self.legacy_call_task()
        response = self.staff(self.doctor).post(reverse('portal:task-complete', args=[callback.task_id]), {'note': 'x' * 1001},
                                                follow=True)
        self.assertContains(response, 'Keep the note to 1,000 characters or fewer.')
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.task.status), ('open', 'open'))

    def test_setting_the_task_done_in_the_editor_records_the_call(self):
        from care.task_services import save_task
        from portal.task_forms import TaskEditorForm

        lead, callback = self.legacy_call_task()
        task = callback.task
        form = TaskEditorForm({'title': task.title, 'description': task.description, 'patient': task.patient_id,
                               'assigned_to': task.assigned_to_id, 'priority': task.priority, 'status': 'done'},
                              instance=task, company=self.company)
        self.assertTrue(form.is_valid(), form.errors)
        save_task(company=self.company, actor=self.doctor, form=form)
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.called_by), ('called', self.doctor))

    def test_confirming_the_call_from_the_request_completes_its_task(self):
        lead, callback = self.legacy_call_task()
        confirm_called(callback=callback, actor=self.super_admin, note='Spoke to her.')
        task = ClinicalTask.objects.get(pk=callback.task_id)
        self.assertEqual(task.status, 'done')
        self.assertIn('Called by Joshua Super', task.description)

    def test_no_task_when_they_were_called_before_booking_or_never_asked(self):
        client = Client()
        lead = self.submit_enquiry(client, wants_call='yes')
        callback = CallbackRequest.objects.get(lead=lead)
        confirm_called(callback=callback, actor=self.admin, note='Called first.')
        self.book(client)
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.task_id), (CallbackRequest.Status.CALLED, None))
        self.assertFalse(ClinicalTask.objects.filter(title__contains='Please Call Me').exists())
        self.assertFalse(AuditEvent.objects.filter(action='callback.task_raised').exists())
        # Put on the list only because their card payment went through when the time was taken (care.checkout): booking
        # settles it, so it closes without a task.
        other = Client()
        lead = self.submit_enquiry(other, email='nocall@calls.test', id_number='P-CALL-002')
        paid = CallbackRequest.objects.create(company=self.company, lead=lead, name=str(lead), phone='082 000 0000',
                                              note='Paid R630 by card, but it couldn’t be booked.')
        self.book(other)
        paid.refresh_from_db()
        self.assertEqual((paid.status, paid.task), ('booked', None))
        self.assertFalse(ClinicalTask.objects.filter(title__contains='Please Call Me').exists())

    def test_close_callbacks_without_an_appointment_still_closes_as_booked(self):
        lead = Lead.objects.create(company=self.company, first_name='Old', last_name='Path', email='old@calls.test',
                                   submission_key='0b6fd7b6-2a43-4c1c-8f53-5b7c9f1f2a10')
        callback = request_callback(lead=lead, phone='083 000 0000')
        close_callbacks(lead)
        callback.refresh_from_db()
        self.assertEqual((callback.status, callback.task), ('booked', None))


class OverviewAndMessagesTests(CallTaskFixture):
    """A Super Admin's Overview: Please Call Me beside the appointments, Open Tasks across the page, Patients and Recent
    Conversations closed until opened. And an open conversation on a phone, its actions in a sheet (markup only;
    staff_mobile.css)."""

    def test_super_admin_overview_lists_waiting_leads_and_the_open_tasks(self):
        lead, callback = self.legacy_call_task()
        waiting = Lead.objects.create(company=self.company, first_name='Pieter', last_name='Lead', email='pieter@calls.test',
                                      submission_key='4e3c2a1b-6f63-4b1c-9b21-0d1c7c3f4a11')
        call = request_callback(lead=waiting, phone='071 555 0199', note='Medical aid question')
        client = self.staff(self.super_admin)
        page = client.get(reverse('portal:desktop-dashboard'))
        self.assertEqual([item.pk for item in page.context['please_calls']], [call.pk])
        self.assertEqual(page.context['please_call_count'], 1)
        content = page.content.decode()
        self.assertIn('Please Call Me', content)
        self.assertIn('href="tel:0715550199"', content)
        # Open Tasks follows the two cards, then Patients and Recent Conversations, closed.
        self.assertLess(content.index('id="please-call"'), content.index('id="tasks"'))
        self.assertLess(content.index('id="tasks"'), content.index('id="patients"'))
        self.assertLess(content.index('id="patients"'), content.index('id="messages"'))
        self.assertEqual(content.count('<details>'), 2)
        self.assertNotIn('<details open', content)
        self.assertIn(f'data-modal-open="call-task-{callback.task_id}"', content)
        # Confirm Called from the Overview comes back to it.
        response = client.post(reverse('portal:callback-called', args=[call.pk]),
                               {'workflow_context': page.context['please_calls'][0].called_context, 'note': 'Booked for Monday.',
                                'next': reverse('portal:desktop-dashboard') + '#please-call'})
        self.assertRedirects(response, reverse('portal:desktop-dashboard') + '#please-call', fetch_redirect_response=False)
        call.refresh_from_db()
        self.assertEqual((call.status, call.staff_note), ('called', 'Booked for Monday.'))
        # An outside address isn't followed.
        other = request_callback(lead=waiting, phone='071 555 0199')
        page = client.get(reverse('portal:desktop-dashboard'))
        response = client.post(reverse('portal:callback-called', args=[other.pk]),
                               {'workflow_context': page.context['please_calls'][0].called_context, 'next': 'https://example.com/'})
        self.assertRedirects(response, f"{reverse('portal:staff-leads')}#please-call-heading", fetch_redirect_response=False)

    def test_doctor_and_practice_admin_keep_the_simple_overview_with_confirm_called(self):
        lead, callback = self.legacy_call_task()
        for user in (self.doctor, self.admin):
            with self.subTest(user=user.email):
                page = self.staff(user).get(reverse('portal:desktop-dashboard'))
                self.assertNotIn('please_calls', page.context)
                self.assertNotContains(page, 'id="please-call"')
                self.assertNotContains(page, '<details>')
                self.assertContains(page, f'id="call-task-{callback.task_id}"')
        mobile = self.staff(self.super_admin).get(reverse('portal:mobile-dashboard'))
        self.assertContains(mobile, 'id="please-call"')
        self.assertContains(mobile, f'id="call-task-{callback.task_id}"')

    def test_an_open_conversation_is_marked_so_it_fills_a_phone(self):
        lead, _ = self.asked_and_booked()
        patient = lead.converted_patient
        thread = MessageThread.objects.create(company=self.company, patient=patient, subject='Dose question',
                                              last_message_at=timezone.now())
        MessageThreadParticipant.objects.create(company=self.company, thread=thread, user=self.doctor)
        PatientMessage.objects.create(company=self.company, thread=thread, sender=patient.user, body='Is nausea normal?')
        team = TeamThread.objects.create(company=self.company, subject='Courier', last_message_at=timezone.now())
        TeamThreadMember.objects.create(company=self.company, thread=team, user=self.doctor)
        TeamMessage.objects.create(company=self.company, thread=team, sender=self.doctor, body='Friday this week.')
        client = self.staff(self.doctor)
        for url, open_query in ((reverse('portal:staff-inbox'), {'thread': thread.pk}),
                                (reverse('portal:team-inbox'), {'thread': team.pk})):
            with self.subTest(url=url):
                opened = client.get(url, open_query)
                self.assertContains(opened, 'inbox-content--thread')
                self.assertContains(opened, '<span class="record-reply__long">Send Reply</span><span class="record-reply__short" hidden>Send</span>')
                self.assertNotContains(client.get(url), 'inbox-content--thread')
                self.assertNotContains(client.get(url, {'compose': 1}), 'inbox-content--thread')

    @staticmethod
    def sheet(page, dialog_id):
        content = page.content.decode()
        start = content.index(f'id="{dialog_id}"')
        return content[start:content.index('</dialog>', start)]

    def test_a_conversations_actions_open_as_a_sheet_on_a_phone_and_follow_who_is_in_it(self):
        """On a phone the header's actions wait behind one round button and open as a sheet (James, 5 Dec 2026). A Super
        Admin reading a conversation they aren't in gets Open Record only; their reply adds them, and then the sheet has
        Mark as Unread and Message Action too and the "not in this conversation" note is gone (both live regions)."""
        lead, _ = self.asked_and_booked()
        patient = lead.converted_patient
        thread = MessageThread.objects.create(company=self.company, patient=patient, subject='Dose question',
                                              last_message_at=timezone.now())
        MessageThreadParticipant.objects.create(company=self.company, thread=thread, user=self.doctor)
        PatientMessage.objects.create(company=self.company, thread=thread, sender=patient.user, body='Is nausea normal?')
        client = self.staff(self.super_admin)
        url = reverse('portal:staff-inbox')
        page = client.get(url, {'scope': 'other', 'thread': thread.pk})
        self.assertContains(page, 'class="record-messages__more" type="button" data-modal-open="conversation-tools"')
        sheet = self.sheet(page, 'conversation-tools')
        self.assertIn('data-live-region="tools"', sheet)
        self.assertIn('Open Record', sheet)
        self.assertNotIn('Mark as Unread', sheet)
        self.assertNotIn('Message Action', sheet)
        self.assertContains(page, '<div data-live-region="membership"><p class="record-messages__note">You’re not in this conversation.')
        client.post(reverse('portal:staff-message-create', args=[thread.pk]),
                    {'body': 'Joining in.', 'return_to': 'patient_messages', 'status': '', 'patients': '', 'q': '', 'scope': 'other'})
        self.assertTrue(MessageThreadParticipant.objects.filter(thread=thread, user=self.super_admin).exists())
        page = client.get(url, {'thread': thread.pk})
        sheet = self.sheet(page, 'conversation-tools')
        for action in ('Open Record', 'Mark as Unread', 'Message Action', 'data-modal-open="conversation-manage"'):
            self.assertIn(action, sheet)
        self.assertContains(page, '<div data-live-region="membership"></div>')
        # The header keeps its own buttons for wider screens.
        self.assertContains(page, 'record-messages__tool" type="submit" name="state" value="unread"')
        # Team messages: the same round button and sheet.
        team = TeamThread.objects.create(company=self.company, subject='Courier', last_message_at=timezone.now())
        TeamThreadMember.objects.create(company=self.company, thread=team, user=self.doctor)
        TeamMessage.objects.create(company=self.company, thread=team, sender=self.doctor, body='Friday this week.')
        page = self.staff(self.doctor).get(reverse('portal:team-inbox'), {'thread': team.pk})
        self.assertContains(page, 'data-modal-open="team-conversation-tools"')
        sheet = self.sheet(page, 'team-conversation-tools')
        self.assertIn('data-modal-open="team-conversation-manage"', sheet)
        self.assertNotIn('Open Record', sheet)
