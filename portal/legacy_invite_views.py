"""Legacy patients' invites to the app (care.legacy_invites, James and Dr Czech, 9 Dec 2026).

Staff: the Legacy Patients tab under Leads and Dropouts lists everyone brought over from Zoho with where their invite
is, for Super Admins and practice administrators (who don't open patient records, so Jackie invites from here). Each
row has Send Invite, which opens a dialog showing the email it goes to, correctable there; ticking rows and Send
Invites to Selected invites them all at the emails on file. A Super Admin can also invite from the record's Legacy
Record card.

Patients: the emailed link opens Join the App, where they check their details, add what's missing, choose a password
and accept the Terms and Conditions and Privacy Policy, and are then signed in to the patient portal.
"""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, password_validation
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from care.addresses import address_for
from care.legacy_invites import (
    INVITE_DAYS, JOINED, NOT_INVITING, STATUS_LABELS, address_required, can_invite, invite_problem, invite_status,
    join_app, link_valid_until, patient_from_invite, send_invite, send_invites, status_filter, with_email_status,
)
from care.models import LegacyRecord
from practices.models import Patient

from .filter_menus import TickedChoiceField, list_tools, ticked_sections
from .followup_views import AdminFollowUpView
from .operations_forms import DeliveryAddressForm
from .workflow_context import make_workflow_context, validate_workflow_context

WORKFLOW = 'legacy-invite'


class LegacyFilter(forms.Form):
    q = forms.CharField(label='Search', required=False, max_length=200)
    access = TickedChoiceField(label='App access', choices=tuple(STATUS_LABELS.items()))
    stage = TickedChoiceField(label='Legacy stage', choices=LegacyRecord.Stage.choices)


class InviteForm(forms.Form):
    email = forms.EmailField(label='Email', max_length=254)


def with_invites(request, company, membership, records, now=None):
    """Each record's invite status, when its link works until, and for an inviter the dialog's token and why it can't
    be sent, if it can't."""
    now = now or timezone.now()
    inviting = can_invite(membership)
    for record in records:
        patient = record.patient
        record.invite_status = invite_status(patient, record, now)
        record.invite_status_label = STATUS_LABELS[record.invite_status]
        record.link_valid_until = link_valid_until(record)
        record.can_send_invite = inviting and record.invite_status != JOINED
        if record.can_send_invite:
            record.invite_context = make_workflow_context(request, company, WORKFLOW, record)
            record.invite_problem = invite_problem(patient)
    return records


def safe_next(request, fallback):
    target = request.POST.get('next', '')
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                  require_https=request.is_secure()):
        return target
    return fallback


class LegacyPatientListView(AdminFollowUpView):
    """Everyone from Zoho, with where their invite to the app is."""

    nav_section = 'legacy'
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        self.require_admin()
        form = LegacyFilter(request.GET)
        everyone = with_email_status(LegacyRecord.objects.for_company(self.company).filter(patient__is_active=True))
        queryset = everyone.select_related('patient__user', 'patient__assigned_doctor', 'invited_by').order_by(
            'patient__last_name', 'patient__first_name', 'pk')
        if form.is_valid():
            for term in form.cleaned_data['q'].split():
                queryset = queryset.filter(
                    Q(patient__first_name__icontains=term) | Q(patient__last_name__icontains=term)
                    | Q(legacy_ref__icontains=term) | Q(patient__contact_email__icontains=term)
                    | Q(patient__user__email__icontains=term))
            if form.cleaned_data['access']:
                queryset = queryset.filter(status_filter(form.cleaned_data['access']))
            if form.cleaned_data['stage']:
                queryset = queryset.filter(stage__in=form.cleaned_data['stage'])
        else:
            queryset = queryset.none()
        page = Paginator(queryset, 25).get_page(request.GET.get('page'))
        with_invites(request, self.company, self.membership, page)
        query = request.GET.copy()
        query.pop('page', None)
        count = page.paginator.count
        tools = list_tools(action=reverse('portal:legacy-patients'), data=request.GET, form=form,
                           label='Filter legacy patients', placeholder='Name, Legacy ref or email',
                           sections=ticked_sections(form, request.GET, ('access', 'stage'), icons={'stage': 'list'}))
        totals = {status: everyone.filter(status_filter([status])).count() for status in STATUS_LABELS}
        return render(request, 'portal/legacy_patients.html', self.context(
            filter_form=form, page_obj=page, pagination_query=query.urlencode(), invite_days=INVITE_DAYS,
            count_label=f'{count} patient{pluralize(count)}', totals=totals, status_labels=STATUS_LABELS,
            can_invite=can_invite(self.membership), opens_records=self.membership.role == 'super_admin',
            here=request.get_full_path(), **tools))


