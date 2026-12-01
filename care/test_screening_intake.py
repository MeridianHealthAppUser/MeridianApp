import uuid
from datetime import timedelta

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from care.checkout import can_check_out
from care.forms import EligibilityQuestionnaireForm
from care.intake import notice_fingerprint, practice_notices, save_intake, screening_outcome
from care.models import ConsentDocument, Lead, ScreeningFormVersion, ScreeningQuestion, ScreeningQuestionnaire
from care.screening import live_version, screening_findings
from practices.models import Company

AT = ScreeningQuestion.AnswerType
SURGERY_REASON = "Previous weight-loss surgery needs a clinician's review."
MEDS_REASON = 'This medicine needs a clinician’s review.'
DECLINE_REASON = 'This medicine can’t be taken with treatment.'


class ScreeningIntakeFlagTests(TestCase):
    def setUp(self):
        self.company = Company.objects.get_or_create(slug=settings.SINGLE_PRACTICE_SLUG, defaults={'name': 'Flag Clinic'})[0]
        v1 = live_version(self.company)
        v1.status = ScreeningFormVersion.Status.SUPERSEDED
        v1.save()
        self.version = ScreeningFormVersion.objects.create(
            company=self.company, number=2, status=ScreeningFormVersion.Status.PUBLISHED)
        for q in v1.questions.all():
            q.pk = None
            q.version = self.version
            q.save()
        ScreeningQuestion.objects.create(
            company=self.version.company, version=self.version, key='c_surgery', tier=ScreeningQuestion.Tier.CUSTOM,
            answer_type=AT.YES_NO, label='Surgery?', position=90, options=[
                {'value': 'yes', 'label': 'Yes', 'outcome': 'review', 'reason': SURGERY_REASON},
                {'value': 'no', 'label': 'No', 'outcome': 'continue', 'reason': ''}])
        ScreeningQuestion.objects.create(
            company=self.version.company, version=self.version, key='c_meds', tier=ScreeningQuestion.Tier.CUSTOM,
            answer_type=AT.MULTIPLE, label='Medicines?', position=91, required=False, options=[
                {'value': 'a', 'label': 'A', 'outcome': 'review', 'reason': MEDS_REASON},
                # Saved before outcomes existed: flag true still means a review.
                {'value': 'b', 'label': 'B', 'flag': True, 'reason': MEDS_REASON},
                {'value': 'c', 'label': 'C', 'outcome': 'decline', 'reason': DECLINE_REASON}])
        # The practice's approved notices, so nothing here depends on DEBUG's draft ones.
        for kind in (ConsentDocument.Kind.SERVICE, ConsentDocument.Kind.TELEHEALTH):
            ConsentDocument.objects.create(
                company=self.company, kind=kind, version=f'{kind}-v1', title=kind, body=f'{kind} notice.',
                effective_from=timezone.localdate() - timedelta(days=1))

    def data(self, **extra):
        data = {
            'practice': self.company.pk, 'submission_token': 'x', 'first_name': 'A', 'last_name': 'B',
            'email': 'a@example.com', 'phone': '0821234567', 'id_number': '123', 'height_cm': '168', 'weight_kg': '94',
            'age': '34', 'goal_weight_kg': '75', 'gender': 'female', 'adult': 'yes', 'weight_related_condition': 'no', 'pregnancy': 'no', 'thyroid_history': 'no',
            'pancreatitis': 'no', 'service_consent': 'on', 'custom_c_surgery': 'no',
        }
        data.update(extra)
        return data

    def save(self, **extra):
        form = EligibilityQuestionnaireForm(self.data(**extra), version=self.version)
        self.assertTrue(form.is_valid(), form.errors)
        notices = notice_fingerprint(practice_notices(self.company))
        return save_intake(form=form, submission_key=uuid.uuid4(), expected_notices=notices)

    def questionnaire(self, lead):
        return ScreeningQuestionnaire.objects.get(lead=lead, stage=1)

    def test_save_intake_refuses_a_version_from_another_practice(self):
        from django.core.exceptions import ValidationError
        other = Company.objects.create(name='Other Clinic', slug='other-clinic')
        form = EligibilityQuestionnaireForm(self.data(), version=live_version(other))
        self.assertTrue(form.is_valid(), form.errors)
        notices = notice_fingerprint(practice_notices(self.company))
        with self.assertRaises(ValidationError):
            save_intake(form=form, submission_key=uuid.uuid4(), expected_notices=notices)
        self.assertFalse(Lead.objects.exists())

    def answers(self, **extra):
        answers = {'age': '34', 'goal_weight_kg': '75', 'gender': 'female', 'adult': 'yes', 'weight_related_condition': 'no', 'pregnancy': 'no', 'thyroid_history': 'no',
                   'pancreatitis': 'no', 'height_cm': '168', 'weight_kg': '94', 'custom': {}}
        answers.update(extra)
        return answers

    def test_findings_list_the_answers_that_fail(self):
        # Pass or fail only (Dr Czech, 30 Nov 2026): an answer set to a review, or the old flag, fails.
        findings = screening_findings(self.version, self.answers(pregnancy='yes', custom={'c_surgery': 'yes', 'c_meds': ['a', 'b', 'c']}))
        self.assertEqual([(f['key'], f['answer'], f['outcome']) for f in findings], [
            ('pregnancy', 'yes', 'decline'), ('c_surgery', 'yes', 'decline'), ('c_meds', 'a', 'decline'),
            ('c_meds', 'b', 'decline'), ('c_meds', 'c', 'decline')])
        self.assertEqual(screening_findings(self.version, self.answers(custom={'c_surgery': 'no'})), [])
        self.assertEqual(screening_findings(None, self.answers()), [])

    def test_a_review_answer_now_fails_with_its_reason_after_core_reasons(self):
        lead = self.save(age='16', custom_c_surgery='yes')  # under 18: Are you 18 or older? is No
        answers = self.questionnaire(lead).answers
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.DECLINED)
        self.assertEqual(answers['adult'], 'no')
        self.assertEqual(answers['screening_reasons'][-1], SURGERY_REASON)
        self.assertEqual(len(answers['screening_reasons']), 2)
        self.assertTrue(lead.screening_flagged)
        self.assertEqual(answers['screening_rules_version'], 'screening-v2')

    @override_settings(DEBUG=False)
    def test_the_live_site_decides_the_same_way(self):
        # James, 28 Nov 2026: the rules decide on every site, not only with DEBUG on.
        lead = self.save(custom_c_surgery='yes')
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.DECLINED)
        self.assertEqual(self.questionnaire(lead).answers['screening_reasons'], [SURGERY_REASON])
        self.assertTrue(lead.screening_flagged)
        lead = self.save()
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.CLEARED)
        self.assertTrue(can_check_out(lead, self.questionnaire(lead)))

    def test_a_decline_wins_over_a_review(self):
        lead = self.save(custom_c_surgery='yes', custom_c_meds=['a', 'c'])
        answers = self.questionnaire(lead).answers
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.DECLINED)
        self.assertEqual(answers['screening_reasons'], [SURGERY_REASON, MEDS_REASON, DECLINE_REASON])
        self.assertFalse(can_check_out(lead, self.questionnaire(lead)))

    def test_a_core_answer_can_decline(self):
        question = self.version.questions.get(key='adult')
        question.options = [dict(o, outcome='decline', reason='Adults only.') if o['value'] == 'no' else o for o in question.options]
        question.save()
        lead = self.save(age='17')
        self.assertEqual(lead.screening_status, Lead.ScreeningStatus.DECLINED)
        self.assertEqual(self.questionnaire(lead).answers['screening_reasons'], ['Adults only.'])

    def test_the_bmi_rules_follow_the_version(self):
        def status(**answers):
            return screening_outcome(self.version, self.answers(**answers))[0]
        S = Lead.ScreeningStatus
        # Version 1's rules: below 27 needed a review, which now fails (30 Nov 2026); 27 to below 30 needs a
        # weight-related condition.
        self.assertEqual(status(weight_kg='70'), S.DECLINED)                    # BMI 24.8
        self.assertEqual(status(weight_kg='80'), S.DECLINED)                    # BMI 28.3, no condition
        self.assertEqual(status(weight_kg='80', weight_related_condition='yes'), S.CLEARED)
        self.assertEqual(status(weight_kg='94'), S.CLEARED)                     # BMI 33.3
        self.assertIn('Your BMI is below 27, the practice’s screening limit.',
                      screening_outcome(self.version, self.answers(weight_kg='70'))[1])
        self.version.bmi_below_outcome = ScreeningFormVersion.Outcome.DECLINE
        self.version.bmi_condition_below = 28
        self.version.save()
        self.assertEqual(status(weight_kg='70'), S.DECLINED)
        self.assertEqual(status(weight_kg='80'), S.CLEARED)                     # 28.3 is above the new limit
        self.version.bmi_below_outcome = self.version.bmi_condition_outcome = ScreeningFormVersion.Outcome.CONTINUE
        self.version.bmi_condition_below = 30
        self.version.save()
        self.assertEqual(status(weight_kg='70'), S.CLEARED)
        self.assertEqual(status(weight_kg='80'), S.CLEARED)

    def test_duplicate_reasons_are_listed_once(self):
        lead = self.save(custom_c_surgery='no', custom_c_meds=['a', 'b'])
        answers = self.questionnaire(lead).answers
        self.assertEqual(answers['screening_reasons'], [MEDS_REASON])
        self.assertEqual(len(answers['flags']), 2)

    def test_saved_questionnaire_links_its_version(self):
        lead = self.save()
        questionnaire = self.questionnaire(lead)
        self.assertEqual(questionnaire.form_version, self.version)
        self.assertEqual(questionnaire.answers['form_version'], self.version.number)
        self.assertEqual(questionnaire.answers['flags'], [])
        self.assertFalse(lead.screening_flagged)

    def test_flagged_lead_cannot_check_out(self):
        lead = self.save(custom_c_surgery='yes')
        self.assertFalse(can_check_out(lead, self.questionnaire(lead)))
