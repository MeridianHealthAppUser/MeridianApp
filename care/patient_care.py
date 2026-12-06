"""Patient self-service writes, always revalidated under the relevant locks."""

from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, IntegerField, Value
from django.db.models.functions import Cast
from django.utils import timezone

from practices.models import Company, CompanyMembership, Patient
from practices.tenancy import require_enabled_company
from .availability import SAST, open_slots_for_day
from .models import Appointment, AvailabilitySlot, LateFollowUpChange, PatientEvent, PatientSubscription
from .notifications import queue as notify
from .scheduling import ensure_clinician_available
from .services import record_audit


def _own_active_patient(company, patient, actor):
    require_enabled_company(company)
    if not getattr(actor, 'is_active', False) or not company.is_active or not patient.is_active or patient.user_id != actor.pk or patient.company_id != company.pk:
        raise PermissionDenied('You need an active patient record in the selected practice.')


def patient_busy_intervals(patient, day):
    """The patient's bookings across their own records, never another identity."""
    start = datetime.combine(day, time.min, tzinfo=SAST)
    end = start + timedelta(days=1)
    duration = ExpressionWrapper(Cast('duration_minutes', IntegerField()) * Value(timedelta(minutes=1)), output_field=DurationField())
    return Appointment.objects.filter(patient__user_id=patient.user_id, starts_at__lt=end).exclude(
        status__in=(Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW),
    ).annotate(patient_booking_end=ExpressionWrapper(F('starts_at') + duration, output_field=DateTimeField())).filter(
        patient_booking_end__gt=start,
    ).values_list('starts_at', 'patient_booking_end')


# Follow-ups (James, 28 Nov 2026, from the proposal's "one follow-up consultation per month included for active
# subscribers, enforced by the booking rules"): a patient books follow-ups only while their subscription runs, and one
# a calendar month. Booked, completed and no-show follow-ups count; cancelled ones don't, unless the patient cancelled
# or asked to move it less than 24 hours before it (James, 3 Dec 2026): that uses the month's follow-up up, and another
# one that month is charged (LateFollowUpChange). Staff can still book either, with a warning in the booking dialog.
LATE_CHANGE_HOURS = 24


def is_late_follow_up(appointment, now=None):
    """A follow-up less than 24 hours from its start (or already started): cancelling or moving it now for the patient
    uses that month's follow-up."""
    now = timezone.now() if now is None else now
    return (appointment.appointment_type == Appointment.Type.FOLLOW_UP
            and appointment.starts_at - now < timedelta(hours=LATE_CHANGE_HOURS))


def record_late_follow_up_change(appointment, *, kind, starts_at, actor):
    """Note that this follow-up, which was at starts_at, was cancelled or moved for the patient under 24 hours."""
    return LateFollowUpChange.objects.create(company_id=appointment.company_id, patient_id=appointment.patient_id,
                                             appointment=appointment, kind=kind, starts_at=starts_at, recorded_by=actor)


def late_change_note(starts_at):
    """How the patient's record explains it, after "Cancelled by the patient" or "Moved at the patient's request"."""
    return (f'less than 24 hours before it, so it counts as the {timezone.localtime(starts_at, SAST):%B} follow-up and '
            'another one that month is charged.')


def _month_bounds(day):
    start = day.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    return datetime.combine(start, time.min, tzinfo=SAST), datetime.combine(end, time.min, tzinfo=SAST)
def has_active_subscription(patient):
    """A subscription still running: paid up, or with a payment being retried. Paused and cancelled ones don't count."""
    return PatientSubscription.objects.filter(patient=patient, status__in=(
        PatientSubscription.Status.ACTIVE, PatientSubscription.Status.PAYMENT_RETRY)).exists()


def follow_up_that_month(patient, day, *, exclude=None):
    """The patient's follow-up in day's calendar month (not cancelled), if any; exclude is one being moved."""
    start, end = _month_bounds(day)
    rows = Appointment.objects.filter(
        patient=patient, appointment_type=Appointment.Type.FOLLOW_UP, starts_at__gte=start, starts_at__lt=end,
    ).exclude(status=Appointment.Status.CANCELLED)
    if exclude is not None:
        rows = rows.exclude(pk=exclude.pk)
    return rows.order_by('starts_at').first()


def late_change_that_month(patient, day):
    """The patient's first late cancellation or late move of a follow-up in day's calendar month, if any."""
    start, end = _month_bounds(day)
    return LateFollowUpChange.objects.filter(patient=patient, starts_at__gte=start, starts_at__lt=end).order_by('starts_at').first()


def _day(appointment):
    on = timezone.localtime(appointment.starts_at, SAST)
    return f'{on:%a}, {on:%-d %b}'


def _month(late):
    return f'{timezone.localtime(late.starts_at, SAST):%B}'


def patient_follow_up_notice(patient, day=None):
    """Why this patient can't book a follow-up (on day, if given) themselves, or ''."""
    if not has_active_subscription(patient):
        return ('Follow-ups are included with an active subscription. Start your subscription on My Treatment to book '
                'one, or message the practice.')
    other = follow_up_that_month(patient, day) if day else None
    if other:
        return (f'You already have a follow-up on {_day(other)}. One follow-up is included each calendar month, '
                'so choose a date in another month.')
    late = late_change_that_month(patient, day) if day else None
    if late:
        done = 'cancelled' if late.kind == LateFollowUpChange.Kind.CANCELLED else 'moved at your request'
        return (f'Your follow-up on {_day(late)} was {done} less than 24 hours before it, so it counts as your '
                f'{_month(late)} follow-up. Another follow-up in {_month(late)} is charged: message the practice to '
                'book one, or choose a date in another month.')
    return ''


