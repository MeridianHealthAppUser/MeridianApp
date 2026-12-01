import json
from datetime import datetime, time as time_of_day
from decimal import Decimal
from urllib.parse import urlsplit

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.validators import MaxLengthValidator
from django.db.models import Case, When
from django.utils import timezone
from django.utils.text import slugify

from practices.models import Company, CompanyMembership, Patient

from .models import (
    SCREENING_STEPS, Appointment, ClinicalNote, ClinicalTask, Lead, ScreeningFormVersion, ScreeningQuestion, WeightEntry,
)
from .screening import GENDERS, SEX_LABEL, WANTS_CALL, WANTS_CALL_LABEL
from .tag_forms import TagFieldsMixin
from .widgets import QUARTER_HOUR_CHOICES, QuarterHourDateTimeField, quarter_hour_text


class DecimalCommaField(forms.DecimalField):
    """A measurement typed on a phone, such as a weight: 119,8 or 119.8.

    A phone set to South Africa shows a comma as the keypad's decimal key, and Safari's number box (type=number)
    won't take a comma, so this is a text box that brings up the same keypad (inputmode=decimal) and reads either mark
    (James, 15 Nov 2026). The field's own limits are still checked here."""

    widget = forms.TextInput(attrs={'inputmode': 'decimal'})

    def to_python(self, value):
        if isinstance(value, str):
            value = value.strip().replace(' ', '').replace(',', '.')
        return super().to_python(value)


class CompanyBoundModelForm(forms.ModelForm):
    """A form that never lets a browser provide the tenancy boundary."""

    def __init__(self, *args, company, **kwargs):
        self.company = company
        super().__init__(*args, **kwargs)
        self._server_values = {}
        self._bind_instance(company=company)

    def _bind_instance(self, **values):
        self._server_values.update(values)
        for name, value in values.items():
            setattr(self.instance, name, value)

    def _get_validation_exclusions(self):
        # These fields are intentionally absent from the browser form, but must
        # participate in model validation and multi-column uniqueness checks.
        return super()._get_validation_exclusions() - self._server_values.keys()

    def _post_clean(self):
        self._bind_instance(**self._server_values)
        super()._post_clean()

    def _update_errors(self, errors):
        # Model.clean() can identify an invalid server-owned relationship. A
        # field absent from the form must become a visible non-field error,
        # otherwise ModelForm raises ValueError while displaying validation.
        if hasattr(errors, 'error_dict'):
            mapped = {}
            for field, messages in errors.error_dict.items():
                target = field if field in self.fields else NON_FIELD_ERRORS
                mapped.setdefault(target, []).extend(messages)
            errors = ValidationError(mapped)
        super()._update_errors(errors)


class PatientBoundModelForm(CompanyBoundModelForm):
    """Optionally bind a patient from the URL while checking posted values."""

    def __init__(self, *args, company, patient=None, **kwargs):
        self.patient = patient
        super().__init__(*args, company=company, **kwargs)
        self.fields['patient'].queryset = Patient.objects.filter(company=company, is_active=True)
        if patient is not None:
            self._bind_instance(patient=patient)
            self.fields['patient'].widget = forms.HiddenInput()
            self.fields['patient'].required = False
            self.initial['patient'] = patient.pk

    def clean_patient(self):
        patient = self.cleaned_data['patient']
        if self.patient is not None:
            if patient is not None and patient.pk != self.patient.pk:
                raise ValidationError('This form belongs to a different patient. Reload the patient record and try again.')
            if self.patient.company_id != self.company.pk or not self.patient.is_active:
                raise ValidationError('The patient must be active in the current practice.')
            return self.patient
        return patient


