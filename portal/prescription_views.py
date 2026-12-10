"""Initiate, renew or change a prescription and edit summary data from the patient record Overview."""

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from care.clinical_summary import FIELDS, edit_summary
from care.models import MedicationDose, StartingPlan, TreatmentAuthorization
from care.prescriptions import (
    DEFAULT_WEEKS, WEEK_CHOICES, change_prescription, confirm_prescription, current_prescription, plan_steps,
    prescription_options, renew_prescription, weeks_text,
)
from care.starting_plans import initiate_prescription, offered_plans
from practices.models import Patient

from .record_access import require_record_change
from .views import StaffCompanyRequiredMixin
from .workflow_context import validate_workflow_context


WEEKS = [(str(weeks), weeks_text(weeks)) for weeks in WEEK_CHOICES]


class LengthOrEndDate(forms.Form):
    """How long a prescription runs: weeks (4 to 24), or for a legacy patient an end date the doctor picks (by_date;
    Dr Czech and James, 10 Dec 2026)."""

    weeks = forms.TypedChoiceField(choices=WEEKS, coerce=int, initial=str(DEFAULT_WEEKS), widget=forms.RadioSelect,
                                   required=False)
    ends_on = forms.DateField(required=False, label='Valid until', widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, *args, by_date=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.by_date = by_date

    def clean(self):
        data = super().clean()
        if self.by_date:
            data['weeks'] = None
            if not data.get('ends_on') and 'ends_on' not in self.errors:
                self.add_error('ends_on', 'Choose the date the prescription ends.')
        else:
            data['ends_on'] = None
            if data.get('weeks') in (None, ''):
                self.add_error('weeks', 'Choose how many weeks.')
        return data

    def length(self):
        """weeks= or ends_on= for care.prescriptions."""
        return {'ends_on': self.cleaned_data['ends_on']} if self.by_date else {'weeks': self.cleaned_data['weeks']}


class RenewPrescriptionForm(LengthOrEndDate):
    current = forms.IntegerField(widget=forms.HiddenInput)
    acknowledge_flags = forms.BooleanField(required=False)


class ChangePrescriptionForm(LengthOrEndDate):
    current = forms.IntegerField(required=False, widget=forms.HiddenInput)
    medicine = forms.CharField(max_length=255)
    dose = forms.ModelChoiceField(queryset=MedicationDose.objects.none(), label='Dose')
    reason = forms.CharField(required=False, max_length=500, label='Reason')
    acknowledge_flags = forms.BooleanField(required=False)

    def __init__(self, *args, options, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['dose'].queryset = MedicationDose.objects.filter(
            pk__in=[dose.pk for doses in options.values() for dose in doses]).select_related('pen')

    def clean(self):
        data = super().clean()
        if data.get('dose') and data.get('medicine') and data['dose'].medicine != data['medicine']:
            self.add_error('dose', 'Choose a dose of the selected medicine.')
        return data


class InitiatePrescriptionForm(forms.Form):
    """Initiate prescription: one of the starting plans, and how long the whole prescription runs."""

    current = forms.IntegerField(required=False, widget=forms.HiddenInput)
    plan = forms.ModelChoiceField(queryset=StartingPlan.objects.none(), label='Starting plan',
                                  error_messages={'required': 'Choose a starting plan.'})
    weeks = forms.TypedChoiceField(choices=WEEKS, coerce=int, widget=forms.RadioSelect)
    reason = forms.CharField(required=False, max_length=500, label='Reason')
    acknowledge_flags = forms.BooleanField(required=False)

    def __init__(self, *args, plans, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['plan'].queryset = StartingPlan.objects.filter(pk__in=[plan.pk for plan in plans])


class SummaryEditForm(forms.Form):
    field = forms.ChoiceField(choices=list(FIELDS.items()))
    value = forms.CharField(required=False, max_length=2000, strip=False)


def render_overview(request, view, patient, status=400, **overrides):
    from .patient_workspace import workspace_tab_context

    context = workspace_tab_context(request, view.company, view.membership, patient, 'overview', **overrides)
    return render(request, 'portal/patient_workspace.html', context, status=status)


@method_decorator(never_cache, name='dispatch')
class RecordActionMixin(LoginRequiredMixin, StaffCompanyRequiredMixin):
    http_method_names = ('post',)

    def patient(self, pk):
        patient = get_object_or_404(Patient.objects.for_company(self.company).select_related('user', 'assigned_doctor'),
                                    pk=pk, is_active=True)
        require_record_change(self.membership, self.request.user, patient)
        return patient

    def current(self, patient, value):
        if not value:
            return None
        return TreatmentAuthorization.objects.for_company(self.company).filter(pk=value, patient=patient).first()

    def overview_url(self, patient, anchor):
        from .patient_workspace import workspace_url

        return f'{workspace_url(patient)}#{anchor}'


class PrescriptionRenewView(RecordActionMixin, View):
    def post(self, request, pk):
        # A doctor renews a prescription, and so does the practice's Super Admin, doctor or not (James, 26 Nov 2026).
        if not (self.membership.is_prescriber or self.membership.role == self.membership.Role.SUPER_ADMIN):
            raise PermissionDenied('Only a doctor or the Super Admin can renew a prescription.')
        patient = self.patient(pk)
        form = RenewPrescriptionForm(request.POST, by_date=patient.is_legacy)
        if form.is_valid():
            try:
                validate_workflow_context(request, self.company, 'patient-prescription', patient=patient)
                renewal = renew_prescription(
                    company=self.company, patient=patient, actor=request.user,
                    current=self.current(patient, form.cleaned_data['current']), **form.length(),
                    acknowledge_flags=form.cleaned_data['acknowledge_flags'], request=request,
                )
                messages.success(request, f'Prescription renewed to {renewal.expires_on:%-d %b %Y}. It is written to the clinical log under your name.')
                return redirect(self.overview_url(patient, 'record-prescription'))
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
        return render_overview(request, self, patient, renew_form=form, open_dialog='renew')


class PrescriptionChangeView(RecordActionMixin, View):
    def post(self, request, pk):
        if not self.membership.is_prescriber:
            raise PermissionDenied('Only a doctor can change or create a prescription.')
        patient = self.patient(pk)
        options = prescription_options(self.company, current_prescription(self.company, patient))
        form = ChangePrescriptionForm(request.POST, options=options, by_date=patient.is_legacy)
        if form.is_valid():
            try:
                validate_workflow_context(request, self.company, 'patient-prescription', patient=patient)
                prescription = change_prescription(
                    company=self.company, patient=patient, actor=request.user,
                    current=self.current(patient, form.cleaned_data['current']), dose=form.cleaned_data['dose'],
                    **form.length(), reason=form.cleaned_data['reason'],
                    acknowledge_flags=form.cleaned_data['acknowledge_flags'], request=request,
                )
                messages.success(request, f'Prescription saved: {prescription.product.name} {prescription.max_dose} to '
                                          f'{prescription.expires_on:%-d %b %Y}. It is written to the clinical log under your name.')
                return redirect(self.overview_url(patient, 'record-prescription'))
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
        return render_overview(request, self, patient, change_form=form, open_dialog='change')


class PrescriptionConfirmView(RecordActionMixin, View):
    """The doctor confirms a prescription written too long before the patient started or first paid
    (care.prescriptions.confirm_prescription)."""

    def post(self, request, pk):
        if not self.membership.is_prescriber:
            raise PermissionDenied('Only a doctor can confirm a prescription.')
        patient = self.patient(pk)
        try:
            validate_workflow_context(request, self.company, 'patient-prescription', patient=patient)
            current = self.current(patient, request.POST.get('current'))
            if current is None:
                raise ValidationError('Choose the prescription to confirm.')
            confirm_prescription(company=self.company, patient=patient, actor=request.user, authorization=current,
                                 request=request)
            messages.success(request, 'Prescription confirmed. It now starts today, and this is written to the clinical log.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        return redirect(self.overview_url(patient, 'record-prescription'))


class PrescriptionInitiateView(RecordActionMixin, View):
    def post(self, request, pk):
        if not self.membership.is_prescriber:
            raise PermissionDenied('Only a doctor can initiate a prescription.')
        patient = self.patient(pk)
        form = InitiatePrescriptionForm(request.POST, plans=offered_plans(self.company))
        if form.is_valid():
            try:
                validate_workflow_context(request, self.company, 'patient-prescription', patient=patient)
                first = initiate_prescription(
                    company=self.company, patient=patient, actor=request.user,
                    current=self.current(patient, form.cleaned_data['current']), plan=form.cleaned_data['plan'],
                    weeks=form.cleaned_data['weeks'], reason=form.cleaned_data['reason'],
                    acknowledge_flags=form.cleaned_data['acknowledge_flags'], request=request,
                )
                messages.success(request, f'Prescription initiated to {plan_steps(first).last().expires_on:%-d %b %Y}, starting on '
                                          f'{first.product.name} {first.max_dose}. It is written to the clinical log under your name.')
                return redirect(self.overview_url(patient, 'record-prescription'))
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
        return render_overview(request, self, patient, initiate_form=form, open_dialog='initiate')


class SummaryEditView(RecordActionMixin, View):
    def post(self, request, pk):
        if not self.membership.has_clinical_access:
            raise PermissionDenied('Only a clinician or a Super Admin can edit summary data.')
        patient = self.patient(pk)
        form = SummaryEditForm(request.POST)
        if form.is_valid():
            try:
                validate_workflow_context(request, self.company, 'patient-summary', patient=patient)
                edit_summary(company=self.company, patient=patient, actor=request.user,
                             field=form.cleaned_data['field'], value=form.cleaned_data['value'], request=request)
                return redirect(self.overview_url(patient, 'record-summary'))
            except ValidationError as error:
                for message in error.messages:
                    form.add_error(None, message)
        return render_overview(request, self, patient, summary_error=' '.join(
            message for errors in form.errors.values() for message in errors), summary_error_field=request.POST.get('field', ''))