def staff_follow_up_warning(patient, day, *, exclude=None):
    """What staff booking a follow-up for patient on day should know; they can still book it. '' when nothing."""
    other = follow_up_that_month(patient, day, exclude=exclude)
    if other:
        return (f'{patient} already has a follow-up on {_day(other)}. Patients can book one follow-up a calendar '
                'month; you can still book this one.')
    late = late_change_that_month(patient, day)
    if late:
        done = 'cancelled' if late.kind == LateFollowUpChange.Kind.CANCELLED else 'asked to move'
        return (f'{patient} {done} their follow-up on {_day(late)} less than 24 hours before it, so it counts as their '
                f'{_month(late)} follow-up and another one that month is charged. You can still book this one.')
    if not has_active_subscription(patient):
        return (f'{patient} has no active subscription. Patients need one to book follow-ups themselves; you can '
                'still book this one.')
    return ''


@transaction.atomic
def book_patient_appointment(*, company, patient, actor, clinician_id, starts_at, appointment_type, request=None):
    # All patient self-bookings acquire both identity locks in a stable order;
    # clinician availability edits and existing booking services share the
    # clinician lock. This also serialises one patient's bookings with two doctors.
    if type(clinician_id) is not int or clinician_id <= 0:
        raise ValidationError('Choose an available doctor.')
    locked = {user.pk: user for user in get_user_model().objects.select_for_update().filter(
        pk__in=sorted({actor.pk, clinician_id}),
    ).order_by('pk')}
    actor = locked.get(actor.pk)
    clinician = locked.get(clinician_id)
    company = Company.objects.get(pk=company.pk)
    patient = Patient.objects.select_for_update().get(pk=patient.pk)
    if actor is None:
        raise PermissionDenied('Your account is no longer active.')
    _own_active_patient(company, patient, actor)
    if clinician is None or not clinician.is_active or not CompanyMembership.objects.filter(
        user=clinician, company=company, is_active=True, clinician_type__in=CompanyMembership.CLINICIAN_TYPES,
    ).exists():
        raise ValidationError('This clinician is no longer available in this practice.')
    if appointment_type != Appointment.Type.FOLLOW_UP:
        raise ValidationError('Patients can book 15-minute follow-up appointments only.')
    if not isinstance(starts_at, datetime) or timezone.is_naive(starts_at) or starts_at <= timezone.now():
        raise ValidationError('Choose a future appointment time.')
    if timezone.localdate(starts_at, SAST) > timezone.localdate(timezone.now(), SAST) + timedelta(days=90):
        raise ValidationError('Choose an appointment within the next 90 days.')
    # A duplicate browser submission returns the existing booking without adding
    # another appointment, event or audit row.
    existing = Appointment.objects.for_company(company).filter(
        patient=patient, clinician=clinician, starts_at=starts_at, appointment_type=appointment_type,
        duration_minutes=15, status=Appointment.Status.BOOKED,
    ).first()
    if existing:
        return existing, False
    day = timezone.localdate(starts_at, SAST)
    notice = patient_follow_up_notice(patient, day)
    if notice:
        raise ValidationError(notice)
    slots = open_slots_for_day(company=company, clinicians=[clinician], day=day, duration_minutes=15, limit=1000)
    slot = next((slot for slot in slots if slot.starts_at == starts_at), None)
    if slot is None:
        raise ValidationError('This time is no longer available. Choose another time.')
    ensure_clinician_available(company=company, clinician=clinician, starts_at=starts_at, duration_minutes=15)
    ends_at = starts_at + timedelta(minutes=15)
    if any(starts_at < finish and ends_at > begin for begin, finish in patient_busy_intervals(patient, day)):
        raise ValidationError('You already have an appointment that overlaps this time. Choose another time.')
    appointment = Appointment(company=company, patient=patient, clinician=clinician,
                              starts_at=starts_at, duration_minutes=15, appointment_type=appointment_type)
    appointment.full_clean()
    appointment.save()
    if slot.pk is not None:
        AvailabilitySlot.objects.filter(pk=slot.pk, company=company, is_booked=False, appointment__isnull=True).update(
            is_booked=True, appointment=appointment, updated_at=timezone.now(),
        )
    PatientEvent.objects.create(
        company=company, patient=patient, category=PatientEvent.Category.APPOINTMENT,
        title='Appointment booked',
        detail=f'{appointment.get_appointment_type_display()} with {clinician.full_name} on {timezone.localtime(starts_at, SAST):%d %B %Y at %H:%M}.',
        source_type=appointment._meta.label_lower, source_id=str(appointment.pk), is_patient_visible=True,
    )
    record_audit(company=company, actor=actor, patient=patient, action='appointment.patient_booked', target=appointment, request=request)
    notify('appointment_booked', appointment.pk, actor.pk)
    return appointment, True
