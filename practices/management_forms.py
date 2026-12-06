"""Constrained forms with expiring, practice-bound write contexts."""

import copy

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import password_validators_help_text_html, validate_password
from django.core import signing
from django.core.exceptions import ValidationError

from .management_services import NEW_STAFF_DETAIL_FIELDS, manageable_practices
from .models import Company, CompanyMembership
from .tenancy import multi_practice_enabled, require_multi_practice

MANAGEMENT_CONTEXT_SALT = 'practices.management-context.v1'
MANAGEMENT_CONTEXT_MAX_AGE = 12 * 60 * 60
CONTEXT_ERROR = ('This form expired or the selected practice or account changed. '
                 'No changes were saved. Reload the page before trying again.')


def make_management_context(request, company, kind, record=None):
    return signing.dumps({'actor_id': request.user.pk, 'company_id': company.pk,
        'kind': kind, 'record_id': record.pk if record else None,
        'updated_at': record.updated_at.isoformat() if record else None}, salt=MANAGEMENT_CONTEXT_SALT)


def validate_management_context(request, company, kind, record=None):
    token = request.POST.get('management_context', '')
    if not token or len(token) > 4096:
        raise ValidationError(CONTEXT_ERROR)
    try:
        data = signing.loads(token, salt=MANAGEMENT_CONTEXT_SALT, max_age=MANAGEMENT_CONTEXT_MAX_AGE)
    except (signing.BadSignature, TypeError, ValueError):
        raise ValidationError(CONTEXT_ERROR) from None
    expected = {'actor_id': request.user.pk, 'company_id': company.pk, 'kind': kind,
                'record_id': record.pk if record else None}
    if not isinstance(data, dict) or any(data.get(key) != value for key, value in expected.items()):
        raise ValidationError(CONTEXT_ERROR)
    return data


CLINICIAN_TYPE_HELP = ('Clinicians can be booked, assigned patients and keep clinical records. Only doctors can '
                       'authorise treatment, compound or request blood tests. Practice administrators are not clinicians.')


def clinician_type_field():
    return forms.ChoiceField(label='Clinician type', required=False, help_text=CLINICIAN_TYPE_HELP,
                             choices=(('', 'None'), *CompanyMembership.ClinicianType.choices))


def check_clinician_type(form, data):
    role, clinician_type = data.get('role'), data.get('clinician_type', '')
    if role == CompanyMembership.Role.DOCTOR and not clinician_type:
        form.add_error('clinician_type', 'Clinician access needs a clinician type: Doctor or Dietitian.')
    elif role == CompanyMembership.Role.PRACTICE_ADMIN and clinician_type:
        form.add_error('clinician_type', 'Practice administrators are not clinicians. Choose None.')


class StaffUserForm(forms.Form):
    mode = forms.ChoiceField(label='Account action', choices=(('create', 'Create a new staff login'),
                                      ('link', 'Link an existing account')))
    email = forms.EmailField(max_length=254)
    role = forms.ChoiceField(choices=CompanyMembership.Role.choices)
    clinician_type = clinician_type_field()
    practices = forms.ModelMultipleChoiceField(queryset=Company.objects.none(),
        widget=forms.CheckboxSelectMultiple, help_text='Only practices where you are a Super Admin appear here.')
    title = forms.ChoiceField(choices=get_user_model().Title.choices, initial=get_user_model().Title.DR, required=False,
                              label='Title (new accounts only)')
    first_name = forms.CharField(max_length=150, required=False, label='First name (new accounts only)')
    last_name = forms.CharField(max_length=150, required=False, label='Last name (new accounts only)')
    password1 = forms.CharField(required=False, strip=False, label='Password (new accounts only)',
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
        help_text=password_validators_help_text_html())
    password2 = forms.CharField(required=False, strip=False, label='Confirm password',
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}))

    def __init__(self, *args, actor, company, **kwargs):
        super().__init__(*args, **kwargs)
        # The rest of a new account's details, as Users and roles edits them later, straight after the name.
        for name in NEW_STAFF_DETAIL_FIELDS:
            field = copy.deepcopy(MembershipForm.base_fields[name])
            field.label = f'{field.label} (new accounts only)'
            self.fields[name] = field
        self.order_fields(['mode', 'email', 'role', 'clinician_type', 'practices', 'title', 'first_name', 'last_name',
                           *NEW_STAFF_DETAIL_FIELDS])
        self.fields['practices'].queryset = manageable_practices(actor)
        self.initial.setdefault('practices', [company.pk])
        if not multi_practice_enabled():
            self.fields['practices'].widget = forms.MultipleHiddenInput()
            self.fields['practices'].help_text = ''

    def clean(self):
        data = super().clean()
        data['email'] = data.get('email', '').lower()
        check_clinician_type(self, data)
        if data.get('mode') == 'create':
            for field in ('first_name', 'last_name', 'password1', 'password2'):
                if not data.get(field):
                    self.add_error(field, 'Required for a new staff account.')
            if data.get('password1') != data.get('password2'):
                self.add_error('password2', 'The passwords do not match.')
            if data.get('password1'):
                user = get_user_model()(email=data.get('email', ''), first_name=data.get('first_name', ''),
                                        last_name=data.get('last_name', ''))
                try:
                    validate_password(data['password1'], user=user)
                except ValidationError as exc:
                    self.add_error('password1', exc)
        elif data.get('mode') == 'link' and any(data.get(key) for key in
                                              ('first_name', 'last_name', 'password1', 'password2', *NEW_STAFF_DETAIL_FIELDS)):
            raise ValidationError('Leave name, password and detail fields empty when linking an existing account.')
        return data


