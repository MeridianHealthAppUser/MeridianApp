from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import slugify


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Company(TimeStampedModel):
    """The tenancy boundary. A company represents a medical practice."""

    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True, max_length=80)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ('name',)
        verbose_name_plural = 'companies'

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class CompanyScopedQuerySet(models.QuerySet):
    def for_company(self, company):
        return self.filter(company=company)


class CompanyScopedModel(TimeStampedModel):
    """Base for all future clinical/business records that belong to one practice."""

    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name='%(app_label)s_%(class)s_records',
    )

    objects = CompanyScopedQuerySet.as_manager()

    class Meta:
        abstract = True


class CompanyMembership(TimeStampedModel):
    class Role(models.TextChoices):
        # The stored value predates clinician types; this role is clinical staff without admin rights.
        DOCTOR = 'doctor', 'Clinician'
        PRACTICE_ADMIN = 'practice_admin', 'Practice administrator'
        SUPER_ADMIN = 'super_admin', 'Super admin'

    class ClinicianType(models.TextChoices):
        DOCTOR = 'doctor', 'Doctor'
        DIETITIAN = 'dietitian', 'Dietitian'

    # Any clinician can be booked, assigned patients and keep clinical records.
    # Only prescribers can authorise treatment, compound or request blood tests.
    CLINICIAN_TYPES = tuple(ClinicianType.values)
    PRESCRIBER_TYPES = (ClinicianType.DOCTOR,)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='company_memberships',
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        related_name='memberships',
    )
    role = models.CharField(max_length=32, choices=Role.choices)
    clinician_type = models.CharField(max_length=16, choices=ClinicianType.choices, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('user', 'company'), name='one_role_per_user_per_company'),
            models.CheckConstraint(
                condition=~models.Q(role='practice_admin', clinician_type__in=('doctor', 'dietitian')),
                name='practice_admin_is_not_a_clinician',
            ),
        ]
        indexes = [models.Index(fields=('user', 'company', 'is_active'))]
        ordering = ('company__name', 'user__email')

    def __str__(self):
        return f'{self.user}: {self.company} ({self.get_role_display()})'

    def clean(self):
        super().clean()
        if self.role == self.Role.PRACTICE_ADMIN and self.clinician_type:
            raise ValidationError({'clinician_type': 'Practice administrators are not clinicians. Choose None.'})

    def save(self, *args, **kwargs):
        # Clinician access always carries a type; callers that predate types mean Doctor.
        if self.role == self.Role.DOCTOR and not self.clinician_type:
            self.clinician_type = self.ClinicianType.DOCTOR
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'clinician_type'}
        elif self.role == self.Role.PRACTICE_ADMIN and self.clinician_type:
            self.clinician_type = ''
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'clinician_type'}
        super().save(*args, **kwargs)

    @property
    def is_clinician(self):
        return self.clinician_type in self.CLINICIAN_TYPES

    @property
    def is_prescriber(self):
        return self.clinician_type in self.PRESCRIBER_TYPES

    @property
    def is_admin(self):
        """Practice admins and Super Admins run the practice; the Clinician role sees only Care."""
        return self.role in (self.Role.PRACTICE_ADMIN, self.Role.SUPER_ADMIN)

    @property
    def has_clinical_access(self):
        """Clinical records are open to clinicians and to Super Admins."""
        return self.is_clinician or self.role == self.Role.SUPER_ADMIN

    @property
    def title(self):
        """How the account menu names this person, e.g. "Dietitian" or "Super admin · Doctor"."""
        if self.role == self.Role.DOCTOR and self.clinician_type:
            return self.get_clinician_type_display()
        if self.clinician_type:
            return f'{self.get_role_display()} · {self.get_clinician_type_display()}'
        return self.get_role_display()


class DemoDataSet(CompanyScopedModel):
    """Persistent ownership for an explicitly created, removable synthetic dataset."""

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        CLEARED = 'cleared', 'Cleared'

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='created_demo_data_sets')
    cleared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='cleared_demo_data_sets')
    cleared_at = models.DateTimeField(null=True, blank=True)
    summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ('-created_at',)
        constraints = [
            models.UniqueConstraint(fields=('company',), condition=models.Q(status='active'),
                                    name='one_active_demo_set_per_company'),
            models.CheckConstraint(condition=models.Q(status__in=('active', 'cleared')),
                                   name='demo_data_set_valid_status'),
        ]


class Patient(CompanyScopedModel):
    """A company-local patient record optionally linked to a portal sign-on."""

    demo_data_set = models.ForeignKey(DemoDataSet, null=True, blank=True, on_delete=models.PROTECT,
                                      related_name='patients')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='patient_records',
    )
    class Title(models.TextChoices):
        MR = 'MR', 'Mr'
        MRS = 'MRS', 'Mrs'
        MS = 'MS', 'Ms'
        MISS = 'MISS', 'Miss'
        DR = 'DR', 'Dr'
        PROF = 'PROF', 'Prof'

    title = models.CharField(max_length=8, choices=Title.choices, blank=True)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    date_of_birth = models.DateField(null=True, blank=True)
    id_number = models.CharField(max_length=32, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    city = models.CharField(max_length=120, blank=True)
    assigned_doctor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_patients',
    )
    medical_record_number = models.CharField(max_length=64, blank=True)
    is_active = models.BooleanField(default=True)
    # Brought over from the practice's records from before the app (Zoho, behind the WordPress site) with
    # `manage.py import_legacy_patients`, rather than signed up through the screening (James and Dr Czech, 9 Dec 2026).
    # It stays set once they have a login: Insights tells new and legacy patients apart by it.
    is_legacy = models.BooleanField('Legacy patient', default=False)
    # Where a patient without a login is written to, such as their invite to the app; once they have a login its email
    # is used. Not unique: some legacy patients share an email with a partner or a parent.
    contact_email = models.EmailField('Contact email', blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('company', 'medical_record_number'),
                condition=~models.Q(medical_record_number=''),
                name='unique_patient_record_number_per_company',
            ),
            models.UniqueConstraint(
                fields=('company', 'user'),
                condition=models.Q(user__isnull=False),
                name='one_patient_login_per_company',
            ),
            models.UniqueConstraint(
                fields=('company', 'id_number'),
                condition=~models.Q(id_number=''),
                name='unique_patient_id_number_per_company',
            ),
        ]
        indexes = [
            models.Index(fields=('company', 'last_name', 'first_name')),
        ]
        ordering = ('last_name', 'first_name')

    def __str__(self):
        return f'{self.first_name} {self.last_name}'

    @property
    def email(self):
        """Their login's email, or the contact email of a patient without a login."""
        return self.user.email if self.user_id else self.contact_email

    @property
    def has_app_access(self):
        """They have a login to the patient app. Legacy patients are brought over without one ("No App Access")."""
        return self.user_id is not None

    def clean(self):
        super().clean()
        if self.assigned_doctor_id and self.company_id and not CompanyMembership.objects.filter(
            user_id=self.assigned_doctor_id,
            company_id=self.company_id,
            clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
            is_active=True,
        ).exists():
            raise ValidationError({
                'assigned_doctor': 'The assigned clinician must be active in this practice.'
            })

# Create your models here.
