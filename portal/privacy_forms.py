"""Narrow privacy forms, with actor/practice/record-bound write tokens."""

import uuid
from datetime import date

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator

from care.models import ConsentDocument, PatientDataRequest
from practices.models import Company
from .filter_menus import TickedChoiceField
from practices.tenancy import multi_practice_enabled


CONTEXT_SALT = 'portal.privacy-context.v1'
CONTEXT_ERROR = 'This form expired or its practice changed. Nothing was saved. Reload and check the selected practice.'


def privacy_context(request, company, kind, *, record_id=None, version=None):
    return signing.dumps({'actor_id': request.user.pk, 'company_id': company.pk, 'kind': kind,
                          'record_id': record_id, 'version': version, 'submission_key': str(uuid.uuid4())}, salt=CONTEXT_SALT)


def validate_privacy_context(request, company, kind, *, record_id=None):
    token = request.POST.get('privacy_context', '')
    if not token or len(token) > 4096:
        raise ValidationError(CONTEXT_ERROR)
    try:
        data = signing.loads(token, salt=CONTEXT_SALT, max_age=12 * 60 * 60)
    except (signing.BadSignature, ValueError, TypeError):
        raise ValidationError(CONTEXT_ERROR) from None
    expected = {'actor_id': request.user.pk, 'company_id': company.pk, 'kind': kind, 'record_id': record_id}
    if not isinstance(data, dict) or any(data.get(key) != value for key, value in expected.items()):
        raise ValidationError(CONTEXT_ERROR)
    return data


class DetailsChangeForm(forms.Form):
    description = forms.CharField(label='What needs changing?', max_length=5000,
        help_text='Describe the personal details your practice administrator should review. Do not include passwords or payment-card details.',
        widget=forms.Textarea(attrs={'rows': 6}))


class DataRequestForm(forms.Form):
    kind = forms.ChoiceField(label='What would you like help with?', choices=PatientDataRequest.Kind.choices)
    description = forms.CharField(label='Your request', max_length=5000,
        help_text='Explain what you need. Do not include passwords or payment-card details.',
        widget=forms.Textarea(attrs={'rows': 6}))


class DataRequestReplyForm(forms.Form):
    # Submitted is where a request starts, not something a reply sets; Resolved comes first as the usual outcome.
    status = forms.ChoiceField(label='Updated status', initial=PatientDataRequest.Status.RESOLVED, choices=[
        (status, dict(PatientDataRequest.Status.choices)[status]) for status in (
            PatientDataRequest.Status.RESOLVED, PatientDataRequest.Status.IN_REVIEW, PatientDataRequest.Status.DECLINED)])
    body = forms.CharField(label='Response visible to the patient', max_length=5000,
                          widget=forms.Textarea(attrs={'rows': 6}))


class DataRequestFilterForm(forms.Form):
    q = forms.CharField(label='Search data requests', max_length=200, required=False)
    status = TickedChoiceField(label='Status', choices=PatientDataRequest.Status.choices)
    kind = TickedChoiceField(label='Type', choices=PatientDataRequest.Kind.choices)


class AccessHistoryFilterForm(forms.Form):
    scope = forms.ChoiceField(label='Practice scope', choices=(('current', 'This practice'), ('all', 'All my active practices')))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not multi_practice_enabled():
            self.fields['scope'].choices = (('current', 'This practice'),)
            self.fields['scope'].widget = forms.HiddenInput()


class PublicPracticeForm(forms.Form):
    practice = forms.ModelChoiceField(label='Practice', queryset=Company.objects.none(), empty_label=None)

    def __init__(self, *args, **kwargs):
        from practices.tenancy import enabled_companies, multi_practice_enabled

        super().__init__(*args, **kwargs)
        self.fields['practice'].queryset = enabled_companies()
        if not multi_practice_enabled():
            self.fields['practice'].widget = forms.HiddenInput()


class PolicyVersionForm(forms.Form):
    """A new version of the Terms and Conditions or the Privacy Policy: numbered and titled for it (Dr Czech,
    26 Nov 2026). No "approved for publication" tick: pressing Publish Version is the confirmation (Dr Czech,
    30 Nov 2026)."""

    kind = forms.ChoiceField(label='Document type', choices=[
        (kind.value, kind.label) for kind in ConsentDocument.QUESTIONNAIRE_KINDS])
    body = forms.CharField(label='Approved document text', max_length=100000,
                           widget=forms.Textarea(attrs={'rows': 16}), help_text='Plain text.')
    effective_from = forms.DateField(label='Effective from', widget=forms.DateInput(attrs={
        'type': 'date', 'min': '1900-01-01', 'max': '2100-12-31',
    }), validators=[MinValueValidator(date(1900, 1, 1)), MaxValueValidator(date(2100, 12, 31))])