STAFF_DETAIL_FIELDS = ('title', 'first_name', 'last_name', *NEW_STAFF_DETAIL_FIELDS)


class MembershipForm(forms.Form):
    role = forms.ChoiceField(choices=CompanyMembership.Role.choices)
    clinician_type = clinician_type_field()
    is_active = forms.BooleanField(required=False, label='Active in this practice',
        help_text='Turning this off removes only this practice’s staff access. The shared login and other practices stay unchanged.')
    # Kept here by a Super Admin only; staff read some of them on My profile and change none.
    title = forms.ChoiceField(choices=(('', 'Not recorded'), *get_user_model().Title.choices), required=False, label='Title')
    first_name = forms.CharField(max_length=150, required=False, label='First name')
    last_name = forms.CharField(max_length=150, required=False, label='Last name')
    contact_number = forms.CharField(max_length=30, required=False, label='Contact number')
    hpcsa_number = forms.CharField(max_length=20, required=False, label='HPCSA registration number',
        help_text='Clinicians only.')
    note_signature = forms.CharField(max_length=120, required=False, label='How consult notes are signed',
        help_text='Clinicians only. For example: S. Marchant, MBChB')
    pathcare_name = forms.CharField(max_length=60, required=False, label='PathCare referring name',
        help_text='Doctors only, as PathCare holds it: SURNAME,DR INITIALS, for example CZECH,DR J C. Needed to request blood tests.')
    pathcare_code = forms.CharField(max_length=20, required=False, label='PathCare doctor code',
        help_text='Doctors only, for example CZEJC0. Needed to request blood tests.')

    def __init__(self, *args, membership=None, **kwargs):
        super().__init__(*args, **kwargs)
        if not multi_practice_enabled():
            self.fields['is_active'].help_text = ('Turning this off archives this practice membership without deleting the account. '
                'Unfinished work must be resolved first. Archived memberships can be restored in Settings → Archived Records.')
        if membership is not None and membership.role in ('doctor', 'practice_admin'):
            self.fields['is_active'].disabled = True
            self.initial['is_active'] = membership.is_active
            self.fields['is_active'].help_text = 'Use Archive membership or Restore membership above to confirm a status change.'

    def clean(self):
        data = super().clean()
        check_clinician_type(self, data)
        return data


class PracticeForm(forms.ModelForm):
    def clean(self):
        require_multi_practice()
        return super().clean()

    class Meta:
        model = Company
        fields = ('name', 'slug')
        labels = {'name': 'Practice name', 'slug': 'Unique practice identifier'}
        help_texts = {'slug': 'Lowercase letters, numbers and hyphens; not a website domain.'}


class UserFilterForm(forms.Form):
    q = forms.CharField(required=False, max_length=120, label='Search name or email')
    status = forms.ChoiceField(required=False, choices=(('', 'All memberships'),
                                    ('active', 'Active'), ('inactive', 'Archived')))
    role = forms.ChoiceField(required=False, choices=(('', 'All staff roles'), *CompanyMembership.Role.choices))
