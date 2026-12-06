"""Physical stock counts append corrections without rewriting operational history."""
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError

from practices.models import CompanyMembership

from .inventory import receive_stock, set_stock_on_hand, stock_rows
from .models import (AuditEvent, MedicationProduct, PracticeSettings, PurchaseOrder, PurchaseOrderItem,
                     Shipment, ShipmentItem, StockMovement)
from .operations import dispatch_shipment
from .test_operations import OperationsFixture


class StockOnHandAdjustmentTests(OperationsFixture):
    def row(self, product=None):
        pk = (product or self.product).pk
        return next(row for row in stock_rows(self.company) if row['product'].pk == pk)

    def adjust(self, quantity, **kwargs):
        values = dict(company=self.company, actor=self.super_admin, product=self.product,
                      quantity=quantity, reason='Physical count correction',
                      expected_revision=self.row()['stock_revision'])
        values.update(kwargs)
        return set_stock_on_hand(**values)

    def audits(self):
        return AuditEvent.objects.filter(action='inventory.stock_adjusted').order_by('pk')

    def snapshot(self):
        return list(StockMovement.objects.order_by('pk').values()), list(self.audits().values())

    def test_counts_up_down_and_zero_append_signed_movements_with_audited_before_and_after(self):
        original = list(StockMovement.objects.order_by('pk').values())
        for before, target, delta in ((100, 108, 8), (108, 95, -13), (95, 0, -95)):
            with self.subTest(target=target):
                movement = self.adjust(target, reason='  Shelf count verified  ')
                self.assertEqual((movement.company, movement.product, movement.actor, movement.quantity,
                                  movement.reason, movement.shipment_id, movement.purchase_order_item_id),
                                 (self.company, self.product, self.super_admin, delta,
                                  'Shelf count verified', None, None))
                row = self.row()
                self.assertEqual((row['on_hand'], row['stock_revision']), (target, movement.pk))
                audit = self.audits().last()
                self.assertEqual((audit.company, audit.actor, audit.target_type, audit.target_id),
                                 (self.company, self.super_admin, 'care.medicationproduct', str(self.product.pk)))
                self.assertEqual(audit.metadata, {'before': before, 'after': target,
                    'product_id': self.product.pk, 'reason': 'Shelf count verified',
                    'submission_key': None, 'movement_id': movement.pk})
        self.assertEqual(list(StockMovement.objects.filter(pk__in=[row['id'] for row in original])
                              .order_by('pk').values()), original)

    def test_unchanged_count_is_audited_without_a_zero_movement(self):
        before = list(StockMovement.objects.order_by('pk').values())
        self.assertIsNone(self.adjust(100, submission_key='unchanged-count'))
        self.assertEqual(list(StockMovement.objects.order_by('pk').values()), before)
        self.assertEqual(self.audits().get().metadata, {'before': 100, 'after': 100,
            'product_id': self.product.pk, 'reason': 'Physical count correction',
            'submission_key': 'unchanged-count'})

    def test_zero_revision_for_empty_active_product_ledger_can_be_counted(self):
        StockMovement.objects.filter(product=self.product).delete()
        self.assertEqual((self.row()['on_hand'], self.row()['stock_revision']), (0, 0))
        movement = self.adjust(7, expected_revision=0)
        self.assertEqual((movement.quantity, self.row()['on_hand']), (7, 7))

    def test_archived_product_cannot_be_counted_or_replay_an_old_adjustment(self):
        self.adjust(90, submission_key='before-archive')
        MedicationProduct.objects.filter(pk=self.product.pk).update(is_active=False)
        before = self.snapshot()
        for key in (None, 'before-archive'):
            with self.subTest(key=key), self.assertRaisesMessage(ValidationError, 'Restore an archived product'):
                self.adjust(90, submission_key=key)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.row()['on_hand'], 90)
        self.assertFalse(self.row()['product'].is_active)

    def test_correction_can_clear_an_existing_negative_balance(self):
        StockMovement.objects.create(company=self.company, product=self.product,
                                     actor=self.admin, quantity=-105, reason='Earlier dispatch')
        self.assertEqual(self.row()['on_hand'], -5)
        self.assertEqual(self.adjust(0).quantity, 5)
        self.assertEqual(self.row()['on_hand'], 0)

    def test_reservations_shipments_purchase_orders_and_old_receipts_are_preserved(self):
        parcel = self.locked(self.shipment(quantity=4))
        order = PurchaseOrder.objects.create(company=self.company, number=1, submission_key=uuid4(),
                                             created_by=self.admin)
        line = PurchaseOrderItem.objects.create(company=self.company, purchase_order=order,
            product=self.product, quantity=20, quantity_received=5, product_name=self.product.name,
            strength=self.product.strength, category=self.product.category)
        receipt = StockMovement.objects.create(company=self.company, product=self.product, actor=self.admin,
            purchase_order_item=line, quantity=5, reason='Supplier delivery', batch='LOT-1')
        models = (Shipment, ShipmentItem, PurchaseOrder, PurchaseOrderItem)
        before = {model: list(model.objects.order_by('pk').values()) for model in models}
        previous = list(StockMovement.objects.order_by('pk').values())
        movement = self.adjust(2)
        row = self.row()
        self.assertEqual((row['on_hand'], row['reserved'], row['available'], row['shortage']), (2, 4, -2, 2))
        self.assertEqual([item.shipment_id for item in row['reservations']], [parcel.pk])
        self.assertEqual({model: list(model.objects.order_by('pk').values()) for model in models}, before)
        self.assertEqual(list(StockMovement.objects.exclude(pk=movement.pk).order_by('pk').values()), previous)
        receipt.refresh_from_db()
        self.assertEqual((receipt.quantity, receipt.purchase_order_item_id, receipt.batch), (5, line.pk, 'LOT-1'))

    def test_new_receipt_rejects_stale_revision_without_writes(self):
        revision = self.row()['stock_revision']
        receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=3)
        before = self.snapshot()
        with self.assertRaisesMessage(ValidationError, 'Stock changed'):
            self.adjust(98, expected_revision=revision)
        self.assertEqual(self.snapshot(), before)

    def test_new_dispatch_rejects_stale_revision(self):
        parcel = self.locked(self.shipment(quantity=4))
        revision = self.row()['stock_revision']
        dispatch_shipment(shipment=parcel, actor=self.admin, tracking_number='COUNT-TEST', confirm=True)
        before = self.snapshot()
        with self.assertRaisesMessage(ValidationError, 'Stock changed'):
            self.adjust(98, expected_revision=revision)
        self.assertEqual(self.snapshot(), before)

    def test_new_movements_reject_stale_revision_even_when_balance_returns_to_original(self):
        revision = self.row()['stock_revision']
        receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=4)
        parcel = self.locked(self.shipment(quantity=4))
        dispatch_shipment(shipment=parcel, actor=self.admin, tracking_number='COUNT-SAME', confirm=True)
        self.assertEqual(self.row()['on_hand'], 100)
        before = self.snapshot()
        with self.assertRaisesMessage(ValidationError, 'Stock changed'):
            self.adjust(100, expected_revision=revision)
        self.assertEqual(self.snapshot(), before)

    def test_other_products_and_foreign_company_movements_do_not_change_this_revision(self):
        revision = self.row()['stock_revision']
        receive_stock(company=self.company, actor=self.admin, product=self.open_product, quantity=4)
        StockMovement.objects.create(company=self.beta, product=self.product,
                                     actor=self.beta_admin, quantity=90)
        self.assertEqual((self.row()['on_hand'], self.row()['stock_revision']), (100, revision))
        self.assertEqual(self.adjust(98, expected_revision=revision).quantity, -2)

    def test_replay_returns_original_correction_before_stale_check_without_reapplying(self):
        revision = self.row()['stock_revision']
        movement = self.adjust(90, expected_revision=revision, submission_key='count-retry')
        receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=5)
        before = self.snapshot()
        replayed = self.adjust(90, expected_revision=revision, submission_key='count-retry')
        self.assertEqual(replayed.pk, movement.pk)
        self.assertEqual(self.row()['on_hand'], 95)
        self.assertEqual(self.snapshot(), before)

    def test_replay_of_unchanged_count_stays_unchanged_after_new_stock_arrives(self):
        revision = self.row()['stock_revision']
        self.assertIsNone(self.adjust(100, expected_revision=revision, submission_key='same-count-retry'))
        receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=5)
        before = self.snapshot()
        self.assertIsNone(self.adjust(100, expected_revision=revision, submission_key='same-count-retry'))
        self.assertEqual(self.row()['on_hand'], 105)
        self.assertEqual(self.snapshot(), before)

    def test_practice_admin_can_correct_stock_with_an_audit_and_replay_without_reapplying(self):
        revision = self.row()['stock_revision']
        movement = self.adjust(90, actor=self.admin, reason='Practice administrator shelf count',
                               expected_revision=revision, submission_key='practice-admin-count')
        self.assertEqual((movement.company, movement.product, movement.actor, movement.quantity),
                         (self.company, self.product, self.admin, -10))
        audit = self.audits().get()
        self.assertEqual((audit.company, audit.actor, audit.target_type, audit.target_id),
                         (self.company, self.admin, 'care.medicationproduct', str(self.product.pk)))
        self.assertEqual(audit.metadata, {'before': 100, 'after': 90, 'product_id': self.product.pk,
            'reason': 'Practice administrator shelf count', 'submission_key': 'practice-admin-count',
            'movement_id': movement.pk})
        receive_stock(company=self.company, actor=self.admin, product=self.product, quantity=5)
        before = self.snapshot()
        replayed = self.adjust(90, actor=self.admin, reason='Practice administrator shelf count',
                               expected_revision=revision, submission_key='practice-admin-count')
        self.assertEqual(replayed.pk, movement.pk)
        self.assertEqual(self.row()['on_hand'], 95)
        self.assertEqual(self.snapshot(), before)

    def test_only_active_practice_administrators_or_super_admins_can_correct_stock_or_replay(self):
        PracticeSettings.objects.filter(company=self.company).update(doctors_ship=True)
        before = self.snapshot()
        for actor in (self.doctor, self.patient_user, self.other_user, self.beta_admin):
            with self.subTest(actor=actor.pk), self.assertRaises(PermissionDenied):
                self.adjust(80, actor=actor)
        self.assertEqual(self.snapshot(), before)
        for actor in (self.admin, self.super_admin):
            key = f'restricted-replay-{actor.pk}'
            self.adjust(90, actor=actor, submission_key=key)
            before = self.snapshot()
            CompanyMembership.objects.filter(company=self.company, user=actor).update(is_active=False)
            with self.subTest(inactive_actor=actor.pk), self.assertRaises(PermissionDenied):
                self.adjust(90, actor=actor, submission_key=key)
            self.assertEqual(self.snapshot(), before)

    def test_inactive_actor_or_company_cannot_correct_stock(self):
        before = self.snapshot()
        for actor in (self.admin, self.super_admin):
            # A caller holding an old active User instance cannot bypass current account state.
            type(actor).objects.filter(pk=actor.pk).update(is_active=False)
            with self.subTest(inactive_actor=actor.pk), self.assertRaises(PermissionDenied):
                self.adjust(80, actor=actor)
            type(actor).objects.filter(pk=actor.pk).update(is_active=True)
        self.company.is_active = False
        self.company.save(update_fields=('is_active',))
        for actor in (self.admin, self.super_admin):
            with self.subTest(inactive_company_actor=actor.pk), self.assertRaises(PermissionDenied):
                self.adjust(80, actor=actor)
        self.assertEqual(self.snapshot(), before)

    def test_foreign_or_missing_product_is_rejected_without_writes(self):
        before = self.snapshot()
        for product in (self.beta_product, MedicationProduct(pk=999999), MedicationProduct()):
            with self.subTest(product=product.pk), self.assertRaises(ValidationError):
                self.adjust(80, product=product)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_counts_reasons_and_revisions_never_write(self):
        before = self.snapshot()
        invalid = [{'quantity': value} for value in (-1, 2147483648, True, False, '4', '', None, 4.0,
                                                     Decimal('4'), [])]
        invalid += [{'reason': value} for value in ('', ' \n\t ', 'a' * 501, None, 3)]
        invalid += [{'expected_revision': value} for value in (-1, True, False, '1', None, 1.0, [])]
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ValidationError):
                quantity = values.get('quantity', 90)
                self.adjust(quantity, **{key: value for key, value in values.items() if key != 'quantity'})
        self.assertEqual(self.snapshot(), before)

    def test_maximum_supported_count_and_reason_length_are_accepted(self):
        movement = self.adjust(2147483647, reason='r' * 500)
        self.assertEqual(movement.quantity, 2147483547)
        self.assertEqual(self.row()['on_hand'], 2147483647)
        self.assertEqual(len(movement.reason), 500)
        self.assertEqual(self.adjust(0).quantity, -2147483647)

    def test_audit_failure_rolls_back_the_correction(self):
        before = self.snapshot()
        with patch('care.inventory.record_audit', side_effect=RuntimeError('Audit unavailable')):
            with self.assertRaisesMessage(RuntimeError, 'Audit unavailable'):
                self.adjust(90)
        self.assertEqual(self.snapshot(), before)
