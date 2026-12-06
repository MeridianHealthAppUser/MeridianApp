from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from practices.models import Company

from .models import SCREENING_STEPS, Lead, ScreeningFormVersion, ScreeningQuestion
from .screening_v1 import VERSION_1_NOTE, VERSION_1_QUESTIONS

# Chronic medication (health_context) moves with the rest since the form has steps (30 Nov 2026); How did you hear
# about us? stays on the last step.
MOVABLE_CORE_KEYS = ('adult', 'weight_related_condition', 'pregnancy', 'thyroid_history', 'pancreatitis', 'health_context')
FIXED_CORE_KEYS = ('heard_from',)
CORE_KEYS = MOVABLE_CORE_KEYS + FIXED_CORE_KEYS
# Are you 18 or older? is answered from Age on the first step, so the form never asks it (30 Nov 2026).
FROM_AGE_KEY = 'adult'
# Built-in questions Screening Setup can remove from a draft (1 Dec 2026), all but these two. A removed one is simply
# not asked: the form drops its field and the answers leave it out.
KEPT_CORE_KEYS = (FROM_AGE_KEY,) + FIXED_CORE_KEYS
# The BMI band that needs a weight-related condition only applies while the form asks about one.
CONDITION_KEY = 'weight_related_condition'
STEP_TITLES = dict(SCREENING_STEPS)
LAST_STEP = SCREENING_STEPS[-1][0]
# Where each built-in question sits; any other question starts on Health Questions.
DEFAULT_STEPS = {'adult': 1, 'health_context': 3, 'heard_from': LAST_STEP}


def default_step(key):
    return DEFAULT_STEPS.get(key, 4)


NEW_QUESTION_LABEL = 'New question'


def live_version(company):
    """The published screening form version; Version 1 is created only for a company with no version at all."""
    published = ScreeningFormVersion.objects.filter(company=company, status=ScreeningFormVersion.Status.PUBLISHED).first()
    if published is not None:
        return published  # fast path: no lock on the common read path
    with transaction.atomic():
        Company.objects.select_for_update().get(pk=company.pk)
        published = ScreeningFormVersion.objects.filter(company=company, status=ScreeningFormVersion.Status.PUBLISHED).first()
        if published is not None:
            return published
        if ScreeningFormVersion.objects.filter(company=company).exists():
            raise ScreeningFormVersion.DoesNotExist(f'{company} has screening versions but none is published.')
        version = ScreeningFormVersion.objects.create(
            company=company, number=1, status=ScreeningFormVersion.Status.PUBLISHED,
            published_at=timezone.now(), note=VERSION_1_NOTE)
        ScreeningQuestion.objects.bulk_create([
            ScreeningQuestion(company=version.company, version=version, step=default_step(q['key']),
                              **{**q, 'options': [dict(o) for o in q['options']]})
            for q in VERSION_1_QUESTIONS
        ])
        return version


def movable_questions(version):
    """The questions Screening Setup can order and move between steps, by step and then position."""
    return list(version.questions.exclude(key__in=FIXED_CORE_KEYS).order_by('step', 'position', 'pk'))


def questions_by_key(version):
    return {q.key: q for q in version.questions.all()}


def asks_condition(version):
    """Whether the version asks about a weight-related condition, which its second BMI rule depends on."""
    return version is not None and version.questions.filter(key=CONDITION_KEY).exists()


def shown_bmi(weight_kg, height_cm):
    """The BMI as the form shows it, to one decimal: the rules compare this, so a BMI shown as 25.0 passes a limit of
    25 (Dr Czech, 1 Dec 2026). The saved answer keeps two decimals."""
    from decimal import ROUND_HALF_UP
    bmi = Decimal(str(weight_kg)) / (Decimal(str(height_cm)) / 100) ** 2
    return bmi.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)


Outcome = ScreeningFormVersion.Outcome
OUTCOME_RANK = {Outcome.CONTINUE: 0, Outcome.REVIEW: 1, Outcome.DECLINE: 2}
# Pass or fail only (Dr Czech, 30 Nov 2026): what Screening Setup offers.
PASS_FAIL = ((Outcome.CONTINUE, Outcome.CONTINUE.label), (Outcome.DECLINE, Outcome.DECLINE.label))


def pass_fail(outcome):
    """A rule's outcome as it works now: a doctor's review, from before 30 Nov 2026, fails like a decline."""
    return Outcome.CONTINUE if outcome == Outcome.CONTINUE else Outcome.DECLINE


