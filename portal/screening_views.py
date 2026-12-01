"""Settings > Screening Setup (Super Admins only): the overview, a read-only version, the draft editor, the
phone-width preview and the POST endpoints that call the care.screening services. Views stay thin."""

import json
from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin

from care.forms import EligibilityQuestionnaireForm, ScreeningQuestionForm, clean_outcome
from care.intake import practice_notices
from care.models import SCREENING_STEPS, ScreeningFormVersion, ScreeningQuestion
from care.screening import (
    FIXED_CORE_KEYS, FROM_AGE_KEY, KEPT_CORE_KEYS, PASS_FAIL, STALE_DRAFT, STEP_TITLES, add_question, asks_condition,
    change_summary, discard_draft, draft_version, live_version, movable_questions, option_outcome, overall_outcome,
    pass_fail, publish_draft, reorder, retire_question, save_question, save_rules, start_draft)
from practices.models import CompanyMembership

from .views import StaffCompanyRequiredMixin

CORE_NOTE = 'The medical profile uses this answer'
# The questionnaire's locked fields, named as their steps (30 Nov 2026): the first two open the form, the call-back
# and the acceptance close it, on the last step with How did you hear about us? (1 Dec 2026).
LOCKED_BLOCKS = (('Personal Information', 'Name, email, contact number, ID or passport number, age, goal weight and sex'),
                 ('Height and Weight', 'Weight, height and the BMI worked out from them'),
                 ('A Call From Us', 'Would you like us to call you? Optional; Yes please goes on the Please call list'),
                 ('Before You Submit', 'Wording comes from Policy Versions'))


class CoreWordingForm(forms.Form):
    """A core question: its wording, and what each of its answers leads to (James, 28 Nov 2026). The answers
    themselves stay as they are."""

    label = forms.CharField(max_length=300)
    help_text = forms.CharField(max_length=500, required=False)
    options = forms.CharField(required=False)
    step = forms.TypedChoiceField(choices=SCREENING_STEPS, coerce=int, required=False, empty_value=None)

    def __init__(self, *args, question, **kwargs):
        super().__init__(*args, **kwargs)
        self.question = question

    def clean_label(self):
        return self.cleaned_data['label'].strip()

    def clean_options(self):
        current = self.question.options
        raw = self.cleaned_data.get('options')
        if not raw or not current:
            return current
        try:
            items = json.loads(raw)
        except ValueError:
            items = None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValidationError('The answers could not be read. Reload the page and try again.')
        sent = {item.get('value'): item for item in items}
        options = []
        for option in current:
            item = sent.get(option.get('value'), {'outcome': option_outcome(option), 'reason': option.get('reason', '')})
            outcome, reason = clean_outcome(item, option.get('label', option.get('value')))
            options.append({**{k: v for k, v in option.items() if k != 'flag'}, 'outcome': outcome, 'reason': reason})
        return options


