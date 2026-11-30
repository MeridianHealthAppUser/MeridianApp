"""Appointments are initial consultations or follow-ups only (Dr Czech, 29 Nov 2026).

Six-month reviews and ad-hoc appointments already counted as follow-up consults in reports and Insights; any that
exist become follow-ups. Going back restores the choices but not the old types, which aren't recorded anywhere else.
"""

from django.db import migrations, models


def to_follow_ups(apps, schema_editor):
    Appointment = apps.get_model('care', 'Appointment')
    Appointment.objects.filter(appointment_type__in=('review', 'ad_hoc')).update(appointment_type='follow_up')


class Migration(migrations.Migration):

    dependencies = [
        ("care", "0073_screening_outcomes"),
    ]

    operations = [
        migrations.RunPython(to_follow_ups, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="appointment",
            name="appointment_type",
            field=models.CharField(
                choices=[("initial", "Initial consultation"), ("follow_up", "Follow-up")],
                default="follow_up",
                max_length=16,
            ),
        ),
    ]
