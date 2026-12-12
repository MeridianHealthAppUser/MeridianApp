"""Company-scoped clinical, pharmacy, finance, and audit records.

Every operational record inherits the protected company key so querying data from
one practice cannot accidentally return data from another practice.
"""

import secrets
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from practices.models import CompanyMembership, CompanyScopedModel, CompanyScopedQuerySet, Patient
from .emails import validate_email_list


# South Africa's provinces, as delivery and collection addresses give them.
PROVINCES = (
    ('EC', 'Eastern Cape'), ('FS', 'Free State'), ('GP', 'Gauteng'), ('KZN', 'KwaZulu-Natal'), ('LP', 'Limpopo'),
    ('MP', 'Mpumalanga'), ('NC', 'Northern Cape'), ('NW', 'North West'), ('WC', 'Western Cape'),
)


class PatientCompanyScopedModel(CompanyScopedModel):
    """Base for records owned by a single patient in a single practice."""

    patient = models.ForeignKey(
        Patient,
        on_delete=models.PROTECT,
        related_name='%(app_label)s_%(class)s_records',
    )

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        if self.patient_id and self.company_id and self.patient.company_id != self.company_id:
            raise ValidationError({'patient': 'The patient must belong to the same company as this record.'})


class PracticeSettings(CompanyScopedModel):
    """Operational defaults that belong to one practice, never to a user."""

    class Weekday(models.IntegerChoices):
        MONDAY = 0, 'Monday'
        TUESDAY = 1, 'Tuesday'
        WEDNESDAY = 2, 'Wednesday'
        THURSDAY = 3, 'Thursday'
        FRIDAY = 4, 'Friday'
        SATURDAY = 5, 'Saturday'
        SUNDAY = 6, 'Sunday'

    initial_consult_fee = models.DecimalField(max_digits=10, decimal_places=2, default=630)
    # Treatment prices and how often parcels go out belong to each dose in the catalogue (MedicationDose). There is no
    # practice-wide review interval: each prescription carries its own (TreatmentAuthorization.review_interval_days);
    # the unused practice default and the category planning rules were removed on 11 Dec 2026 (James).
    # The day of the week parcels go out. Pens are ordered for the week's parcels before it.
    shipping_weekday = models.PositiveSmallIntegerField('Parcels go out on', choices=Weekday.choices, default=Weekday.TUESDAY)
    # Pens are ordered for a shipping day at the order cut-off before it (Dr Czech, 26 Nov 2026: Monday 15:00 for
    # Tuesday parcels). A payment received by then has its parcel that shipping day; one received later, the shipping
    # day after, and the parcels and payments after it move a week too (care.parcels.first_shipping_day). Repeat
    # payments are taken a week before each parcel, with a retry on the cut-off day (care.billing).
    order_cutoff_weekday = models.PositiveSmallIntegerField(
        'Order cut-off', choices=Weekday.choices, default=Weekday.MONDAY,
        help_text='Payments received by then go out on the next shipping day. Later ones go out a week later, and so '
                  'does everything after them.',
    )
    order_cutoff_time = models.TimeField('Order cut-off time', default=time(15, 0))
    payment_grace_days = models.PositiveSmallIntegerField(default=7)
    support_email = models.EmailField(blank=True)
    timezone_name = models.CharField(max_length=64, default='Africa/Johannesburg')
    # Off by default: access is governed by permissions, and every change is logged regardless.
    store_view_log = models.BooleanField(
        'Store view log on database', default=False,
        help_text='Also record when people view, download or export records. Stored for the practice audit only and never shown in the app.',
    )
    # Billing (care.billing). A parcel is locked for its week only once what it is for has been paid.
    require_payment = models.BooleanField(
        'Parcels need payment before they go out', default=True,
        help_text='Check and lock week holds back any parcel whose subscription payment or order is not paid.',
    )
    payment_retry_days = models.CharField(
        'Retry a failed payment after', max_length=40, default='3,7',
        help_text='Days after the payment date, separated by commas. After the last retry the payment goes to the failure queue.',
    )

    class NewDebitOrder(models.TextChoices):
        HIGHER = 'higher', 'Only when the amount goes above what the patient approved'
        ANY_CHANGE = 'any', 'Whenever the prescription or its price changes'

    # When a prescription or price change asks the patient to confirm their card again (care.billing.review_mandates).
    # Only when the amount goes up, by default (22 Nov 2026): a dose change at the same or a lower price carries on
    # charging the card the patient already saved.
    new_debit_order = models.CharField('Ask patients to confirm their card again', max_length=10,
                                       choices=NewDebitOrder.choices, default=NewDebitOrder.HIGHER)
    # Weekly shipping and Dispatch history (care.operations) for doctors as well as administrators. Off by default:
    # shipping is administrative work for practice administrators and Super Admins.
    doctors_ship = models.BooleanField(
        'Doctors can set up and ship parcels', default=False,
        help_text='Weekly shipping and Dispatch history for doctors: marking parcels ready, checking payment, locking the '
                  'week, booking The Courier Guy and recording the collection.',
    )
    # The Courier Guy (care.courier): where parcels are collected and the parcel the practice usually sends.
    collection_business = models.CharField('Business name', max_length=150, blank=True)
    collection_street = models.CharField('Street address', max_length=200, blank=True)
    collection_suburb = models.CharField('Suburb', max_length=120, blank=True)
    collection_city = models.CharField('City', max_length=120, blank=True)
    collection_province = models.CharField('Province', max_length=3, blank=True, choices=PROVINCES)
    collection_postal_code = models.CharField('Postal code', max_length=10, blank=True)
    collection_contact = models.CharField('Contact name', max_length=150, blank=True)
    collection_phone = models.CharField('Contact number', max_length=32, blank=True)
    collection_email = models.EmailField('Contact email', blank=True)
    courier_service_level = models.CharField(
        'Service level', max_length=20, default='ECO',
        help_text='Only used when the app books waybills with The Courier Guy. Use a service code from your Courier '
                  'Guy account. Parcels booked in their portal get their service level there.',
    )
    parcel_length_cm = models.PositiveSmallIntegerField('Parcel length (cm)', default=30)
    parcel_width_cm = models.PositiveSmallIntegerField('Parcel width (cm)', default=20)
    parcel_height_cm = models.PositiveSmallIntegerField('Parcel height (cm)', default=15)
    parcel_weight_kg = models.DecimalField('Parcel weight (kg)', max_digits=5, decimal_places=2, default=Decimal('2.00'))
    # Purchase orders (care.purchasing): printed as Bill to. Ship to is the courier collection address above.
    po_bill_to_name = models.CharField('Bill to (name of entity)', max_length=150, blank=True)
    po_billing_street = models.CharField('Billing street address', max_length=200, blank=True)
    po_billing_suburb = models.CharField('Billing suburb', max_length=120, blank=True)
    po_billing_city = models.CharField('Billing city or town', max_length=120, blank=True)
    po_billing_province = models.CharField('Billing province', max_length=3, blank=True, choices=PROVINCES)
    po_billing_postal_code = models.CharField('Billing postal code', max_length=10, blank=True)
    po_vat_number = models.CharField('Practice VAT number', max_length=20, blank=True,
                                     help_text='Leave blank if the practice isn’t VAT-registered.')
    po_pharmacy_number = models.CharField('Dispensing licence number', max_length=20, blank=True)
    po_accounts_email = models.EmailField('Accounts email', blank=True)
    po_doctor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name='+', verbose_name='Doctor named on purchase orders',
                                  help_text='Their name and HPCSA number are printed on every purchase order.')
    po_delivery_instructions = models.CharField('Delivery instructions for suppliers', max_length=300, blank=True)
    # The monthly doctor activity report (care.activity_reports, Dr Czech, Nov 2026): on the 25th, each doctor's
    # consults, messages and blood results reviewed from the 25th of the month before to the 24th, at these rates.
    # One address or several, separated by commas (James, 3 Dec 2026): the report goes to them all in one email.
    activity_report_email = models.CharField(
        'Send the monthly activity report to', max_length=1000, blank=True, validators=[validate_email_list],
        help_text='Each doctor’s activity and payout from the 25th of last month to the 24th, emailed on the 25th to every '
                  'address given (separate them with commas). Leave blank to stop it.',
    )
    activity_rate_initial = models.DecimalField('Per new consult (R)', max_digits=10, decimal_places=2, default=Decimal('300.00'),
                                                validators=[MinValueValidator(Decimal('0'))])
    activity_rate_follow_up = models.DecimalField('Per follow-up consult (R)', max_digits=10, decimal_places=2, default=Decimal('170.00'),
                                                  validators=[MinValueValidator(Decimal('0'))])
    activity_rate_messages = models.DecimalField('Per message answered (R)', max_digits=10, decimal_places=2, default=Decimal('10.00'),
                                                 validators=[MinValueValidator(Decimal('0'))])
    activity_rate_review = models.DecimalField('Per blood result reviewed (R)', max_digits=10, decimal_places=2, default=Decimal('10.00'),
                                               validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company',), name='one_practice_settings_per_company')]

    def po_billing_lines(self):
        """The billing address as a purchase order prints it, a line for each part that is filled in."""
        last = ' '.join(part for part in (self.po_billing_city, self.po_billing_postal_code) if part)
        return [part for part in (self.po_billing_street, self.po_billing_suburb, last) if part]

    def retry_days(self):
        """The retry schedule as whole days, in order: '3,7' is [3, 7]. Anything unreadable is left out."""
        days = []
        for part in (self.payment_retry_days or '').split(','):
            part = part.strip()
            if part.isdigit() and 0 < int(part) <= 60:
                days.append(int(part))
        return sorted(set(days))


class ConsentDocument(CompanyScopedModel):
    """A versioned legal document; historical text is retained for auditability. The Terms and Conditions and the
    Privacy Policy are the two a screening questionnaire is submitted with (Dr Czech, 26 Nov 2026), kept apart from the
    practice's website. Each new version is numbered 1, 2, 3 for its kind and titled as its kind
    (care.privacy.publish_policy_version)."""

    class Kind(models.TextChoices):
        SERVICE = 'service', 'Privacy Policy'
        MARKETING = 'marketing', 'Marketing communications'
        TELEHEALTH = 'telehealth', 'Terms and Conditions'

    # The two a questionnaire is accepted with, as Settings > Policy versions offers them.
    QUESTIONNAIRE_KINDS = (Kind.TELEHEALTH, Kind.SERVICE)

    kind = models.CharField(max_length=16, choices=Kind.choices)
    version = models.CharField(max_length=64)
    title = models.CharField(max_length=255)
    body = models.TextField()
    content_hash = models.CharField(max_length=128, blank=True)
    effective_from = models.DateField(default=timezone.localdate)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'kind', 'version'), name='unique_consent_document_version')]
        ordering = ('kind', '-effective_from')


class Lead(CompanyScopedModel):
    # A submission is an enquiry, not an authentication identity. Nullable for
    # historical/imported leads; the public form always supplies a unique key.
    submission_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class ScreeningStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        CLEARED = 'cleared', 'Cleared for consult'
        REFERRED = 'referred', 'Needs clinician review'
        DECLINED = 'declined', 'Not eligible'

    class Stage(models.TextChoices):
        QUESTIONNAIRE = 'questionnaire', 'Questionnaire'
        BOOKING = 'booking', 'Booking'
        CONSULTATION = 'consultation', 'Consultation'
        CONVERTED = 'converted', 'Converted to patient'
        CLOSED = 'closed', 'Closed'

    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone = models.CharField(max_length=32, blank=True)
    id_number = models.CharField(max_length=32, blank=True)
    bmi = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    screening_status = models.CharField(max_length=16, choices=ScreeningStatus.choices, default=ScreeningStatus.PENDING)
    stage = models.CharField(max_length=20, choices=Stage.choices, default=Stage.QUESTIONNAIRE)
    converted_patient = models.OneToOneField(Patient, null=True, blank=True, on_delete=models.SET_NULL, related_name='source_lead')
    # How did you hear about us? on the screening form (answers['heard_from']), for Insights' sources of bookings.
    # Google (Search Results) added, and every label in Title Case, 29 Nov 2026 (migration 0075 brings the live and draft
    # screening forms' copy up to date).
    HEARD_FROM = (('google_search', 'Google (Search Results)'), ('google', 'Google (Sponsored Link)'),
                  ('ai_overview', 'AI Overview'), ('word_of_mouth', 'Word of Mouth'), ('facebook', 'Facebook'),
                  ('instagram', 'Instagram'))
    # From the unsubscribe link at the foot of a journey email (care.journeys); the enquiry itself is kept.
    emails_unsubscribed_at = models.DateTimeField(null=True, blank=True)
    screening_flagged = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=('company', 'stage', 'screening_status')), models.Index(fields=('company', 'email'))]
        ordering = ('-created_at',)

    def __str__(self):
        return f'{self.first_name} {self.last_name}'

    def clean(self):
        super().clean()
        if self.converted_patient_id and self.company_id and self.converted_patient.company_id != self.company_id:
            raise ValidationError({'converted_patient': 'The patient must belong to the same company as this lead.'})


# The fail message (Dr Czech, 30 Nov 2026), shown on the step that failed; each version keeps its own, editable in
# Screening Setup.
DEFAULT_DECLINE_MESSAGE = (
    'Our Medical Assessment has identified one or more factors that mean medical weight loss may not be safe or suitable '
    'for you right now. However, you are welcome to contact us at support@meridianhealth.co.za with a short summary of '
    'your medical history and your goals, and one of our team will be in touch.')

# The screening form's steps, in order (Dr Czech, 30 Nov 2026). Each question in Screening Setup belongs to one; the
# fixed fields sit in theirs (portal/questionnaire.html). Five since 1 Dec 2026, as on the Meridian website: the
# call-back question shares the last step with How did you hear about us? and the acceptance.
SCREENING_STEPS = ((1, 'Personal Information'), (2, 'Height and Weight'), (3, 'Medical History'),
                   (4, 'Health Questions'), (5, 'Last Step'))


