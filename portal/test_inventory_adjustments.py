"""Practice administrators and Super Admins correct stock counts without replacing the ledger."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core import signing
from django.db.models import Sum
from django.test import Client
from django.urls import reverse

from care.models import AuditEvent, Shipment, StockMovement
from practices.models import CompanyMembership
from .test_operations import OperationsPortalFixture
from .workflow_context import SALT


class InventoryStockAdjustmentTests(OperationsPortalFixture):
    def setUp(self):
        super().setUp()
        self.login(self.super_admin)

    def row(self, response, product=None):
        pk = (product or self.product).pk
        return next(row for row in response.context['modal_rows'] if row['product'].pk == pk)

    def update(self, quantity, *, reason='Physical stock count', token=None, product=None, q=''):
        product = product or self.product
        if token is None:
            token = self.row(self.page('inventory', q=q), product)['stock_context']
        return self.client.post(reverse('portal:inventory-on-hand', args=[product.pk]),
            {'quantity': quantity, 'reason': reason, 'workflow_context': token, 'q': q})

    def balance(self, product=None):
        return StockMovement.objects.filter(company=self.company, product=product or self.product).aggregate(
            total=Sum('quantity'))['total'] or 0

    def test_super_admin_and_practice_admin_have_stock_editor_and_receipt_access(self):
        page = self.page('inventory')
        self.assertTrue(page.context['can_edit_stock'])
        self.assertContains(page, f'data-modal-open="inventory-on-hand-{self.product.pk}"')
        self.assertEqual(self.row(page)['stock_form']['quantity'].value(), 100)
        self.login(self.admin)
        page = self.page('inventory', **{'on-hand': self.product.pk})
        self.assertTrue(page.context['can_edit_stock'])
        self.assertTrue(self.row(page)['stock_open'])
        self.assertContains(page, f'data-modal-open="inventory-on-hand-{self.product.pk}"')
        self.assertContains(page, f'id="inventory-on-hand-{self.product.pk}"')
        self.assertTrue(self.row(page)['stock_context'])
        self.assertEqual(self.row(page)['stock_form']['quantity'].value(), 100)
        self.assertContains(page, 'data-modal-open="receive-stock"')
        # Editing the physical count does not grant catalogue planning permissions.
        self.assertFalse(page.context['can_edit_awc'])
        self.assertFalse(page.context['can_edit_metrics'])
        self.assertNotIn('awc_context', self.row(page))
        self.assertNotIn('safety_stock_context', self.row(page))

    def test_practice_admin_can_submit_modal_count_and_adjustment_is_recorded_under_their_name(self):
        self.login(self.admin)
        query = 'Explicit prescribed'
        page = self.page('inventory', q=query, **{'on-hand': self.product.pk})
        self.assertTrue(self.row(page)['stock_open'])
        self.assertFalse(page.context['receipt_open'])
        self.assertContains(page, f'action="{reverse("portal:inventory-on-hand", args=[self.product.pk])}"')
        before = StockMovement.objects.count()
        response = self.update('87', reason='Practice administrator counted the shelf',
                               token=self.row(page)['stock_context'], q=query)
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response['Location'])
        self.assertEqual(target.path, reverse('portal:inventory'))
        self.assertEqual(parse_qs(target.query), {'q': [query]})
        self.assertEqual((self.balance(), StockMovement.objects.count()), (87, before + 1))
        movement = StockMovement.objects.filter(product=self.product).latest('pk')
        self.assertEqual((movement.quantity, movement.actor, movement.reason),
                         (-13, self.admin, 'Practice administrator counted the shelf'))
        event = AuditEvent.objects.get(action='inventory.stock_adjusted')
        self.assertEqual((event.actor, event.metadata['before'], event.metadata['after']), (self.admin, 100, 87))

    def test_counts_increase_decrease_and_zero_append_adjustments_and_preserve_search(self):
        original = list(StockMovement.objects.order_by('pk').values())
        before = 100
        for quantity in (125, 80, 0):
            with self.subTest(quantity=quantity):
                response = self.update(str(quantity), reason='  Counted in storeroom  ', q='Explicit prescribed')
                self.assertEqual(response.status_code, 302)
                target = urlsplit(response['Location'])
                self.assertEqual(target.path, reverse('portal:inventory'))
                self.assertEqual(parse_qs(target.query), {'q': ['Explicit prescribed']})
                self.assertEqual(self.balance(), quantity)
                movement = StockMovement.objects.filter(product=self.product).latest('pk')
                self.assertEqual((movement.quantity, movement.actor, movement.reason),
                                 (quantity - before, self.super_admin, 'Counted in storeroom'))
                event = AuditEvent.objects.filter(action='inventory.stock_adjusted').latest('pk')
                self.assertEqual((event.metadata['before'], event.metadata['after']), (before, quantity))
                before = quantity
        self.assertEqual(list(StockMovement.objects.filter(pk__in=[row['id'] for row in original])
            .order_by('pk').values()), original)
        history = self.page('inventory-movements')
        self.assertContains(history, 'Counted in storeroom')

    def test_saving_current_count_does_not_create_zero_quantity_movement(self):
        before = list(StockMovement.objects.order_by('pk').values())
        self.assertEqual(self.update('100').status_code, 302)
        self.assertEqual(list(StockMovement.objects.order_by('pk').values()), before)
        self.assertEqual(self.balance(), 100)

    def test_invalid_input_reopens_stock_dialog_and_preserves_submitted_values(self):
        before = StockMovement.objects.count(), AuditEvent.objects.count()
        cases = (('', 'Count'), ('-1', 'Count'), ('1.5', 'Count'), ('2147483648', 'Count'),
                 ('invalid', 'Count'), ('90', ''), ('90', '   '), ('90', 'x' * 501))
        for quantity, reason in cases:
            with self.subTest(quantity=quantity, reason=reason[:20]):
                token = self.row(self.page('inventory'))['stock_context']
                response = self.update(quantity, reason=reason, token=token, q='no matching stock')
                self.assertEqual(response.status_code, 400)
                row = self.row(response)
                self.assertTrue(row['stock_open'])
                self.assertTrue(row['stock_form'].errors)
                self.assertEqual(row['stock_form']['quantity'].value(), quantity)
                self.assertEqual(row['stock_form']['reason'].value(), reason)
                self.assertEqual(row['stock_context'], token)
                self.assertEqual(response.context['search'], 'no matching stock')
                self.assertEqual(response.context['rows'], [])
                self.assertFalse(response.context['receipt_open'])
                self.assertEqual(sum(bool(item.get('stock_open')) for item in response.context['modal_rows']), 1)
                self.assertFalse(any(item.get('awc_open') or item['lead_time_open'] or
                    item['safety_stock_open'] or item['reserved_open'] for item in response.context['modal_rows']))
        self.assertEqual((StockMovement.objects.count(), AuditEvent.objects.count()), before)

    def test_context_rejects_tampering_other_product_kind_actor_and_expiry(self):
        page = self.page('inventory')
        good = self.row(page)['stock_context']
        data = signing.loads(good, salt=SALT)
        data['actor'] = self.admin.pk
        wrong_actor = signing.dumps(data, salt=SALT)
        with patch('django.core.signing.time.time', return_value=1):
            expired = signing.dumps(signing.loads(good, salt=SALT), salt=SALT)
        tokens = ('', good + 'tampered', self.row(page, self.open_product)['stock_context'],
                  self.row(page)['safety_stock_context'], wrong_actor, expired)
        for token in tokens:
            with self.subTest(token=token):
                response = self.update('90', token=token)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.row(response)['stock_context'], token)
        self.assertEqual(self.balance(), 100)
        self.assertFalse(AuditEvent.objects.filter(action='inventory.stock_adjusted').exists())

    def test_new_receipt_rejects_stale_count_and_retains_old_context_until_reload(self):
        token = self.row(self.page('inventory'))['stock_context']
        StockMovement.objects.create(company=self.company, product=self.product, actor=self.admin,
                                     quantity=5, reason='New receipt')
        before = StockMovement.objects.count()
        response = self.update('90', token=token)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.row(response)['stock_form'].non_field_errors())
        self.assertEqual(self.row(response)['stock_context'], token)
        self.assertEqual(self.update('90', token=self.row(response)['stock_context']).status_code, 400)
        self.assertEqual((self.balance(), StockMovement.objects.count()), (105, before))
        self.assertEqual(self.update('90').status_code, 302)
        self.assertEqual(self.balance(), 90)

    def test_ledger_changes_with_same_balance_still_reject_old_count(self):
        token = self.row(self.page('inventory'))['stock_context']
        for quantity in (5, -5):
            StockMovement.objects.create(company=self.company, product=self.product, actor=self.admin,
                                         quantity=quantity, reason='Stock moved after count opened')
        self.assertEqual(self.balance(), 100)
        self.assertEqual(self.update('90', token=token).status_code, 400)
        self.assertEqual(self.balance(), 100)

    def test_repeated_submission_does_not_apply_again_after_later_receipt(self):
        token = self.row(self.page('inventory'))['stock_context']
        self.assertEqual(self.update('90', token=token).status_code, 302)
        StockMovement.objects.create(company=self.company, product=self.product, actor=self.admin,
                                     quantity=5, reason='Later receipt')
        before = StockMovement.objects.count(), AuditEvent.objects.filter(action='inventory.stock_adjusted').count()
        self.assertEqual(self.update('90', token=token).status_code, 302)
        self.assertEqual((StockMovement.objects.count(),
            AuditEvent.objects.filter(action='inventory.stock_adjusted').count()), before)
        self.assertEqual(self.balance(), 95)

    def test_stock_count_below_reserved_keeps_shipments_and_reservations(self):
        shipment = self.locked(self.shipment(quantity=4))
        before = list(Shipment.objects.order_by('pk').values()), list(shipment.items.values())
        self.assertEqual(self.update('2').status_code, 302)
        row = self.row(self.page('inventory'))
        self.assertEqual((row['on_hand'], row['reserved'], row['available'], row['shortage']), (2, 4, -2, 2))
        self.assertEqual((list(Shipment.objects.order_by('pk').values()), list(shipment.items.values())), before)

    def test_endpoint_enforces_authorised_roles_signed_actor_foreign_product_login_and_csrf(self):
        token = self.row(self.page('inventory'))['stock_context']
        self.assertEqual(self.update('90', token=token, product=self.beta_product).status_code, 404)
        for actor in (self.doctor, self.patient_user):
            self.login(actor)
            self.assertEqual(self.update('90', token=token).status_code, 403)
        # A newly authorised administrator still cannot submit a Super Admin's form.
        self.login(self.admin)
        self.assertEqual(self.update('90', token=token).status_code, 400)
        self.login(self.super_admin)
        CompanyMembership.objects.filter(company=self.company, user=self.super_admin).update(is_active=False)
        self.assertEqual(self.update('90', token=token).status_code, 403)
        CompanyMembership.objects.filter(company=self.company, user=self.super_admin).update(is_active=True)
        self.client.logout()
        self.assertEqual(self.update('90', token=token).status_code, 302)
        client = Client(enforce_csrf_checks=True)
        self.login(self.super_admin, client=client)
        self.assertEqual(client.post(reverse('portal:inventory-on-hand', args=[self.product.pk]),
            {'quantity': '90', 'reason': 'Count', 'workflow_context': token}).status_code, 403)
        self.assertEqual(self.balance(), 100)

    def test_practice_admin_form_does_not_authorise_a_revoked_or_demoted_membership(self):
        self.login(self.admin)
        token = self.row(self.page('inventory'))['stock_context']
        membership = CompanyMembership.objects.get(company=self.company, user=self.admin)
        before = StockMovement.objects.count(), AuditEvent.objects.count()
        CompanyMembership.objects.filter(pk=membership.pk).update(is_active=False)
        self.assertEqual(self.update('90', token=token).status_code, 403)
        CompanyMembership.objects.filter(pk=membership.pk).update(is_active=True, role='doctor')
        self.assertEqual(self.update('90', token=token).status_code, 403)
        self.assertEqual((StockMovement.objects.count(), AuditEvent.objects.count()), before)
        self.assertEqual(self.balance(), 100)

    def test_switching_practice_rejects_previous_context(self):
        token = self.row(self.page('inventory'))['stock_context']
        CompanyMembership.objects.create(company=self.beta, user=self.super_admin, role='super_admin')
        self.select(self.beta)
        self.assertEqual(self.update('90', token=token, product=self.beta_product).status_code, 400)
        self.assertFalse(StockMovement.objects.filter(company=self.beta).exists())
        self.assertEqual(self.balance(), 100)

    def test_opening_stock_count_is_read_only_and_works_when_search_hides_product(self):
        before = StockMovement.objects.count(), AuditEvent.objects.count()
        page = self.page('inventory', q='no matching stock', **{'on-hand': self.product.pk})
        self.assertTrue(self.row(page)['stock_open'])
        self.assertEqual(page.context['rows'], [])
        self.assertFalse(page.context['receipt_open'])
        self.assertContains(page, f'id="inventory-on-hand-{self.product.pk}"')
        self.assertEqual(self.client.get(reverse('portal:inventory-on-hand', args=[self.product.pk])).status_code, 405)
        foreign = self.page('inventory', **{'on-hand': self.beta_product.pk})
        self.assertFalse(any(row.get('stock_open') for row in foreign.context['modal_rows']))
        self.assertEqual((StockMovement.objects.count(), AuditEvent.objects.count()), before)
