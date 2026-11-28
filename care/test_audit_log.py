"""The change log is append-only (the signed proposal's Section 3.3; James, 28 Nov 2026)."""

from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from practices.models import Company, Patient

from .demo_data import _delete_log_entries
from .models import AuditEvent, ChangeLogIsAppendOnly
from .services import record_audit


class ChangeLogTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Log Practice', slug='log-practice')
        self.user = get_user_model().objects.create_user(email='log-doctor@example.test', first_name='Lee')
        self.patient = Patient.objects.create(company=self.company, first_name='Pat', last_name='Log')
        self.entry = record_audit(company=self.company, actor=self.user, patient=self.patient,
                                  action='patient.contact_updated', target=self.patient)

    def written(self):
        return AuditEvent.objects.filter(pk=self.entry.pk).values_list('action', 'actor_id', 'patient_id').get()

    def test_entries_cannot_be_changed_or_deleted(self):
        before = self.written()
        self.entry.action = 'patient.something_else'
        attempts = (
            self.entry.save, self.entry.delete,
            lambda: AuditEvent.objects.filter(pk=self.entry.pk).update(action='patient.something_else'),
            lambda: AuditEvent.objects.filter(pk=self.entry.pk).delete(),
            lambda: AuditEvent.objects.bulk_update([self.entry], ['action']),
            lambda: AuditEvent._base_manager.filter(pk=self.entry.pk).delete(),
            lambda: AuditEvent.objects.update_or_create(pk=self.entry.pk, defaults={'action': 'patient.something_else'}),
        )
        for attempt in attempts:
            with self.subTest(attempt=attempt), self.assertRaises(ChangeLogIsAppendOnly):
                attempt()
        self.assertEqual(self.written(), before)
        # New entries are still added as before.
        record_audit(company=self.company, actor=self.user, patient=self.patient, action='patient.contact_updated')
        self.assertEqual(AuditEvent.objects.filter(patient_id=self.patient.pk).count(), 2)

    def test_removing_a_patient_or_user_leaves_their_entries_as_written(self):
        # Demo data removes its patients; their entries stay, with the ids they were written with.
        before = self.written()
        Patient.objects.filter(pk=self.patient.pk).delete()
        get_user_model().objects.filter(pk=self.user.pk).delete()
        self.assertEqual(self.written(), before)
        entry = AuditEvent.objects.select_related('actor', 'patient').get(pk=self.entry.pk)
        self.assertEqual((entry.actor, entry.patient), (None, None))

    @skipUnless(connection.vendor == 'postgresql', 'The database trigger is on Postgres, as in production and CI.')
    def test_the_database_refuses_changes_whatever_sends_them(self):
        before = self.written()
        for sql in ('UPDATE care_auditevent SET action = %s WHERE id = %s', 'DELETE FROM care_auditevent WHERE id = %s'):
            params = ['patient.something_else', self.entry.pk] if sql.startswith('UPDATE') else [self.entry.pk]
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql, params)
        self.assertEqual(self.written(), before)

    @skipUnless(connection.vendor == 'postgresql', 'The database trigger is on Postgres, as in production and CI.')
    def test_only_clearing_demo_data_gets_a_delete_through(self):
        # care.demo_data._delete_log_entries switches meridian.demo_log_purge on for its own transaction: deletes then
        # pass, changes never do, and the switch ends with the transaction.
        before = self.written()
        with self.assertRaises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT set_config('meridian.demo_log_purge', 'on', true)")
            cursor.execute('UPDATE care_auditevent SET action = %s WHERE id = %s', ['patient.something_else', self.entry.pk])
        self.assertEqual(self.written(), before)
        with transaction.atomic():
            _delete_log_entries([self.entry.pk])
        self.assertFalse(AuditEvent.objects.filter(pk=self.entry.pk).exists())
        # ...and it switches the exception off again straight after, so the next delete is refused.
        other = record_audit(company=self.company, actor=self.user, action='patient.contact_updated')
        with self.assertRaises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('DELETE FROM care_auditevent WHERE id = %s', [other.pk])