class ScreeningFormVersion(CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PUBLISHED = 'published', 'Published'
        SUPERSEDED = 'superseded', 'Superseded'

    class Outcome(models.TextChoices):
        """What an answer, or a BMI rule, leads to: pass or fail (Dr Czech, 30 Nov 2026). Any fail stops the form. Each
        answer option keeps its own in ScreeningQuestion.options. A doctor's review (28–30 Nov 2026) now counts as a
        fail; older versions keep it as they had it."""
        CONTINUE = 'continue', 'Pass'
        REVIEW = 'review', 'Needs a doctor’s review'
        DECLINE = 'decline', 'Fail'

    number = models.PositiveIntegerField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    based_on = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    published_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    # The BMI rules and the fail (decline) message, edited with the questions in Screening Setup. The defaults are the
    # rules the form had before they could be edited: below 27, or from 27 to below 30 without a weight-related
    # condition, fails (a doctor's review until 30 Nov 2026).
    bmi_minimum = models.DecimalField(max_digits=4, decimal_places=1, default=Decimal('27.0'))
    bmi_below_outcome = models.CharField(max_length=10, choices=Outcome.choices, default=Outcome.DECLINE)
    bmi_condition_below = models.DecimalField(max_digits=4, decimal_places=1, default=Decimal('30.0'))
    bmi_condition_outcome = models.CharField(max_length=10, choices=Outcome.choices, default=Outcome.DECLINE)
    decline_message = models.TextField(max_length=1500, default=DEFAULT_DECLINE_MESSAGE)

    RULE_FIELDS = ('bmi_minimum', 'bmi_below_outcome', 'bmi_condition_below', 'bmi_condition_outcome', 'decline_message')

    class Meta:
        ordering = ('-number',)
        constraints = [
            models.UniqueConstraint(fields=('company', 'number'), name='unique_screening_version_number'),
            models.UniqueConstraint(fields=('company',), condition=models.Q(status='draft'), name='one_screening_draft_per_company'),
            models.UniqueConstraint(fields=('company',), condition=models.Q(status='published'), name='one_live_screening_version_per_company'),
        ]

    def __str__(self):
        return f'Screening form v{self.number} ({self.get_status_display()})'


class ScreeningQuestion(CompanyScopedModel):
    class Tier(models.TextChoices):
        CORE = 'core', 'Core'
        CUSTOM = 'custom', 'Custom'

    class AnswerType(models.TextChoices):
        YES_NO = 'yes_no', 'Yes / No'
        YES_NO_UNSURE = 'yes_no_unsure', 'Yes / No / Not sure'
        SINGLE = 'single', 'One choice'
        MULTIPLE = 'multiple', 'Several choices'
        SHORT_TEXT = 'short_text', 'Short text'
        LONG_TEXT = 'long_text', 'Long text'
        NUMBER = 'number', 'Number'

    version = models.ForeignKey(ScreeningFormVersion, on_delete=models.CASCADE, related_name='questions')
    key = models.SlugField(max_length=60)
    tier = models.CharField(max_length=16, choices=Tier.choices)
    answer_type = models.CharField(max_length=20, choices=AnswerType.choices)
    label = models.CharField(max_length=300)
    help_text = models.CharField(max_length=500, blank=True)
    required = models.BooleanField(default=False)
    options = models.JSONField(default=list, blank=True)
    number_min = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    number_max = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    position = models.PositiveSmallIntegerField()
    # The form step it is asked on (SCREENING_STEPS); within a step, questions follow their position.
    step = models.PositiveSmallIntegerField(choices=SCREENING_STEPS, default=4)

    class Meta:
        ordering = ('position', 'pk')
        constraints = [models.UniqueConstraint(fields=('version', 'key'), name='unique_screening_question_key_per_version')]

    def __str__(self):
        return f'{self.key}: {self.label}'


class ScreeningQuestionnaire(CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SUBMITTED = 'submitted', 'Submitted'
        REVIEWED = 'reviewed', 'Reviewed'

    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name='questionnaires')
    stage = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    answers = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_questionnaires')
    clinical_notes = models.TextField(blank=True)
    form_version = models.ForeignKey(ScreeningFormVersion, null=True, blank=True, on_delete=models.PROTECT, related_name='submissions')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('lead', 'stage'), name='one_questionnaire_stage_per_lead')]
        ordering = ('-created_at',)

    def clean(self):
        super().clean()
        if self.lead_id and self.company_id and self.lead.company_id != self.company_id:
            raise ValidationError({'lead': 'The lead must belong to the same company as this questionnaire.'})


class ConsentRecord(CompanyScopedModel):
    """An acceptance, with a copy of the exact wording accepted (its title, text and SHA-256 fingerprint: Dr Czech,
    26 Nov 2026), as well as the document version it points to."""

    class ConsentType(models.TextChoices):
        SERVICE = 'service', 'Privacy Policy'
        MARKETING = 'marketing', 'Marketing communications'
        TELEHEALTH = 'telehealth', 'Terms and Conditions'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='consent_records')
    lead = models.ForeignKey(Lead, null=True, blank=True, on_delete=models.SET_NULL, related_name='consent_records')
    patient = models.ForeignKey(Patient, null=True, blank=True, on_delete=models.SET_NULL, related_name='consent_records')
    document = models.ForeignKey(ConsentDocument, null=True, blank=True, on_delete=models.PROTECT, related_name='acceptances')
    consent_type = models.CharField(max_length=16, choices=ConsentType.choices)
    document_version = models.CharField(max_length=64)
    document_title = models.CharField(max_length=255, blank=True)
    document_text = models.TextField(blank=True)
    document_hash = models.CharField(max_length=64, blank=True)
    accepted = models.BooleanField(default=False)
    accepted_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=100, default='web')
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'consent_type', 'accepted'))]
        ordering = ('-created_at',)

    def clean(self):
        super().clean()
        for field in ('lead', 'patient', 'document'):
            related = getattr(self, field, None)
            if related and self.company_id and related.company_id != self.company_id:
                raise ValidationError({field: f'The {field} must belong to the same company as this consent.'})


class MedicationProduct(CompanyScopedModel):
    """What the dispensary orders and sends: for a main medicine, a pen (Semaglutide 0.25 mg). What a doctor prescribes
    is a dose (MedicationDose), and several doses can come in the same pen."""

    demo_data_set = models.ForeignKey('practices.DemoDataSet', null=True, blank=True,
                                      on_delete=models.PROTECT, related_name='products')

    class Category(models.TextChoices):
        WEIGHT_MANAGEMENT = 'weight_management', 'Weight management'
        HORMONE = 'hormone', 'Hormone therapy'
        OTHER = 'other', 'Other'

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=24, choices=Category.choices, default=Category.WEIGHT_MANAGEMENT)
    strength = models.CharField(max_length=80, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    starting_awc = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, default=None,
                                        validators=[MinValueValidator(Decimal('0'))])
    lead_time_weeks = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, default=None,
                                          validators=[MinValueValidator(Decimal('0'))])
    safety_stock = models.PositiveIntegerField(null=True, blank=True, default=None)
    allowance = models.CharField(max_length=120, blank=True)
    requires_authorisation = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    requires_cold_chain = models.BooleanField(default=True)
    is_compounded = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'name', 'strength'), name='unique_product_strength_per_company')]
        ordering = ('name', 'strength')

    def __str__(self):
        return ' '.join(part for part in (self.name, self.strength) if part)


class MedicationDose(CompanyScopedModel):
    """A dose a doctor can prescribe, kept in the Pharmacy catalogue by Super Admins: how much of a medicine is taken
    how often, the pen it comes in, how many pens go out how often, and what the patient pays how often. The medicine
    is the pen's name. A medicine's doses are its dose ladder when a doctor changes a prescription.

    Supply is stored as the practice dispenses it, never worked out from the mg in a pen: pens hold more than their
    label (Tirzepatide 7.5 mg weekly comes as a 10 mg pen every 5 weeks)."""

    class Frequency(models.TextChoices):
        WEEKLY = 'weekly', 'Weekly'
        DAILY = 'daily', 'Daily'
        AS_DIRECTED = 'as_directed', 'As directed'

    class Tier(models.TextChoices):
        STANDARD = 'standard', 'Standard'
        STEP_UP = 'step_up', 'Step-up'
        IF_NECESSARY = 'if_necessary', 'Only if necessary'

    pen = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='doses')
    # The mg stays a number: doses are listed lowest first, the record's chart scales its dose bars by it, and the
    # weekly timeline says "up from" or "down from" by it.
    amount_mg = models.DecimalField(max_digits=7, decimal_places=3)
    # How the patient sets the pen for this dose, e.g. "30 clicks" (Dr Czech via James, 11 Dec 2026), shown in brackets
    # after the mg on the weekly timeline and My Treatment: "0.2 mg (30 clicks)". Wording only, read from the catalogue
    # each time, so it stays editable once the dose is prescribed; the prescription's own dose text doesn't carry it.
    dose_note = models.CharField('Note in brackets', max_length=40, blank=True)
    frequency = models.CharField(max_length=16, choices=Frequency.choices, default=Frequency.WEEKLY)
    pens_per_dispatch = models.PositiveSmallIntegerField(default=1)
    dispatch_weeks = models.PositiveSmallIntegerField(default=4)
    # Charged every billing_weeks. Left blank until the practice knows it; a dose without a price can't be prescribed.
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    billing_weeks = models.PositiveSmallIntegerField(default=4)
    tier = models.CharField(max_length=16, choices=Tier.choices, default=Tier.STANDARD)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ('pen__name', 'amount_mg', 'pk')

    def __str__(self):
        return f'{self.medicine} {self.label}'

    @property
    def medicine(self):
        return self.pen.name

    @property
    def amount_text(self):
        """'0.25', '1', '12.5': the amount as a doctor writes it."""
        return f'{Decimal(str(self.amount_mg)).normalize():f}'

    @property
    def amount_display(self):
        """'0.2 mg (30 clicks)', or '0.2 mg' without a note: the amount as the weekly timeline and My Treatment show it."""
        return f'{self.amount_text} mg ({self.dose_note})' if self.dose_note else f'{self.amount_text} mg'

    @property
    def label(self):
        """'0.25 mg weekly': the dose and how often it is taken."""
        return f'{self.amount_text} mg {self.get_frequency_display().lower()}'

    @property
    def dispatch_text(self):
        """'1 × 4 mg pen every 4 weeks'."""
        pens = 'pen' if self.pens_per_dispatch == 1 else 'pens'
        return f'{self.pens_per_dispatch} × {self.pen.strength} {pens} {weeks_phrase(self.dispatch_weeks)}'.replace('  ', ' ')

    @property
    def billing_text(self):
        """'every 4 weeks', for after the price."""
        return weeks_phrase(self.billing_weeks)

    @property
    def is_prescribable(self):
        return self.is_active and self.price is not None and self.pen.is_active

    def clean(self):
        super().clean()
        if self.pen_id and self.company_id and self.pen.company_id != self.company_id:
            raise ValidationError({'pen': 'The pen must belong to the same company as the dose.'})


def weeks_phrase(weeks):
    return 'every week' if weeks == 1 else f'every {weeks} weeks'


class DosePriceChange(CompanyScopedModel):
    """A dose's new price from a date, set on its catalogue page (care.dose_prices). Until that day the dose keeps its
    price; billing periods that start on or after it are billed at the new one. On the day, the daily debit run makes
    it the dose's price (applied_at) and asks patients on the dose to approve their debit order for the new amount."""

    dose = models.ForeignKey(MedicationDose, on_delete=models.CASCADE, related_name='price_changes')
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])
    effective_on = models.DateField()
    # The price it replaced, kept when it takes effect.
    previous_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    applied_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')

    class Meta:
        ordering = ('effective_on', 'pk')
        indexes = [models.Index(fields=('dose', 'effective_on'))]
        constraints = [models.CheckConstraint(condition=models.Q(price__gte=0), name='dose_price_change_nonnegative')]

    def __str__(self):
        return f'{self.dose} R{self.price} from {self.effective_on:%-d %b %Y}'

    @property
    def is_scheduled(self):
        return self.applied_at is None and self.cancelled_at is None

    def clean(self):
        super().clean()
        if self.dose_id and self.company_id and self.dose.company_id != self.company_id:
            raise ValidationError({'dose': 'The dose must belong to the same company as its price change.'})


