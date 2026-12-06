"""The screening form as on the Meridian website (Dr Czech, 1 Dec 2026).

- Five steps: the call-back question now shares the last step with How did you hear about us? and the acceptance, so
  any question on the old step 6 moves to step 5.
- A new live version asks the website's health questions, each Yes or No with Yes failing: type 1 diabetes, a GLP-1
  allergy, MTC or MEN 2 (the thyroid question, reworded); pregnancy, now or in the next 6 months; and a new question on
  bulimia or anorexia. Pancreatitis and the weight-related condition are no longer asked.
- The medications box mentions contraceptives; How did you hear about us? reads "And lastly, …" and is required.
- BMI: below 25 fails, 25 and above passes. With no weight-related condition asked, the condition band closes
  (it starts and ends at 25).
- A draft in progress gets the same changes and is numbered after the new version. Leads keep the version they
  answered, so their answers still read in the wording they saw.

Going back restores the six step choices only; the questions and the new version stay.
"""

from decimal import Decimal

from django.db import migrations, models
from django.utils import timezone

LAST_STEP = 5
NOTE = 'Health questions as on the Meridian website (Dr Czech, 1 Dec 2026)'
REMOVED = ('pancreatitis', 'weight_related_condition')
CONDITIONS = ('Type 1 Diabetes, a known allergy to GLP-1 agonists, a personal or family history of Medullary Thyroid '
              'Carcinoma (MTC), or Multiple Endocrine Neoplasia Syndrome type 2 (MEN 2)?')
PREGNANCY = 'Pregnant, or planning to become pregnant in the next 6 months?'
EATING_KEY = 'c_bulimia-or-anorexia'
EATING = 'Current or prior history of bulimia or anorexia?'
MEDICATIONS = 'Please list all medications, including contraceptives, that you are on'
HEARD_FROM = 'And lastly, how did you hear about us?'
# Health Questions in the website's order, then any others in their order.
HEALTH_QUESTIONS = ('thyroid_history', 'pregnancy', EATING_KEY)
BMI_LIMIT = Decimal('25.0')


def _yes_fails(reason):
    """Yes or No, Yes failing: exactly what Screening Setup saves for a Yes/No question."""
    return [{'value': 'yes', 'label': 'Yes', 'outcome': 'decline', 'reason': reason},
            {'value': 'no', 'label': 'No', 'outcome': 'continue', 'reason': ''}]


def _ask_the_websites_questions(Question, version):
    Question.objects.filter(version=version, key__in=REMOVED).delete()
    rows = {row.key: row for row in Question.objects.filter(version=version)}
    if 'thyroid_history' in rows:
        row = rows['thyroid_history']
        row.label, row.help_text, row.answer_type, row.step = CONDITIONS, '', 'yes_no', 4
        row.options = _yes_fails('Has one of the listed conditions (type 1 diabetes, GLP-1 allergy, MTC, MEN 2).')
        row.save()
    if 'pregnancy' in rows:
        row = rows['pregnancy']
        row.label, row.help_text, row.step = PREGNANCY, '', 4
        row.save()
    if EATING_KEY in rows:
        row = rows[EATING_KEY]
        row.label, row.help_text, row.answer_type, row.required, row.step = EATING, '', 'yes_no', True, 4
        row.save()
    else:
        rows[EATING_KEY] = Question.objects.create(
            company_id=version.company_id, version=version, key=EATING_KEY, tier='custom', answer_type='yes_no',
            label=EATING, help_text='', required=True, options=_yes_fails('Current or prior history of bulimia or anorexia.'),
            position=0, step=4)
    if 'health_context' in rows:
        row = rows['health_context']
        row.label = MEDICATIONS
        row.save()
    if 'heard_from' in rows:
        row = rows['heard_from']
        row.label, row.help_text, row.required, row.step = HEARD_FROM, 'Tick all that apply.', True, LAST_STEP
        row.save()
    order = {key: n for n, key in enumerate(HEALTH_QUESTIONS)}
    movable = sorted((row for key, row in rows.items() if key != 'heard_from'),
                     key=lambda row: (row.step, order.get(row.key, 100), row.position, row.pk))
    for position, row in enumerate(movable, start=1):
        if row.position != position:
            Question.objects.filter(pk=row.pk).update(position=position)


def _bmi_from_25(version):
    version.bmi_minimum = version.bmi_condition_below = BMI_LIMIT
    version.bmi_below_outcome = 'decline'
    version.save(update_fields=['bmi_minimum', 'bmi_condition_below', 'bmi_below_outcome'])


def forwards(apps, schema_editor):
    Version = apps.get_model('care', 'ScreeningFormVersion')
    Question = apps.get_model('care', 'ScreeningQuestion')
    Question.objects.filter(step__gt=LAST_STEP).update(step=LAST_STEP)
    rule_fields = ('bmi_minimum', 'bmi_below_outcome', 'bmi_condition_below', 'bmi_condition_outcome', 'decline_message')
    question_fields = ('key', 'tier', 'answer_type', 'label', 'help_text', 'required', 'options', 'number_min',
                       'number_max', 'position', 'step')
    for live in list(Version.objects.filter(status='published')):
        company_id = live.company_id
        top = max(Version.objects.filter(company_id=company_id).values_list('number', flat=True))
        draft = Version.objects.filter(company_id=company_id, status='draft').first()
        if draft is not None:
            draft.number = top + 2
            draft.save(update_fields=['number'])
        live.status = 'superseded'
        live.save(update_fields=['status'])
        new = Version.objects.create(company_id=company_id, number=top + 1, status='published', based_on=live,
                                     published_at=timezone.now(), note=NOTE,
                                     **{field: getattr(live, field) for field in rule_fields})
        Question.objects.bulk_create([
            Question(company_id=company_id, version=new, **{field: getattr(row, field) for field in question_fields})
            for row in Question.objects.filter(version=live)])
        _ask_the_websites_questions(Question, new)
        _bmi_from_25(new)
        if draft is not None:
            _ask_the_websites_questions(Question, draft)
            _bmi_from_25(draft)
            draft.based_on = new
            draft.save(update_fields=['based_on'])


class Migration(migrations.Migration):

    dependencies = [
        ('care', '0076_screening_steps_pass_fail'),
    ]

    operations = [
        migrations.AlterField(
            model_name='screeningquestion',
            name='step',
            field=models.PositiveSmallIntegerField(
                choices=[(1, 'Personal Information'), (2, 'Height and Weight'), (3, 'Medical History'),
                         (4, 'Health Questions'), (5, 'Last Step')],
                default=4,
            ),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