class ScreeningRulesForm(forms.ModelForm):
    """The draft's BMI rules and the fail message, pass or fail only (Dr Czech, 30 Nov 2026)."""

    class Meta:
        model = ScreeningFormVersion
        fields = ScreeningFormVersion.RULE_FIELDS
        labels = {'bmi_minimum': 'Lowest BMI', 'bmi_below_outcome': 'Below the lowest BMI',
                  'bmi_condition_below': 'Weight-related condition needed below BMI',
                  'bmi_condition_outcome': 'Without a weight-related condition', 'decline_message': 'Fail message'}
        widgets = {'bmi_minimum': forms.NumberInput(attrs={'step': '0.1'}), 'bmi_condition_below': forms.NumberInput(attrs={'step': '0.1'}),
                   'decline_message': forms.Textarea(attrs={'rows': 4})}
        help_texts = {'bmi_minimum': 'Compared with the BMI as the form shows it, to one decimal.',
                      'bmi_condition_below': 'From the lowest BMI up to this, the person needs a weight-related condition.',
                      'decline_message': 'Shown on the step that fails, and the form stops there. An email address becomes a link.'}

    CONDITION_FIELDS = ('bmi_condition_below', 'bmi_condition_outcome')

    def __init__(self, *args, condition=True, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('bmi_below_outcome', 'bmi_condition_outcome'):
            self.fields[name].choices = PASS_FAIL
            if self.instance.pk:
                self.initial[name] = pass_fail(getattr(self.instance, name))
        # The weight-related condition band only while the form asks about one (1 Dec 2026): otherwise it closes, from
        # the lowest BMI to the lowest BMI, and isn't shown.
        self.condition = condition
        if not condition:
            for name in self.CONDITION_FIELDS:
                self.fields[name].required = False
                self.fields[name].widget = forms.HiddenInput()

    def clean_decline_message(self):
        return self.cleaned_data['decline_message'].strip()

    def clean(self):
        cleaned = super().clean()
        if not self.condition:
            cleaned['bmi_condition_below'] = cleaned.get('bmi_minimum')
            cleaned['bmi_condition_outcome'] = cleaned.get('bmi_condition_outcome') or self.instance.bmi_condition_outcome
        low, limit = cleaned.get('bmi_minimum'), cleaned.get('bmi_condition_below')
        for name, value in (('bmi_minimum', low), ('bmi_condition_below', limit)):
            if value is not None and not Decimal('10') <= value <= Decimal('60'):
                self.add_error(name, 'Enter a BMI from 10 to 60.')
        if low is not None and limit is not None and limit < low:
            self.add_error('bmi_condition_below', 'This can’t be below the lowest BMI.')
        if 'decline_message' in cleaned and not cleaned['decline_message']:
            self.add_error('decline_message', 'Write the message a declined person sees.')
        return cleaned


class SuperAdminView(View):
    """Runs after StaffCompanyRequiredMixin has set the practice and membership, and before any lookup."""

    def dispatch(self, request, *args, **kwargs):
        if self.membership.role != CompanyMembership.Role.SUPER_ADMIN:
            raise PermissionDenied('Only a Super Admin can change the screening questions.')
        return super().dispatch(request, *args, **kwargs)

    def page(self, request, template, status=200, **context):
        return render(request, template, dict(
            company=self.company, active_membership=self.membership, nav_section='screening',
            page_title='Screening Setup', **context), status=status)

    def draft_or_404(self):
        draft = draft_version(self.company)
        if draft is None:
            raise Http404('There is no draft.')
        return draft

    def check_draft(self, request, posted=None):
        """The editor that posted this was showing the company's current draft, not an older or newer one."""
        draft = draft_version(self.company)
        posted = request.POST.get('draft_id') if posted is None else posted
        if draft is None or not str(posted).isdigit() or draft.pk != int(posted):
            raise ValidationError(STALE_DRAFT)
        return draft

    def wants_json(self, request):
        return 'application/json' in request.headers.get('Accept', '')

    def refused(self, request, error, *, to_editor=True):
        messages.error(request, ' '.join(error.messages))
        return redirect('portal:screening-draft' if to_editor and draft_version(self.company) else 'portal:screening-setup')


class ScreeningStaffView(LoginRequiredMixin, StaffCompanyRequiredMixin, SuperAdminView):
    pass


def decorate(question):
    """Template helpers on a question: its worst answer outcome, core, movable, options as JSON."""
    question.worst = overall_outcome([{'outcome': option_outcome(o)} for o in question.options])
    question.is_core = question.tier == ScreeningQuestion.Tier.CORE
    question.movable = question.key not in FIXED_CORE_KEYS
    # Built-in questions can be removed too, but Are you 18 or older? and How did you hear about us? (1 Dec 2026).
    question.removable = question.key not in KEPT_CORE_KEYS
    # Are you 18 or older? is answered from Age, so it has no step of its own (30 Nov 2026).
    question.from_age = question.key == FROM_AGE_KEY
    question.step_title = STEP_TITLES.get(question.step, '')
    question.decides = question.movable and question.answer_type in ('yes_no', 'yes_no_unsure', 'single', 'multiple')
    question.option_rows = [dict(o, outcome=option_outcome(o)) for o in question.options]
    question.options_json = json.dumps(question.options)
    return question


def row_html(request, question, selected=False):
    return render_to_string('portal/includes/screening_builder_row.html',
                            {'question': decorate(question), 'selected_key': question.key if selected else '', 'can_edit': True,
                             'draft_id': question.version_id}, request=request)


def summary_html(request, draft, live):
    return render_to_string('portal/includes/screening_change_summary.html',
                            {'summary': change_summary(draft, live), 'live': live}, request=request)


RULES_KEY = 'rules'


def draft_url(key=''):
    return reverse('portal:screening-draft') + (f'?q={key}' if key else '')


@method_decorator(never_cache, name='dispatch')
class ScreeningOverviewView(ScreeningStaffView):
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        live = live_version(self.company)
        versions = list(ScreeningFormVersion.objects.filter(company=self.company).select_related('published_by')
                        .annotate(answered=Count('submissions')).order_by('-number'))
        draft = next((v for v in versions if v.status == ScreeningFormVersion.Status.DRAFT), None)
        return self.page(request, 'portal/screening_questions.html', live=live, draft=draft, versions=versions,
                         live_row=next(v for v in versions if v.pk == live.pk))


@method_decorator(never_cache, name='dispatch')
class ScreeningVersionView(ScreeningStaffView):
    http_method_names = ('get', 'head', 'options')

    def get(self, request, number):
        version = get_object_or_404(ScreeningFormVersion.objects.filter(company=self.company), number=number)
        movable = [decorate(q) for q in movable_questions(version)]
        fixed = [decorate(q) for q in version.questions.filter(key__in=FIXED_CORE_KEYS).order_by('position')]
        return self.page(request, 'portal/screening_version.html', version=version, rules=version,
                         rules_condition=asks_condition(version), movable=movable, fixed=fixed,
                         locked_blocks=LOCKED_BLOCKS, core_note=CORE_NOTE)


@method_decorator(never_cache, name='dispatch')
class DraftStartView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request):
        try:
            start_draft(company=self.company, actor=request.user, request=request)
        except ValidationError as error:
            return self.refused(request, error, to_editor=False)
        return redirect('portal:screening-draft')