class TreatmentAuthorization(PatientCompanyScopedModel):
    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        EXPIRED = 'expired', 'Expired'
        PAUSED = 'paused', 'Paused'
        CANCELLED = 'cancelled', 'Cancelled'

    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='authorizations')
    # The catalogue dose a prescription was written for: product is its pen, max_dose its label and
    # quantity_per_cycle its pens per dispatch. Its interval sets the supply cycle. Blank on other authorisations.
    dose = models.ForeignKey(MedicationDose, null=True, blank=True, on_delete=models.PROTECT, related_name='authorizations')
    prescribed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='treatment_authorizations')
    max_dose = models.CharField(max_length=80)
    quantity_per_cycle = models.PositiveSmallIntegerField(default=1)
    starts_on = models.DateField(default=timezone.localdate)
    expires_on = models.DateField()
    review_interval_days = models.PositiveSmallIntegerField(default=180)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    instructions = models.TextField(blank=True)
    # A renewal or change writes a new authorisation and supersedes the one it replaces.
    replaces = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='replacements')
    change_reason = models.CharField(max_length=500, blank=True)
    log_text = models.TextField(blank=True, help_text='The line written to the clinical log when this prescription was made.')
    # Initiate prescription saves a starting plan as one authorisation per step, each with its own strength and
    # dates, so dispensing only allows each month's strength while its step is current. The steps share plan_key.
    plan_key = models.UUIDField(null=True, blank=True, db_index=True)
    plan_step = models.PositiveSmallIntegerField(null=True, blank=True)
    # The doctor must confirm the prescription is still right before the patient starts, or before the first parcel goes
    # out: it was written more than a first payment period before the patient started or first paid
    # (care.prescriptions.confirm_prescription). Kept on a starting plan's first step.
    needs_confirmation = models.BooleanField(default=False)
    # When the course moved its end (care.prescriptions: treatment starting on the first payment, or carrying on after a
    # missed payment), the day it ended as the doctor wrote it and why it moved, for the "moved from" notes. On the
    # first step. Older records only: since 12 Dec 2026 a prescription's end never moves (James).
    ends_as_written = models.DateField(null=True, blank=True)
    moved_because = models.CharField(max_length=120, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', 'status', 'expires_on'))]
        ordering = ('-starts_on',)

    def clean(self):
        super().clean()
        if self.product_id and self.company_id and self.product.company_id != self.company_id:
            raise ValidationError({'product': 'The product must belong to the same company as the authorization.'})
        if self.dose_id and self.product_id and self.dose.pen_id != self.product_id:
            raise ValidationError({'dose': 'The dose must come in the authorised product.'})
        if self.expires_on and self.starts_on and self.expires_on < self.starts_on:
            raise ValidationError({'expires_on': 'The authorization cannot expire before it starts.'})
        if self.prescribed_by_id and self.company_id and not CompanyMembership.objects.filter(
            user_id=self.prescribed_by_id,
            company_id=self.company_id,
            clinician_type__in=CompanyMembership.PRESCRIBER_TYPES,
            is_active=True,
        ).exists():
            raise ValidationError({'prescribed_by': 'Only an active doctor in this practice can prescribe treatment.'})


class StartingPlan(CompanyScopedModel):
    """A standard way to start treatment, offered by Initiate prescription and kept in the Pharmacy catalogue by Super
    Admins: steps of one dose for some weeks each, then a last dose until the prescription ends. The doses can be of
    different medicines, so a plan is known by its name (care.starting_plans)."""

    name = models.CharField(max_length=80)
    then_dose = models.ForeignKey(MedicationDose, on_delete=models.PROTECT, related_name='starting_plans_ending')
    # The doctor picks the prescription's total weeks; this is the choice the dialog starts on.
    default_weeks = models.PositiveSmallIntegerField(default=24)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ('name', 'pk')


class StartingPlanStep(CompanyScopedModel):
    plan = models.ForeignKey(StartingPlan, on_delete=models.CASCADE, related_name='steps')
    position = models.PositiveSmallIntegerField()
    dose = models.ForeignKey(MedicationDose, on_delete=models.PROTECT, related_name='starting_plan_steps')
    weeks = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ('position',)
        constraints = [models.UniqueConstraint(fields=('plan', 'position'), name='unique_starting_plan_step')]


class PatientSubscription(PatientCompanyScopedModel):
    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        PAYMENT_RETRY = 'payment_retry', 'Payment retry'
        PAUSED = 'paused', 'Paused'
        CANCELLED = 'cancelled', 'Cancelled'

    authorization = models.ForeignKey(TreatmentAuthorization, null=True, blank=True, on_delete=models.SET_NULL, related_name='subscriptions')
    plan_name = models.CharField(max_length=255)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    cycle_number = models.PositiveIntegerField(default=1)
    # What the plan costs is the price of the dose in effect (care.treatment.dose_in_effect), so it follows the
    # prescription through a starting plan and any change.
    starts_on = models.DateField(default=timezone.localdate)
    next_debit_on = models.DateField(null=True, blank=True)
    review_due_on = models.DateField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    # Why the patient cancelled: at least one of CANCELLATION_REASONS, and anything they added. One win-back email
    # follows a cancellation (care.treatment.change_subscription_status).
    cancellation_reasons = models.JSONField(default=list, blank=True)
    cancellation_note = models.CharField(max_length=500, blank=True)
    winback_sent_at = models.DateTimeField(null=True, blank=True)

    CANCELLATION_REASONS = (
        ('cost', 'The cost'),
        ('side_effects', 'Side effects'),
        ('slow_results', 'My results are too slow'),
        ('goal_reached', 'I’ve reached my goal'),
        ('break', 'I want a break'),
        ('other', 'Something else'),
    )

    class Meta:
        indexes = [models.Index(fields=('company', 'status', 'next_debit_on'))]
        ordering = ('-created_at',)

    def cancellation_reason_labels(self):
        labels = dict(self.CANCELLATION_REASONS)
        return [labels[reason] for reason in self.cancellation_reasons if reason in labels]

    @property
    def next_payment_on(self):
        """When the card is next charged: None before a card is added, or when the prescription ends before that
        payment's parcel (care.billing.next_payment_on)."""
        from .billing import next_payment_on
        return next_payment_on(self)

    @property
    def prescription_ends_on(self):
        from .billing import prescription_ends_on
        return prescription_ends_on(self)

    def clean(self):
        super().clean()
        if self.authorization_id and self.company_id and self.authorization.company_id != self.company_id:
            raise ValidationError({'authorization': 'The authorization must belong to the same company as the subscription.'})


class SubscriptionDiscount(PatientCompanyScopedModel):
    """An auditable pricing instruction. Paid and submitted payments keep their saved amounts."""
    class Kind(models.TextChoices):
        AMOUNT = 'amount', 'Rand off each payment'
        PERCENT = 'percent', 'Percentage off each payment'

    subscription = models.ForeignKey(PatientSubscription, on_delete=models.PROTECT, related_name='discounts')
    effective_on = models.DateField()
    payment_on = models.DateField(null=True, blank=True, help_text='One due date; blank applies to all unpaid payments from the effective date.')
    target_cycle = models.ForeignKey('SubscriptionCycle', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    kind = models.CharField(max_length=10, choices=Kind.choices)
    value = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ('-pk',)
        constraints = [models.CheckConstraint(condition=models.Q(value__gte=0), name='subscription_discount_nonnegative')]

    def clean(self):
        super().clean()
        if self.subscription_id and (self.subscription.company_id != self.company_id or self.subscription.patient_id != self.patient_id):
            raise ValidationError('The discount must belong to this subscription and patient.')
        if self.kind == self.Kind.PERCENT and self.value > 100:
            raise ValidationError({'value': 'Enter a percentage from 0 to 100.'})
        if self.payment_on and self.payment_on < self.effective_on:
            raise ValidationError('The payment must fall on or after the effective date.')


class SubscriptionCycle(PatientCompanyScopedModel):
    """One billing period of a subscription (care.billing): what is collected for it, when, and whether it was paid.
    Its parcels are the ones planned up to its last day, so a paid cycle is what lets them go out.

    Pending covers a debit not yet collected and one being retried (attempts > 0); Failed is a debit whose retries
    have all failed, in the failure queue until someone pays it or records the payment."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PAID = 'paid', 'Paid'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'

    subscription = models.ForeignKey(PatientSubscription, on_delete=models.PROTECT, related_name='cycles')
    cycle_number = models.PositiveIntegerField()
    starts_on = models.DateField()
    # The last day the cycle pays for. Older cycles from before billing ran have none.
    ends_on = models.DateField(null=True, blank=True)
    due_on = models.DateField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    base_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    discount = models.ForeignKey(SubscriptionDiscount, null=True, blank=True, on_delete=models.PROTECT, related_name='cycles')
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    idempotency_key = models.CharField(max_length=128, blank=True)
    mandate = models.ForeignKey('DebitMandate', null=True, blank=True, on_delete=models.PROTECT, related_name='cycles')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_on = models.DateField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('subscription', 'cycle_number'), name='one_subscription_cycle_number'),
            models.UniqueConstraint(
                fields=('company', 'idempotency_key'),
                condition=~models.Q(idempotency_key=''),
                name='unique_subscription_cycle_idempotency_key',
            ),
        ]
        indexes = [models.Index(fields=('company', 'status', 'due_on'))]
        ordering = ('-starts_on',)

    def clean(self):
        super().clean()
        if self.subscription_id and self.company_id and self.subscription.company_id != self.company_id:
            raise ValidationError({'subscription': 'The subscription must belong to the same company as this cycle.'})
        if self.subscription_id and self.patient_id and self.subscription.patient_id != self.patient_id:
            raise ValidationError({'patient': 'The cycle patient must match the subscription patient.'})


class Invoice(PatientCompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        ISSUED = 'issued', 'Issued'
        PAID = 'paid', 'Paid'
        VOID = 'void', 'Void'

    invoice_number = models.CharField(max_length=80)
    subscription_cycle = models.OneToOneField(
        SubscriptionCycle,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoice',
    )
    issued_on = models.DateField(default=timezone.localdate)
    due_on = models.DateField()
    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    # Who it was issued to, as the patient record had them then (care.billing.billed_to): a later correction to the
    # patient's details doesn't change an invoice already issued.
    billed_to = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'invoice_number'), name='unique_invoice_number_per_company')]
        indexes = [models.Index(fields=('company', 'status', 'due_on'))]
        ordering = ('-issued_on', '-created_at')

    def clean(self):
        super().clean()
        if self.subscription_cycle_id and self.company_id and self.subscription_cycle.company_id != self.company_id:
            raise ValidationError({'subscription_cycle': 'The cycle must belong to the same company as this invoice.'})
        if self.subscription_cycle_id and self.patient_id and self.subscription_cycle.patient_id != self.patient_id:
            raise ValidationError({'patient': 'The invoice patient must match the subscription cycle patient.'})


class InvoiceLine(CompanyScopedModel):
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name='lines')
    description = models.CharField(max_length=255)
    quantity = models.PositiveSmallIntegerField(default=1)
    unit_amount = models.DecimalField(max_digits=10, decimal_places=2)
    line_total = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ('id',)

    def clean(self):
        super().clean()
        if self.invoice_id and self.company_id and self.invoice.company_id != self.company_id:
            raise ValidationError({'invoice': 'The invoice must belong to the same company as this line.'})


class Appointment(PatientCompanyScopedModel):
    # Initial consultations and follow-ups only (Dr Czech, 29 Nov 2026): six-month reviews and ad-hoc appointments
    # became follow-ups (migration 0074).
    class Type(models.TextChoices):
        INITIAL = 'initial', 'Initial consultation'
        FOLLOW_UP = 'follow_up', 'Follow-up'

    class Status(models.TextChoices):
        BOOKED = 'booked', 'Booked'
        COMPLETED = 'completed', 'Completed'
        CANCELLED = 'cancelled', 'Cancelled'
        NO_SHOW = 'no_show', 'No show'

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='appointments')
    appointment_type = models.CharField(max_length=16, choices=Type.choices, default=Type.FOLLOW_UP)
    starts_at = models.DateTimeField()
    duration_minutes = models.PositiveSmallIntegerField(default=15)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.BOOKED)
    video_link = models.URLField(blank=True)
    outcome_notes = models.TextField(blank=True)
    # When the reminder email went (care/notifications.py), or the confirmation if booked within the reminder time.
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    # Why it was cancelled, as the patient sees it. A reason the practice gives is in the patient's cancellation email.
    cancellation_reason = models.CharField(max_length=500, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'clinician', 'starts_at')), models.Index(fields=('company', 'patient', 'starts_at'))]
        ordering = ('starts_at',)

    def clean(self):
        super().clean()
        if self.clinician_id and self.company_id and not CompanyMembership.objects.filter(
            user_id=self.clinician_id,
            company_id=self.company_id,
            clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
            is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})


class LateFollowUpChange(PatientCompanyScopedModel):
    """A follow-up the patient cancelled, or asked to move, less than 24 hours before it (James, 3 Dec 2026). It counts
    as that calendar month's follow-up, as a no-show does: the patient can't book another one themselves that month,
    and another one is charged; staff can still book it, with a warning. Made when a patient cancels on My Appointments,
    or when staff moving the follow-up say the patient asked for it. Cancelling or moving it for the practice doesn't
    count (care/patient_care.py)."""

    class Kind(models.TextChoices):
        CANCELLED = 'cancelled', 'Cancelled by the patient'
        MOVED = 'moved', 'Moved at the patient’s request'

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name='late_changes')
    kind = models.CharField(max_length=16, choices=Kind.choices)
    # When the follow-up was before the change: the month it uses up.
    starts_at = models.DateTimeField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', 'starts_at'))]

    def __str__(self):
        return f'{self.get_kind_display()} under 24 hours: {self.starts_at:%Y-%m-%d %H:%M}'


class AppointmentStartReminder(CompanyScopedModel):
    """A successful 15-minute reminder, separately for each recipient and booked start.

    A later retry sends only the recipient whose email failed. Changing the start
    time makes a new reminder eligible without erasing the earlier delivery.
    """

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name='start_reminders')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    starts_at = models.DateTimeField()
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=('appointment', 'starts_at', 'recipient'), name='one_start_reminder_per_recipient',
        )]


class AvailabilitySlot(CompanyScopedModel):
    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='availability_slots')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    is_booked = models.BooleanField(default=False)
    appointment = models.OneToOneField(Appointment, null=True, blank=True, on_delete=models.SET_NULL, related_name='availability_slot')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'clinician', 'starts_at'), name='unique_clinician_slot_per_company')]
        ordering = ('starts_at',)

    def clean(self):
        super().clean()
        if self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': 'The slot must end after it starts.'})
        if self.appointment_id and self.company_id and self.appointment.company_id != self.company_id:
            raise ValidationError({'appointment': 'The appointment must belong to the same company.'})
        if self.clinician_id and self.company_id and not CompanyMembership.objects.filter(
            user_id=self.clinician_id,
            company_id=self.company_id,
            clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
            is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})


class DoctorWorkingPattern(CompanyScopedModel):
    """A practice-specific standing week ("Regular working hours"), including explicit non-working days.

    A working day has one row per period it's worked, such as Monday 08:00–11:00 and 13:00–16:00; a day not
    worked has a single row with no times. care.availability.save_working_pattern keeps a day's periods apart.
    """

    class Weekday(models.IntegerChoices):
        MONDAY = 0, 'Monday'
        TUESDAY = 1, 'Tuesday'
        WEDNESDAY = 2, 'Wednesday'
        THURSDAY = 3, 'Thursday'
        FRIDAY = 4, 'Friday'
        SATURDAY = 5, 'Saturday'
        SUNDAY = 6, 'Sunday'

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='working_patterns')
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices)
    is_working = models.BooleanField(default=False)
    starts_at = models.TimeField(null=True, blank=True)
    ends_at = models.TimeField(null=True, blank=True)

    class Meta:
        ordering = ('weekday', 'starts_at')
        indexes = [models.Index(fields=('company', 'clinician', 'weekday'), name='doctor_working_day_idx')]
        constraints = [
            models.CheckConstraint(condition=models.Q(weekday__gte=0, weekday__lte=6), name='doctor_working_weekday_range'),
            models.CheckConstraint(
                condition=(
                    models.Q(is_working=False, starts_at__isnull=True, ends_at__isnull=True)
                    | models.Q(is_working=True, starts_at__isnull=False, ends_at__isnull=False, ends_at__gt=models.F('starts_at'))
                ),
                name='doctor_working_hours_valid',
            ),
        ]

    def clean(self):
        super().clean()
        if self.company_id and self.clinician_id and not CompanyMembership.objects.filter(
            company_id=self.company_id, company__is_active=True, user_id=self.clinician_id,
            user__is_active=True, clinician_type__in=CompanyMembership.CLINICIAN_TYPES, is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})
        if self.is_working:
            if not isinstance(self.starts_at, time) or not isinstance(self.ends_at, time):
                raise ValidationError('Set a start and end time for every working day.')
            if self.starts_at.tzinfo is not None or self.ends_at.tzinfo is not None:
                raise ValidationError({
                    field: 'Working hours must be local South Africa times.'
                    for field in ('starts_at', 'ends_at') if getattr(self, field).tzinfo is not None
                })
            if self.ends_at <= self.starts_at:
                raise ValidationError({'ends_at': 'Working hours must end after they start on the same day.'})
        elif self.starts_at is not None or self.ends_at is not None:
            raise ValidationError('Non-working days must not have working hours.')


class DoctorTimeOff(CompanyScopedModel):
    """Private origin-practice record whose blocked time applies everywhere."""

    class Reason(models.TextChoices):
        LEAVE = 'leave', 'Leave'
        SICK = 'sick', 'Sick leave'
        OTHER = 'other', 'Other'

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='time_off_periods')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    # Days off no longer ask for a reason; older records keep the one they were given.
    reason = models.CharField(max_length=16, choices=Reason.choices, blank=True, default='')
    is_active = models.BooleanField(default=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='cancelled_doctor_time_off',
    )

    class Meta:
        ordering = ('starts_at', 'pk')
        indexes = [
            models.Index(fields=('company', 'clinician', 'starts_at')),
            models.Index(fields=('clinician', 'is_active', 'starts_at', 'ends_at')),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F('starts_at')), name='doctor_time_off_positive'),
            models.CheckConstraint(
                condition=models.Q(ends_at__lte=models.F('starts_at') + timedelta(days=366)),
                name='doctor_time_off_max_year',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_active=True, cancelled_at__isnull=True, cancelled_by__isnull=True)
                    | models.Q(is_active=False, cancelled_at__isnull=False)
                ),
                name='doctor_time_off_cancel_state',
            ),
        ]

    def clean(self):
        super().clean()
        if self.company_id and self.clinician_id and not CompanyMembership.objects.filter(
            company_id=self.company_id, company__is_active=True, user_id=self.clinician_id,
            user__is_active=True, clinician_type__in=CompanyMembership.CLINICIAN_TYPES, is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})
        if isinstance(self.starts_at, datetime) and isinstance(self.ends_at, datetime):
            if timezone.is_naive(self.starts_at) or timezone.is_naive(self.ends_at):
                raise ValidationError({
                    field: 'Time off must use timezone-aware start and end times.'
                    for field in ('starts_at', 'ends_at') if timezone.is_naive(getattr(self, field))
                })
            if self.ends_at <= self.starts_at:
                raise ValidationError({'ends_at': 'Time off must end after it starts.'})
            if self.ends_at - self.starts_at > timedelta(days=366):
                raise ValidationError({'ends_at': 'Each time-off period can cover at most 366 days.'})


class DoctorSpecialDay(CompanyScopedModel):
    """Different working hours on one date, replacing the weekly pattern for that date only.

    A day off on the same date still wins. A special day may fall on a normally non-working weekday.
    """

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='special_days')
    date = models.DateField()
    starts_at = models.TimeField()
    ends_at = models.TimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_special_days',
    )

    class Meta:
        ordering = ('date', 'pk')
        constraints = [
            models.UniqueConstraint(fields=('company', 'clinician', 'date'), name='unique_doctor_special_day'),
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F('starts_at')), name='doctor_special_day_hours_valid'),
        ]

    def clean(self):
        super().clean()
        if self.company_id and self.clinician_id and not CompanyMembership.objects.filter(
            company_id=self.company_id, company__is_active=True, user_id=self.clinician_id,
            user__is_active=True, clinician_type__in=CompanyMembership.CLINICIAN_TYPES, is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})
        if isinstance(self.starts_at, time) and isinstance(self.ends_at, time):
            if self.starts_at.tzinfo is not None or self.ends_at.tzinfo is not None:
                raise ValidationError('Special hours must be local South Africa times.')
            if self.ends_at <= self.starts_at:
                raise ValidationError({'ends_at': 'The finish time must be after the start time.'})


class ClinicalEncounter(PatientCompanyScopedModel):
    """The signed clinical result of a consultation, distinct from its booking."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        COMPLETED = 'completed', 'Completed'
        SIGNED = 'signed', 'Signed'

    appointment = models.OneToOneField(Appointment, null=True, blank=True, on_delete=models.SET_NULL, related_name='encounter')
    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='clinical_encounters')
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    occurred_at = models.DateTimeField(default=timezone.now)
    clinical_summary = models.TextField(blank=True)
    signed_at = models.DateTimeField(null=True, blank=True)
    signed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='signed_encounters')
    revision = models.PositiveIntegerField(default=0)
    submission_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    signing_task = models.OneToOneField(
        'ClinicalTask', null=True, blank=True, on_delete=models.PROTECT, related_name='encounter_signing',
    )
    signed_note = models.OneToOneField(
        'ClinicalNote', null=True, blank=True, on_delete=models.PROTECT, related_name='signed_encounter',
    )

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', 'occurred_at')), models.Index(fields=('company', 'clinician', 'status'))]
        ordering = ('-occurred_at',)

    def clean(self):
        super().clean()
        if self.appointment_id and self.company_id and self.appointment.company_id != self.company_id:
            raise ValidationError({'appointment': 'The appointment must belong to the same company.'})
        if self.appointment_id and self.patient_id and self.appointment.patient_id != self.patient_id:
            raise ValidationError({'patient': 'The encounter patient must match the appointment patient.'})
        if self.appointment_id and self.clinician_id and self.appointment.clinician_id != self.clinician_id:
            raise ValidationError({'clinician': 'The encounter clinician must match the appointment clinician.'})
        if self.signing_task_id and (
            self.signing_task.company_id != self.company_id or self.signing_task.patient_id != self.patient_id
        ):
            raise ValidationError({'signing_task': 'The signing task must belong to this patient and practice.'})
        if self.signed_note_id and (
            self.signed_note.company_id != self.company_id or self.signed_note.patient_id != self.patient_id
            or self.signed_note.author_id != self.clinician_id
        ):
            raise ValidationError({'signed_note': 'The signed note must belong to this clinician, patient and practice.'})
        if self.clinician_id and self.company_id and not CompanyMembership.objects.filter(
            user_id=self.clinician_id,
            company_id=self.company_id,
            clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
            is_active=True,
        ).exists():
            raise ValidationError({'clinician': 'The clinician must be active in this practice.'})


