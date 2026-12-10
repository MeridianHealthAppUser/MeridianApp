"""Starting plans are known by their name, not one medicine (James, 10 Dec 2026): a plan can start on one brand and
step up to another. A plan saved without a name takes its medicine's name, so it is still told apart in the catalogue."""

from django.db import migrations, models


def name_unnamed_plans(apps, schema_editor):
    StartingPlan = apps.get_model('care', 'StartingPlan')
    for plan in StartingPlan.objects.filter(name=''):
        plan.name = ' '.join(plan.medicine.split())[:80] or 'Starting plan'
        plan.save(update_fields=['name'])


def keep_names(apps, schema_editor):
    """Back: each plan's medicine is its last dose's."""
    StartingPlan = apps.get_model('care', 'StartingPlan')
    for plan in StartingPlan.objects.select_related('then_dose__pen'):
        plan.medicine = plan.then_dose.pen.name
        plan.save(update_fields=['medicine'])


class Migration(migrations.Migration):

    dependencies = [
        ('care', '0087_legacy_invites'),
    ]

    operations = [
        migrations.RunPython(name_unnamed_plans, migrations.RunPython.noop),
        migrations.AlterModelOptions(name='startingplan', options={'ordering': ('name', 'pk')}),
        migrations.AlterField(model_name='startingplan', name='name', field=models.CharField(max_length=80)),
        migrations.RemoveField(model_name='startingplan', name='medicine'),
        migrations.RunPython(migrations.RunPython.noop, keep_names),
    ]