@method_decorator(never_cache, name='dispatch')
class LegacyInviteSendView(AdminFollowUpView):
    """Send Invite: one patient, to the email in the dialog (saved first when it was corrected)."""

    http_method_names = ('post',)

    def post(self, request, pk):
        if not can_invite(self.membership):
            raise PermissionDenied(NOT_INVITING)
        record = get_object_or_404(LegacyRecord.objects.for_company(self.company).select_related('patient'),
                                   patient_id=pk, patient__is_active=True)
        back = safe_next(request, reverse('portal:legacy-patients'))
        form = InviteForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Enter a valid email address for the invite, such as name@example.com.')
            return redirect(back)
        try:
            validate_workflow_context(request, self.company, WORKFLOW, record)
            delivery = send_invite(company=self.company, patient=record.patient, actor=request.user,
                                   email=form.cleaned_data['email'], request=request)
        except ValidationError as error:
            messages.error(request, f'Invite not sent to {record.patient}: {" ".join(error.messages)}')
        else:
            messages.success(request, f'Invite sent to {record.patient} at {delivery.recipient_email}. The link works '
                                      f'for {INVITE_DAYS} days.')
        return redirect(back)


@method_decorator(never_cache, name='dispatch')
class LegacyInvitesSendView(AdminFollowUpView):
    """Send Invites to Selected: each ticked patient, at the email on file."""

    http_method_names = ('post',)

    def post(self, request):
        if not can_invite(self.membership):
            raise PermissionDenied(NOT_INVITING)
        back = safe_next(request, reverse('portal:legacy-patients'))
        ids = [value for value in request.POST.getlist('patients') if value.isdigit()][:200]
        patients = list(Patient.objects.for_company(self.company).filter(pk__in=ids, is_legacy=True, is_active=True)
                        .order_by('last_name', 'first_name'))
        if not patients:
            messages.error(request, 'Tick the patients to invite first.')
            return redirect(back)
        result = send_invites(company=self.company, patients=patients, actor=request.user, request=request)
        if result.sent:
            messages.success(request, f'Invites sent to {len(result.sent)} patient{pluralize(len(result.sent))}. Each '
                                      f'link works for {INVITE_DAYS} days.')
        if result.not_sent:
            reasons = '; '.join(f'{patient}: {why}' for patient, why in result.not_sent[:5])
            more = f' and {len(result.not_sent) - 5} more' if len(result.not_sent) > 5 else ''
            messages.error(request, f'Not sent to {len(result.not_sent)}: {reasons}{more}.')
        return redirect(back)


# Joining, for the patient: two steps (James, 9 Dec 2026), their details first and the password last

DETAILS_STEP, PASSWORD_STEP = 'details', 'password'