class RecordTag(CompanyScopedModel):
    """A practice's free-form labels, independent of workflow status."""

    name = models.CharField(max_length=64)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_record_tags')

    class Meta:
        ordering = ('name', 'pk')
        constraints = [models.UniqueConstraint(Lower('name'), 'company', name='unique_record_tag_name_per_company')]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        self.name = ' '.join(self.name.split())
        if not self.name:
            raise ValidationError({'name': 'Enter a tag name.'})


class TaskTagAssignment(CompanyScopedModel):
    task = models.ForeignKey('ClinicalTask', on_delete=models.CASCADE, related_name='tag_assignments')
    tag = models.ForeignKey(RecordTag, on_delete=models.PROTECT, related_name='task_assignments')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('task', 'tag'), name='unique_task_tag_assignment')]

    def clean(self):
        super().clean()
        if self.task_id and self.company_id and self.task.company_id != self.company_id:
            raise ValidationError({'task': 'The task must belong to the same practice.'})
        if self.tag_id and self.company_id and self.tag.company_id != self.company_id:
            raise ValidationError({'tag': 'The tag must belong to the same practice.'})


class ClinicalNoteTagAssignment(CompanyScopedModel):
    note = models.ForeignKey('ClinicalNote', on_delete=models.CASCADE, related_name='tag_assignments')
    tag = models.ForeignKey(RecordTag, on_delete=models.PROTECT, related_name='note_assignments')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('note', 'tag'), name='unique_clinical_note_tag_assignment')]

    def clean(self):
        super().clean()
        if self.note_id and self.company_id and self.note.company_id != self.company_id:
            raise ValidationError({'note': 'The note must belong to the same practice.'})
        if self.tag_id and self.company_id and self.tag.company_id != self.company_id:
            raise ValidationError({'tag': 'The tag must belong to the same practice.'})


class ClinicalTask(PatientCompanyScopedModel):
    class Priority(models.TextChoices):
        LOW = 'low', 'Low'
        NORMAL = 'normal', 'Normal'
        HIGH = 'high', 'High'
        URGENT = 'urgent', 'Urgent'

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        IN_PROGRESS = 'in_progress', 'In progress'
        DONE = 'done', 'Done'
        CANCELLED = 'cancelled', 'Cancelled'

    patient = models.ForeignKey(Patient, on_delete=models.PROTECT, null=True, blank=True, related_name='care_clinicaltask_records')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_clinical_tasks')
    tags = models.ManyToManyField('RecordTag', through='TaskTagAssignment', related_name='tasks', blank=True)
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='clinical_tasks')
    priority = models.CharField(max_length=12, choices=Priority.choices, default=Priority.NORMAL)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    due_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'assigned_to', 'status', 'due_at')), models.Index(fields=('company', 'patient', 'status'))]
        ordering = ('due_at', '-created_at')

    def mark_done(self):
        self.status = self.Status.DONE
        self.completed_at = timezone.now()
        self.save(update_fields=('status', 'completed_at', 'updated_at'))

    def clean(self):
        super().clean()
        if self.assigned_to_id and self.company_id and not CompanyMembership.objects.filter(
            company_id=self.company_id, user_id=self.assigned_to_id,
            is_active=True, user__is_active=True,
        ).exists():
            raise ValidationError({'assigned_to': 'Choose an active staff member in this practice.'})


class ClinicalNote(PatientCompanyScopedModel):
    class NoteType(models.TextChoices):
        CONSULT = 'consult', 'Consultation note'
        REVIEW = 'review', 'Review note'
        PHONE = 'phone', 'Phone call'
        SYSTEM = 'system', 'System note'
        # Written from the record's log with Create note: just "Note".
        GENERAL = 'general', 'Note'

    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='clinical_notes')
    note_type = models.CharField(max_length=16, choices=NoteType.choices, default=NoteType.CONSULT)
    body = models.TextField()
    is_private = models.BooleanField(default=False)
    tags = models.ManyToManyField('RecordTag', through='ClinicalNoteTagAssignment', related_name='clinical_notes', blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', '-created_at'))]
        ordering = ('-created_at',)


class LabRequest(PatientCompanyScopedModel):
    class Status(models.TextChoices):
        REQUESTED = 'requested', 'Requested'
        # The patient had the tests and marked them Done on My Tasks; the lab doesn't usually send them a report.
        DONE = 'done', 'Done, review pending'
        UPLOADED = 'uploaded', 'Results uploaded'
        REVIEWED = 'reviewed', 'Reviewed'

    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='lab_requests')
    panel_name = models.CharField(max_length=255)
    requested_on = models.DateField(default=timezone.localdate)
    # Required by: tests not done and reviewed a week after it pause the subscription and shipping (care.blood_tests).
    due_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.REQUESTED)
    done_at = models.DateTimeField(null=True, blank=True)
    # When the patient was told, on the Required by date, that their subscription will be paused until it's done.
    due_notice_sent_at = models.DateTimeField(null=True, blank=True)
    result_summary = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_lab_requests')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    submission_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    review_task = models.OneToOneField(
        ClinicalTask, null=True, blank=True, on_delete=models.PROTECT, related_name='lab_review_request',
    )

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', 'status'))]
        ordering = ('-requested_on',)


    def clean(self):
        super().clean()
        if self.requested_by_id and self.company_id and not CompanyMembership.objects.filter(
            company_id=self.company_id, user_id=self.requested_by_id,
            clinician_type__in=CompanyMembership.PRESCRIBER_TYPES, is_active=True, user__is_active=True,
        ).exists():
            raise ValidationError({'requested_by': 'The requesting clinician must be an active doctor in this practice.'})
        if self.review_task_id and (
            self.review_task.company_id != self.company_id or self.review_task.patient_id != self.patient_id
        ):
            raise ValidationError({'review_task': 'The review task must belong to this patient and practice.'})
        if self.reviewed_by_id and self.reviewed_by_id != self.requested_by_id:
            raise ValidationError({'reviewed_by': 'Only the requesting clinician can review these results.'})


class PatientFile(PatientCompanyScopedModel):
    """One private file kept for a patient, such as a PathCare form or an uploaded lab report.

    Read and write it only through care.patient_files. The bytes are in private object storage
    (storage_key) or, where no storage is configured or before they are moved there, in content.
    A file never has a public URL; the app serves it after its own access checks.
    """

    class Kind(models.TextChoices):
        PATHCARE_FORM = 'pathcare_form', 'PathCare request form'
        LAB_RESULT = 'lab_result', 'Lab result report'
        BLOOD_RESULT = 'blood_result', 'Blood result report'

    kind = models.CharField(max_length=32, choices=Kind.choices)
    filename = models.CharField(max_length=160)
    content_type = models.CharField(max_length=100, default='application/pdf')
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    storage_key = models.CharField(max_length=512, blank=True)
    content = models.BinaryField(null=True, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='uploaded_patient_files')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'patient', 'kind'), name='patient_file_lookup_idx')]
        constraints = [
            models.UniqueConstraint(fields=('storage_key',), condition=~models.Q(storage_key=''),
                                    name='unique_patient_file_storage_key'),
            models.CheckConstraint(condition=models.Q(content__isnull=False) | ~models.Q(storage_key=''),
                                   name='patient_file_has_bytes'),
        ]

    def __str__(self):
        return f'{self.get_kind_display()} {self.pk}'


def _check_patient_file(record):
    if record.file_id and (record.file.company_id != record.company_id or record.file.patient_id != record.patient_id):
        raise ValidationError({'file': 'The file must belong to the same patient and practice.'})