class ClinicalTaskForm(TagFieldsMixin, PatientBoundModelForm):
    class Meta:
        model = ClinicalTask
        fields = ('patient', 'title', 'description', 'assigned_to', 'priority', 'due_at')
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
        }
        field_classes = {'due_at': QuarterHourDateTimeField}

    def __init__(self, *args, company, **kwargs):
        kwargs.setdefault('auto_id', 'task_%s')
        super().__init__(*args, company=company, **kwargs)
        self.fields['assigned_to'].queryset = get_user_model().objects.filter(
            is_active=True,
            company_memberships__company=company,
            company_memberships__is_active=True,
        ).distinct().order_by('first_name', 'last_name', 'email')
        self.fields['assigned_to'].required = False
        self.fields['description'].max_length = 10000
        self.fields['description'].validators.append(MaxLengthValidator(10000))
        self.fields['description'].widget.attrs['maxlength'] = 10000
        self.setup_tag_fields(company, self.instance)

    def clean(self):
        data = super().clean()
        # This compact legacy form creates tasks only; posted workflow state
        # cannot silently mark a newly raised patient task complete.
        data['status'] = ClinicalTask.Status.OPEN
        return data


BOOKING_DURATIONS = (15, 30)


class AppointmentForm(PatientBoundModelForm):
    """Booking: the patient, clinician and type, then a date, a time from the clinician's free quarter hours on it,
    and how long. A single start time (`starts_at`) is still accepted, as older forms send it."""

    duration_minutes = forms.TypedChoiceField(
        label='Duration', coerce=int, initial=15, choices=[(minutes, f'{minutes} minutes') for minutes in BOOKING_DURATIONS],
    )
    date = forms.DateField(label='Date', required=False, widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}))
    time = forms.ChoiceField(label='Time', required=False, choices=[('', 'Choose a time'), *QUARTER_HOUR_CHOICES])

    class Meta:
        model = Appointment
        fields = ('patient', 'clinician', 'appointment_type', 'starts_at', 'duration_minutes', 'video_link')
        widgets = {
            'video_link': forms.URLInput(attrs={'placeholder': 'https://'}),
        }
        field_classes = {'starts_at': QuarterHourDateTimeField}

    def __init__(self, *args, company, **kwargs):
        kwargs.setdefault('auto_id', 'appointment_%s')
        super().__init__(*args, company=company, **kwargs)
        self.fields['clinician'].queryset = get_user_model().objects.filter(
            is_active=True,
            company_memberships__company=company,
            company_memberships__clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
            company_memberships__is_active=True,
        ).distinct().order_by('first_name', 'last_name', 'email')
        # Clinicians by name, with their title; nothing chosen to start with.
        self.fields['clinician'].label_from_instance = lambda person: person.titled_name
        self.fields['clinician'].empty_label = 'Choose a clinician'
        self.fields['patient'].empty_label = 'Choose a patient'
        self.fields['starts_at'].required = False
        self.fields['starts_at'].widget = forms.HiddenInput()
        if not self.instance.pk:
            kind = self.initial.get('appointment_type', Appointment.Type.FOLLOW_UP)
            self.initial.setdefault('duration_minutes', 30 if kind == Appointment.Type.INITIAL else 15)
        starts_at = self.initial.get('starts_at') or self.instance.starts_at
        if starts_at:
            local = timezone.localtime(starts_at) if timezone.is_aware(starts_at) else starts_at
            self.initial.setdefault('date', local.date())
            self.initial.setdefault('time', quarter_hour_text(local))

    def clean_video_link(self):
        link = self.cleaned_data['video_link']
        if link and urlsplit(link).scheme != 'https':
            raise ValidationError('Use an HTTPS link for the video consultation.')
        return link

    def clean(self):
        cleaned = super().clean()
        day, at = cleaned.get('date'), cleaned.get('time')
        if day and at:
            cleaned['starts_at'] = timezone.make_aware(datetime.combine(day, time_of_day.fromisoformat(at)))
        elif day or at or not cleaned.get('starts_at'):
            if not any(name in self.errors for name in ('date', 'time', 'starts_at')):
                self.add_error('time', 'Choose a date and a time.')
            return cleaned
        clinician = cleaned.get('clinician')
        starts_at = cleaned.get('starts_at')
        duration = cleaned.get('duration_minutes')
        if starts_at <= timezone.now():
            self.add_error('starts_at', 'Choose a future appointment time.')
            return cleaned
        if clinician and duration:
            from .scheduling import ensure_clinician_available
            try:
                ensure_clinician_available(
                    company=self.company, clinician=clinician, starts_at=starts_at, duration_minutes=duration,
                    exclude_appointment=self.instance if self.instance.pk else None,
                )
            except ValidationError as error:
                if getattr(error, 'code', None) == 'appointment_overlap':
                    self.add_error('starts_at', 'This clinician already has an appointment during that time.')
                else:
                    self.add_error('starts_at', error)
        # The date and time are now the start; what's left is what booking takes.
        cleaned.pop('date', None)
        cleaned.pop('time', None)
        return cleaned