def option_outcome(option):
    """An answer option's outcome, pass or fail. Options saved before outcomes existed had flag: true, a review, which
    now fails."""
    outcome = option.get('outcome') if isinstance(option, dict) else None
    if outcome in OUTCOME_RANK:
        return pass_fail(outcome)
    return Outcome.DECLINE if isinstance(option, dict) and option.get('flag') else Outcome.CONTINUE


def fail_values(question):
    """The answer values that fail, for the form to stop on the step (static/js/questionnaire.js)."""
    return [option.get('value') for option in question.options if option_outcome(option) != Outcome.CONTINUE]


def screening_findings(version, answers):
    """Every chosen answer that needs a review or declines, in the order the patient sees the questions, then the BMI
    rules: [{'key', 'answer', 'outcome', 'reason'}]. `answers` is EligibilityQuestionnaireForm.cleaned_answers()."""
    if version is None:
        return []
    Type = ScreeningQuestion.AnswerType
    custom = answers.get('custom') or {}
    findings = []
    for question in movable_questions(version):
        if question.answer_type not in (Type.YES_NO, Type.YES_NO_UNSURE, Type.SINGLE, Type.MULTIPLE):
            continue
        answer = custom.get(question.key) if question.tier == ScreeningQuestion.Tier.CUSTOM else answers.get(question.key)
        chosen = answer if isinstance(answer, list) else [answer]
        for option in question.options:
            outcome = option_outcome(option)
            if outcome != Outcome.CONTINUE and option.get('value') in chosen:
                findings.append({'key': question.key, 'answer': option['value'], 'outcome': outcome,
                                 'reason': option.get('reason', '')})
    return findings + bmi_findings(version, answers)


def _bmi_text(value):
    return f'{value:.1f}'.rstrip('0').rstrip('.')


def bmi_findings(version, answers):
    """The BMI rules: below the minimum, or from the minimum to below the condition limit without a weight-related
    condition (only while the form asks about one). The BMI is compared as shown, to one decimal (shown_bmi)."""
    try:
        bmi = shown_bmi(answers['weight_kg'], answers['height_cm'])
    except (KeyError, ArithmeticError, ValueError):
        return []
    low, limit = version.bmi_minimum, version.bmi_condition_below
    below, condition = pass_fail(version.bmi_below_outcome), pass_fail(version.bmi_condition_outcome)
    if bmi < low:
        if below == Outcome.CONTINUE:
            return []
        return [{'key': 'bmi', 'answer': str(answers.get('bmi', '')), 'outcome': below,
                 'reason': f'Your BMI is below {_bmi_text(low)}, the practice’s screening limit.'}]
    if bmi < limit and answers.get('weight_related_condition') == 'no' and condition != Outcome.CONTINUE:
        return [{'key': 'bmi', 'answer': str(answers.get('bmi', '')), 'outcome': condition,
                 'reason': f'At a BMI from {_bmi_text(low)} to below {_bmi_text(limit)}, treatment needs a weight-related condition.'}]
    return []


def overall_outcome(findings):
    """Fail if any finding fails, otherwise pass. A review, from before 30 Nov 2026, fails."""
    return max((pass_fail(f['outcome']) for f in findings), key=OUTCOME_RANK.get, default=Outcome.CONTINUE)


_YES_NO_LABELS = {'yes': 'Yes', 'no': 'No', 'unsure': 'Not sure'}
NOT_RECORDED = 'Not recorded'


def _display_value(question, value, labels=None):
    """One saved answer as staff read it: option labels from the answered version (over any labels given), text as
    typed."""
    if value in (None, '', []):
        return NOT_RECORDED
    labels = dict(labels or {})
    if question is None or question.answer_type in ('yes_no', 'yes_no_unsure'):
        labels.update(_YES_NO_LABELS)
    if question is not None:
        labels.update({option.get('value'): option.get('label', option.get('value')) for option in question.options})
    if isinstance(value, list):
        return ', '.join(str(labels.get(item, item)) for item in value)
    return str(labels.get(value, value))


def answered_version(questionnaire):
    """The version a lead answered. A lead with none (answered before versions existed) saw Version 1, not today's form."""
    if questionnaire.form_version_id:
        return questionnaire.form_version
    first = ScreeningFormVersion.objects.filter(company=questionnaire.company, number=1).first()
    return first or live_version(questionnaire.company)