class PathCareRequestForm(PatientCompanyScopedModel):
    """A filled, flattened PathCare request form for a blood-test request, as emailed to the patient.

    The stored file is what "View form" and "Resend" serve; it is never regenerated or made public.
    """

    class EmailStatus(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'

    lab_request = models.OneToOneField(LabRequest, on_delete=models.PROTECT, related_name='pathcare_form')
    tests = models.TextField()
    file = models.OneToOneField(PatientFile, on_delete=models.PROTECT, related_name='pathcare_form')
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    email_to = models.EmailField()
    email_status = models.CharField(max_length=16, choices=EmailStatus.choices, default=EmailStatus.QUEUED)
    email_attempts = models.PositiveIntegerField(default=0)
    emailed_at = models.DateTimeField(null=True, blank=True)
    send_count = models.PositiveIntegerField(default=1, help_text='The first send and every resend.')

    class Meta:
        ordering = ('-created_at', '-pk')

    def clean(self):
        super().clean()
        if self.lab_request_id and (
            self.lab_request.company_id != self.company_id or self.lab_request.patient_id != self.patient_id
        ):
            raise ValidationError({'lab_request': 'The form must belong to the request patient and practice.'})
        _check_patient_file(self)


class LabResult(PatientCompanyScopedModel):
    """A single protected PDF report (in file); never exposed through public storage."""

    lab_request = models.OneToOneField(LabRequest, on_delete=models.PROTECT, related_name='result')
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='uploaded_lab_results')
    filename = models.CharField(max_length=160)
    file = models.OneToOneField(PatientFile, on_delete=models.PROTECT, related_name='lab_result')
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)

    class Meta:
        ordering = ('-created_at', 'pk')
        constraints = [
            models.CheckConstraint(condition=models.Q(size__gt=0, size__lte=5 * 1024 * 1024), name='lab_result_size_limit'),
        ]

    def clean(self):
        super().clean()
        if self.lab_request_id and (
            self.lab_request.company_id != self.company_id or self.lab_request.patient_id != self.patient_id
        ):
            raise ValidationError({'lab_request': 'The result must belong to the request patient and practice.'})
        _check_patient_file(self)


class BloodResult(PatientCompanyScopedModel):
    """A blood result a clinician recorded by hand on the Blood results tab, usually from a lab other than
    PathCare (PathCare results are mostly read on the PathCare portal). The lab's PDF may be attached."""

    taken_on = models.DateField()
    lab_name = models.CharField(max_length=120)
    results = models.TextField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='recorded_blood_results')
    file = models.OneToOneField(PatientFile, null=True, blank=True, on_delete=models.PROTECT, related_name='blood_result')

    class Meta:
        ordering = ('-taken_on', '-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'patient', 'taken_on'), name='blood_result_lookup_idx')]

    def clean(self):
        super().clean()
        _check_patient_file(self)


class WeightEntry(PatientCompanyScopedModel):
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='recorded_weights')
    recorded_on = models.DateField(default=timezone.localdate)
    weight_kg = models.DecimalField(max_digits=5, decimal_places=2)
    note = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('patient', 'recorded_on'), name='one_weight_entry_per_patient_per_day')]
        ordering = ('-recorded_on',)


class MessageThread(PatientCompanyScopedModel):
    """A conversation between one patient and the staff members taking part in it.

    Staff see a conversation only when they are a participant, except Super Admins,
    who read every conversation in their practice and join one by replying (care.messaging).
    """

    subject = models.CharField(max_length=255)
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='opened_message_threads')
    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL, through='MessageThreadParticipant', through_fields=('thread', 'user'),
        related_name='message_threads', blank=True,
    )
    is_closed = models.BooleanField(default=False)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # The message the patient was last emailed about (its time); the next email waits until they've read it.
    patient_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', 'is_closed', 'last_message_at'))]
        ordering = ('-last_message_at', '-created_at')


class MessageThreadParticipant(CompanyScopedModel):
    """A staff member in a conversation, with their own read position; added_by is empty for the first recipient.

    Messages anyone else sent (the patient or a colleague) after last_read_at are unread for this person
    only. Empty means they haven't read it yet: everything others sent is unread, as for a new team member.
    """

    thread = models.ForeignKey(MessageThread, on_delete=models.CASCADE, related_name='participant_links')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='message_thread_links')
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    last_read_at = models.DateTimeField(null=True, blank=True)
    # The message they were last emailed about (its time); the next email waits until they've read up to it.
    last_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('thread', 'user'), name='one_participant_link_per_thread')]
        ordering = ('created_at', 'pk')

    def clean(self):
        super().clean()
        if self.thread_id and self.company_id and self.thread.company_id != self.company_id:
            raise ValidationError({'thread': 'The conversation must belong to the same company.'})


class ClinicianAssignment(PatientCompanyScopedModel):
    """Each period a clinician was assigned to a patient; the open row is the current one."""

    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='clinician_assignments')
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('patient',), condition=models.Q(ended_at__isnull=True),
                                               name='one_open_clinician_assignment_per_patient')]
        ordering = ('-created_at', '-pk')


class TeamThread(CompanyScopedModel):
    """A conversation between staff members of one practice.

    Patients never see these, even when one is linked to them. Like patient
    conversations, only the members can list or read it, and any of them can
    close it (every message is kept; nobody can reply) or reopen it.
    """

    subject = models.CharField(max_length=255)
    patient = models.ForeignKey(Patient, null=True, blank=True, on_delete=models.PROTECT, related_name='team_threads')
    is_closed = models.BooleanField(default=False)
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, through='TeamThreadMember', through_fields=('thread', 'user'),
                                     related_name='team_threads', blank=True)
    last_message_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'last_message_at'))]
        ordering = ('-last_message_at', '-created_at')

    def clean(self):
        super().clean()
        if self.patient_id and self.company_id and self.patient.company_id != self.company_id:
            raise ValidationError({'patient': 'The patient must belong to the same practice.'})


class TeamThreadMember(CompanyScopedModel):
    """A staff member in a team conversation, with their own read position."""

    thread = models.ForeignKey(TeamThread, on_delete=models.CASCADE, related_name='member_links')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='team_thread_links')
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    last_read_at = models.DateTimeField(null=True, blank=True)
    # The message they were last emailed about (its time); the next email waits until they've read up to it.
    last_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('thread', 'user'), name='one_member_link_per_team_thread')]
        ordering = ('created_at', 'pk')


class TeamMessage(CompanyScopedModel):
    thread = models.ForeignKey(TeamThread, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_team_messages')
    body = models.TextField()

    class Meta:
        ordering = ('created_at', 'pk')


class PatientMessage(CompanyScopedModel):
    thread = models.ForeignKey(MessageThread, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_patient_messages')
    body = models.TextField()
    # The recipient's read state: the patient's for staff messages. Unchanged by staff reading.
    read_at = models.DateTimeField(null=True, blank=True)
    # The practice's receipt on a patient's message: when a staff member first opened it, and who. Kept for the
    # patient side and history only; each staff member's unread state is MessageThreadParticipant.last_read_at.
    staff_read_at = models.DateTimeField(null=True, blank=True)
    staff_read_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('created_at',)

    def clean(self):
        super().clean()
        if self.thread_id and self.company_id and self.thread.company_id != self.company_id:
            raise ValidationError({'thread': 'The message thread must belong to the same company.'})


class PatientEvent(PatientCompanyScopedModel):
    """A patient timeline entry, with an explicit patient-visibility boundary."""

    class Category(models.TextChoices):
        CLINICAL = 'clinical', 'Clinical'
        APPOINTMENT = 'appointment', 'Appointment'
        MEDICATION = 'medication', 'Medication'
        DELIVERY = 'delivery', 'Delivery'
        PAYMENT = 'payment', 'Payment'
        MESSAGE = 'message', 'Message'
        ADMIN = 'admin', 'Administration'

    category = models.CharField(max_length=16, choices=Category.choices)
    title = models.CharField(max_length=255)
    detail = models.TextField(blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)
    source_type = models.CharField(max_length=100, blank=True)
    source_id = models.CharField(max_length=64, blank=True)
    is_patient_visible = models.BooleanField(default=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'patient', '-occurred_at'))]
        ordering = ('-occurred_at', '-created_at')


class Shipment(PatientCompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        HELD = 'held', 'Held'
        READY = 'ready', 'Ready to dispatch'
        DISPATCHED = 'dispatched', 'Dispatched'
        DELIVERED = 'delivered', 'Delivered'
        CANCELLED = 'cancelled', 'Cancelled'

    subscription = models.ForeignKey(PatientSubscription, null=True, blank=True, on_delete=models.SET_NULL, related_name='shipments')
    cycle_number = models.PositiveIntegerField(default=1)
    scheduled_for = models.DateField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    tracking_number = models.CharField(max_length=120, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    hold_reason = models.CharField(max_length=500, blank=True)
    authorization = models.ForeignKey(TreatmentAuthorization, null=True, blank=True, on_delete=models.PROTECT, related_name='recorded_shipments')
    prepared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='prepared_shipments')
    prepared_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    dispatch_snapshot = models.JSONField(default=dict, blank=True)
    # The practice's own note on this parcel, from the Weekly shipping list's Notes column.
    note = models.CharField(max_length=500, blank=True)
    # The Courier Guy (care.courier): the shipment booked for the parcel once its week is locked, and its waybill.
    waybill = models.CharField(max_length=60, blank=True)
    courier_shipment_id = models.CharField(max_length=60, blank=True)
    courier_status = models.CharField(max_length=60, blank=True)
    courier_status_updated_at = models.DateTimeField(null=True, blank=True)
    courier_error = models.CharField(max_length=500, blank=True)
    waybill_created_at = models.DateTimeField(null=True, blank=True)
    # The name, address and number The Courier Guy was given when the parcel was booked (care.courier.booked_delivery):
    # dispatch records where it was actually sent, even if the patient's address changed after booking.
    booked_address = models.JSONField(default=dict, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'status', 'scheduled_for')), models.Index(fields=('company', 'patient', 'cycle_number'))]
        ordering = ('-scheduled_for',)

    def clean(self):
        super().clean()
        if self.subscription_id and self.company_id and self.subscription.company_id != self.company_id:
            raise ValidationError({'subscription': 'The subscription must belong to the same company.'})

    @property
    def courier_status_label(self):
        """The Courier Guy's latest status for the parcel, in words ("At the hub"), or ''."""
        from .courier import status_label

        return status_label(self.courier_status) if self.courier_status else ''


class ShipmentItem(CompanyScopedModel):
    shipment = models.ForeignKey(Shipment, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='shipment_items')
    dose = models.CharField(max_length=80)
    quantity = models.PositiveIntegerField()
    # The actual batch and expiry packed are noted at dispatch for recall tracing.
    # Product-level stock deductions live in StockMovement.
    batch_note = models.CharField(max_length=120, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'shipment'))]

    def clean(self):
        super().clean()
        for field in ('shipment', 'product'):
            related = getattr(self, field, None)
            if related and self.company_id and related.company_id != self.company_id:
                raise ValidationError({field: f'The {field} must belong to the same company.'})


class EarlierDispatchList(CompanyScopedModel):
    """The practice's dispatch list from before the app, as the CSV Dr Czech kept it (8 Dec 2026): shown under
    Dispatch History as the sheet was, and downloaded as the same file. It isn't matched to patients or turned into
    shipments. Read and write it only through care.earlier_dispatches. Every upload is kept; the latest is shown."""

    filename = models.CharField(max_length=160)
    content = models.BinaryField()
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    row_count = models.PositiveIntegerField()  # Its lines: rows with more than one filled cell, not week headings.
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='+')

    class Meta:
        ordering = ('-created_at', '-pk')

    def __str__(self):
        return self.filename


class Payment(PatientCompanyScopedModel):
    """One attempt to take money, or money the practice recorded by hand: a subscription debit (one row per try), a
    once-off card payment for a non-prescription request, the first consultation, or a payment received outside the
    platform (EFT, cash) recorded by the practice."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PAID = 'paid', 'Paid'
        FAILED = 'failed', 'Failed'
        REFUNDED = 'refunded', 'Refunded'

    class Kind(models.TextChoices):
        SUBSCRIPTION = 'subscription', 'Subscription debit'
        ONCE_OFF = 'once_off', 'Once-off purchase'
        CONSULTATION = 'consultation', 'Consultation'
        MANUAL = 'manual', 'Recorded by the practice'

    class Method(models.TextChoices):
        DEBICHECK = 'debicheck', 'DebiCheck debit order'
        CARD = 'card', 'Card'
        EFT = 'eft', 'EFT'
        CASH = 'cash', 'Cash'
        OTHER = 'other', 'Other'

    subscription = models.ForeignKey(PatientSubscription, null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')
    subscription_cycle = models.ForeignKey(SubscriptionCycle, null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')
    appointment = models.ForeignKey(Appointment, null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')
    invoice = models.OneToOneField(Invoice, null=True, blank=True, on_delete=models.SET_NULL, related_name='payment')
    pharmacy_order = models.ForeignKey('PharmacyOrder', null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')
    # A parcel paid for outside the platform, recorded from the Weekly shipping list.
    shipment = models.ForeignKey('Shipment', null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')
    kind = models.CharField(max_length=16, choices=Kind.choices, blank=True)
    method = models.CharField(max_length=16, choices=Method.choices, blank=True)
    provider = models.CharField(max_length=20, blank=True)
    attempt = models.PositiveSmallIntegerField(default=1)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    due_on = models.DateField()
    paid_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    provider_reference = models.CharField(max_length=120, blank=True)
    # Paid by the patient on the provider's page (a card checkout), rather than collected with their debit order: a
    # checkout that fails isn't a failed debit, so it doesn't use up a retry.
    checkout = models.BooleanField(default=False)
    failure_reason = models.CharField(max_length=500, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        indexes = [models.Index(fields=('company', 'status', 'due_on'))]
        ordering = ('-due_on',)

    def clean(self):
        super().clean()
        for field in ('subscription', 'subscription_cycle', 'appointment', 'invoice', 'pharmacy_order', 'shipment'):
            related = getattr(self, field, None)
            if related and self.company_id and related.company_id != self.company_id:
                raise ValidationError({field: f'The {field} must belong to the same company.'})


def consult_checkout_key():
    return secrets.token_urlsafe(24)


class ConsultCheckout(CompanyScopedModel):
    """The initial-consultation fee paid by card straight after the screening (Peach's card form, 4 Dec 2026), before
    there is a patient: the time it's for, held from other enquiries while they pay (care.checkout.HOLD_MINUTES), and
    what Peach said. Paid, it books the consultation and becomes the patient's Payment; if that time was taken
    meanwhile, it stays Paid until they choose another (they don't pay again)."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for the payment'
        PAID = 'paid', 'Paid, not booked yet'
        FAILED = 'failed', 'Not paid'
        BOOKED = 'booked', 'Paid and booked'

    lead = models.ForeignKey(Lead, on_delete=models.PROTECT, related_name='consult_checkouts')
    clinician = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    starts_at = models.DateTimeField()
    # The login that was signed in when they paid (someone who already has one); otherwise one is made on booking.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    provider = models.CharField(max_length=20)
    # Peach's checkout ("checkout:…") while the card form is open, then its payment id.
    provider_reference = models.CharField(max_length=120, blank=True)
    # In the address Peach sends them back to, so only that address can ask how the payment went.
    return_key = models.CharField(max_length=64, default=consult_checkout_key, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    paid_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=500, blank=True)
    patient_reason = models.CharField(max_length=300, blank=True)
    payment = models.OneToOneField(Payment, null=True, blank=True, on_delete=models.SET_NULL, related_name='consult_checkout')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'status', 'starts_at'))]

    def __str__(self):
        return f'Consultation payment {self.pk} for {self.lead}'