class ClinicalNoteForm(TagFieldsMixin, CompanyBoundModelForm):
    class Meta:
        model = ClinicalNote
        fields = ('note_type', 'body', 'is_private')
        widgets = {'body': forms.Textarea(attrs={'rows': 5, 'placeholder': 'Add a clinically appropriate note…'})}

    def __init__(self, *args, company, patient, author, **kwargs):
        self.patient = patient
        self.author = author
        super().__init__(*args, company=company, **kwargs)
        self._bind_instance(patient=patient, author=author)
        self.setup_tag_fields(company, self.instance)


class LogNoteForm(CompanyBoundModelForm):
    """Create note on the record's log: one text box. It is a general note ("Note") that clinical staff read."""

    body = forms.CharField(label='Note', max_length=10000, widget=forms.Textarea(attrs={'rows': 6, 'placeholder': 'Write a note…'}))

    class Meta:
        model = ClinicalNote
        fields = ('body',)

    def __init__(self, *args, company, patient, author, **kwargs):
        self.patient = patient
        self.author = author
        super().__init__(*args, company=company, **kwargs)
        self._bind_instance(patient=patient, author=author, note_type=ClinicalNote.NoteType.GENERAL)


class WeightEntryForm(CompanyBoundModelForm):
    weight_kg = DecimalCommaField(label='Weight (kg)', min_value=20, max_value=400, max_digits=5, decimal_places=2)

    class Meta:
        model = WeightEntry
        fields = ('recorded_on', 'weight_kg', 'note')
        widgets = {
            'recorded_on': forms.DateInput(attrs={'type': 'date'}),
            'note': forms.TextInput(attrs={'placeholder': 'Optional note'}),
        }

    def __init__(self, *args, company, patient, recorded_by, **kwargs):
        self.patient = patient
        self.recorded_by = recorded_by
        super().__init__(*args, company=company, **kwargs)
        self._bind_instance(patient=patient, recorded_by=recorded_by)

    def clean_recorded_on(self):
        recorded_on = self.cleaned_data['recorded_on']
        if recorded_on > timezone.localdate():
            raise ValidationError('Choose today or an earlier date.')
        existing = WeightEntry.objects.filter(patient=self.patient, recorded_on=recorded_on)
        if self.instance.pk:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise ValidationError('A weight has already been recorded for this date. Choose a different date.')
        return recorded_on


class PatientMessageForm(forms.Form):
    body = forms.CharField(
        label='Message',
        max_length=5000,
        widget=forms.Textarea(attrs={'rows': 4, 'placeholder': 'Write a message…'}),
    )