class JoinDetailsForm(forms.Form):
    """Step 1: the details we have from WordPress, to check, and what's missing, to add (care.patient_details checks
    them again when they're saved)."""

    title = forms.ChoiceField(label='Title (optional)', required=False,
                              choices=[('', 'Choose a title'), *Patient.Title.choices])
    first_name = forms.CharField(label='First name', max_length=150,
                                 widget=forms.TextInput(attrs={'autocomplete': 'given-name'}))
    last_name = forms.CharField(label='Last name', max_length=150,
                                widget=forms.TextInput(attrs={'autocomplete': 'family-name'}))
    date_of_birth = forms.DateField(label='Date of birth', widget=forms.DateInput(attrs={'type': 'date', 'autocomplete': 'bday'},
                                                                                  format='%Y-%m-%d'))
    id_number = forms.CharField(label='ID or passport number', max_length=32)
    phone = forms.CharField(label='Mobile number', max_length=32,
                            widget=forms.TextInput(attrs={'type': 'tel', 'autocomplete': 'tel'}))

    def details(self, patient):
        return {**self.cleaned_data, 'city': patient.city}

    def summary(self):
        data = self.cleaned_data
        title = dict(Patient.Title.choices).get(data['title'], '')
        return [('Name', ' '.join(part for part in (title, data['first_name'], data['last_name']) if part)),
                ('Date of birth', f'{data["date_of_birth"]:%-d %B %Y}'), ('ID or passport number', data['id_number']),
                ('Mobile number', data['phone'])]


class JoinPasswordForm(forms.Form):
    """Step 2: their password, and the Terms and Conditions and Privacy Policy to accept."""

    password1 = forms.CharField(label='Password', strip=False,
                                widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
                                help_text=password_validation.password_validators_help_text_html())
    password2 = forms.CharField(label='Confirm password', strip=False,
                                widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}))
    accept = forms.BooleanField(error_messages={'required': 'Please accept the Terms and Conditions and Privacy Policy to join.'})
    notices = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, patient, names=('', ''), **kwargs):
        self.patient, self.names = patient, names
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        first, second = cleaned.get('password1'), cleaned.get('password2')
        if first and second and first != second:
            self.add_error('password2', 'The two passwords don’t match.')
        elif first:
            user = get_user_model()(email=self.patient.contact_email, first_name=self.names[0], last_name=self.names[1])
            try:
                password_validation.validate_password(first, user)
            except ValidationError as error:
                self.add_error('password1', error)
        return cleaned

    def password_fields(self):
        return [self['password1'], self['password2']]


# What a patient types into the address themselves: the city and contact number come filled in from their record, so
# they alone don't start one.
TYPED_ADDRESS_FIELDS = ('recipient', 'business', 'street', 'suburb', 'province', 'postal_code', 'instructions')
# The Delivery Address section's hint, by why the address is asked for (James, 10 Dec 2026).
ADDRESS_HINTS = {
    'needed': 'Where we send your parcels. Check it, or add it if it’s missing.',
    'on_file': 'Where we’d send any parcels. Check it, and correct anything that has changed.',
    'optional': 'Optional: leave it blank and add it later on My Profile, or fill it in now.',
}
PARTLY_FILLED = 'Finish your delivery address, or clear what you’ve typed to add it later on My Profile.'


def address_line(values):
    parts = (values.get('business'), values.get('street'), values.get('suburb'), values.get('city'),
             values.get('postal_code'))
    return ', '.join(part for part in parts if part)