class PayoutRun(CompanyScopedModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        REVIEW = 'review', 'In review'
        APPROVED = 'approved', 'Approved'
        PAID = 'paid', 'Paid'

    period_start = models.DateField()
    period_end = models.DateField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='approved_payout_runs')
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'period_start', 'period_end'), name='one_payout_run_per_company_period')]
        ordering = ('-period_end',)


class DoctorPayoutLine(CompanyScopedModel):
    payout_run = models.ForeignKey(PayoutRun, on_delete=models.CASCADE, related_name='lines')
    doctor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='payout_lines')
    first_consults = models.PositiveIntegerField(default=0)
    reviews = models.PositiveIntegerField(default=0)
    messages = models.PositiveIntegerField(default=0)
    rate_basis = models.CharField(max_length=255, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('payout_run', 'doctor'), name='one_doctor_line_per_payout_run')]

    def clean(self):
        super().clean()
        if self.payout_run_id and self.company_id and self.payout_run.company_id != self.company_id:
            raise ValidationError({'payout_run': 'The payout run must belong to the same company.'})


class EmailJourney(CompanyScopedModel):
    """One email of a journey (care.journeys): sent delay_days after someone joins its track, while they are still in
    it. A person moves between tracks as their care changes (they book, start treatment, cancel, a debit fails), so
    each track's emails stop by themselves once they no longer apply. Super Admins write and switch them on under
    Settings > Email journeys."""

    class Track(models.TextChoices):
        SCREENED = 'screened', 'Completed screening but did not book'
        CONSULTED = 'consulted', 'Had a consultation'
        EARLY = 'early', 'Treatment months 1 to 6'
        ONGOING = 'ongoing', 'Treatment month 5 onwards'
        CANCELLED = 'cancelled', 'Cancelled subscription'
        PAYMENT_FAILED = 'payment_failed', 'Failed subscription payment'

    class Button(models.TextChoices):
        NONE = '', 'No button'
        QUESTIONNAIRE = 'questionnaire', 'Finish booking (questionnaire)'
        BOOK = 'book', 'Book a consult'
        SUBSCRIPTION = 'subscription', 'Start my subscription'
        WEIGHT = 'weight', 'Log my weight'
        MEDICAL = 'medical', 'Check my medical information'
        BLOODS = 'bloods', 'My blood tests'
        TREATMENT = 'treatment', 'My treatment'
        BILLING = 'billing', 'Update my payment details'
        MESSAGES = 'messages', 'Message my care team'

    class Design(models.TextChoices):
        TEXT = 'text', 'Simple text in the Meridian layout'
        HTML = 'html', 'Uploaded HTML: the whole email, designed in Mailchimp'

    name = models.CharField(max_length=255)
    track = models.CharField(max_length=24, choices=Track.choices)
    delay_days = models.PositiveSmallIntegerField('Days after joining the track', default=0)
    subject_template = models.CharField('Subject', max_length=255)
    # Simple text (the message and a button, in the Meridian layout), or an email designed in Mailchimp and uploaded
    # as its .html (care.journey_html; James and Dr Czech, 12 Dec 2026). Each keeps its own content, so switching back
    # loses nothing.
    design = models.CharField('Email design', max_length=10, choices=Design.choices, default=Design.TEXT)
    body_template = models.TextField('Message', blank=True, help_text='Plain text. {first_name} is replaced with the person’s first name.')
    button = models.CharField(max_length=20, choices=Button.choices, blank=True)
    html_template = models.TextField('HTML', blank=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'name'), name='unique_email_journey_name_per_company')]
        ordering = ('track', 'delay_days', 'pk')

    def __str__(self):
        return self.name


class EmailDelivery(CompanyScopedModel):
    """An email the platform sent, logged against the patient (or the enquiry, for someone without a record yet): a
    journey email, or one of the notifications in care.notifications. The communications log lists these."""

    journey = models.ForeignKey(EmailJourney, null=True, blank=True, on_delete=models.PROTECT, related_name='deliveries')
    patient = models.ForeignKey(Patient, null=True, blank=True, on_delete=models.SET_NULL, related_name='email_deliveries')
    lead = models.ForeignKey(Lead, null=True, blank=True, on_delete=models.SET_NULL, related_name='email_deliveries')
    recipient_email = models.EmailField()
    # The notification it was (care.notifications.KINDS), or "journey".
    kind = models.CharField(max_length=40, blank=True)
    subject = models.CharField(max_length=255, blank=True)
    # Which time the person joined the track: the subscription or cycle that put them there, so a later return gets
    # the emails again.
    entry_key = models.CharField(max_length=64, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, default='queued')

    class Meta:
        indexes = [models.Index(fields=('company', 'status', 'sent_at')), models.Index(fields=('company', 'patient', 'sent_at'))]
        ordering = ('-created_at', '-pk')
        constraints = [
            models.UniqueConstraint(fields=('journey', 'patient', 'entry_key'),
                                    condition=models.Q(journey__isnull=False, patient__isnull=False),
                                    name='one_journey_email_per_patient_entry'),
            models.UniqueConstraint(fields=('journey', 'lead', 'entry_key'),
                                    condition=models.Q(journey__isnull=False, lead__isnull=False, patient__isnull=True),
                                    name='one_journey_email_per_lead_entry'),
        ]

    def clean(self):
        super().clean()
        if self.journey_id and self.company_id and self.journey.company_id != self.company_id:
            raise ValidationError({'journey': 'The email journey must belong to the same company.'})


class ChangeLogIsAppendOnly(RuntimeError):
    """Raised for any attempt to change or remove a change-log entry (AuditEvent)."""


APPEND_ONLY = 'The change log is append-only: its entries cannot be changed or deleted.'


class AuditEventQuerySet(CompanyScopedQuerySet):
    """The change log takes new entries only (the signed proposal's Section 3.3; James, 28 Nov 2026). Bulk changes and
    deletes are refused here, and on Postgres a database trigger refuses them too (care migration 0072)."""

    def update(self, **kwargs):
        raise ChangeLogIsAppendOnly(APPEND_ONLY)

    def bulk_update(self, objs, fields, batch_size=None):
        raise ChangeLogIsAppendOnly(APPEND_ONLY)

    def delete(self):
        raise ChangeLogIsAppendOnly(APPEND_ONLY)

    delete.queryset_only = True


class AuditEvent(CompanyScopedModel):
    # Who and which patient keep the ids they were written with, even if that user or patient is later removed (demo
    # data is): no database constraint, and nothing is cleared on delete, because clearing would change the entry.
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.DO_NOTHING,
                              db_constraint=False, related_name='audit_events')
    patient = models.ForeignKey(Patient, null=True, blank=True, on_delete=models.DO_NOTHING, db_constraint=False,
                                related_name='audit_events')
    action = models.CharField(max_length=255)
    target_type = models.CharField(max_length=100, blank=True)
    target_id = models.CharField(max_length=64, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    objects = AuditEventQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=('company', '-created_at')), models.Index(fields=('company', 'patient', '-created_at'))]
        ordering = ('-created_at',)
        # Django's own lookups and deletes use this manager too, so they can't get round the rules above.
        base_manager_name = 'objects'

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ChangeLogIsAppendOnly(APPEND_ONLY)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ChangeLogIsAppendOnly(APPEND_ONLY)


class CompanyInvite(CompanyScopedModel):
    email = models.EmailField()
    role = models.CharField(max_length=32, choices=(
        ('doctor', 'Doctor'),
        ('practice_admin', 'Practice administrator'),
        ('super_admin', 'Super admin'),
    ))
    token = models.CharField(max_length=128, unique=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='sent_company_invites')
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=('company', 'email', 'accepted_at'))]
        ordering = ('-created_at',)


class PatientMedicalProfile(PatientCompanyScopedModel):
    """Patient-maintained history, separate from signed clinical assessment."""

    patient = models.OneToOneField(Patient, on_delete=models.PROTECT, related_name='medical_profile')
    answers = models.JSONField(default=dict, blank=True)
    revision = models.PositiveIntegerField(default=0)
    saved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')


class PatientMedicalProfileRevision(PatientCompanyScopedModel):
    profile = models.ForeignKey(PatientMedicalProfile, on_delete=models.PROTECT, related_name='history')
    revision = models.PositiveIntegerField()
    answers = models.JSONField(default=dict, blank=True)
    saved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=('profile', 'revision'), name='unique_medical_profile_revision')]
        ordering = ('-revision',)

    def clean(self):
        super().clean()
        if self.profile_id and (self.profile.patient_id != self.patient_id or self.profile.company_id != self.company_id):
            raise ValidationError('The profile history must belong to the same patient and practice.')


class PatientClinicalSummary(PatientCompanyScopedModel):
    """The doctor's editable summary, first filled from the screening questionnaire and medical profile.

    The questionnaire and the patient's own profile are never changed by edits here.
    """

    class Answer(models.TextChoices):
        NO = 'no', 'No'
        YES = 'yes', 'Yes'
        UNSURE = 'unsure', 'Unsure'
        NOT_APPLICABLE = 'not_applicable', 'Not applicable'

    patient = models.OneToOneField(Patient, on_delete=models.PROTECT, related_name='clinical_summary')
    height_cm = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    start_weight_kg = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    goal_weight_kg = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    medical_history = models.TextField(blank=True)
    surgical_history = models.TextField(blank=True)
    chronic_medication = models.TextField(blank=True)
    allergies = models.TextField(blank=True)
    pancreatitis = models.CharField(max_length=16, choices=Answer.choices, blank=True)
    thyroid_cancer = models.CharField(max_length=16, choices=Answer.choices, blank=True)
    pregnancy = models.CharField(max_length=16, choices=Answer.choices, blank=True)
    seeded_from = models.DateTimeField(null=True, blank=True, help_text='When the screening assessment it was filled from was submitted.')

    def clean(self):
        super().clean()
        if self.goal_weight_kg is not None and not 40 <= self.goal_weight_kg <= 250:
            raise ValidationError({'goal_weight_kg': 'Give a goal weight between 40 and 250 kg.'})
        if self.height_cm is not None and not 80 <= self.height_cm <= 260:
            raise ValidationError({'height_cm': 'Give a height between 80 and 260 cm.'})


class LegacyRecord(PatientCompanyScopedModel):
    """What the practice's records from before the app (Zoho, behind the WordPress site) say about a legacy patient that
    has no other place in the app: the staff-only Legacy Record card on the record's Overview. Written once, by
    `manage.py import_legacy_patients` from the cleaned workbook (James, 9 Dec 2026); the patient never sees it. Their
    consult notes, background and lab results are clinical notes tagged Legacy."""

    class Stage(models.TextChoices):
        ON_MEDICATION = 'on_medication', 'On medication'
        STOPPED = 'stopped', 'Stopped or lost contact'
        CONSULTED_ELSEWHERE = 'consulted_elsewhere', 'Consulted, not on our medication'
        CONSULTED = 'consulted', 'Consulted'
        ENQUIRY = 'enquiry', 'Enquiry only'

    patient = models.OneToOneField(Patient, on_delete=models.PROTECT, related_name='legacy_record')
    legacy_ref = models.CharField('Legacy ref', max_length=20)
    stage = models.CharField('Legacy stage', max_length=24, choices=Stage.choices)
    meds_from_us = models.CharField('Meds from us?', max_length=20, blank=True)
    heard_from = models.CharField('Heard about us', max_length=200, blank=True)
    sex = models.CharField(max_length=10, blank=True)
    other_numbers = models.CharField('Other numbers', max_length=200, blank=True)
    # The initials Zoho gave each consult (JC, JB, AVN…): legacy notes have no author in the app.
    clinicians = models.CharField(max_length=100, blank=True)
    consult_entries = models.PositiveIntegerField(default=0)
    first_consult_on = models.DateField('First consult', null=True, blank=True)
    last_consult_on = models.DateField('Last consult', null=True, blank=True)
    address_check = models.CharField(max_length=30, blank=True)
    address_as_entered = models.TextField(blank=True)
    alternate_address = models.TextField(blank=True)
    flags = models.CharField(max_length=500, blank=True)
    zoho_rows = models.CharField('Zoho rows', max_length=500, blank=True)
    # Their invite to the app (care.legacy_invites): when it was last sent and by whom, and when they joined, that is
    # chose a password and accepted the policies, which links their login ("converted to access user", Dr Czech).
    invited_at = models.DateTimeField(null=True, blank=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    joined_at = models.DateTimeField('Joined the app', null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('company', 'legacy_ref'), name='unique_legacy_ref_per_company')]

    def __str__(self):
        return self.legacy_ref


class PatientSummaryEdit(PatientCompanyScopedModel):
    """One change to a summary field: who, when, and the value before and after."""

    summary = models.ForeignKey(PatientClinicalSummary, on_delete=models.CASCADE, related_name='edits')
    field = models.CharField(max_length=40)
    old_value = models.TextField(blank=True)
    new_value = models.TextField(blank=True)
    edited_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('-created_at', '-pk')


class PharmacyOrder(PatientCompanyScopedModel):
    """A local supply request, not a payment or permission to dispense."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Basket'
        SUBMITTED = 'submitted', 'Requested'
        ACCEPTED = 'accepted', 'Accepted for preparation'
        CANCELLED = 'cancelled', 'Cancelled'

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    revision = models.PositiveIntegerField(default=0)
    delivery_address = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    shipment = models.OneToOneField(Shipment, null=True, blank=True, on_delete=models.PROTECT, related_name='pharmacy_order')
    # A once-off card payment (care.billing.start_order_payment), or a payment the practice recorded for it.
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        constraints = [models.UniqueConstraint(fields=('patient',), condition=models.Q(status='draft'), name='one_patient_draft_basket')]

    def clean(self):
        super().clean()
        if self.shipment_id and (self.shipment.patient_id != self.patient_id or self.shipment.company_id != self.company_id):
            raise ValidationError('The order shipment must belong to this patient and practice.')


class PharmacyOrderItem(CompanyScopedModel):
    order = models.ForeignKey(PharmacyOrder, on_delete=models.PROTECT, related_name='items')
    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='order_items')
    quantity = models.PositiveSmallIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    product_name = models.CharField(max_length=255)
    strength = models.CharField(max_length=80, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('order', 'product'), name='one_product_per_pharmacy_order'),
            models.CheckConstraint(condition=models.Q(quantity__gt=0, quantity__lte=100), name='pharmacy_order_quantity_limit'),
        ]

    @property
    def total_price(self):
        """The line's price: its quantity at its unit price."""
        return self.quantity * self.unit_price

    def clean(self):
        super().clean()
        if self.order_id and self.order.company_id != self.company_id:
            raise ValidationError('The basket must belong to this practice.')
        if self.product_id and self.product.company_id != self.company_id:
            raise ValidationError('The product must belong to this practice.')


