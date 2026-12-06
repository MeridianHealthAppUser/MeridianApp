import importlib

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from care.forms import EligibilityQuestionnaireForm
from care.models import Lead, ScreeningFormVersion, ScreeningQuestion, ScreeningQuestionnaire
from care.screening import FROM_AGE_KEY, MOVABLE_CORE_KEYS, live_version
from care.screening_v1 import VERSION_1_NOTE, VERSION_1_QUESTIONS
from practices.models import Company


class ScreeningModelTests(TestCase):
    def test_one_draft_and_one_published_version_per_company(self):
        company = Company.objects.create(name='Alpha Screening', slug='alpha-screening')
        other = Company.objects.create(name='Beta Screening', slug='beta-screening')
        Status = ScreeningFormVersion.Status
        ScreeningFormVersion.objects.create(company=company, number=1, status=Status.DRAFT)
        ScreeningFormVersion.objects.create(company=company, number=2, status=Status.PUBLISHED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScreeningFormVersion.objects.create(company=company, number=3, status=Status.DRAFT)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScreeningFormVersion.objects.create(company=company, number=4, status=Status.PUBLISHED)
        ScreeningFormVersion.objects.create(company=company, number=5, status=Status.SUPERSEDED)
        ScreeningFormVersion.objects.create(company=company, number=6, status=Status.SUPERSEDED)
        ScreeningFormVersion.objects.create(company=other, number=1, status=Status.DRAFT)

    def test_question_keys_are_unique_within_a_version(self):
        company = Company.objects.create(name='Gamma Screening', slug='gamma-screening')
        v1 = ScreeningFormVersion.objects.create(company=company, number=1)
        v2 = ScreeningFormVersion.objects.create(company=company, number=2, status=ScreeningFormVersion.Status.SUPERSEDED)
        kwargs = dict(company=company, tier=ScreeningQuestion.Tier.CUSTOM,
                      answer_type=ScreeningQuestion.AnswerType.YES_NO, label='Smoker?', position=1)
        ScreeningQuestion.objects.create(version=v1, key='smoker', **kwargs)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScreeningQuestion.objects.create(version=v1, key='smoker', **kwargs)
        ScreeningQuestion.objects.create(version=v2, key='smoker', **kwargs)


class VersionOneTests(TestCase):
    def test_live_version_creates_version_1_once(self):
        company = Company.objects.create(name='V1 Practice', slug='v1-practice')
        version = live_version(company)
        self.assertEqual((version.number, version.status, version.note), (1, 'published', VERSION_1_NOTE))
        rows = [(q.key, q.label, q.help_text, q.required, q.answer_type, q.tier, q.options, q.position)
                for q in version.questions.order_by('position')]
        expected = [(q['key'], q['label'], q['help_text'], q['required'], q['answer_type'], q['tier'], q['options'], q['position'])
                    for q in VERSION_1_QUESTIONS]
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows, expected)
        self.assertEqual({q.company_id for q in version.questions.all()}, {company.pk})
        self.assertEqual(live_version(company).pk, version.pk)
        self.assertEqual(ScreeningFormVersion.objects.filter(company=company).count(), 1)

    def test_live_version_fast_path_does_not_lock(self):
        company = Company.objects.create(name='Fast Practice', slug='fast-practice')
        version = live_version(company)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(live_version(company).pk, version.pk)
        self.assertEqual(len(ctx), 1)
        self.assertFalse(any('FOR UPDATE' in q['sql'] for q in ctx.captured_queries))

    def test_version_1_matches_todays_form(self):
        by_key = {q['key']: q for q in VERSION_1_QUESTIONS}
        for key in MOVABLE_CORE_KEYS:
            field = EligibilityQuestionnaireForm.base_fields[key]
            if not hasattr(field, 'choices'):
                continue  # chronic medication: free text
            self.assertEqual([o['value'] for o in by_key[key]['options']], [v for v, _ in field.choices])
            # Are you 18 or older? is answered from Age since 30 Nov 2026, so the form never asks it.
            self.assertEqual(by_key[key]['required'], field.required or key == FROM_AGE_KEY)
        # Version 1 has today's sources but Google (Search Results), in their wording before Title Case (29 Nov 2026,
        # migration 0075).
        sources = importlib.import_module('care.migrations.0075_heard_from_google_search')
        self.assertEqual([(o['value'], o['label']) for o in by_key['heard_from']['options']], list(sources.OLD_SOURCES))
        # The same sources as the form; Google (Search Results) moved first on 30 Nov 2026 (migration 0076).
        self.assertEqual(sorted(sources.SOURCES), sorted(Lead.HEARD_FROM))

    def test_migration_copy_matches_module(self):
        # Version 1 as 0071 froze it, with 0073's outcomes in place of flags (28 Nov 2026), is the module's Version 1.
        migration = importlib.import_module('care.migrations.0071_screening_version_1')
        outcomes = importlib.import_module('care.migrations.0073_screening_outcomes')
        self.assertEqual(tuple({**q, 'options': outcomes.converted(q['key'], q['tier'], q['options'])}
                               for q in migration.VERSION_1_QUESTIONS), VERSION_1_QUESTIONS)
        self.assertEqual(migration.VERSION_1_NOTE, VERSION_1_NOTE)

    def test_migration_backfills_existing_questionnaires(self):
        migration = importlib.import_module('care.migrations.0071_screening_version_1')
        company = Company.objects.create(name='Backfill Practice', slug='backfill-practice')
        lead = Lead.objects.create(company=company, first_name='A', last_name='B', email='ab@example.com')
        questionnaire = ScreeningQuestionnaire.objects.create(company=company, lead=lead)
        migration.create_version_1(django_apps, None)
        questionnaire.refresh_from_db()
        self.assertEqual(questionnaire.form_version.number, 1)
        self.assertEqual(questionnaire.form_version.questions.count(), 7)
        before = ScreeningFormVersion.objects.count(), ScreeningQuestion.objects.count()
        migration.create_version_1(django_apps, None)
        self.assertEqual((ScreeningFormVersion.objects.count(), ScreeningQuestion.objects.count()), before)