@method_decorator(never_cache, name='dispatch')
@method_decorator(sensitive_post_parameters('password1', 'password2'), name='dispatch')
class LegacyJoinView(View):
    """Join the App, from a legacy patient's invite: Check Your Details (step 1), then Choose Your Password (step 2).
    Step 2 carries step 1's answers in the form, and joining checks everything again."""

    http_method_names = ('get', 'post', 'head', 'options')
    template_name = 'portal/legacy_join.html'

    def problem_page(self, request, patient, problem):
        if problem == JOINED:
            messages.info(request, f'You’ve already joined the app. Sign in with {patient.user.email} and your password.')
            return redirect('accounts:login')
        return render(request, 'portal/legacy_join_invalid.html', {
            'expired': problem == 'expired', 'days': INVITE_DAYS, 'support_email': settings.SUPPORT_EMAIL,
        }, status=410 if problem == 'expired' else 404)

    def build(self, patient, data=None):
        from care.intake import notice_fingerprint, practice_notices

        self.documents = practice_notices(patient.company)
        details = JoinDetailsForm(data, initial={name: getattr(patient, name) for name in JoinDetailsForm.base_fields},
                                  label_suffix='')
        address = address_for(patient)
        self.address_state = 'needed' if address_required(patient) else 'on_file' if address is not None else 'optional'
        # An optional address the patient started is checked like any other, so a partly filled one is never dropped.
        self.address_started = data is not None and any((data.get(f'address-{name}') or '').strip()
                                                        for name in TYPED_ADDRESS_FIELDS)
        self.address_required = self.address_state != 'optional' or self.address_started
        address_form = DeliveryAddressForm(data, prefix='address', instance_address=address, patient=patient,
                                           for_patient=True, label_suffix='')
        if not self.address_required:
            for field in address_form.fields.values():
                field.required = False
        names = (data.get('first_name', ''), data.get('last_name', '')) if data is not None else ('', '')
        password = JoinPasswordForm(data if data is not None and data.get('step') == 'join' else None, patient=patient,
                                    names=names, initial={'notices': notice_fingerprint(self.documents)}, label_suffix='')
        return details, address_form, password

    def display(self, request, patient, step, details, address_form, password, status=200):
        context = {'patient': patient, 'step': step, 'details_form': details, 'address_form': address_form,
                   'password_form': password, 'documents': self.documents,
                   'address_hint': ADDRESS_HINTS[self.address_state], 'days': INVITE_DAYS,
                   'support_email': settings.SUPPORT_EMAIL}
        if step == PASSWORD_STEP:
            context['summary'] = details.summary()
            context['address_summary'] = address_line(address_form.address()) if self.address_required else ''
        return render(request, self.template_name, context, status=status)

    def get(self, request, patient_id, token):
        patient, problem = patient_from_invite(patient_id, token)
        if problem:
            return self.problem_page(request, patient, problem)
        return self.display(request, patient, DETAILS_STEP, *self.build(patient))

    def step_one_valid(self, patient, details, address_form):
        """Step 1's answers, checked as the practice's own forms check them (care.patient_details, care.addresses), so a
        problem shows on step 1 rather than after the password."""
        from care.addresses import _clean as clean_address
        from care.patient_details import _clean as clean_details

        valid = details.is_valid() & address_form.is_valid()
        if details.is_valid():
            try:
                clean_details(patient.company, patient, details.details(patient))
            except ValidationError as error:
                for name, errors in error.error_dict.items():
                    for item in errors:
                        details.add_error(name if name in details.fields else None, item)
                valid = False
        if address_form.is_valid() and self.address_required:
            try:
                clean_address(address_form.address())
            except ValidationError as error:
                address_form.add_error(None, error)
                valid = False
        if not address_form.is_valid() and self.address_state == 'optional':
            address_form.add_error(None, PARTLY_FILLED)
        return valid

    def post(self, request, patient_id, token):
        patient, problem = patient_from_invite(patient_id, token)
        if problem:
            return self.problem_page(request, patient, problem)
        step = request.POST.get('step')
        details, address_form, password = self.build(patient, request.POST)
        if step == 'back' or not self.step_one_valid(patient, details, address_form):
            return self.display(request, patient, DETAILS_STEP, details, address_form, password,
                                status=200 if step == 'back' else 400)
        if step != 'join':
            return self.display(request, patient, PASSWORD_STEP, details, address_form, password)
        if not password.is_valid():
            return self.display(request, patient, PASSWORD_STEP, details, address_form, password, status=400)
        try:
            user = join_app(patient_id=patient.pk, token=token, details=details.details(patient),
                            address=address_form.address() if self.address_required else None,
                            password=password.cleaned_data['password1'], notices=password.cleaned_data['notices'],
                            request=request)
        except ValidationError as error:
            if hasattr(error, 'error_dict'):  # A detail the practice's own checks refused: back to step 1.
                for name, errors in error.error_dict.items():
                    for item in errors:
                        details.add_error(name if name in details.fields else None, item)
                return self.display(request, patient, DETAILS_STEP, details, address_form, password, status=400)
            password.add_error(None, error)
            return self.display(request, patient, PASSWORD_STEP, details, address_form, password, status=400)
        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        messages.success(request, f'Welcome to the Meridian Health app, {user.first_name}. Next time, sign in '
                                  f'with {user.email} and your password.')
        return redirect('portal:patient-dashboard')