GENDERS = (('female', 'Female'), ('male', 'Male'))
# Asked as Sex since 1 Dec 2026 (Dr Czech); the answer keeps its key, gender.
SEX_LABEL = 'Sex'
WANTS_CALL = (('yes', 'Yes please'), ('no', 'No thank you'))
WANTS_CALL_LABEL = 'Would you like us to call you to answer any questions you may have about medical weight loss?'


def display_answers(questionnaire):
    """The lead's answers in the wording of the version they answered: [{'label', 'value', 'flag_reason'}].

    Locked details first, then that version's questions step by step, then the call-back and heard-from. A flag shows
    when it was flagged at submission (answers['flags']), whatever the version's options say now. Title went from the
    form on 30 Nov 2026, Sex (first asked as Gender) and Age came, and Goal weight on 1 Dec 2026; each shows when the
    lead answered it."""
    from practices.models import Patient

    answers = questionnaire.answers or {}
    version = answered_version(questionnaire)
    by_key = questions_by_key(version)
    reasons = {}
    for flag in answers.get('flags', []):
        if flag.get('reason'):
            reasons.setdefault(flag.get('key'), []).append(flag['reason'])
    rows = []

    def add(label, value, key=None):
        rows.append({'label': label, 'value': value or NOT_RECORDED, 'flag_reason': '; '.join(reasons.get(key, []))})

    if answers.get('title'):
        add('Title', dict(Patient.Title.choices).get(answers.get('title'), ''))
    if 'gender' in answers:
        add(SEX_LABEL, dict(GENDERS).get(answers.get('gender'), ''))
    if 'age' in answers:
        add('Age', answers.get('age') and str(answers['age']))
    if 'goal_weight_kg' in answers:
        add('Goal weight (kg)', answers.get('goal_weight_kg') and str(answers['goal_weight_kg']))
    add('Height (cm)', answers.get('height_cm') and str(answers['height_cm']))
    add('Weight (kg)', answers.get('weight_kg') and str(answers['weight_kg']))
    add('BMI at submission', answers.get('bmi') and str(answers['bmi']), 'bmi')
    custom = answers.get('custom') or {}
    for question in movable_questions(version):
        value = custom.get(question.key) if question.tier == ScreeningQuestion.Tier.CUSTOM else answers.get(question.key)
        add(question.label, _display_value(question, value), question.key)
    if 'wants_call' in answers:
        add(WANTS_CALL_LABEL, dict(WANTS_CALL).get(answers.get('wants_call'), ''))
    question = by_key.get('heard_from')
    # The form ticks sources from Lead.HEARD_FROM, so one added since the version was set up still reads by name.
    add(question.label if question else 'How did you hear about us?',
        _display_value(question, answers.get('heard_from'), dict(Lead.HEARD_FROM)), 'heard_from')
    return rows


# --- Builder services: draft, edit, reorder, publish, discard -------------------------------------------------------
import copy
import json

from django.core.exceptions import ValidationError
from django.utils.text import slugify

from .services import record_audit

STALE_DRAFT = 'This draft was published or discarded. Reload the page.'
MAX_CUSTOM_QUESTIONS = 25
_Status = ScreeningFormVersion.Status


def _lock(company):
    return Company.objects.select_for_update().get(pk=company.pk)


def _draft(company):
    draft = ScreeningFormVersion.objects.filter(company=company, status=_Status.DRAFT).first()
    if draft is None:
        raise ValidationError(STALE_DRAFT)
    return draft


def draft_version(company):
    return ScreeningFormVersion.objects.filter(company=company, status=_Status.DRAFT).first()


def new_custom_key(company, label):
    """`c_` + slug of the label (50 characters at most), `-2`, `-3`... if any version of the company already uses it."""
    used = set(ScreeningQuestion.objects.filter(company=company).values_list('key', flat=True))
    base = ('c_' + (slugify(label) or 'question'))[:50].rstrip('-_')
    key, n = base, 2
    while key in used:
        suffix = f'-{n}'
        key, n = base[:50 - len(suffix)] + suffix, n + 1
    return key