class HelpRequest(PatientCompanyScopedModel):
    """A patient's "Something is wrong, help me" from their care plan. It's on Leads and Dropouts > Dropouts until the
    practice confirms it's resolved, or until the patient cancels, when they move to the cancelled list there."""

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        RESOLVED = 'resolved', 'Resolved'
        CANCELLED = 'cancelled', 'Subscription cancelled'

    subscription = models.ForeignKey(PatientSubscription, null=True, blank=True, on_delete=models.SET_NULL, related_name='help_requests')
    # The conversation it started with the patient's clinician and the practice administrators.
    thread = models.ForeignKey('MessageThread', null=True, blank=True, on_delete=models.SET_NULL, related_name='help_requests')
    reason = models.TextField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_help_requests')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'status'))]


class CallbackRequest(CompanyScopedModel):
    """A lead awaiting a call about screening or an unfinished booking, with the outcome and caller's note."""

    class Status(models.TextChoices):
        OPEN = 'open', 'Waiting for a call'
        CALLED = 'called', 'Called'
        BOOKED = 'booked', 'Booked'

    lead = models.ForeignKey(Lead, null=True, blank=True, on_delete=models.SET_NULL, related_name='callback_requests')
    name = models.CharField(max_length=300)
    phone = models.CharField(max_length=32)
    email = models.EmailField(blank=True)
    note = models.CharField(max_length=1000, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    called_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='callback_requests_called')
    called_at = models.DateTimeField(null=True, blank=True)
    staff_note = models.CharField(max_length=1000, blank=True)
    # Older bookings linked a patient task here. Completing it still records the call.
    task = models.OneToOneField(ClinicalTask, null=True, blank=True, on_delete=models.PROTECT, related_name='callback_request')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'status'))]

    def clean(self):
        super().clean()
        if self.lead_id and self.company_id and self.lead.company_id != self.company_id:
            raise ValidationError({'lead': 'The enquiry must belong to the same company.'})
        if self.task_id and self.company_id and self.task.company_id != self.company_id:
            raise ValidationError({'task': 'The task must belong to the same company.'})


class AdministrativeFollowUp(CompanyScopedModel):
    """Append-only administrative notes; never a clinical task or login identity."""

    class Status(models.TextChoices):
        OPEN = 'open', 'Follow-up required'
        DONE = 'done', 'Follow-up complete'

    lead = models.ForeignKey(Lead, null=True, blank=True, on_delete=models.PROTECT, related_name='follow_ups')
    subscription = models.ForeignKey(PatientSubscription, null=True, blank=True, on_delete=models.PROTECT, related_name='follow_ups')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='administrative_follow_ups')
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='assigned_administrative_follow_ups')
    note = models.TextField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    next_contact_on = models.DateField(null=True, blank=True)
    stage_before = models.CharField(max_length=20, blank=True)
    stage_after = models.CharField(max_length=20, blank=True)
    submission_key = models.UUIDField(unique=True, editable=False)

    class Meta:
        ordering = ('-created_at', '-pk')
        constraints = [models.CheckConstraint(condition=(models.Q(lead__isnull=False, subscription__isnull=True) | models.Q(lead__isnull=True, subscription__isnull=False)), name='follow_up_has_one_target')]

    def clean(self):
        super().clean()
        for field in ('lead', 'subscription'):
            target = getattr(self, field)
            if target and target.company_id != self.company_id:
                raise ValidationError({field: 'Choose a record in this practice.'})
        if self.assigned_to_id and not CompanyMembership.objects.filter(company_id=self.company_id, user_id=self.assigned_to_id, user__is_active=True, is_active=True, role__in=('practice_admin', 'super_admin')).exists():
            raise ValidationError({'assigned_to': 'Choose an active administrator in this practice.'})


class PatientCommunicationPreference(PatientCompanyScopedModel):
    patient = models.OneToOneField(Patient, on_delete=models.PROTECT, related_name='communication_preference')
    marketing_enabled = models.BooleanField(default=False)
    # From the unsubscribe link in a journey email, or turned off on My profile. Emails about payments still go.
    journey_emails_off_at = models.DateTimeField(null=True, blank=True)


class DeliveryAddress(PatientCompanyScopedModel):
    """Where a patient's parcels go and the number the courier calls: one per patient. The patient keeps it on My
    profile (and gives it when they start their subscription); the practice can change it from the Weekly shipping
    list. Every change is in the audit log (care.addresses)."""

    patient = models.OneToOneField(Patient, on_delete=models.PROTECT, related_name='delivery_address')
    recipient = models.CharField('Recipient', max_length=150, blank=True, help_text='Leave blank to use the patient’s name.')
    business = models.CharField('Business or complex name', max_length=150, blank=True)
    street = models.CharField('Street address', max_length=200)
    suburb = models.CharField('Suburb', max_length=120)
    city = models.CharField('City or town', max_length=120)
    province = models.CharField('Province', max_length=3, choices=PROVINCES)
    postal_code = models.CharField('Postal code', max_length=10)
    phone = models.CharField('Contact number', max_length=32)
    instructions = models.CharField('Delivery instructions', max_length=300, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    def __str__(self):
        return ', '.join(self.lines())

    def lines(self):
        """The address as it is written on a parcel, a line for each part that is filled in."""
        return [part for part in (self.business, self.street, self.suburb,
                                  ' '.join(part for part in (self.city, self.postal_code) if part),
                                  self.get_province_display()) if part]

    def missing(self):
        """What the courier still needs, as the field labels, or nothing when the address is complete."""
        required = ('street', 'suburb', 'city', 'province', 'postal_code', 'phone')
        return [str(self._meta.get_field(name).verbose_name) for name in required if not str(getattr(self, name)).strip()]


class DebitMandate(PatientCompanyScopedModel):
    """A patient's authority for the practice to collect their subscription (care.billing): a DebiCheck debit order,
    the default, or a card the payment provider keeps. The amount is the most collected each time; a prescription or
    price change that needs more asks the patient to confirm a new one (Update needed). Card and bank details stay
    with the provider: only a label such as "FNB ···1234" is kept here."""

    class Method(models.TextChoices):
        DEBICHECK = 'debicheck', 'DebiCheck debit order'
        CARD = 'card', 'Card'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for approval'
        ACTIVE = 'active', 'Active'
        UPDATE_NEEDED = 'update_needed', 'New amount to confirm'
        CANCELLED = 'cancelled', 'Cancelled'
        FAILED = 'failed', 'Not approved'

    subscription = models.ForeignKey(PatientSubscription, null=True, blank=True, on_delete=models.PROTECT, related_name='mandates')
    method = models.CharField(max_length=16, choices=Method.choices, default=Method.DEBICHECK)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    interval_weeks = models.PositiveSmallIntegerField(default=4)
    reference = models.CharField(max_length=40, blank=True)
    provider = models.CharField(max_length=20)
    provider_reference = models.CharField(max_length=120, blank=True)
    # A card's first transaction, made while the patient was there to approve it with their bank (3-D Secure): every
    # later charge, which the practice makes on its own, names it (Peach's standingInstruction.initialTransactionId).
    provider_initial_transaction = models.CharField(max_length=120, blank=True)
    account_label = models.CharField(max_length=80, blank=True)
    # A DebiCheck debit order with Stitch is collected on one weekday (1 Monday to 7 Sunday): the bank only accepts
    # collections on the day the patient approved.
    collection_day = models.PositiveSmallIntegerField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('-created_at', '-pk')
        indexes = [models.Index(fields=('company', 'patient', 'status'))]

    @property
    def status_text(self):
        """The status as patients and staff read it: a card is saved, where a debit order is approved."""
        if self.method == self.Method.CARD:
            return {self.Status.PENDING: 'Not saved yet', self.Status.FAILED: 'Not saved'}.get(self.status, self.get_status_display())
        return self.get_status_display()

    def clean(self):
        super().clean()
        if self.subscription_id and self.company_id and (self.subscription.company_id != self.company_id
                                                         or self.subscription.patient_id != self.patient_id):
            raise ValidationError({'subscription': 'The subscription must belong to the same patient and practice.'})


class PatientDataRequest(PatientCompanyScopedModel):
    class Kind(models.TextChoices):
        ACCESS = 'access', 'Request a copy of my information'
        CORRECTION = 'correction', 'Request a correction'
        DELETION = 'deletion', 'Request deletion review'
        QUESTION = 'question', 'Privacy question'

    class Status(models.TextChoices):
        OPEN = 'open', 'Submitted'
        IN_REVIEW = 'in_review', 'In review'
        RESOLVED = 'resolved', 'Resolved'
        DECLINED = 'declined', 'Declined with explanation'

    kind = models.CharField(max_length=16, choices=Kind.choices)
    description = models.TextField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    submission_key = models.UUIDField(unique=True, editable=False)
    # The practice task raised with the request; marking the request Resolved or Declined completes it.
    task = models.OneToOneField(ClinicalTask, null=True, blank=True, on_delete=models.PROTECT, related_name='data_request')

    class Meta:
        ordering = ('-created_at', '-pk')


class PatientDataRequestReply(CompanyScopedModel):
    data_request = models.ForeignKey(PatientDataRequest, on_delete=models.PROTECT, related_name='replies')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='data_request_replies')
    body = models.TextField()
    status = models.CharField(max_length=16, choices=PatientDataRequest.Status.choices)
    submission_key = models.UUIDField(unique=True, editable=False)

    class Meta:
        ordering = ('created_at', 'pk')

    def clean(self):
        super().clean()
        if self.data_request_id and self.data_request.company_id != self.company_id:
            raise ValidationError({'data_request': 'Choose a request in this practice.'})


class DoctorActivityStatement(CompanyScopedModel):
    """Immutable activity/rate snapshot after approval. Never a transfer of money."""

    doctor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='activity_statements')
    period_start = models.DateField()
    period_end = models.DateField()
    counts = models.JSONField(default=dict)
    rates = models.JSONField(default=dict)
    source_ids = models.JSONField(default=dict)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    prepared_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='prepared_activity_statements')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='approved_activity_statements')
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-period_end', 'doctor_id')
        constraints = [models.UniqueConstraint(fields=('company', 'doctor', 'period_start', 'period_end'), name='unique_doctor_activity_statement')]

    def clean(self):
        super().clean()
        if self.period_end and self.period_start and self.period_end < self.period_start:
            raise ValidationError({'period_end': 'The end date must be on or after the start date.'})
        if self.amount is not None and self.amount < 0:
            raise ValidationError({'amount': 'Amounts cannot be negative.'})


class ActivityReport(CompanyScopedModel):
    """One month's doctor activity report (care.activity_reports): each doctor's new and follow-up consults, messages
    answered and blood results reviewed from the 25th to the 24th, at the practice's rates, as it was emailed. The log
    Insights > Activity statements lists. Nothing is paid."""

    period_start = models.DateField()
    period_end = models.DateField()
    # [{doctor_id, doctor, counts: {initial, follow_up, messages, review, initial_completed, follow_up_completed},
    #   amounts: {...}, total}] in Rand as strings.
    rows = models.JSONField(default=list)
    rates = models.JSONField(default=dict)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    sent_to = models.CharField(max_length=1000, blank=True)  # Every address it went to, separated by commas.
    sent_at = models.DateTimeField(null=True, blank=True)
    # None when the monthly job made it; else who pressed Send now.
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('-period_end', '-pk')
        constraints = [models.UniqueConstraint(fields=('company', 'period_start', 'period_end'), name='one_activity_report_per_period')]


class InsightNote(CompanyScopedModel):
    """A dated note on one of Insights' charts (Dr Czech, Nov 2026), such as "Decreased price to R1000": a marker at its
    month on that chart only (26 Nov 2026), so a price change doesn't mark the consults chart."""

    class Chart(models.TextChoices):
        BOOKINGS = 'bookings', 'Bookings per month'
        SOURCES = 'sources', 'Sources of bookings'
        SIGNUPS = 'signups', 'New subscriptions per month'
        MRR = 'mrr', 'Monthly recurring revenue'
        DROPOUTS = 'dropouts', 'Dropouts per month'
        CHURN = 'churn', 'Churn rate'
        DOCTORS = 'doctors', 'Each doctor, per month'
        RETENTION = 'retention', 'Retention at a fixed month'

    chart = models.CharField(max_length=16, choices=Chart.choices)
    on = models.DateField('Date')
    label = models.CharField('Note', max_length=160)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('on', 'pk')


class InsightFigure(CompanyScopedModel):
    """A month's figure from before the app (Dr Czech's spreadsheet). Insights uses it in place of the app's own count
    for that month and measure."""

    class Metric(models.TextChoices):
        NEW_BOOKINGS = 'new_bookings', 'New patient bookings'
        GOOGLE = 'source_google', 'Google (Sponsored Link)'
        AI_OVERVIEW = 'source_ai_overview', 'AI Overview'
        WORD_OF_MOUTH = 'source_word_of_mouth', 'Word of Mouth'
        FACEBOOK = 'source_facebook', 'Facebook'
        INSTAGRAM = 'source_instagram', 'Instagram'

    month = models.DateField()
    metric = models.CharField(max_length=32, choices=Metric.choices)
    value = models.PositiveIntegerField()
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ('month', 'metric')
        constraints = [models.UniqueConstraint(fields=('company', 'month', 'metric'), name='one_insight_figure_per_month')]

    def clean(self):
        super().clean()
        if self.month and self.month.day != 1:
            raise ValidationError({'month': 'Use the first day of the month.'})