class PatientThreadForm(PatientMessageForm):
    subject = forms.CharField(
        label='Subject',
        max_length=255,
        widget=forms.TextInput(attrs={'placeholder': 'What can we help with?'}),
    )

    def __init__(self, *args, patient=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.has_recipients = True
        if patient is None:
            return  # Staff start conversations with themselves in them.
        # Patients write to their assigned clinician by default, a clinician who was assigned to them before,
        # or a practice administrator.
        from .messaging import recipient_choices

        people = recipient_choices(patient)
        ids = [person.pk for person in people]
        notes = {person.pk: person.recipient_note for person in people}
        self.fields['recipient'] = forms.ModelChoiceField(
            label='To', empty_label=None, initial=ids[0] if ids else None, required=False,
            # In the order recipient_choices gives: the assigned clinician, past clinicians, then administrators.
            queryset=get_user_model().objects.filter(pk__in=ids).order_by(
                Case(*[When(pk=pk, then=position) for position, pk in enumerate(ids)])) if ids else get_user_model().objects.none(),
        )
        self.default_recipient = people[0] if people else None
        self.fields['recipient'].label_from_instance = (
            lambda user: f'{user.full_name} ({notes[user.pk]})' if notes.get(user.pk) else user.full_name)
        self.order_fields(['recipient', 'subject', 'body'])
        self.has_recipients = bool(people)

    def clean_recipient(self):
        # Older forms and links post no recipient: they reach the assigned clinician.
        recipient = self.cleaned_data.get('recipient') or self.default_recipient
        if recipient is None:
            raise ValidationError('You can message a clinician once your practice assigns one to you.')
        return recipient


def custom_field_name(key):
    return f'custom_{key}'


# Free text left blank is saved as None (Dr Czech, 30 Nov 2026), and the box says so.
TEXT_NONE = 'None'
TEXT_PLACEHOLDER = 'Type here, or leave blank if none'
FREE_TEXT_TYPES = (ScreeningQuestion.AnswerType.SHORT_TEXT, ScreeningQuestion.AnswerType.LONG_TEXT)
CHOICE_TYPES = (ScreeningQuestion.AnswerType.YES_NO, ScreeningQuestion.AnswerType.YES_NO_UNSURE,
                ScreeningQuestion.AnswerType.SINGLE, ScreeningQuestion.AnswerType.MULTIPLE)


def none_if_blank(value):
    return value if isinstance(value, str) and value.strip() else TEXT_NONE


class EligibilityQuestionnaireForm(forms.Form):
    """A practice-linked enquiry. This form never creates a login or patient.

    Built from a ScreeningFormVersion: locked fields stay in code, core questions take their label, help text and
    answers from the version, and custom questions become `custom_<key>` fields. Asked in steps (Dr Czech,
    30 Nov 2026): `steps` lists each step's number, title and the version's questions on it, and
    portal/questionnaire.html puts the locked fields in theirs. `version` is keyword-only and may be None only where no
    practice exists; the form then keeps its code labels, adds no custom fields, and its steps hold no questions.
    """

    practice = forms.ModelChoiceField(queryset=Company.objects.none(), label='Practice', empty_label='Choose a practice')
    submission_token = forms.CharField(widget=forms.HiddenInput, max_length=8000)
    # Autofill and the right phone keyboard for each answer: most people fill this in on a phone.
    first_name = forms.CharField(max_length=150, label='First name', widget=forms.TextInput(attrs={'autocomplete': 'given-name'}))
    last_name = forms.CharField(max_length=150, label='Last name', widget=forms.TextInput(attrs={'autocomplete': 'family-name'}))
    email = forms.EmailField(label='Email', widget=forms.EmailInput(attrs={'autocomplete': 'email'}))
    phone = forms.CharField(max_length=32, label='Contact number', widget=forms.TextInput(attrs={'type': 'tel', 'autocomplete': 'tel'}))
    id_number = forms.CharField(max_length=32, label='ID or passport number',
                                widget=forms.TextInput(attrs={'autocomplete': 'off', 'autocapitalize': 'characters', 'spellcheck': 'false'}))
    # Age answers Are you 18 or older? (adult), and Sex took Title's place (Dr Czech, 30 Nov 2026; asked as Gender until
    # 1 Dec 2026, so the answer keeps that key).
    age = forms.IntegerField(label='Age', min_value=1, max_value=120,
                             widget=forms.TextInput(attrs={'inputmode': 'numeric', 'autocomplete': 'off', 'maxlength': '3'}))
    # As on the Meridian website (1 Dec 2026). The patient's clinical summary starts with it (care.clinical_summary),
    # within the summary's own limits.
    goal_weight_kg = DecimalCommaField(label='Goal weight (kg)', min_value=40, max_value=250, decimal_places=1, max_digits=5,
                                       widget=forms.TextInput(attrs={'inputmode': 'decimal', 'autocomplete': 'off', 'placeholder': 'e.g. 75'}))
    gender = forms.ChoiceField(label=SEX_LABEL, choices=GENDERS, widget=forms.RadioSelect)
    weight_kg = DecimalCommaField(label='Current weight (kg)', min_value=25, max_value=400, decimal_places=1, max_digits=6,
                                  widget=forms.TextInput(attrs={'inputmode': 'decimal', 'placeholder': 'Insert digits only'}))
    height_cm = DecimalCommaField(label='Height (cm)', min_value=80, max_value=260, decimal_places=1, max_digits=5,
                                  widget=forms.TextInput(attrs={'inputmode': 'decimal', 'placeholder': 'e.g. 174'}))
    adult = forms.ChoiceField(label='Are you 18 or older?', choices=(('yes', 'Yes'), ('no', 'No')), required=False)
    weight_related_condition = forms.ChoiceField(
        label='Do you have a weight-related condition?', choices=(('yes', 'Yes'), ('no', 'No')), widget=forms.RadioSelect,
        help_text='High blood pressure, type 2 diabetes, sleep apnoea, fatty liver, high cholesterol.',
    )
    pregnancy = forms.ChoiceField(
        label='Are you pregnant, breastfeeding, or planning a pregnancy within a year?',
        choices=(('yes', 'Yes'), ('no', 'No')), widget=forms.RadioSelect,
    )
    thyroid_history = forms.ChoiceField(
        label='Any personal or family history of medullary thyroid cancer or MEN2?',
        choices=(('yes', 'Yes'), ('no', 'No'), ('unsure', 'Not sure')), widget=forms.RadioSelect,
    )
    pancreatitis = forms.ChoiceField(label='Have you ever had pancreatitis?', choices=(('yes', 'Yes'), ('no', 'No')), widget=forms.RadioSelect)
    health_context = forms.CharField(
        label='Chronic medication and allergies',
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={'rows': 3}),
        strip=False,
    )
    # Optional: Yes please puts them on the practice's Please call list (care.followups.request_callback).
    wants_call = forms.ChoiceField(label=WANTS_CALL_LABEL, required=False, choices=WANTS_CALL, widget=forms.RadioSelect)
    # Optional; Insights counts the sources of bookings from it (Dr Czech, Nov 2026).
    heard_from = forms.MultipleChoiceField(label='How did you hear about us?', required=False, choices=Lead.HEARD_FROM,
                                           widget=forms.CheckboxSelectMultiple)
    service_consent = forms.BooleanField(label='I accept the Terms and Conditions and the Privacy Policy.')

    def __init__(self, data=None, *args, version, bound_practice=None, **kwargs):
        from practices.tenancy import enabled_companies, multi_practice_enabled

        self.bound_practice = bound_practice
        self.version = version
        kwargs.setdefault('label_suffix', '')  # labels without a colon, as the questions read
        super().__init__(data, *args, **kwargs)
        self.screening_items = []
        self.fixed_items = {}
        self.age_fails = False
        self.bmi_rules = {}
        if version is not None:
            self._build_from_version(version)
        self.steps = self._steps()
        self.fields['practice'].queryset = enabled_companies().order_by('name')
        if not multi_practice_enabled():
            self.fields['practice'].widget = forms.HiddenInput()
            self.initial.setdefault('practice', self.fields['practice'].queryset.values_list('pk', flat=True).first())
        if bound_practice:
            self.initial['practice'] = bound_practice.pk
            self.fields['practice'].queryset = self.fields['practice'].queryset.filter(pk=bound_practice.pk)

    def _build_from_version(self, version):
        from .screening import (
            CORE_KEYS, FIXED_CORE_KEYS, FROM_AGE_KEY, KEPT_CORE_KEYS, fail_values, movable_questions, option_outcome,
            pass_fail, questions_by_key)

        questions = questions_by_key(version)
        for key in CORE_KEYS:
            if key not in questions and key not in KEPT_CORE_KEYS:
                del self.fields[key]  # removed in Screening Setup (1 Dec 2026): not asked, not answered
            elif key in questions:  # self.fields holds per-form copies, so the class-level fields stay untouched
                field = self.fields[key]
                field.label = questions[key].label
                field.help_text = questions[key].help_text
                if key in FIXED_CORE_KEYS:
                    # How did you hear about us? is required when the version says so (1 Dec 2026, as on the website).
                    field.required = questions[key].required
                    continue
                if not questions[key].options:
                    continue
                # A core question's answers come from the version, which may ask fewer of them (Yes or No only).
                field.choices = [(o['value'], o.get('label', o['value'])) for o in questions[key].options]
        movable = movable_questions(version)
        for question in movable:
            if question.tier == ScreeningQuestion.Tier.CUSTOM:
                self.fields[custom_field_name(question.key)] = self._custom_field(question)
            field = self.fields[question.key if question.tier == ScreeningQuestion.Tier.CORE else custom_field_name(question.key)]
            if question.answer_type in FREE_TEXT_TYPES and not question.required:
                field.widget.attrs['placeholder'] = TEXT_PLACEHOLDER
            # The answers that fail: the form stops on the step (static/js/questionnaire.js); the server checks again.
            question.fail_values = ' '.join(fail_values(question)) if question.answer_type in CHOICE_TYPES else ''
        if FROM_AGE_KEY in questions:
            self.age_fails = any(o.get('value') == 'no' and option_outcome(o) != ScreeningFormVersion.Outcome.CONTINUE
                                 for o in questions[FROM_AGE_KEY].options)
        # The BMI rules, for the form to stop on the step that fails them (as text: no locale formatting).
        self.bmi_rules = {
            'minimum': str(version.bmi_minimum), 'condition_below': str(version.bmi_condition_below),
            'below_fails': pass_fail(version.bmi_below_outcome) != ScreeningFormVersion.Outcome.CONTINUE,
            'condition_fails': pass_fail(version.bmi_condition_outcome) != ScreeningFormVersion.Outcome.CONTINUE,
        }
        self.screening_items = [
            (q, self[q.key if q.tier == ScreeningQuestion.Tier.CORE else custom_field_name(q.key)])
            for q in movable if q.key != FROM_AGE_KEY]
        self.fixed_items = {key: (questions[key], self[key]) for key in FIXED_CORE_KEYS if key in questions}

    def _steps(self):
        """Each step with the version's questions on it, in order; How did you hear about us? ends the last one."""
        from .screening import LAST_STEP

        by_step = {}
        for question, field in self.screening_items:
            by_step.setdefault(question.step, []).append((question, field))
        steps = [{'number': number, 'title': title, 'items': by_step.get(number, []), 'last': number == LAST_STEP}
                 for number, title in SCREENING_STEPS]
        for step in steps:
            step['heading_id'] = f'screening-step-{step["number"]}-heading'
        return steps

    @staticmethod
    def _custom_field(question):
        Type = ScreeningQuestion.AnswerType
        common = {'label': question.label, 'help_text': question.help_text, 'required': question.required}
        choices = [(option['value'], option['label']) for option in question.options]
        kind = question.answer_type
        if kind in (Type.YES_NO, Type.YES_NO_UNSURE, Type.SINGLE):
            return forms.ChoiceField(choices=choices, widget=forms.RadioSelect, **common)
        if kind == Type.MULTIPLE:
            return forms.MultipleChoiceField(choices=choices, widget=forms.CheckboxSelectMultiple, **common)
        if kind == Type.LONG_TEXT:
            return forms.CharField(max_length=2000, widget=forms.Textarea(attrs={'rows': 3}), strip=False, **common)
        if kind == Type.NUMBER:
            return DecimalCommaField(min_value=question.number_min, max_value=question.number_max,
                                      max_digits=10, decimal_places=2, **common)
        return forms.CharField(max_length=200, **common)

    def clean_practice(self):
        practice = self.cleaned_data['practice']
        if self.bound_practice and practice.pk != self.bound_practice.pk:
            raise ValidationError('This enquiry belongs to a different practice. Start a new questionnaire to choose another practice.')
        return practice

    def clean_email(self):
        return self.cleaned_data['email'].lower()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('age') is not None:
            cleaned['adult'] = 'yes' if cleaned['age'] >= 18 else 'no'
        return cleaned

    def _custom_answers(self):
        answers = {}
        for question in self.version.questions.filter(tier=ScreeningQuestion.Tier.CUSTOM) if self.version else ():
            value = self.cleaned_data.get(custom_field_name(question.key))
            if question.answer_type == ScreeningQuestion.AnswerType.MULTIPLE:
                answers[question.key] = list(value or [])
            elif question.answer_type in FREE_TEXT_TYPES:
                answers[question.key] = none_if_blank(value)
            else:
                answers[question.key] = '' if value is None else format(value, 'f') if isinstance(value, Decimal) else str(value)
        return answers

    def cleaned_answers(self):
        data = self.cleaned_data
        height_m = data['height_cm'] / 100
        bmi = (data['weight_kg'] / (height_m * height_m)).quantize(Decimal('0.01'))
        answers = {
            'gender': data['gender'],
            'age': data['age'],
            'goal_weight_kg': str(data['goal_weight_kg']),
            'adult': data['adult'],
        }
        # The built-in questions this version asks: one removed in Screening Setup has no field and no answer.
        for key in ('weight_related_condition', 'pregnancy', 'thyroid_history', 'pancreatitis'):
            if key in self.fields:
                answers[key] = data[key]
        answers.update({
            'height_cm': str(data['height_cm']),
            'weight_kg': str(data['weight_kg']),
        })
        if 'health_context' in self.fields:
            answers['health_context'] = none_if_blank(data['health_context'])
        return {
            **answers,
            'wants_call': data.get('wants_call') or '',
            'heard_from': data.get('heard_from') or [],
            'service_consent': True,
            'telehealth_consent': True,
            'bmi': str(bmi),
            'custom': self._custom_answers(),
        }