@transaction.atomic
def start_draft(*, company, actor, request=None):
    _lock(company)
    existing = draft_version(company)
    if existing is not None:
        return existing
    live = live_version(company)
    number = max(ScreeningFormVersion.objects.filter(company=company).values_list('number', flat=True)) + 1
    draft = ScreeningFormVersion.objects.create(company=company, number=number, status=_Status.DRAFT, based_on=live, created_by=actor,
                                                **{field: getattr(live, field) for field in ScreeningFormVersion.RULE_FIELDS})
    ScreeningQuestion.objects.bulk_create([
        ScreeningQuestion(
            company=company, version=draft, key=q.key, tier=q.tier, answer_type=q.answer_type, label=q.label,
            help_text=q.help_text, required=q.required, options=copy.deepcopy(q.options), number_min=q.number_min,
            number_max=q.number_max, position=q.position, step=q.step)
        for q in live.questions.all()
    ])
    record_audit(company=company, actor=actor, action='screening.draft_started', target=draft, request=request,
                 metadata={'number': draft.number, 'based_on': live.number})
    return draft


@transaction.atomic
def add_question(*, company, actor, label=NEW_QUESTION_LABEL, request=None):
    _lock(company)
    draft = _draft(company)
    movable = movable_questions(draft)
    if sum(q.tier == ScreeningQuestion.Tier.CUSTOM for q in movable) >= MAX_CUSTOM_QUESTIONS:
        raise ValidationError(f'A form can have at most {MAX_CUSTOM_QUESTIONS} custom questions.')
    row = ScreeningQuestion.objects.create(
        company=company, version=draft, key=new_custom_key(company, label), tier=ScreeningQuestion.Tier.CUSTOM,
        answer_type=ScreeningQuestion.AnswerType.YES_NO, label=label, required=False,
        options=[{'value': 'yes', 'label': 'Yes', 'outcome': 'continue', 'reason': ''},
                 {'value': 'no', 'label': 'No', 'outcome': 'continue', 'reason': ''}],
        position=max((q.position for q in movable), default=0) + 1, step=default_step(''))
    record_audit(company=company, actor=actor, action='screening.question_added', target=row, request=request,
                 metadata={'key': row.key, 'label': row.label})
    return row


def _locked_draft_row(question):
    """The question re-read under the company lock, only if its version is still the company's draft."""
    company = question.company
    _lock(company)
    draft = _draft(company)
    row = ScreeningQuestion.objects.filter(pk=question.pk, company=company, version=draft).first()
    if row is None:
        raise ValidationError(STALE_DRAFT)
    return row


_CUSTOM_FIELDS = ('answer_type', 'label', 'help_text', 'required', 'options', 'number_min', 'number_max', 'step')


@transaction.atomic
def save_question(*, question, actor, cleaned, request=None):
    row = _locked_draft_row(question)
    fields = ('label', 'help_text', 'options', 'step') if row.tier == ScreeningQuestion.Tier.CORE else _CUSTOM_FIELDS
    if row.key in FIXED_CORE_KEYS or row.key == FROM_AGE_KEY:
        fields = tuple(name for name in fields if name != 'step')  # these stay where they are
    if row.tier == ScreeningQuestion.Tier.CORE and 'options' in cleaned:
        # A core question's answers stay as they are: only what each leads to, and its reason, can change.
        sent = {o.get('value'): o for o in cleaned['options'] if isinstance(o, dict)}
        cleaned = {**cleaned, 'options': [
            {**{k: v for k, v in o.items() if k != 'flag'}, 'outcome': option_outcome(sent.get(o['value'], o)),
             'reason': sent.get(o['value'], o).get('reason', '')} for o in row.options]}
    changed = []
    for name in fields:
        if name == 'step' and cleaned.get('step') not in STEP_TITLES:
            continue  # not sent, as from an editor opened before steps: it stays where it is
        if name in cleaned and getattr(row, name) != cleaned[name]:
            setattr(row, name, cleaned[name])
            changed.append(name)
    row.save()
    record_audit(company=row.company, actor=actor, action='screening.question_changed', target=row, request=request,
                 metadata={'key': row.key, 'fields': changed})
    return row


@transaction.atomic
def retire_question(*, question, actor, request=None):
    row = _locked_draft_row(question)
    if row.key in KEPT_CORE_KEYS:
        raise ValidationError('This question stays on the form.')
    key, label = row.key, row.label
    company = row.company
    row.delete()
    record_audit(company=company, actor=actor, action='screening.question_retired', request=request,
                 metadata={'key': key, 'label': label})