@method_decorator(never_cache, name='dispatch')
class DraftEditorView(ScreeningStaffView):
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        draft = self.draft_or_404()
        live = live_version(self.company)
        movable = [decorate(q) for q in movable_questions(draft)]
        fixed = [decorate(q) for q in draft.questions.filter(key__in=FIXED_CORE_KEYS).order_by('position')]
        keys = {q.key for q in movable + fixed}
        keys.add(RULES_KEY)
        selected = request.GET.get('q') if request.GET.get('q') in keys else (movable[0].key if movable else '')
        return self.page(
            request, 'portal/screening_draft.html', draft=draft, live=live, movable=movable, fixed=fixed,
            selected_key=selected, summary=change_summary(draft, live), locked_blocks=LOCKED_BLOCKS, core_note=CORE_NOTE,
            answer_types=ScreeningQuestionForm.CUSTOM_TYPES, outcomes=PASS_FAIL, steps=SCREENING_STEPS,
            rules_form=ScreeningRulesForm(instance=draft, condition=asks_condition(draft)), rules=draft,
            rules_condition=asks_condition(draft))


@method_decorator(never_cache, name='dispatch')
class QuestionAddView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request):
        try:
            self.check_draft(request)
            question = add_question(company=self.company, actor=request.user, request=request)
        except ValidationError as error:
            return self.refused(request, error)
        return redirect(draft_url(question.key))


@method_decorator(never_cache, name='dispatch')
class QuestionSaveView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def fail(self, request, key, status, errors):
        if self.wants_json(request):
            return JsonResponse({'ok': False, 'errors': errors}, status=status)
        messages.error(request, ' '.join(m for items in errors.values() for m in items))
        return redirect(draft_url(key) if draft_version(self.company) else 'portal:screening-setup')

    def post(self, request, key):
        draft = self.draft_or_404()
        question = get_object_or_404(draft.questions, key=key)
        try:
            self.check_draft(request)
        except ValidationError as error:
            return self.fail(request, key, 409, {'__all__': list(error.messages)})
        if question.tier == ScreeningQuestion.Tier.CORE:
            form = CoreWordingForm(request.POST, question=question)
        else:
            form = ScreeningQuestionForm(request.POST, question=question)
        if not form.is_valid():
            return self.fail(request, key, 400, {f: [str(m) for m in errs] for f, errs in form.errors.items()})
        try:
            saved = save_question(question=question, actor=request.user, cleaned=form.cleaned_data, request=request)
        except ValidationError as error:
            return self.fail(request, key, 409, {'__all__': list(error.messages)})
        if self.wants_json(request):
            return JsonResponse({'ok': True, 'row_html': row_html(request, saved, selected=True),
                                 'summary_html': summary_html(request, draft, live_version(self.company))})
        messages.success(request, 'Question saved in the draft.')
        return redirect(draft_url(saved.key))


@method_decorator(never_cache, name='dispatch')
class QuestionRetireView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request, key):
        draft = self.draft_or_404()
        question = get_object_or_404(draft.questions, key=key)
        try:
            self.check_draft(request)
            retire_question(question=question, actor=request.user, request=request)
        except ValidationError as error:
            return self.refused(request, error)
        messages.success(request, 'Question removed from the draft.')
        return redirect('portal:screening-draft')


