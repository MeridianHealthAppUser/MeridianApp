"""How did you hear about us? gains Google (Search Results), after Google (sponsored link), and every source is in
Title Case (James, 29 Nov 2026).

The screening form ticks its sources from care.models.Lead.HEARD_FROM, which now has them. This brings the live and
draft versions' copy of the question up to date too, keeping each answer's outcome, so Screening Setup lists the same
sources and staff read the same names on an answered form. Superseded versions keep the sources they were answered
with. The labels of Insights' earlier figures (InsightFigure.metric) follow.
"""

from django.db import migrations, models

SOURCES = (('google', 'Google (Sponsored Link)'), ('google_search', 'Google (Search Results)'),
           ('ai_overview', 'AI Overview'), ('word_of_mouth', 'Word of Mouth'), ('facebook', 'Facebook'),
           ('instagram', 'Instagram'))
# As they were before.
OLD_SOURCES = (('google', 'Google (sponsored link)'), ('ai_overview', 'AI overview'), ('word_of_mouth', 'Word of mouth'),
               ('facebook', 'Facebook'), ('instagram', 'Instagram'))
CURRENT = ('published', 'draft')


def _relabel(apps, sources):
    ScreeningQuestion = apps.get_model('care', 'ScreeningQuestion')
    values = {value for value, _ in sources}
    for question in ScreeningQuestion.objects.filter(key='heard_from', version__status__in=CURRENT):
        by_value = {option.get('value'): option for option in question.options or []}
        options = [{**by_value.get(value, {'outcome': 'continue', 'reason': ''}), 'value': value, 'label': label}
                   for value, label in sources]
        options += [option for option in question.options or [] if option.get('value') not in values | {'google_search'}]
        if options != question.options:
            question.options = options
            question.save(update_fields=['options'])


def add_option(apps, schema_editor):
    _relabel(apps, SOURCES)


def remove_option(apps, schema_editor):
    _relabel(apps, OLD_SOURCES)


class Migration(migrations.Migration):

    dependencies = [
        ("care", "0074_appointment_types_initial_and_follow_up"),
    ]

    operations = [
        migrations.RunPython(add_option, remove_option),
        migrations.AlterField(
            model_name="insightfigure",
            name="metric",
            field=models.CharField(
                choices=[
                    ("new_bookings", "New patient bookings"),
                    ("source_google", "Google (Sponsored Link)"),
                    ("source_ai_overview", "AI Overview"),
                    ("source_word_of_mouth", "Word of Mouth"),
                    ("source_facebook", "Facebook"),
                    ("source_instagram", "Instagram"),
                ],
                max_length=32,
            ),
        ),
    ]