@transaction.atomic
def reorder(*, company, actor, keys, request=None):
    _lock(company)
    draft = _draft(company)
    by_key = {q.key: q for q in movable_questions(draft)}
    if len(keys) != len(set(keys)) or set(keys) != set(by_key):
        raise ValidationError('The order does not match the questions on this draft. Reload the page.')
    for position, key in enumerate(keys, start=1):
        if by_key[key].position != position:
            ScreeningQuestion.objects.filter(pk=by_key[key].pk).update(position=position)
    record_audit(company=company, actor=actor, action='screening.reordered', target=draft, request=request,
                 metadata={'keys': list(keys)})


def _question_form(row):
    from .forms import ScreeningQuestionForm
    data = {'answer_type': row.answer_type, 'label': row.label, 'help_text': row.help_text,
            'options': json.dumps(row.options), 'number_min': row.number_min, 'number_max': row.number_max}
    if row.required:
        data['required'] = 'on'
    return ScreeningQuestionForm(data, question=row)


def change_summary(draft, live):
    """What changed between two versions, compared by key: added, reworded, retired (labels) and reordered (bool)."""
    new = {q.key: q for q in draft.questions.order_by('position', 'pk')}
    old = {q.key: q for q in live.questions.order_by('position', 'pk')} if live is not None else {}
    compared = ('label', 'help_text', 'answer_type', 'required', 'options', 'step')
    reworded = [q.label for key, q in new.items()
                if key in old and any(getattr(q, f) != getattr(old[key], f) for f in compared)]
    new_order = [q.key for q in movable_questions(draft) if q.key in old]
    old_order = [q.key for q in movable_questions(live) if q.key in new] if live is not None else []
    rules = live is not None and any(getattr(draft, f) != getattr(live, f) for f in ScreeningFormVersion.RULE_FIELDS)
    return {'added': [q.label for k, q in new.items() if k not in old], 'reworded': reworded,
            'retired': [q.label for k, q in old.items() if k not in new], 'reordered': new_order != old_order,
            'rules': rules}


@transaction.atomic
def save_rules(*, company, actor, cleaned, request=None):
    """The draft's BMI rules and decline message (Screening Rules in the editor)."""
    _lock(company)
    draft = _draft(company)
    changed = [f for f in ScreeningFormVersion.RULE_FIELDS if f in cleaned and getattr(draft, f) != cleaned[f]]
    for field in changed:
        setattr(draft, field, cleaned[field])
    if changed:
        draft.save(update_fields=changed)
    record_audit(company=company, actor=actor, action='screening.rules_changed', target=draft, request=request,
                 metadata={'fields': changed})
    return draft


@transaction.atomic
def publish_draft(*, company, actor, request=None):
    _lock(company)
    draft = _draft(company)
    custom = list(draft.questions.filter(tier=ScreeningQuestion.Tier.CUSTOM).order_by('position'))
    if len(custom) > MAX_CUSTOM_QUESTIONS:
        raise ValidationError(f'A form can have at most {MAX_CUSTOM_QUESTIONS} custom questions.')
    for row in custom:
        if row.label.strip() == NEW_QUESTION_LABEL:
            raise ValidationError(f'Give “{NEW_QUESTION_LABEL}” its real wording before publishing.')
        form = _question_form(row)
        if not form.is_valid():
            problems = '; '.join(m for errors in form.errors.values() for m in errors)
            raise ValidationError(f'“{row.label}” needs fixing before you publish: {problems}')
        # The form normalises (it can synthesise Yes/No); a stored row must already be exactly what it produces.
        cleaned = form.cleaned_data
        if (cleaned['options'] != row.options or cleaned['number_min'] != row.number_min
                or cleaned['number_max'] != row.number_max):
            raise ValidationError(f'“{row.label}” has answers or limits that are not valid. Open it and save it again.')
    live = ScreeningFormVersion.objects.filter(company=company, status=_Status.PUBLISHED).first()
    changes = change_summary(draft, live)
    if live is not None:
        live.status = _Status.SUPERSEDED
        live.save(update_fields=['status'])
    draft.status = _Status.PUBLISHED
    draft.published_by = actor
    draft.published_at = timezone.now()
    draft.save(update_fields=['status', 'published_by', 'published_at'])
    record_audit(company=company, actor=actor, action='screening.published', target=draft, request=request,
                 metadata={'number': draft.number, 'changes': changes})
    return draft


@transaction.atomic
def discard_draft(*, company, actor, request=None):
    _lock(company)
    draft = _draft(company)
    number = draft.number
    draft.delete()
    record_audit(company=company, actor=actor, action='screening.draft_discarded', request=request,
                 metadata={'number': number})