class AppointmentProposal(PatientCompanyScopedModel):
    """A proposed appointment change; pending proposals reserve no time slot."""

    class ProposerRole(models.TextChoices):
        DOCTOR = 'doctor', 'Doctor'
        PATIENT = 'patient', 'Patient'

    class Kind(models.TextChoices):
        RESCHEDULE = 'reschedule', 'Reschedule'
        REBOOK = 'rebook', 'Rebook'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Awaiting response'
        ACCEPTED = 'accepted', 'Accepted'
        DECLINED = 'declined', 'Declined'
        WITHDRAWN = 'withdrawn', 'Withdrawn'
        SUPERSEDED = 'superseded', 'Replaced by a newer proposal'

    appointment = models.ForeignKey(Appointment, on_delete=models.PROTECT, related_name='proposals')
    thread = models.ForeignKey(MessageThread, on_delete=models.PROTECT, related_name='appointment_proposals')
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='proposed_appointment_changes')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='received_appointment_proposals')
    proposer_role = models.CharField(max_length=12, choices=ProposerRole.choices)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    original_starts_at = models.DateTimeField()
    original_status = models.CharField(max_length=16, choices=Appointment.Status.choices)
    original_clinician = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='appointment_proposal_snapshots')
    original_duration_minutes = models.PositiveSmallIntegerField()
    proposed_starts_at = models.DateTimeField()
    note = models.CharField(max_length=2000, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    responded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='appointment_proposal_responses')
    responded_at = models.DateTimeField(null=True, blank=True)
    resulting_appointment = models.ForeignKey(Appointment, null=True, blank=True, on_delete=models.PROTECT, related_name='accepted_rebooking_proposals')

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('appointment',),
                condition=models.Q(status='pending'),
                name='one_pending_proposal_per_appointment',
            ),
        ]
        indexes = [models.Index(fields=('company', 'patient', 'status'))]
        ordering = ('-created_at', '-pk')

    def clean(self):
        super().clean()
        errors = {}
        for field in ('appointment', 'thread', 'resulting_appointment'):
            if getattr(self, f'{field}_id', None):
                related = getattr(self, field)
                if self.company_id and related.company_id != self.company_id:
                    errors[field] = 'The record must belong to the same practice as this proposal.'
                elif self.patient_id and related.patient_id != self.patient_id:
                    errors[field] = 'The record must belong to the same patient as this proposal.'

        if self.patient_id and self.original_clinician_id:
            patient_user_id = self.patient.user_id
            if not patient_user_id:
                errors['patient'] = 'The patient needs an active portal account to agree to a time.'
            elif self.proposer_role == self.ProposerRole.DOCTOR:
                if self.proposed_by_id != self.original_clinician_id:
                    errors['proposed_by'] = 'Only the appointment clinician can propose as the doctor.'
                if self.recipient_id != patient_user_id:
                    errors['recipient'] = 'A doctor proposal must be addressed to the patient.'
            elif self.proposer_role == self.ProposerRole.PATIENT:
                if self.proposed_by_id != patient_user_id:
                    errors['proposed_by'] = 'Only the patient can propose through their portal.'
                if self.recipient_id != self.original_clinician_id:
                    errors['recipient'] = 'A patient proposal must be addressed to the appointment clinician.'

        if self.proposed_by_id and self.proposed_by_id == self.recipient_id:
            errors['recipient'] = 'A proposal requires two different people to agree.'
        if self.kind == self.Kind.RESCHEDULE and self.original_status != Appointment.Status.BOOKED:
            errors['kind'] = 'Only a booked appointment can be rescheduled.'
        if self.kind == self.Kind.REBOOK and self.original_status not in (
            Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW,
        ):
            errors['kind'] = 'Only a cancelled or missed appointment can be rebooked.'
        if self.resulting_appointment_id:
            if self.status != self.Status.ACCEPTED or self.kind != self.Kind.REBOOK:
                errors['resulting_appointment'] = 'A new appointment belongs only to an accepted rebooking.'
            elif self.resulting_appointment_id == self.appointment_id:
                errors['resulting_appointment'] = 'A rebooking must retain the original appointment and create a new one.'
        if self.responded_by_id:
            if self.status in (self.Status.ACCEPTED, self.Status.DECLINED) and self.responded_by_id != self.recipient_id:
                errors['responded_by'] = 'Only the recipient can accept or decline a proposal.'
            elif self.status == self.Status.WITHDRAWN and self.responded_by_id != self.proposed_by_id:
                errors['responded_by'] = 'Only the proposer can withdraw a proposal.'
        if self.status == self.Status.PENDING:
            if self.responded_by_id or self.responded_at:
                errors['status'] = 'A pending proposal cannot already have a response.'
            if self.company_id and not self.company.is_active:
                errors['company'] = 'This practice is inactive.'
            if self.patient_id and not self.patient.is_active:
                errors['patient'] = 'This patient record is inactive.'
            for field in ('proposed_by', 'recipient'):
                if getattr(self, f'{field}_id', None) and not getattr(self, field).is_active:
                    errors[field] = 'Both participants need active accounts.'
            if self.original_clinician_id and self.company_id and not CompanyMembership.objects.filter(
                company_id=self.company_id, user_id=self.original_clinician_id,
                clinician_type__in=CompanyMembership.CLINICIAN_TYPES, is_active=True,
            ).exists():
                errors['original_clinician'] = 'The clinician must be active in this practice.'
        if errors:
            raise ValidationError(errors)


# Imported after the shared patient-scoped base and clinical models exist.
from .compounding_models import AuthorizationReviewReminder, CompoundingRecord  # noqa: E402, F401


class StockMovement(CompanyScopedModel):
    """Signed stock movement; receipts are positive and dispatches negative."""
    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='stock_movements')
    shipment = models.ForeignKey(Shipment, null=True, blank=True, on_delete=models.PROTECT, related_name='stock_movements')
    purchase_order_item = models.ForeignKey('PurchaseOrderItem', null=True, blank=True, on_delete=models.PROTECT,
                                           related_name='stock_movements')
    quantity = models.IntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    batch = models.CharField(max_length=120, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    is_override = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('shipment', 'product'), name='one_stock_dispatch_per_product')]
        ordering = ('-created_at', '-pk')

    def clean(self):
        super().clean()
        if self.product_id and self.product.company_id != self.company_id:
            raise ValidationError('Stock product must belong to this practice.')
        if self.shipment_id and self.shipment.company_id != self.company_id:
            raise ValidationError('Shipment must belong to this practice.')
        if self.purchase_order_item_id:
            item = self.purchase_order_item
            if item.company_id != self.company_id or item.purchase_order.company_id != self.company_id:
                raise ValidationError('The purchase order line must belong to this practice.')
            if item.product_id != self.product_id:
                raise ValidationError('The stock product must match its purchase order line.')
            if self.shipment_id or self.quantity <= 0:
                raise ValidationError('A purchase order receipt must add stock without a shipment.')
        if not self.quantity:
            raise ValidationError('Stock quantity cannot be zero.')


class PurchaseOrder(CompanyScopedModel):
    """A practice's supplier order; placing it does not receive or reserve physical stock."""

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        RECEIVED = 'received', 'Received'
        CANCELLED = 'cancelled', 'Cancelled'

    demo_data_set = models.ForeignKey('practices.DemoDataSet', null=True, blank=True,
                                      on_delete=models.PROTECT, related_name='purchase_orders')
    number = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    submission_key = models.UUIDField(editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='created_purchase_orders')
    supplier = models.ForeignKey('Supplier', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='purchase_orders')
    supplier_name = models.CharField(max_length=255, blank=True)
    supplier_email = models.EmailField(blank=True)
    # Saved when the order is created (care.purchasing) so later edits never change an order already sent.
    # Orders from before prices existed have empty details and no VAT rate.
    supplier_details = models.JSONField(default=dict, blank=True)
    buyer_details = models.JSONField(default=dict, blank=True)
    vat_rate = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True,
                                   validators=[MinValueValidator(Decimal('0'))])
    eta = models.DateField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)

    class Meta:
        ordering = ('-created_at', '-pk')
        constraints = [
            models.UniqueConstraint(fields=('company', 'number'), name='unique_purchase_order_number'),
            models.UniqueConstraint(fields=('company', 'submission_key'), name='unique_purchase_order_submission'),
            models.CheckConstraint(condition=models.Q(number__gt=0, number__lte=2147483647),
                                   name='purchase_order_number_limit'),
            models.CheckConstraint(condition=models.Q(status__in=('open', 'received', 'cancelled')),
                                   name='purchase_order_valid_status'),
        ]
        indexes = [models.Index(fields=('company', 'status', '-created_at'), name='purchase_order_open_lookup')]

    @property
    def reference(self):
        return f'PO-{self.number:05d}'

    def __str__(self):
        return self.reference

    def clean(self):
        super().clean()
        if self.supplier_id and self.supplier.company_id != self.company_id:
            raise ValidationError({'supplier': 'The supplier must belong to this practice.'})


class PurchaseOrderItem(CompanyScopedModel):
    """A whole-unit supplier order line, retaining the catalogue wording at creation."""

    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name='items')
    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='purchase_order_items')
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    quantity_received = models.PositiveIntegerField(default=0)
    product_name = models.CharField(max_length=255)
    strength = models.CharField(max_length=80, blank=True)
    category = models.CharField(max_length=24, choices=MedicationProduct.Category.choices)
    supplier_code = models.CharField(max_length=100, blank=True)

    class PriceSource(models.TextChoices):
        SUPPLIER = 'supplier', 'Supplier price'
        REFERENCE = 'reference', 'Reference price'

    # Excl. VAT, saved at creation: the supplier's price, or the catalogue reference price when they had none.
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                     validators=[MinValueValidator(Decimal('0'))])
    price_source = models.CharField(max_length=10, choices=PriceSource.choices, blank=True)
    description = models.CharField(max_length=255, blank=True)
    pack_size = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ('pk',)
        constraints = [
            models.CheckConstraint(condition=models.Q(unit_price__isnull=True) | models.Q(unit_price__gte=0),
                                   name='purchase_order_price_not_negative'),
            models.UniqueConstraint(fields=('purchase_order', 'product'), name='one_product_per_purchase_order'),
            models.CheckConstraint(condition=models.Q(quantity__gt=0, quantity__lte=2147483647),
                                   name='purchase_order_quantity_limit'),
            models.CheckConstraint(condition=models.Q(quantity_received__gte=0,
                                                      quantity_received__lte=models.F('quantity')),
                                   name='purchase_order_received_limit'),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.purchase_order_id and self.purchase_order.company_id != self.company_id:
            errors['purchase_order'] = 'The purchase order must belong to this practice.'
        if self.product_id and self.product.company_id != self.company_id:
            errors['product'] = 'The product must belong to this practice.'
        if errors:
            raise ValidationError(errors)


class Supplier(CompanyScopedModel):
    """A practice's supplier contact, managed by its Super Admins."""

    demo_data_set = models.ForeignKey('practices.DemoDataSet', null=True, blank=True,
                                      on_delete=models.PROTECT, related_name='suppliers')
    name = models.CharField(max_length=255)
    contact_name = models.CharField(max_length=120, blank=True)
    email = models.EmailField('Orders email', blank=True)
    phone = models.CharField(max_length=40, blank=True)
    # What a purchase order prints about the supplier (care.purchasing snapshots it onto each order).
    registered_name = models.CharField('Registered company name', max_length=255, blank=True)
    registration_number = models.CharField('Company registration number', max_length=40, blank=True)
    vat_registered = models.BooleanField('VAT-registered', default=True)
    vat_number = models.CharField('VAT number', max_length=20, blank=True)
    address_street = models.CharField('Street address', max_length=200, blank=True)
    address_suburb = models.CharField('Suburb', max_length=120, blank=True)
    address_city = models.CharField('City or town', max_length=120, blank=True)
    address_province = models.CharField('Province', max_length=3, blank=True, choices=PROVINCES)
    address_postal_code = models.CharField('Postal code', max_length=10, blank=True)
    accounts_email = models.EmailField('Accounts email', blank=True)
    payment_terms = models.CharField('Payment terms', max_length=120, blank=True)
    account_number = models.CharField('Our account number', max_length=40, blank=True)
    # Their SAHPRA licence, SA Pharmacy Council or other registration number: optional, with no expiry date
    # (Dr Czech, 6 Dec 2026). The column keeps its first name.
    sahpra_licence_number = models.CharField('SAHPRA/South African Pharmacy Council/Other registration number',
                                             max_length=40, blank=True)
    # Some suppliers only accept their own completed order form: no Meridian PDF is attached to the email.
    uses_own_order_form = models.BooleanField('Supplier-generated PDF', default=False)

    class Meta:
        ordering = ('name', 'pk')
        constraints = [
            models.UniqueConstraint(Lower('name'), 'company', name='unique_supplier_name_per_company'),
            models.CheckConstraint(condition=~models.Q(name=''), name='supplier_name_not_empty'),
        ]

    def __str__(self):
        return self.name

    def address_lines(self):
        """The address as a purchase order prints it, a line for each part that is filled in."""
        last = ' '.join(part for part in (self.address_city, self.address_postal_code) if part)
        return [part for part in (self.address_street, self.address_suburb, last) if part]


class SupplierProduct(CompanyScopedModel):
    """A catalogue product and the code used for it by this supplier."""

    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name='product_links')
    product = models.ForeignKey(MedicationProduct, on_delete=models.PROTECT, related_name='supplier_links')
    supplier_code = models.CharField(max_length=100)
    # The supplier's own wording and price list. A purchase order uses the catalogue reference price
    # (MedicationProduct.price) when no unit price is set here.
    description = models.CharField('Supplier description', max_length=255, blank=True)
    pack_size = models.CharField('Size', max_length=40, blank=True)
    unit_price = models.DecimalField('Unit price excl. VAT (R)', max_digits=10, decimal_places=2, null=True, blank=True,
                                     validators=[MinValueValidator(Decimal('0'))])

    class Meta:
        ordering = ('pk',)
        constraints = [
            models.UniqueConstraint(fields=('supplier', 'product'), name='unique_supplier_product'),
            models.UniqueConstraint(Lower('supplier_code'), 'supplier', name='unique_supplier_product_code'),
            models.CheckConstraint(condition=~models.Q(supplier_code=''), name='supplier_code_not_empty'),
            models.CheckConstraint(condition=models.Q(unit_price__isnull=True) | models.Q(unit_price__gte=0),
                                   name='supplier_product_price_not_negative'),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.supplier_id and self.supplier.company_id != self.company_id:
            errors['supplier'] = 'The supplier must belong to this practice.'
        if self.product_id and self.product.company_id != self.company_id:
            errors['product'] = 'The product must belong to this practice.'
        if not isinstance(self.supplier_code, str) or not self.supplier_code.strip():
            errors['supplier_code'] = 'Enter the supplier’s product code.'
        if errors:
            raise ValidationError(errors)