@method_decorator(never_cache, name='dispatch')
class RulesSaveView(QuestionSaveView):
    """Screening Rules: the draft's BMI rules and decline message, autosaved like a question."""

    def post(self, request):
        draft = self.draft_or_404()
        try:
            self.check_draft(request)
        except ValidationError as error:
            return self.fail(request, RULES_KEY, 409, {'__all__': list(error.messages)})
        form = ScreeningRulesForm(request.POST, instance=ScreeningFormVersion.objects.get(pk=draft.pk),
                                  condition=asks_condition(draft))
        if not form.is_valid():
            return self.fail(request, RULES_KEY, 400, {f: [str(m) for m in errs] for f, errs in form.errors.items()})
        try:
            save_rules(company=self.company, actor=request.user, cleaned=form.cleaned_data, request=request)
        except ValidationError as error:
            return self.fail(request, RULES_KEY, 409, {'__all__': list(error.messages)})
        if self.wants_json(request):
            saved = ScreeningFormVersion.objects.get(pk=draft.pk)
            row = render_to_string('portal/includes/screening_rules_row.html',
                                   {'rules': saved, 'rules_condition': asks_condition(saved), 'selected_key': RULES_KEY,
                                    'can_edit': True}, request=request)
            return JsonResponse({'ok': True, 'row_html': row, 'summary_html': summary_html(request, saved, live_version(self.company))})
        messages.success(request, 'Screening rules saved in the draft.')
        return redirect(draft_url(RULES_KEY))


@method_decorator(never_cache, name='dispatch')
class ReorderView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request):
        try:
            body = json.loads(request.body) if 'json' in request.content_type else {
                'keys': request.POST.getlist('keys'), 'draft_id': request.POST.get('draft_id')}
            keys, number = body.get('keys'), body.get('draft_id')
        except (ValueError, AttributeError):
            keys = number = None
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            return JsonResponse({'ok': False, 'errors': {'__all__': ['The order could not be read. Reload the page.']}}, status=400)
        try:
            draft = self.check_draft(request, number)
            reorder(company=self.company, actor=request.user, keys=keys, request=request)
        except ValidationError as error:
            return JsonResponse({'ok': False, 'errors': {'__all__': list(error.messages)}}, status=409)
        return JsonResponse({'ok': True, 'summary_html': summary_html(request, draft, live_version(self.company))})


@method_decorator(never_cache, name='dispatch')
class PublishView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request):
        try:
            self.check_draft(request)
            version = publish_draft(company=self.company, actor=request.user, request=request)
        except ValidationError as error:
            return self.refused(request, error)
        messages.success(request, f'Version {version.number} is live. New enquiries get these questions from now on.')
        return redirect('portal:screening-setup')


@method_decorator(never_cache, name='dispatch')
class DiscardView(ScreeningStaffView):
    http_method_names = ('post', 'options')

    def post(self, request):
        try:
            self.check_draft(request)
            discard_draft(company=self.company, actor=request.user, request=request)
        except ValidationError as error:
            return self.refused(request, error, to_editor=False)
        messages.success(request, 'Draft discarded.')
        return redirect('portal:screening-setup')


@method_decorator(xframe_options_sameorigin, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class ScreeningPreviewView(ScreeningStaffView):
    """The patient form for one version, as the editor's preview: nothing posts and no lead is made."""

    http_method_names = ('get', 'head', 'options')

    def get(self, request, number):
        version = get_object_or_404(ScreeningFormVersion.objects.filter(company=self.company), number=number)
        form = EligibilityQuestionnaireForm(version=version, bound_practice=self.company, initial={'practice': self.company.pk})
        return render(request, 'portal/questionnaire.html', {
            'preview': True, 'form': form, 'editing': False, 'selected_practice_id': str(self.company.pk),
            'consent_documents_by_practice': [{'practice_id': self.company.pk, 'name': self.company.name,
                                               'documents': practice_notices(self.company)}],
            'demo_screening': settings.DEBUG})


class OldScreeningAddressView(View):
    """Settings > Screening questions became Screening Setup (James, 28 Nov 2026), moving /settings/screening/… to
    /settings/screening-setup/…. Old links land on the same page, and a save sent from an editor opened before the
    move goes on (307 keeps it a POST). The new pages check who is signed in."""

    def address(self, rest):
        query = self.request.META.get('QUERY_STRING', '')
        return '/settings/screening-setup/' + rest + (f'?{query}' if query else '')

    def get(self, request, rest=''):
        return HttpResponseRedirect(self.address(rest))

    def post(self, request, rest=''):
        response = HttpResponseRedirect(self.address(rest))
        response.status_code = 307
        return response

