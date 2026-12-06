"""Archived Records is scoped, reversible, and gated by current Super Admin access."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from care.models import AuditEvent, MedicationProduct, PatientSubscription
from practices.models import CompanyMembership, Patient
from .test_operations import OperationsPortalFixture


class ArchivedRecordsTests(OperationsPortalFixture):
    def setUp(self):
        super().setUp()
        self.login(self.super_admin)
        self.clean_patient = Patient.objects.create(company=self.company, first_name='Archive', last_name='Patient',
                                                    medical_record_number='ARCHIVE-UI')
        self.clean_product = MedicationProduct.objects.create(company=self.company, name='Archive product',
                                                              category='other', price='10')

    def action_url(self, kind='patients', record=None):
        return reverse('portal:archive-action', args=[kind, (record or self.clean_patient).pk])

    def submit(self, kind='patients', record=None, **extra):
        url = self.action_url(kind, record)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        return self.client.post(url, {'workflow_context': page.context['workflow_context'],
            'action': page.context['archive_action'], 'confirm': 'on', **extra})

    def test_settings_has_archived_records_and_four_categories(self):
        page = self.page('archived-records')
        self.assertContains(page, 'Archived Records')
        self.assertEqual([tab['label'] for tab in page.context['archive_tabs']],
                         ['Patients', 'Catalogue', 'Doctors', 'Practice Admins'])
        for tab in ('patients', 'catalogue', 'doctors', 'practice-admins'):
            page = self.page('archived-records', tab=tab)
            self.assertEqual(sum(item['active'] for item in page.context['archive_tabs']), 1)
        self.assertEqual(self.client.get(reverse('portal:archived-records'), {'tab': 'invented'}).status_code, 404)

    def test_patient_archive_and_restore_preserve_record_and_return_to_correct_tab(self):
        before = self.clean_patient.created_at
        response = self.submit()
        self.assertRedirects(response, reverse('portal:archived-records') + '?tab=patients')
        self.clean_patient.refresh_from_db()
        self.assertFalse(self.clean_patient.is_active)
        self.assertEqual(self.clean_patient.created_at, before)
        archive = self.page('archived-records')
        self.assertContains(archive, 'ARCHIVE-UI')
        self.assertContains(archive, self.action_url())
        self.assertNotContains(self.page('patient-list'), 'ARCHIVE-UI')
        self.assertEqual(self.submit().status_code, 302)
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)
        self.assertNotContains(self.page('archived-records'), 'ARCHIVE-UI')
        self.assertEqual(list(AuditEvent.objects.filter(action__in=('record.archived', 'record.restored'))
                             .order_by('pk').values_list('action', flat=True)), ['record.archived', 'record.restored'])

    def test_catalogue_archive_and_restore(self):
        self.assertEqual(self.submit('products', self.clean_product).status_code, 302)
        self.assertContains(self.page('archived-records', tab='catalogue'), 'Archive product')
        self.assertNotContains(self.page('ops-catalogue'), 'Archive product')
        self.assertEqual(self.submit('products', self.clean_product).status_code, 302)
        self.clean_product.refresh_from_db()
        self.assertTrue(self.clean_product.is_active)

    def test_staff_archive_is_practice_local_and_does_not_disable_login(self):
        for kind, role in (('doctors', 'doctor'), ('practice-admins', 'practice_admin')):
            user = get_user_model().objects.create_user(email=f'archive-{role}@example.test', first_name='Archive', last_name=role)
            member = CompanyMembership.objects.create(company=self.company, user=user, role=role)
            other = CompanyMembership.objects.create(company=self.beta, user=user, role=role)
            self.assertEqual(self.submit(kind, member).status_code, 302)
            member.refresh_from_db()
            user.refresh_from_db()
            other.refresh_from_db()
            self.assertFalse(member.is_active)
            self.assertTrue(user.is_active and other.is_active)
            self.assertContains(self.page('archived-records', tab=kind), user.email)
            self.assertEqual(self.submit(kind, member).status_code, 302)
            member.refresh_from_db()
            self.assertTrue(member.is_active)

    def test_live_billing_blocks_confirmation_and_forged_post(self):
        PatientSubscription.objects.create(company=self.company, patient=self.clean_patient, plan_name='Ongoing', status='active')
        page = self.client.get(self.action_url())
        self.assertTrue(page.context['blockers'])
        self.assertContains(page, 'subscriptions')
        self.assertNotContains(page, '>Archive record</button>')
        self.assertEqual(self.submit().status_code, 400)
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)
        self.assertFalse(AuditEvent.objects.filter(action='record.archived').exists())

    def test_work_started_after_confirmation_opened_is_rechecked(self):
        page = self.client.get(self.action_url())
        PatientSubscription.objects.create(company=self.company, patient=self.clean_patient, plan_name='New billing')
        response = self.client.post(self.action_url(), {'workflow_context': page.context['workflow_context'],
                                    'action': 'archive', 'confirm': 'on'})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'subscriptions', status_code=400)
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)

    def test_current_access_tenant_and_csrf_are_enforced(self):
        urls = (reverse('portal:archived-records'), self.action_url())
        for actor in (self.admin, self.doctor, self.patient_user):
            self.login(actor)
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(urls[0]).status_code, 302)
        self.login(self.super_admin)
        self.assertEqual(self.client.get(self.action_url('products', self.beta_product)).status_code, 404)
        self.assertEqual(self.client.get(self.action_url('doctors', self.super_admin.company_memberships.get(company=self.company))).status_code, 404)
        csrf = Client(enforce_csrf_checks=True)
        self.login(self.super_admin, client=csrf)
        self.assertEqual(csrf.post(self.action_url(), {'action': 'archive', 'confirm': 'on'}).status_code, 403)

    def test_signed_action_confirmation_and_stale_version_are_required(self):
        page = self.client.get(self.action_url())
        good = page.context['workflow_context']
        for data in ({'workflow_context': ''}, {'workflow_context': good + 'bad'},
                     {'workflow_context': good, 'action': 'restore'}, {'workflow_context': good, 'confirm': ''}):
            response = self.client.post(self.action_url(), {'action': 'archive', 'confirm': 'on', **data})
            self.assertEqual(response.status_code, 400)
        Patient.objects.filter(pk=self.clean_patient.pk).update(updated_at=timezone.now() + timedelta(seconds=1))
        response = self.client.post(self.action_url(), {'workflow_context': good, 'action': 'archive', 'confirm': 'on'})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'changed in another tab', status_code=400)
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)

    def test_reading_confirmation_and_archive_does_not_mutate_records(self):
        before = AuditEvent.objects.count()
        self.client.get(self.action_url())
        self.page('archived-records')
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)
        self.assertEqual(AuditEvent.objects.count(), before)

    def test_archive_and_restore_popup_fragments_confirm_and_block_before_mutation(self):
        page = self.client.get(self.action_url(), HTTP_X_ARCHIVE_DIALOG='1')
        self.assertContains(page, '<dialog')
        self.assertContains(page, 'Archive this record?')
        self.assertContains(page, 'data-archive-confirm')
        self.assertNotContains(page, '<html')
        self.assertIn('X-Archive-Dialog', page['Vary'])
        PatientSubscription.objects.create(company=self.company, patient=self.clean_patient, plan_name='Live billing')
        blocked = self.client.get(self.action_url(), HTTP_X_ARCHIVE_DIALOG='1')
        self.assertContains(blocked, 'Cannot archive this record')
        self.assertNotContains(blocked, '>Archive record</button>')
        self.clean_patient.refresh_from_db()
        self.assertTrue(self.clean_patient.is_active)
        Patient.objects.filter(pk=self.clean_patient.pk).update(is_active=False)
        restored = self.client.get(self.action_url(), HTTP_X_ARCHIVE_DIALOG='1')
        self.assertContains(restored, 'Restore this record?')
        self.assertContains(restored, '>Restore record</button>')

    def test_restore_popup_explains_dependency_block_before_confirmation(self):
        Patient.objects.filter(pk=self.clean_patient.pk).update(is_active=False, assigned_doctor=self.doctor)
        CompanyMembership.objects.filter(company=self.company, user=self.doctor).update(is_active=False)
        blocked = self.client.get(self.action_url(), HTTP_X_ARCHIVE_DIALOG='1')
        self.assertContains(blocked, 'Cannot restore this record')
        self.assertNotContains(blocked, '>Restore record</button>')
        self.assertContains(blocked, 'clinician')

    def test_archive_search_and_pagination_never_include_active_or_foreign_records(self):
        Patient.objects.filter(pk=self.clean_patient.pk).update(is_active=False)
        for number in range(26):
            Patient.objects.create(company=self.company, first_name='Archive', last_name=f'Page {number:02}', is_active=False)
        Patient.objects.create(company=self.beta, first_name='Archive', last_name='Foreign', is_active=False)
        page = self.page('archived-records', q='Archive')
        section = page.context['sections'][0]
        self.assertEqual(section['page'].paginator.count, 27)
        self.assertEqual(len(section['items']), 25)
        self.assertIn('q=Archive', section['next_url'])
        self.assertNotContains(page, 'Foreign')
        filtered = self.page('archived-records', q='ARCHIVE-UI')
        self.assertEqual(filtered.context['sections'][0]['page'].paginator.count, 1)
        self.assertEqual(self.client.get(reverse('portal:archived-records'), {'q': 'x' * 201}).status_code, 400)
