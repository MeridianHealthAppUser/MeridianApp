"""Archive downloads keep the complete filtered selection, access scope and literal Excel text."""
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from django.urls import reverse
from openpyxl import load_workbook

from care.models import AuditEvent, MedicationDose, MedicationProduct, StartingPlan
from practices.models import CompanyMembership, Patient
from .archive_exports import archive_table
from .test_operations import OperationsPortalFixture


class ArchiveExportTests(OperationsPortalFixture):
    def setUp(self):
        super().setUp()
        self.login(self.super_admin)
        self.archived_patient = Patient.objects.create(company=self.company, first_name='Export', last_name='Patient',
            medical_record_number='EXPORT-PATIENT', is_active=False)
        self.archived_product = MedicationProduct.objects.create(company=self.company, name='Export medicine',
            strength='1 mg', category='other', price=10, is_active=False)
        self.archived_dose = MedicationDose.objects.create(company=self.company, pen=self.archived_product,
            amount_mg='0.25', price=10, is_active=False)
        self.archived_plan = StartingPlan.objects.create(company=self.company, medicine=self.archived_product.name,
            name='Export plan', then_dose=self.archived_dose, default_weeks=24, is_active=False)
        self.staff = {}
        for kind, role in (('doctors', 'doctor'), ('practice-admins', 'practice_admin')):
            user = get_user_model().objects.create_user(email=f'export-{role}@example.test', first_name='Export', last_name=role)
            self.staff[kind] = CompanyMembership.objects.create(company=self.company, user=user, role=role, is_active=False)

    def export(self, **params):
        return self.client.get(reverse('portal:archived-records-export'), params)

    def sheet(self, **params):
        response = self.export(**params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        workbook = load_workbook(BytesIO(b''.join(response.streaming_content)))
        self.addCleanup(workbook.close)
        return workbook.active

    def rows(self, **params):
        return list(self.sheet(**params).values)

    def test_filtered_download_contains_all_pages_and_formula_like_values_are_literal_text(self):
        for number in range(27):
            Patient.objects.create(company=self.company, first_name='Export', last_name=f'Match {number:02}',
                medical_record_number=f'EXPORT-{number:02}', is_active=False)
        Patient.objects.create(company=self.company, first_name='=SUM(1,2)', last_name='Export literal',
            medical_record_number='=1+1', is_active=False)
        Patient.objects.create(company=self.company, first_name='Unmatched', last_name='Archive', is_active=False)
        Patient.objects.create(company=self.company, first_name='Export', last_name='Active', is_active=True)
        Patient.objects.create(company=self.beta, first_name='Export', last_name='Foreign', is_active=False)
        sheet = self.sheet(q='eXpOrT', **{'patients-page': 2})
        rows = list(sheet.values)
        self.assertEqual(rows[0], ('Record type', 'Record', 'Details'))
        self.assertEqual(len(rows) - 1, 29)
        self.assertTrue(all(row[0] == 'Patients' for row in rows[1:]))
        self.assertFalse(any('Foreign' in row[1] or 'Active' in row[1] for row in rows[1:]))
        literal_cells = [cell for row in sheet.iter_rows(min_row=2) for cell in row
                         if isinstance(cell.value, str) and cell.value.startswith('=')]
        self.assertEqual(len(literal_cells), 2)
        self.assertTrue(all(cell.data_type == 's' for cell in literal_cells))
        self.assertEqual(sheet.freeze_panes, 'A2')

    def test_catalogue_download_combines_archived_types_and_respects_record_type_filter(self):
        rows = self.rows(tab='catalogue', q='Export')
        self.assertEqual({row[0] for row in rows[1:]}, {'Products', 'Doses', 'Starting plans'})
        self.assertIn(('Products', str(self.archived_product), 'Other'), rows)
        self.assertIn(('Doses', str(self.archived_dose), str(self.archived_product)), rows)
        self.assertIn(('Starting plans', 'Export medicine · Export plan', '24 weeks'), rows)
        filtered = self.rows(tab='catalogue', record_type='products', q='Export')
        self.assertEqual(filtered[1:], [('Products', str(self.archived_product), 'Other')])

    def test_staff_export_uses_name_and_email_and_never_includes_another_practice(self):
        for kind, member in self.staff.items():
            with self.subTest(kind=kind):
                user = get_user_model().objects.create_user(email=f'foreign-{kind}@example.test', first_name='Export', last_name='Foreign')
                CompanyMembership.objects.create(company=self.beta, user=user, role=member.role, is_active=False)
                self.assertEqual(self.rows(tab=kind, q='Export')[1:],
                    [('Doctors' if kind == 'doctors' else 'Practice Admins', member.user.full_name, member.user.email)])

    def test_invalid_filters_or_tabs_fail_and_post_is_not_allowed(self):
        self.assertEqual(self.export(q='x' * 201).status_code, 400)
        self.assertEqual(self.export(tab='catalogue', record_type='invented').status_code, 400)
        self.assertEqual(self.export(tab='invented').status_code, 404)
        self.assertEqual(self.client.post(reverse('portal:archived-records-export'), {}).status_code, 405)

    def test_current_super_admin_access_is_required_by_endpoint_and_adapter(self):
        for actor in (self.admin, self.doctor, self.patient_user):
            self.login(actor)
            self.assertEqual(self.export().status_code, 403)
        request = RequestFactory().get('/settings/archived-records/export.xlsx')
        request.user = self.admin
        with self.assertRaises(PermissionDenied):
            archive_table(request, self.company)
        self.login(self.super_admin)
        CompanyMembership.objects.filter(company=self.company, user=self.super_admin).update(is_active=False)
        self.assertEqual(self.export().status_code, 403)
        self.client.logout()
        self.assertEqual(self.export().status_code, 302)

    def test_export_only_adds_audit_and_head_has_no_audit_or_record_mutation(self):
        models = (Patient, MedicationProduct, MedicationDose, StartingPlan, CompanyMembership)
        before = {model: list(model.objects.order_by('pk').values()) for model in models}
        audit_count = AuditEvent.objects.count()
        head = self.client.head(reverse('portal:archived-records-export'), {'tab': 'catalogue'})
        self.assertEqual(head.status_code, 200)
        self.assertEqual(b''.join(head.streaming_content), b'')
        self.assertEqual(AuditEvent.objects.count(), audit_count)
        self.rows(tab='catalogue')
        self.assertEqual({model: list(model.objects.order_by('pk').values()) for model in models}, before)
        event = AuditEvent.objects.get(action='archive.exported')
        self.assertEqual((event.company, event.actor, event.metadata),
                         (self.company, self.super_admin, {'tab': 'catalogue', 'rows': 3}))
        self.assertEqual(AuditEvent.objects.count(), audit_count + 1)