class GoogleSearchSourceTests(TestCase):
    """How did you hear about us? gains Google (Search Results) (James, 29 Nov 2026)."""

    def setUp(self):
        self.company = Company.objects.create(name='Source Practice', slug='source-practice')
        self.live = live_version(self.company)  # Version 1, as set up before the source was added.

    def sources(self, version):
        return [(option['value'], option['label']) for option in version.questions.get(key='heard_from').options]

    def test_the_form_offers_it_first_all_in_title_case(self):
        # First, as Dr Czech listed them (30 Nov 2026).
        field = EligibilityQuestionnaireForm(version=self.live).fields['heard_from']
        self.assertEqual([label for _, label in field.choices], ['Google (Search Results)', 'Google (Sponsored Link)',
                                                                  'AI Overview', 'Word of Mouth', 'Facebook', 'Instagram'])

    def test_migration_brings_the_live_and_draft_forms_up_to_date_once_and_leaves_superseded_ones(self):
        from django.contrib.auth import get_user_model

        from care.screening import start_draft
        migration = importlib.import_module('care.migrations.0075_heard_from_google_search')
        Status = ScreeningFormVersion.Status
        old = ScreeningFormVersion.objects.create(company=self.company, number=9, status=Status.SUPERSEDED)
        ScreeningQuestion.objects.create(company=self.company, version=old, key='heard_from', tier='core', answer_type='multiple',
                                         label='How did you hear about us?', position=91,
                                         options=[{'value': 'google', 'label': 'Google (sponsored link)', 'outcome': 'continue', 'reason': ''}])
        draft = start_draft(company=self.company, actor=get_user_model().objects.create_user(email='source-admin@example.com'))
        question = draft.questions.get(key='heard_from')
        question.options = [dict(option, outcome='review', reason='Ask about it.') if option['value'] == 'instagram' else option
                            for option in question.options]
        question.save()
        migration.add_option(django_apps, None)
        migration.add_option(django_apps, None)
        expected = list(migration.SOURCES)  # 0076 then puts Google (Search Results) first (StepsMigrationTests)
        self.assertEqual((self.sources(self.live), self.sources(draft), self.sources(old)),
                         (expected, expected, [('google', 'Google (sponsored link)')]))
        # Each answer keeps its outcome.
        self.assertEqual(draft.questions.get(key='heard_from').options[-1],
                         {'value': 'instagram', 'label': 'Instagram', 'outcome': 'review', 'reason': 'Ask about it.'})
        migration.remove_option(django_apps, None)
        self.assertEqual((self.sources(self.live), self.sources(draft)), (list(migration.OLD_SOURCES), list(migration.OLD_SOURCES)))

    def test_staff_read_its_name_on_a_form_answered_before_the_version_had_it(self):
        from care.screening import display_answers
        lead = Lead.objects.create(company=self.company, first_name='A', last_name='B', email='source@example.com')
        questionnaire = ScreeningQuestionnaire.objects.create(company=self.company, lead=lead, form_version=self.live,
                                                              answers={'heard_from': ['google_search', 'instagram']})
        row = next(row for row in display_answers(questionnaire) if row['label'] == 'How did you hear about us?')
        self.assertEqual(row['value'], 'Google (Search Results), Instagram')


class BuilderServiceTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        self.company = Company.objects.create(name='Builder Practice', slug='builder-practice')
        self.actor = get_user_model().objects.create_user(email='builder-admin@example.com', password='x')
        self.live = live_version(self.company)

    def _audit(self, action):
        from care.models import AuditEvent
        return AuditEvent.objects.filter(company=self.company, action=action)

    def _custom(self, label='Surgery?'):
        from care.screening import add_question
        return add_question(company=self.company, actor=self.actor, label=label)

    def test_built_in_questions_can_be_retired_but_age_and_the_source(self):
        # Dr Czech, 1 Dec 2026: pancreatitis and the weight-related condition went from the form.
        from care.screening import retire_question, start_draft
        draft = start_draft(company=self.company, actor=self.actor)
        retire_question(question=draft.questions.get(key='pancreatitis'), actor=self.actor)
        self.assertFalse(draft.questions.filter(key='pancreatitis').exists())
        for key in ('adult', 'heard_from'):
            with self.subTest(key=key), self.assertRaisesMessage(ValidationError, 'This question stays on the form.'):
                retire_question(question=draft.questions.get(key=key), actor=self.actor)

    def test_start_draft_copies_live_and_returns_existing_draft(self):
        from care.screening import start_draft
        draft = start_draft(company=self.company, actor=self.actor)
        self.assertEqual((draft.number, draft.status, draft.based_on_id, draft.created_by_id), (2, 'draft', self.live.pk, self.actor.pk))
        self.assertEqual([(q.key, q.position, q.options) for q in draft.questions.order_by('position')],
                         [(q.key, q.position, q.options) for q in self.live.questions.order_by('position')])
        self.assertNotEqual({q.pk for q in draft.questions.all()}, {q.pk for q in self.live.questions.all()})
        self.assertEqual(start_draft(company=self.company, actor=self.actor).pk, draft.pk)
        self.assertEqual(self._audit('screening.draft_started').count(), 1)

    def test_core_questions_only_take_wording_and_what_each_answer_leads_to(self):
        from care.screening import save_question, start_draft
        draft = start_draft(company=self.company, actor=self.actor)
        row = draft.questions.get(key='adult')
        save_question(question=row, actor=self.actor, cleaned={
            'label': 'Are you an adult?', 'help_text': 'Help', 'answer_type': 'short_text', 'required': False,
            'options': [{'value': 'x', 'label': 'X', 'outcome': 'review', 'reason': 'r'},
                        {'value': 'no', 'label': 'Nope', 'outcome': 'decline', 'reason': 'Adults only.'}]})
        row.refresh_from_db()
        self.assertEqual((row.label, row.help_text, row.answer_type, row.required), ('Are you an adult?', 'Help', 'yes_no', True))
        self.assertEqual([(o['value'], o['label'], o['outcome'], o['reason']) for o in row.options],
                         [('yes', 'Yes', 'continue', ''), ('no', 'No', 'decline', 'Adults only.')])

    def test_custom_keys_are_never_reused(self):
        from care.screening import add_question, publish_draft, retire_question, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor, label='Surgery?')
        self.assertEqual(row.key, 'c_surgery')
        publish_draft(company=self.company, actor=self.actor)
        draft = start_draft(company=self.company, actor=self.actor)
        retire_question(question=draft.questions.get(key='c_surgery'), actor=self.actor)
        again = add_question(company=self.company, actor=self.actor, label='Surgery?')
        self.assertEqual(again.key, 'c_surgery-2')

    def test_saving_a_new_label_never_changes_the_key(self):
        from care.screening import add_question, save_question, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor, label='Surgery?')
        saved = save_question(question=row, actor=self.actor, cleaned={'label': 'Any operations?'})
        self.assertEqual((saved.key, saved.label), ('c_surgery', 'Any operations?'))

    def test_new_custom_key_from_label(self):
        from care.screening import new_custom_key
        self.assertEqual(new_custom_key(self.company, 'Surgery?'), 'c_surgery')
        self.assertLessEqual(len(new_custom_key(self.company, 'a' * 200)), 50)

    def test_saves_to_a_published_or_missing_draft_are_refused(self):
        from care.screening import add_question, discard_draft, publish_draft, save_question, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor, label='Surgery?')
        publish_draft(company=self.company, actor=self.actor)
        with self.assertRaises(ValidationError):
            save_question(question=row, actor=self.actor, cleaned={'label': 'x'})
        with self.assertRaises(ValidationError):
            add_question(company=self.company, actor=self.actor)
        start_draft(company=self.company, actor=self.actor)
        draft_row = ScreeningQuestion.objects.filter(version__status='draft', tier='custom').first()
        discard_draft(company=self.company, actor=self.actor)
        self.assertFalse(ScreeningQuestion.objects.filter(pk=draft_row.pk).exists())
        with self.assertRaises(ValidationError):
            save_question(question=draft_row, actor=self.actor, cleaned={'label': 'x'})

    def test_question_form_limits(self):
        from care.forms import ScreeningQuestionForm
        import json
        opts = lambda n, **kw: json.dumps([{'label': f'Opt {i}', 'flag': False, 'reason': '', **kw} for i in range(n)])
        base = {'answer_type': 'single', 'label': 'Q?'}
        self.assertFalse(ScreeningQuestionForm({**base, 'options': opts(1)}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'options': opts(13)}).is_valid())
        self.assertTrue(ScreeningQuestionForm({**base, 'options': opts(12)}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'options': json.dumps(
            [{'label': 'A', 'flag': True, 'reason': ''}, {'label': 'B'}])}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'label': 'x' * 301, 'options': opts(2)}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'help_text': 'x' * 501, 'options': opts(2)}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'options': json.dumps(
            [{'label': 'A' * 121}, {'label': 'B'}])}).is_valid())
        self.assertFalse(ScreeningQuestionForm({**base, 'options': 'not json'}).is_valid())
        text = ScreeningQuestionForm({'answer_type': 'short_text', 'label': 'Q?', 'options': opts(3, flag=True)})
        self.assertTrue(text.is_valid())
        self.assertEqual(text.cleaned_data['options'], [])
        # An answer sent with the old flag: true, or as a review, fails: pass or fail only (30 Nov 2026).
        yes_no = ScreeningQuestionForm({'answer_type': 'yes_no', 'label': 'Q?', 'options': json.dumps(
            [{'value': 'yes', 'label': 'Yep', 'flag': True, 'reason': 'Check'}])})
        self.assertTrue(yes_no.is_valid(), yes_no.errors)
        self.assertEqual([(o['value'], o['label'], o['outcome']) for o in yes_no.cleaned_data['options']],
                         [('yes', 'Yep', 'decline'), ('no', 'No', 'continue')])
        review = ScreeningQuestionForm({'answer_type': 'yes_no', 'label': 'Q?', 'options': json.dumps(
            [{'value': 'yes', 'label': 'Yes', 'outcome': 'review', 'reason': 'Check'}])})
        self.assertTrue(review.is_valid(), review.errors)
        self.assertEqual(review.cleaned_data['options'][0]['outcome'], 'decline')
        declines = ScreeningQuestionForm({'answer_type': 'yes_no', 'label': 'Q?', 'options': json.dumps(
            [{'value': 'yes', 'label': 'Yes', 'outcome': 'decline', 'reason': ''}])})
        self.assertFalse(declines.is_valid())
        self.assertIn('Give the reason for “Yes”.', declines.errors['options'])
        self.assertFalse(ScreeningQuestionForm({'answer_type': 'yes_no', 'label': 'Q?', 'options': json.dumps(
            [{'value': 'yes', 'label': 'Yes', 'outcome': 'maybe', 'reason': 'x'}])}).is_valid())

    def test_26th_custom_question_is_refused(self):
        from care.screening import add_question, start_draft
        start_draft(company=self.company, actor=self.actor)
        for _ in range(25):
            add_question(company=self.company, actor=self.actor)
        with self.assertRaises(ValidationError):
            add_question(company=self.company, actor=self.actor)

    def test_renaming_an_answer_keeps_its_value(self):
        import json
        from care.forms import ScreeningQuestionForm
        from care.screening import add_question, save_question, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor)
        row.answer_type, row.options = 'single', [
            {'value': 'sleeve', 'label': 'Sleeve', 'flag': False, 'reason': ''},
            {'value': 'bypass', 'label': 'Bypass', 'flag': False, 'reason': ''}]
        row.save()
        form = ScreeningQuestionForm({'answer_type': 'single', 'label': 'Surgery', 'options': json.dumps([
            {'value': 'sleeve', 'label': 'Gastric sleeve'}, {'value': 'bypass', 'label': 'Bypass'},
            {'label': 'Band'}, {'label': 'Band'}])}, question=row)
        self.assertTrue(form.is_valid(), form.errors)
        row = save_question(question=row, actor=self.actor, cleaned=form.cleaned_data)
        self.assertEqual([(o['value'], o['label']) for o in row.options],
                         [('sleeve', 'Gastric sleeve'), ('bypass', 'Bypass'), ('band', 'Band'), ('band-2', 'Band')])

    def test_reorder_requires_exactly_the_movable_keys(self):
        from care.screening import movable_questions, reorder, start_draft
        draft = start_draft(company=self.company, actor=self.actor)
        keys = [q.key for q in movable_questions(draft)]
        with self.assertRaises(ValidationError):
            reorder(company=self.company, actor=self.actor, keys=keys[:-1])
        with self.assertRaises(ValidationError):
            reorder(company=self.company, actor=self.actor, keys=keys + ['heard_from'])
        with self.assertRaises(ValidationError):
            reorder(company=self.company, actor=self.actor, keys=keys + [keys[0]])
        reorder(company=self.company, actor=self.actor, keys=list(reversed(keys)))
        # Positions follow the order sent; the form still asks each question on its own step.
        self.assertEqual({q.key: q.position for q in movable_questions(draft)},
                         {key: n for n, key in enumerate(reversed(keys), start=1)})

    def test_publish_supersedes_and_records_changes(self):
        from care.screening import publish_draft, start_draft
        start_draft(company=self.company, actor=self.actor)
        self._custom('Surgery?')
        published = publish_draft(company=self.company, actor=self.actor)
        self.live.refresh_from_db()
        self.assertEqual((self.live.status, published.status, published.published_by_id), ('superseded', 'published', self.actor.pk))
        self.assertIsNotNone(published.published_at)
        event = self._audit('screening.published').get()
        self.assertEqual(event.metadata['number'], 2)
        self.assertEqual(event.metadata['changes']['added'], ['Surgery?'])
        self.assertFalse(event.metadata['changes']['reordered'])

    def test_change_summary(self):
        from care.screening import change_summary, movable_questions, save_question, start_draft
        draft = start_draft(company=self.company, actor=self.actor)
        save_question(question=draft.questions.get(key='adult'), actor=self.actor, cleaned={'label': 'Over 18?', 'help_text': ''})
        self._custom('Surgery?')
        summary = change_summary(draft, self.live)
        self.assertEqual(summary, {'added': ['Surgery?'], 'reworded': ['Over 18?'], 'retired': [], 'reordered': False,
                                   'rules': False})
        self.assertEqual(change_summary(self.live, draft)['retired'], ['Surgery?'])

    def test_publish_refuses_a_placeholder_question(self):
        from care.screening import add_question, publish_draft, start_draft
        start_draft(company=self.company, actor=self.actor)
        add_question(company=self.company, actor=self.actor)
        with self.assertRaisesMessage(ValidationError, 'real wording'):
            publish_draft(company=self.company, actor=self.actor)
        self.assertEqual(ScreeningFormVersion.objects.get(company=self.company, number=2).status, 'draft')

    def test_publish_refuses_an_invalid_draft(self):
        from care.screening import add_question, publish_draft, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor)
        ScreeningQuestion.objects.filter(pk=row.pk).update(answer_type='single', options=[], label='Broken one')
        with self.assertRaisesMessage(ValidationError, 'Broken one'):
            publish_draft(company=self.company, actor=self.actor)
        self.assertEqual(ScreeningFormVersion.objects.get(company=self.company, number=2).status, 'draft')

    def test_other_company_cannot_touch_the_draft(self):
        from care.screening import save_question, start_draft
        other = Company.objects.create(name='Other Practice', slug='other-practice')
        draft = start_draft(company=self.company, actor=self.actor)
        row = draft.questions.get(key='adult')
        other_row = start_draft(company=other, actor=self.actor).questions.get(key='adult')
        save_question(question=other_row, actor=self.actor, cleaned={'label': 'Theirs'})
        row.refresh_from_db()
        self.assertEqual(row.label, 'Are you 18 or older?')

    def test_publish_refuses_a_yes_no_row_with_no_options(self):
        from care.screening import add_question, publish_draft, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor, label='Surgery?')
        ScreeningQuestion.objects.filter(pk=row.pk).update(options=[])
        with self.assertRaisesMessage(ValidationError, 'Surgery?'):
            publish_draft(company=self.company, actor=self.actor)

    def test_publish_refuses_a_choice_option_without_a_value(self):
        from care.screening import add_question, publish_draft, start_draft
        start_draft(company=self.company, actor=self.actor)
        row = add_question(company=self.company, actor=self.actor, label='Which?')
        ScreeningQuestion.objects.filter(pk=row.pk).update(answer_type='single', options=[
            {'label': 'A', 'flag': False, 'reason': ''}, {'label': 'B', 'flag': False, 'reason': ''}])
        with self.assertRaisesMessage(ValidationError, 'Which?'):
            publish_draft(company=self.company, actor=self.actor)


