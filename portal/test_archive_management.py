"""Existing edit screens share archive safeguards instead of bypassing them with active checkboxes."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.urls import reverse

from care.models import AuditEvent, MedicationDose, MedicationProduct, StartingPlan, StartingPlanStep
from care.starting_plans import save_starting_plan
from practices.management_services import update_membership
from practices.management_forms import MembershipForm
from practices.models import CompanyMembership

from .operations_forms import DoseForm, ProductForm
from .starting_plan_views import StartingPlanForm
from .test_operations import OperationsPortalFixture


class ArchiveManagementTests(OperationsPortalFixture):
    def setUp(self):
        super().setUp()
        self.login(self.super_admin)

    def product_data(self, **extra):
        values = {'name': self.product.name, 'strength': self.product.strength,
                  'category': self.product.category, 'price': str(self.product.price), **extra}
        return super().product_data(**values)

    def test_product_active_checkbox_cannot_hide_unfinished_stock_and_billing(self):
        token = self.token('ops-product-detail', [self.product.pk])
        response = self.client.post(reverse('portal:ops-product-detail', args=[self.product.pk]),
            self.product_data(workflow_context=token, is_active=''))
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_active)
        self.assertFalse(AuditEvent.objects.filter(action='record.archived').exists())

    def test_product_form_ignores_forged_active_status_without_confirmation(self):
        form = ProductForm(self.product_data(is_active=''), company=self.company, instance=self.product)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.fields['is_active'].disabled)
        self.assertTrue(form.cleaned_data['is_active'])

    def test_dose_active_checkbox_cannot_hide_a_dose_used_by_an_active_starting_plan(self):
        dose = MedicationDose.objects.create(company=self.company, pen=self.product, amount_mg=1, price=100)
        plan = StartingPlan.objects.create(company=self.company, medicine=self.product.name,
                                           then_dose=dose, default_weeks=24)
        StartingPlanStep.objects.create(company=self.company, plan=plan, dose=dose, position=1, weeks=4)
        form = DoseForm({'pen': self.product.pk, 'amount_mg': '1', 'frequency': dose.frequency,
            'pens_per_dispatch': 1, 'dispatch_weeks': 4, 'price': '100', 'billing_weeks': 4,
            'tier': dose.tier, 'is_active': ''}, company=self.company, instance=dose)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.fields['is_active'].disabled)
        self.assertTrue(form.cleaned_data['is_active'])
        form.save()
        dose.refresh_from_db()
        self.assertTrue(dose.is_active)

    def test_membership_editor_preserves_current_status_against_forged_archive_or_restore(self):
        member = CompanyMembership.objects.get(company=self.company, user=self.doctor)
        for current, submitted in ((True, ''), (False, 'on')):
            member.is_active = current
            form = MembershipForm({'role': 'doctor', 'clinician_type': 'doctor', 'is_active': submitted}, membership=member)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertTrue(form.fields['is_active'].disabled)
            self.assertEqual(form.cleaned_data['is_active'], current)

    def test_starting_plan_editor_preserves_current_status_against_forged_archive(self):
        pen = MedicationProduct.objects.create(company=self.company, name='Semaglutide', strength='1 mg', price=100)
        dose = MedicationDose.objects.create(company=self.company, pen=pen, amount_mg=1, price=100)
        plan = StartingPlan.objects.create(company=self.company, medicine='Semaglutide', then_dose=dose)
        form = StartingPlanForm({'medicine': 'Semaglutide', 'then_dose': str(dose.pk), 'default_weeks': 24,
            'step_1_dose': str(dose.pk), 'step_1_weeks': 4, 'is_active': ''}, company=self.company, plan=plan)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.fields['is_active'].disabled)
        self.assertTrue(form.cleaned_data['is_active'])

    def test_existing_staff_service_cannot_disable_or_remove_clinical_access_with_assigned_patients(self):
        member = CompanyMembership.objects.get(company=self.company, user=self.doctor)
        for values in ({'role': 'doctor', 'is_active': False},
                       {'role': 'practice_admin', 'clinician_type': '', 'is_active': True}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                update_membership(actor=self.super_admin, company=self.company, membership=member, **values)
            member.refresh_from_db()
            self.assertEqual((member.role, member.is_active, member.clinician_type), ('doctor', True, 'doctor'))

    def test_super_admin_clinician_cannot_bypass_assigned_patient_guard_by_deactivation(self):
        member = CompanyMembership.objects.get(company=self.company, user=self.doctor)
        member.role = 'super_admin'
        member.save()
        with self.assertRaises(ValidationError):
            update_membership(actor=self.super_admin, company=self.company, membership=member,
                              role='super_admin', clinician_type='doctor', is_active=False)
        member.refresh_from_db()
        self.assertTrue(member.is_active)

    def test_active_management_lists_hide_archived_records_by_default_but_explicit_filters_work(self):
        hidden_product = MedicationProduct.objects.create(company=self.company, name='Archived product', price=100, is_active=False)
        hidden_dose = MedicationDose.objects.create(company=self.company, pen=self.product, amount_mg=2,
                                                     price=100, is_active=False)
        hidden_plan = StartingPlan.objects.create(company=self.company, medicine='Archived medicine',
                                                  then_dose=hidden_dose, is_active=False)
        member = CompanyMembership.objects.get(company=self.company, user=self.admin)
        member.is_active = False
        member.save()
        catalogue = self.page('ops-catalogue')
        self.assertNotIn(hidden_product, catalogue.context['products'])
        self.assertNotIn(hidden_dose, catalogue.context['doses'])
        self.assertNotIn(hidden_plan, catalogue.context['starting_plans'])
        self.assertIn(hidden_product, self.page('ops-catalogue', status='hidden').context['products'])
        self.assertNotIn(member, self.page('management-users').context['memberships'])
        self.assertIn(member, self.page('management-users', status='inactive').context['memberships'])

    def test_archive_entry_points_are_present_on_management_editors_for_super_admins(self):
        dose = MedicationDose.objects.create(company=self.company, pen=self.product, amount_mg=1, price=100)
        plan = StartingPlan.objects.create(company=self.company, medicine=self.product.name,
                                           then_dose=dose, default_weeks=24)
        StartingPlanStep.objects.create(company=self.company, plan=plan, dose=dose, position=1, weeks=4)
        membership = CompanyMembership.objects.get(company=self.company, user=self.doctor)
        for route, record, kind in (('ops-product-detail', self.product, 'products'),
                ('ops-dose-detail', dose, 'doses'), ('ops-starting-plan-detail', plan, 'plans'),
                ('management-membership-edit', membership, 'doctors')):
            with self.subTest(route=route):
                page = self.page(route, [record.pk])
                self.assertContains(page, reverse('portal:archive-action', args=[kind, record.pk]))
        self.login(self.admin)
        for route, record, kind in (('ops-product-detail', self.product, 'products'),
                ('ops-dose-detail', dose, 'doses'), ('ops-starting-plan-detail', plan, 'plans')):
            with self.subTest(route=route):
                self.assertNotContains(self.page(route, [record.pk]),
                                       reverse('portal:archive-action', args=[kind, record.pk]))

    def test_starting_plan_save_reloads_archived_dose_inputs_instead_of_trusting_stale_objects(self):
        pen = MedicationProduct.objects.create(company=self.company, name='Semaglutide', strength='1 mg',
                                               category='weight_management', price=Decimal('100'))
        dose = MedicationDose.objects.create(company=self.company, pen=pen, amount_mg=1, price=100)
        MedicationDose.objects.filter(pk=dose.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            save_starting_plan(company=self.company, actor=self.super_admin, medicine='Semaglutide',
                name='Stale dose plan', steps=[(dose, 4)], then_dose=dose, default_weeks=24, is_active=True)
        self.assertFalse(StartingPlan.objects.filter(name='Stale dose plan').exists())
