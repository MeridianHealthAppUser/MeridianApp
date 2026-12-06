"""The screening form in steps, pass or fail only (Dr Czech, 30 Nov 2026).

- Every question gets the step it is asked on: Are you 18 or older? on Personal Information (Age answers it), chronic
  medication on Medical History, How did you hear about us? on the last step, the rest on Health Questions.
- A doctor's review now fails: answers and BMI rules set to review become fail on the live and draft versions, which
  also get the new fail message. Superseded versions keep what they had.
- A new live version asks Dr Czech's questions: Do you have any of the following? (type 1 diabetes, a GLP-1 allergy,
  MTC, anorexia or bulimia, MEN 2) in place of the MTC/MEN2 question, Yes or No; and four free-text boxes on Medical
  History, the medications one being the old chronic medication question; and the sources of How did you hear about
  us? with Google (Search Results) first. Leads keep the version they answered, so
  their answers still read in the wording they saw. A draft in progress gets the same changes and is numbered after
  the new version.

Going back removes the steps only; the outcomes, messages and the new version stay.
"""

from django.db import migrations, models
from django.utils import timezone

FAIL_MESSAGE = (
    'Our Medical Assessment has identified one or more factors that mean medical weight loss may not be safe or suitable '
    'for you right now. However, you are welcome to contact us at support@meridianhealth.co.za with a short summary of '
    'your medical history and your goals, and one of our team will be in touch.')
DEFAULT_STEPS = {'adult': 1, 'health_context': 3, 'heard_from': 6}
CONDITIONS = ('Type 1 diabetes, a known allergy to GLP-1 medications, a personal or family history of medullary thyroid '
              'carcinoma (MTC), current or prior history of anorexia or bulimia, or Multiple Endocrine Neoplasia syndrome '
              'type 2 (MEN 2)?')
# Medical History, in order; health_context is the chronic medication question it always was.
FREE_TEXT = (
    ('c_conditions-and-surgeries', 'Please list all chronic medical conditions you have, and all surgeries you have had in the past'),
    ('health_context', 'Please list all medications that you are on'),
    ('c_planned-surgeries', 'Are you scheduled to have any surgeries? If yes, please list'),
    ('c_allergies', 'Please list any allergies that you have'),
)
# Health Questions start with these, then any others in their order.
HEALTH_QUESTIONS = ('thyroid_history', 'pregnancy', 'pancreatitis', 'weight_related_condition')
# How did you hear about us?, in Dr Czech's order: Google (Search Results) first (care.models.Lead.HEARD_FROM).
SOURCE_ORDER = ('google_search', 'google', 'ai_overview', 'word_of_mouth', 'facebook', 'instagram')
CURRENT = ('published', 'draft')
NOTE = 'Medical assessment in steps (Dr Czech, 30 Nov 2026)'


def _fails(options):
    """Answers that needed a review fail; each fail keeps a reason for staff."""
    result = []
    for option in options or []:
        outcome = option.get('outcome')
        if outcome == 'review' or (outcome in (None, '') and option.get('flag')):
            option = {**{k: v for k, v in option.items() if k != 'flag'}, 'outcome': 'decline',
                      'reason': option.get('reason') or 'Needed a doctor’s review.'}
        result.append(option)
    return result


def _ask_dr_czechs_questions(Question, version):
    rows = {row.key: row for row in Question.objects.filter(version=version)}
    if 'thyroid_history' in rows:
        row = rows['thyroid_history']
        row.label, row.help_text, row.answer_type, row.step = 'Do you have any of the following?', CONDITIONS, 'yes_no', 4
        row.options = [{'value': 'yes', 'label': 'Yes', 'outcome': 'decline',
                        'reason': 'Has one of the listed conditions (type 1 diabetes, GLP-1 allergy, MTC, anorexia or bulimia, MEN 2).'},
                       {'value': 'no', 'label': 'No', 'outcome': 'continue', 'reason': ''}]
        row.save()
    for key, label in FREE_TEXT:
        if key in rows:
            row = rows[key]
            row.label, row.help_text, row.step = label, '', 3
            row.save()
        elif key.startswith('c_'):
            rows[key] = Question.objects.create(
                company_id=version.company_id, version=version, key=key, tier='custom', answer_type='long_text',
                label=label, help_text='', required=False, options=[], position=0, step=3)
    if 'heard_from' in rows:
        row = rows['heard_from']
        rank = {value: n for n, value in enumerate(SOURCE_ORDER)}
        options = sorted(row.options or [], key=lambda option: rank.get(option.get('value'), len(rank)))
        if options != row.options:
            row.options = options
            row.save()
    order = {key: n for n, (key, _label) in enumerate(FREE_TEXT)}
    order.update({key: n for n, key in enumerate(HEALTH_QUESTIONS)})
    movable = sorted((row for key, row in rows.items() if key != 'heard_from'),
                     key=lambda row: (row.step, order.get(row.key, 100), row.position, row.pk))
    for position, row in enumerate(movable, start=1):
        if row.position != position:
            Question.objects.filter(pk=row.pk).update(position=position)


def forwards(apps, schema_editor):
    Version = apps.get_model('care', 'ScreeningFormVersion')
    Question = apps.get_model('care', 'ScreeningQuestion')
    for key, step in DEFAULT_STEPS.items():
        Question.objects.filter(key=key).update(step=step)
    for version in Version.objects.filter(status__in=CURRENT):
        for field in ('bmi_below_outcome', 'bmi_condition_outcome'):
            if getattr(version, field) == 'review':
                setattr(version, field, 'decline')
        version.decline_message = FAIL_MESSAGE
        version.save(update_fields=['bmi_below_outcome', 'bmi_condition_outcome', 'decline_message'])
        for row in Question.objects.filter(version=version):
            options = _fails(row.options)
            if options != row.options:
                row.options = options
                row.save(update_fields=['options'])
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
        _ask_dr_czechs_questions(Question, new)
        if draft is not None:
            _ask_dr_czechs_questions(Question, draft)
            draft.based_on = new
            draft.save(update_fields=['based_on'])


from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("care", "0075_heard_from_google_search"),
    ]

    operations = [
        migrations.AddField(
            model_name="screeningquestion",
            name="step",
            field=models.PositiveSmallIntegerField(
                choices=[
                    (1, "Personal Information"),
                    (2, "Height and Weight"),
                    (3, "Medical History"),
                    (4, "Health Questions"),
                    (5, "A Call From Us"),
                    (6, "Last Step"),
                ],
                default=4,
            ),
        ),
        migrations.AlterField(
            model_name="screeningformversion",
            name="bmi_below_outcome",
            field=models.CharField(
                choices=[
                    ("continue", "Pass"),
                    ("review", "Needs a doctor’s review"),
                    ("decline", "Fail"),
                ],
                default="decline",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="screeningformversion",
            name="bmi_condition_outcome",
            field=models.CharField(
                choices=[
                    ("continue", "Pass"),
                    ("review", "Needs a doctor’s review"),
                    ("decline", "Fail"),
                ],
                default="decline",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="screeningformversion",
            name="decline_message",
            field=models.TextField(
                default="Our Medical Assessment has identified one or more factors that mean medical weight loss may not be safe or suitable for you right now. However, you are welcome to contact us at support@meridianhealth.co.za with a short summary of your medical history and your goals, and one of our team will be in touch.",
                max_length=1500,
            ),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