def clean_outcome(item, label):
    """An answer's outcome, pass (continue) or fail (decline), and the reason staff see with the answers, needed when it
    fails. A review, or the old flag: true, fails (Dr Czech, 30 Nov 2026)."""
    from .screening import pass_fail

    outcome = item.get('outcome')
    if outcome not in ScreeningFormVersion.Outcome.values:
        if outcome not in (None, ''):
            raise ValidationError(f'Choose what “{label}” leads to.')
        outcome = ScreeningFormVersion.Outcome.REVIEW if item.get('flag') else ScreeningFormVersion.Outcome.CONTINUE
    outcome = pass_fail(outcome)
    reason = str(item.get('reason') or '').strip() if outcome != ScreeningFormVersion.Outcome.CONTINUE else ''
    if outcome != ScreeningFormVersion.Outcome.CONTINUE and not reason:
        raise ValidationError(f'Give the reason for “{label}”.')
    if len(reason) > 300:
        raise ValidationError('A reason can be at most 300 characters.')
    return outcome, reason


class ScreeningQuestionForm(forms.Form):
    """Validates one custom screening question. `options` is a JSON list of {value?, label, outcome, reason}.

    Pass `question=` (the existing row) so option values that already exist are kept when an answer is renamed."""

    CUSTOM_TYPES = [(v, l) for v, l in ScreeningQuestion.AnswerType.choices if v != ScreeningQuestion.AnswerType.YES_NO_UNSURE]
    answer_type = forms.ChoiceField(choices=CUSTOM_TYPES)
    label = forms.CharField(max_length=300)
    help_text = forms.CharField(max_length=500, required=False)
    required = forms.BooleanField(required=False)
    options = forms.CharField(required=False)
    number_min = forms.DecimalField(required=False, max_digits=10, decimal_places=2)
    number_max = forms.DecimalField(required=False, max_digits=10, decimal_places=2)
    # The form step it is asked on; left out, it stays where it is.
    step = forms.TypedChoiceField(choices=SCREENING_STEPS, coerce=int, required=False, empty_value=None)

    def __init__(self, *args, question=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.existing_values = {o['value'] for o in (question.options if question is not None else [])
                                if isinstance(o, dict) and o.get('value')}

    def clean_label(self):
        return self.cleaned_data['label'].strip()

    def _parse_options(self):
        raw = self.cleaned_data.get('options') or '[]'
        try:
            items = json.loads(raw)
        except ValueError:
            raise ValidationError('The answers could not be read. Reload the page and try again.')
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise ValidationError('The answers could not be read. Reload the page and try again.')
        return items

    def _clean_item(self, item):
        label = str(item.get('label') or '').strip()
        if not label:
            raise ValidationError('Every answer needs a label.')
        if len(label) > 120:
            raise ValidationError('An answer label can be at most 120 characters.')
        outcome, reason = clean_outcome(item, label)
        return {'label': label, 'outcome': outcome, 'reason': reason}

    def clean(self):
        cleaned = super().clean()
        answer_type = cleaned.get('answer_type')
        if answer_type is None:
            return cleaned
        Type = ScreeningQuestion.AnswerType
        try:
            items = self._parse_options()
            if answer_type == Type.YES_NO:
                by_value = {i.get('value'): i for i in items}
                options = []
                for value, default in (('yes', 'Yes'), ('no', 'No')):
                    item = {**by_value.get(value, {})}
                    item['label'] = item.get('label') or default
                    options.append({'value': value, **self._clean_item(item)})
            elif answer_type in (Type.SINGLE, Type.MULTIPLE):
                if not 2 <= len(items) <= 12:
                    raise ValidationError('Choice questions need 2 to 12 answers.')
                options = [self._clean_item(i) for i in items]
                taken = {i['value'] for i in items if i.get('value') and i['value'] in self.existing_values}
                for source, option in zip(items, options):
                    if source.get('value') in self.existing_values:
                        option['value'] = source['value']
                        continue
                    base = slugify(option['label'])[:50] or 'option'
                    value, n = base, 2
                    while value in taken:
                        value, n = f'{base}-{n}', n + 1
                    taken.add(value)
                    option['value'] = value
                options = [{'value': o['value'], 'label': o['label'], 'outcome': o['outcome'], 'reason': o['reason']} for o in options]
                if len({o['value'] for o in options}) != len(options):
                    raise ValidationError('Each answer needs a different value.')
            else:
                options = []
        except ValidationError as error:
            self.add_error('options', error)
            options = []
        cleaned['options'] = options
        if answer_type != Type.NUMBER:
            cleaned['number_min'] = cleaned['number_max'] = None
        elif cleaned.get('number_min') is not None and cleaned.get('number_max') is not None \
                and cleaned['number_min'] > cleaned['number_max']:
            self.add_error('number_max', 'The maximum must not be below the minimum.')
        return cleaned
