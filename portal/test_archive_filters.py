from decimal import Decimal

from django.contrib.auth import get_user_model
from django.http import Http404, QueryDict
from django.test import TestCase, override_settings

from care.models import MedicationDose, MedicationProduct, StartingPlan
from practices.models import Company, CompanyMembership, Patient
from .archive_filters import archive_filter_sections, archive_querysets


@override_settings(MULTI_PRACTICE_ENABLED=True)
class ArchiveFiltersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Archive filters', slug='archive-filters')
        cls.beta = Company.objects.create(name='Private practice', slug='archive-filters-beta')
        users = get_user_model().objects
        cls.doctor = users.create_user('sam.archive@example.test', first_name='Sam', last_name='Marchant')
        cls.disabled = users.create_user('disabled.archive@example.test', first_name='Lindi', last_name='Dietitian', is_active=False)
        cls.admin = users.create_user('administrator.archive@example.test', first_name='Practice', last_name='Administrator')
        cls.foreign = users.create_user('private.archive@example.test')
        cls.doctor_member = CompanyMembership.objects.create(company=cls.company, user=cls.doctor,
            role='doctor', is_active=False)
        cls.dietitian_member = CompanyMembership.objects.create(company=cls.company, user=cls.disabled,
            role='doctor', clinician_type='dietitian', is_active=False)
        cls.admin_member = CompanyMembership.objects.create(company=cls.company, user=cls.admin,
            role='practice_admin', is_active=False)
        cls.foreign_member = CompanyMembership.objects.create(company=cls.beta, user=cls.foreign, role='doctor')
        cls.patient = Patient.objects.create(company=cls.company, first_name='Nadia', last_name='Nkosi',
            user=cls.doctor, assigned_doctor=cls.doctor, medical_record_number='MR-102', is_active=False)
        cls.unassigned = Patient.objects.create(company=cls.company, first_name='Pieter', last_name='Botha', is_active=False)
        Patient.objects.create(company=cls.company, first_name='Nadia', last_name='Active patient')
        Patient.objects.create(company=cls.beta, first_name='Nadia', last_name='Private patient', is_active=False)
        cls.product = MedicationProduct.objects.create(company=cls.company, name='Alpha medicine', strength='4 mg',
            price=100, category='weight_management', is_active=False)
        cls.hormone = MedicationProduct.objects.create(company=cls.company, name='Beta hormone', strength='2 mg',
            price=200, category='hormone', is_active=False)
        MedicationProduct.objects.create(company=cls.company, name='Active medicine', price=100)
        MedicationProduct.objects.create(company=cls.beta, name='Private medicine', price=100, is_active=False)
        cls.dose = MedicationDose.objects.create(company=cls.company, pen=cls.product,
            amount_mg=Decimal('0.25'), price=100, is_active=False)
        cls.hormone_dose = MedicationDose.objects.create(company=cls.company, pen=cls.hormone,
            amount_mg=Decimal('0.5'), price=200, is_active=False)
        cls.plan = StartingPlan.objects.create(company=cls.company, medicine='Alpha medicine', name='Gentle start',
            then_dose=cls.dose, is_active=False)
        cls.hormone_plan = StartingPlan.objects.create(company=cls.company, medicine='Beta hormone',
            then_dose=cls.hormone_dose, is_active=False)

    def query(self, tab='patients', data=None):
        return archive_querysets(self.company, tab, data or {})

    def ids(self, sections):
        return {kind: list(records.values_list('pk', flat=True)) for kind, _, records in sections}

    def test_default_sections_contain_only_archived_same_practice_records(self):
        expected = {'patients': {'patients': [self.unassigned.pk, self.patient.pk]},
                    'catalogue': {'products': [self.product.pk, self.hormone.pk],
                                  'doses': [self.dose.pk, self.hormone_dose.pk],
                                  'plans': [self.plan.pk, self.hormone_plan.pk]},
                    'doctors': {'doctors': [self.dietitian_member.pk, self.doctor_member.pk]},
                    'practice-admins': {'practice-admins': [self.admin_member.pk]}}
        for tab, ids in expected.items():
            form, sections = self.query(tab)
            with self.subTest(tab=tab):
                self.assertTrue(form.is_bound)
                self.assertTrue(form.is_valid())
                self.assertEqual(self.ids(sections), ids)

    def test_patient_search_requires_all_words_across_name_record_and_email(self):
        for query in ('NADIA nKoSi', 'nadia MR-102', 'Nkosi sam.archive'):
            form, sections = self.query(data={'q': query})
            with self.subTest(query=query):
                self.assertTrue(form.is_valid())
                self.assertEqual(self.ids(sections), {'patients': [self.patient.pk]})
        self.assertEqual(self.ids(self.query(data={'q': 'Nadia Botha'})[1]), {'patients': []})

    def test_catalogue_search_combines_name_strength_and_displayed_category(self):
        _, sections = self.query('catalogue', {'q': 'ALPHA 4 Weight MANAGEMENT'})
        self.assertEqual(self.ids(sections), {'products': [self.product.pk], 'doses': [self.dose.pk], 'plans': [self.plan.pk]})
        _, sections = self.query('catalogue', {'q': 'gentle alpha'})
        self.assertEqual(self.ids(sections), {'products': [], 'doses': [], 'plans': [self.plan.pk]})

    def test_patient_doctor_choices_include_archived_and_active_clinicians_and_unassigned(self):
        active = get_user_model().objects.create_user('active.doctor@example.test')
        CompanyMembership.objects.create(company=self.company, user=active, role='doctor')
        form, _ = self.query()
        choices = dict(form.fields['doctor'].choices)
        self.assertEqual(set(choices), {'unassigned', str(self.doctor.pk), str(self.disabled.pk), str(active.pk)})
        self.assertNotIn(str(self.foreign.pk), choices)
        self.assertEqual(self.ids(self.query(data={'doctor': str(self.doctor.pk)})[1]), {'patients': [self.patient.pk]})
        self.assertEqual(self.ids(self.query(data={'doctor': 'unassigned'})[1]), {'patients': [self.unassigned.pk]})
        _, sections = self.query(data={'doctor': f'{self.doctor.pk},unassigned'})
        self.assertEqual(set(self.ids(sections)['patients']), {self.patient.pk, self.unassigned.pk})

    def test_catalogue_record_type_restricts_sections_and_category_uses_own_or_parent_product(self):
        _, sections = self.query('catalogue', {'record_type': 'doses,plans', 'category': 'hormone'})
        self.assertEqual(self.ids(sections), {'doses': [self.hormone_dose.pk], 'plans': [self.hormone_plan.pk]})
        _, sections = self.query('catalogue', {'category': 'weight_management'})
        self.assertEqual(self.ids(sections), {'products': [self.product.pk], 'doses': [self.dose.pk], 'plans': [self.plan.pk]})

    def test_staff_filters_combine_clinician_type_account_status_and_all_word_search(self):
        _, sections = self.query('doctors', {'clinician_type': 'doctor', 'account_status': 'enabled', 'q': 'SAM Marchant'})
        self.assertEqual(self.ids(sections), {'doctors': [self.doctor_member.pk]})
        _, sections = self.query('doctors', {'clinician_type': 'dietitian', 'account_status': 'disabled'})
        self.assertEqual(self.ids(sections), {'doctors': [self.dietitian_member.pk]})
        _, sections = self.query('practice-admins', {'account_status': 'enabled', 'q': 'practice administrator.archive'})
        self.assertEqual(self.ids(sections), {'practice-admins': [self.admin_member.pk]})
        _, sections = self.query('doctors', {'account_status': 'enabled,disabled'})
        self.assertEqual(set(self.ids(sections)['doctors']), {self.doctor_member.pk, self.dietitian_member.pk})

    def test_invalid_filters_and_oversized_search_show_no_rows(self):
        cases = [('patients', {'doctor': str(self.foreign.pk)}), ('patients', {'q': 'x' * 201}),
                 ('catalogue', {'category': 'private'}), ('catalogue', {'record_type': 'private'}),
                 ('doctors', {'clinician_type': 'surgeon'}), ('practice-admins', {'account_status': 'active'})]
        for tab, data in cases:
            form, sections = self.query(tab, data)
            with self.subTest(tab=tab, data=data):
                self.assertFalse(form.is_valid())
                self.assertTrue(form.errors)
                self.assertTrue(sections)
                self.assertTrue(all(not records.exists() for _, _, records in sections))

    def test_repeated_and_comma_separated_filters_have_the_same_meaning(self):
        repeated = QueryDict('record_type=products&record_type=plans&category=weight_management&category=hormone')
        compressed = {'record_type': 'products,plans', 'category': 'weight_management,hormone'}
        self.assertEqual(self.ids(self.query('catalogue', repeated)[1]), self.ids(self.query('catalogue', compressed)[1]))

    def test_filter_sections_are_dynamic_keep_checked_values_and_report_errors(self):
        expected = {'patients': ['doctor'], 'catalogue': ['record_type', 'category'],
                    'doctors': ['clinician_type', 'account_status'], 'practice-admins': ['account_status']}
        for tab, names in expected.items():
            form, _ = self.query(tab)
            self.assertEqual([section['name'] for section in archive_filter_sections(form, {})], names)
        data = QueryDict('record_type=doses&category=weight_management')
        form, _ = self.query('catalogue', data)
        sections = archive_filter_sections(form, data)
        self.assertEqual([section['count'] for section in sections], [1, 1])
        form, _ = self.query('catalogue', {'category': 'invalid'})
        self.assertTrue(archive_filter_sections(form, {'category': 'invalid'})[1]['errors'])

    def test_unknown_tab_is_rejected(self):
        with self.assertRaises(Http404):
            self.query('private')
