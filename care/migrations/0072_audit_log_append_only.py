"""The change log (AuditEvent) becomes append-only (the signed proposal's Section 3.3; James, 28 Nov 2026).

The model refuses to change or delete an entry (care.models.AuditEventQuerySet and AuditEvent.save/delete). On
Postgres, which production and CI use, a trigger also refuses any UPDATE or DELETE of a row, whatever code or query
sends it. The actor and patient keep the ids they were written with: their database constraints go, and deleting a
user or patient no longer clears them (that would be an UPDATE the trigger refuses).

One exception (James, 28 Nov 2026): clearing demo data removes the entries about the demo records it removes
(care.demo_data._delete_log_entries). It switches on meridian.demo_log_purge for its own transaction only, and the
trigger then lets DELETEs through, never UPDATEs. Entries about real patients and records are never touched.

TRUNCATE is left alone: Django's TransactionTestCase empties every table with it between tests. Someone with the
database owner's rights could still drop the trigger; the separate-account backups promised in Section 3.3 cover that.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

FUNCTION = """
CREATE OR REPLACE FUNCTION care_auditevent_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('meridian.demo_log_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'The change log is append-only: its entries cannot be changed or deleted.'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
"""
TRIGGER = """
CREATE TRIGGER care_auditevent_append_only BEFORE UPDATE OR DELETE ON care_auditevent
FOR EACH ROW EXECUTE FUNCTION care_auditevent_append_only();
"""


def lock(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    schema_editor.execute(FUNCTION, params=None)
    schema_editor.execute('DROP TRIGGER IF EXISTS care_auditevent_append_only ON care_auditevent;', params=None)
    schema_editor.execute(TRIGGER, params=None)


def unlock(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    schema_editor.execute('DROP TRIGGER IF EXISTS care_auditevent_append_only ON care_auditevent;', params=None)
    schema_editor.execute('DROP FUNCTION IF EXISTS care_auditevent_append_only();', params=None)


class Migration(migrations.Migration):

    dependencies = [
        ("care", "0071_screening_version_1"),
        ("practices", "0005_demo_data_ownership"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="auditevent",
            options={"base_manager_name": "objects", "ordering": ("-created_at",)},
        ),
        migrations.AlterField(
            model_name="auditevent",
            name="actor",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="audit_events",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="auditevent",
            name="patient",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="audit_events",
                to="practices.patient",
            ),
        ),
        migrations.RunPython(lock, unlock),
    ]