class StepsMigrationTests(TestCase):
    """Migration 0076: the form in steps, pass or fail only, and Dr Czech's questions in a new live version
    (30 Nov 2026)."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from care.screening import start_draft
        self.migration = importlib.import_module('care.migrations.0076_screening_steps_pass_fail')
        self.company = Company.objects.create(name='Steps Practice', slug='steps-practice')
        self.v1 = live_version(self.company)
        self.actor = get_user_model().objects.create_user(email='steps-admin@example.com')
        self.draft = start_draft(company=self.company, actor=self.actor)  # Version 2, in progress
        ScreeningQuestion.objects.filter(version__company=self.company).update(step=4)  # as before steps existed
        ScreeningFormVersion.objects.filter(company=self.company).update(bmi_below_outcome='review',
                                                                         bmi_condition_outcome='review')
        # The sources as migration 0075 left them: Google (Search Results) after the sponsored link.
        sources = importlib.import_module('care.migrations.0075_heard_from_google_search').SOURCES
        ScreeningQuestion.objects.filter(version__company=self.company, key='heard_from').update(
            options=[{'value': v, 'label': l, 'outcome': 'continue', 'reason': ''} for v, l in sources])
        self.migration.forwards(django_apps, None)

    def test_a_new_live_version_asks_dr_czechs_questions_on_their_steps(self):
        live = live_version(self.company)
        self.assertEqual((live.number, live.based_on_id, live.note), (3, self.v1.pk, self.migration.NOTE))
        steps = {q.key: (q.step, q.label) for q in live.questions.all()}
        self.assertEqual(steps['adult'][0], 1)
        self.assertEqual([key for key, _ in sorted(((q.key, (q.step, q.position)) for q in live.questions.exclude(key='heard_from')),
                                                    key=lambda item: item[1])],
                         ['adult', 'c_conditions-and-surgeries', 'health_context', 'c_planned-surgeries', 'c_allergies',
                          'thyroid_history', 'pregnancy', 'pancreatitis', 'weight_related_condition'])
        self.assertEqual(steps['health_context'], (3, 'Please list all medications that you are on'))
        self.assertEqual(steps['heard_from'][0], 6)
        self.assertEqual([o['value'] for o in live.questions.get(key='heard_from').options],
                         [value for value, _ in Lead.HEARD_FROM])  # Google (Search Results) first, as the form
        conditions = live.questions.get(key='thyroid_history')
        self.assertEqual((conditions.label, conditions.answer_type), ('Do you have any of the following?', 'yes_no'))
        self.assertIn('Multiple Endocrine Neoplasia syndrome type 2 (MEN 2)?', conditions.help_text)
        self.assertEqual([(o['value'], o['outcome']) for o in conditions.options], [('yes', 'decline'), ('no', 'continue')])
        self.assertFalse(live.questions.get(key='c_allergies').required)
        # Pass or fail only, with the new fail message.
        self.assertEqual((live.bmi_below_outcome, live.bmi_condition_outcome), ('decline', 'decline'))
        self.assertTrue(live.decline_message.startswith('Our Medical Assessment has identified one or more factors'))
        self.assertFalse(any(o.get('outcome') == 'review' for q in live.questions.all() for o in q.options))

    def test_version_1_keeps_its_wording_for_the_leads_that_answered_it(self):
        self.v1.refresh_from_db()
        self.assertEqual(self.v1.status, ScreeningFormVersion.Status.SUPERSEDED)
        old = self.v1.questions.get(key='thyroid_history')
        self.assertEqual((old.label, old.answer_type), ('Any personal or family history of medullary thyroid cancer or MEN2?',
                                                        'yes_no_unsure'))
        self.assertEqual(self.v1.questions.get(key='health_context').step, 3)
        self.assertFalse(self.v1.questions.filter(key='c_allergies').exists())

    def test_a_draft_in_progress_gets_the_same_changes_and_comes_after(self):
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.status, self.draft.number), (ScreeningFormVersion.Status.DRAFT, 4))
        self.assertEqual(self.draft.based_on, live_version(self.company))
        self.assertEqual(self.draft.questions.get(key='thyroid_history').label, 'Do you have any of the following?')
        self.assertTrue(self.draft.questions.filter(key='c_planned-surgeries', step=3).exists())


class WebsiteQuestionsMigrationTests(TestCase):
    """Migration 0077: the form as on the Meridian website, five steps, its health questions and BMI from 25 (Dr Czech,
    1 Dec 2026)."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from care.screening import start_draft
        self.migration = importlib.import_module('care.migrations.0077_screening_as_meridian_website')
        self.company = Company.objects.create(name='Website Practice', slug='website-practice')
        self.v1 = live_version(self.company)
        actor = get_user_model().objects.create_user(email='website-admin@example.com')
        importlib.import_module('care.migrations.0076_screening_steps_pass_fail').forwards(django_apps, None)  # Version 2
        self.v2 = live_version(self.company)
        self.draft = start_draft(company=self.company, actor=actor)  # Version 3, in progress
        self.migration.forwards(django_apps, None)

    def test_a_new_live_version_asks_the_websites_health_questions(self):
        live = live_version(self.company)
        self.assertEqual((live.number, live.based_on_id, live.note), (4, self.v2.pk, self.migration.NOTE))
        order = [(q.step, q.key) for q in live.questions.order_by('step', 'position')]
        self.assertEqual(order, [(1, 'adult'), (3, 'c_conditions-and-surgeries'), (3, 'health_context'),
                                 (3, 'c_planned-surgeries'), (3, 'c_allergies'), (4, 'thyroid_history'), (4, 'pregnancy'),
                                 (4, 'c_bulimia-or-anorexia'), (5, 'heard_from')])
        by_key = {q.key: q for q in live.questions.all()}
        self.assertTrue(by_key['thyroid_history'].label.startswith('Type 1 Diabetes, a known allergy to GLP-1 agonists, a personal '
                                                                    'or family history'))
        self.assertEqual(by_key['pregnancy'].label, 'Pregnant, or planning to become pregnant in the next 6 months?')
        eating = by_key['c_bulimia-or-anorexia']
        self.assertEqual((eating.label, eating.answer_type, eating.required, eating.tier),
                         ('Current or prior history of bulimia or anorexia?', 'yes_no', True, 'custom'))
        self.assertEqual([(o['value'], o['outcome']) for o in eating.options], [('yes', 'decline'), ('no', 'continue')])
        self.assertEqual(by_key['health_context'].label, 'Please list all medications, including contraceptives, that you are on')
        heard = by_key['heard_from']
        self.assertEqual((heard.label, heard.required), ('And lastly, how did you hear about us?', True))
        # Below 25 fails; the weight-related condition band closes with its question.
        self.assertEqual((live.bmi_minimum, live.bmi_condition_below, live.bmi_below_outcome), (25, 25, 'decline'))

    def test_the_eating_question_is_one_screening_setup_would_save(self):
        from care.forms import ScreeningQuestionForm
        from care.screening import _question_form
        row = live_version(self.company).questions.get(key='c_bulimia-or-anorexia')
        form = _question_form(row)
        self.assertIsInstance(form, ScreeningQuestionForm)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['options'], row.options)

    def test_older_versions_keep_their_questions_on_five_steps(self):
        self.v2.refresh_from_db()
        self.assertEqual(self.v2.status, ScreeningFormVersion.Status.SUPERSEDED)
        self.assertTrue(self.v2.questions.filter(key='pancreatitis').exists())
        self.assertEqual(self.v2.questions.get(key='heard_from').step, 5)  # was 6
        self.assertFalse(ScreeningQuestion.objects.filter(step__gt=5).exists())

    def test_a_draft_in_progress_gets_the_same_changes_and_comes_after(self):
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.status, self.draft.number), (ScreeningFormVersion.Status.DRAFT, 5))
        self.assertEqual(self.draft.based_on, live_version(self.company))
        self.assertFalse(self.draft.questions.filter(key__in=('pancreatitis', 'weight_related_condition')).exists())
        self.assertTrue(self.draft.questions.filter(key='c_bulimia-or-anorexia', step=4).exists())
        self.assertEqual(self.draft.bmi_minimum, 25)

    def test_the_form_drops_the_removed_questions_and_needs_a_source(self):
        form = EligibilityQuestionnaireForm(version=live_version(self.company))
        self.assertNotIn('pancreatitis', form.fields)
        self.assertNotIn('weight_related_condition', form.fields)
        self.assertTrue(form.fields['heard_from'].required)
        self.assertEqual([step['title'] for step in form.steps], ['Personal Information', 'Height and Weight', 'Medical History',
                                                                 'Health Questions', 'Last Step'])
