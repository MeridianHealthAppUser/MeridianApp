"""Treatment review reminders: a "Treatment review due" task for the prescribing doctor when a prescription is near its
review date or end. A Super Admin can run the check from Review rules, and it runs by itself every day at 05:00
(run_daily_review_tasks, James 28 Nov 2026). A task acknowledgement is not clinical review."""

from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import DateField, DurationField, Exists, ExpressionWrapper, F, IntegerField, Min, OuterRef, Q
from django.db.models.functions import Cast, Coalesce, Least
from django.utils import timezone

from practices.models import Company, CompanyMembership
from practices.tenancy import require_enabled_company

from .clinical import _active_actor
from .models import AuthorizationReviewReminder, ClinicalTask, Shipment, TreatmentAuthorization
from .prescriptions import PAID_PAST_END, drop_past_end
from .services import record_audit
from .treatment import authorization_is_current, step_in_effect


def _lock_practice(company, actor):
    require_enabled_company(company)
    company = Company.objects.select_for_update().filter(pk=company.pk, is_active=True).first()
    _active_actor(actor)
    if company is None or not CompanyMembership.objects.filter(
        company=company, user=actor, role=CompanyMembership.Role.SUPER_ADMIN, is_active=True,
    ).exists():
        raise PermissionDenied('Only an active Super Admin can run this practice’s review check.')
    return company


def due_authorizations(*, company, on_date=None, within_days=30):
    if type(within_days) is not int or not 0 <= within_days <= 90:
        raise ValidationError('Choose a reminder window between 0 and 90 days.')
    today = on_date or timezone.localdate()
    interval = ExpressionWrapper(Cast('review_interval_days', output_field=IntegerField()) * timedelta(days=1), output_field=DurationField())
    doctor_due = Cast(F('starts_on') + interval, output_field=DateField())
    # A step of a starting plan that another step follows ends by moving on, not by needing a review.
    followed = TreatmentAuthorization.objects.filter(
        plan_key=OuterRef('plan_key'), plan_step__gt=OuterRef('plan_step'),
    ).exclude(status=TreatmentAuthorization.Status.CANCELLED)
    return TreatmentAuthorization.objects.for_company(company).filter(
        patient__company=company, patient__is_active=True, status__in=('active', 'expired'),
    ).exclude(Exists(followed)).select_related('patient', 'company', 'prescribed_by', 'product').annotate(
        subscription_due=Min('subscriptions__review_due_on', filter=~Q(subscriptions__status='cancelled')),
    ).annotate(
        review_due_date=Least('expires_on', doctor_due, Coalesce('subscription_due', 'expires_on')),
    ).filter(review_due_date__lte=today + timedelta(days=within_days)).order_by('review_due_date', 'pk')


@transaction.atomic
def refresh_review_tasks(*, company, actor, within_days=30, request=None):
    """A Super Admin's review check (Review rules)."""
    return _refresh(_lock_practice(company, actor), actor, within_days, request)


@transaction.atomic
def run_daily_review_tasks(company, *, within_days=30):
    """The 05:00 daily run: the same check, made by the system rather than a person (tasks and audit entries have no
    actor), so doctors find their reminders in My tasks when they sign in. Reminders already made are not repeated."""
    require_enabled_company(company)
    locked = Company.objects.select_for_update().filter(pk=company.pk, is_active=True).first()
    if locked is None:
        raise ValidationError('This practice is not active.')
    return _refresh(locked, None, within_days, None)


def _refresh(company, actor, within_days, request):
    today = timezone.localdate()
    stats = dict(due=0, created=0, existing=0, skipped_inactive_doctor=0, shipments_held=0, parcels_dropped=0)
    for authorization in due_authorizations(company=company, within_days=within_days).iterator(chunk_size=100):
        stats['due'] += 1
        if AuthorizationReviewReminder.objects.for_company(company).filter(authorization=authorization).exists():
            stats['existing'] += 1
            continue
        if not authorization.prescribed_by.is_active or not CompanyMembership.objects.filter(
            company=company, user_id=authorization.prescribed_by_id, clinician_type__in=CompanyMembership.PRESCRIBER_TYPES, is_active=True,
        ).exists():
            stats['skipped_inactive_doctor'] += 1
            continue
        task = ClinicalTask(company=company, patient=authorization.patient, created_by=actor,
                            assigned_to=authorization.prescribed_by, title='Treatment review due: acknowledge reminder',
                            description='Arrange doctor review. Completing this task only acknowledges the reminder; it does not renew treatment, change an authorisation or record a clinical review.',
                            priority=ClinicalTask.Priority.HIGH if authorization.review_due_date <= today else ClinicalTask.Priority.NORMAL,
                            due_at=timezone.make_aware(datetime.combine(authorization.review_due_date, time(9))))
        task.full_clean()
        task.save()
        reminder = AuthorizationReviewReminder(company=company, patient=authorization.patient, authorization=authorization,
                                               task=task, due_on=authorization.review_due_date)
        reminder.full_clean()
        reminder.save()
        record_audit(company=company, actor=actor, patient=authorization.patient, action='review_reminder.created',
                     target=reminder, request=request, metadata={'authorization_id': authorization.pk, 'task_id': task.pk})
        stats['created'] += 1
    # A parcel that can no longer go out by the last day of its prescription (which never moves: James, 12 Dec 2026)
    # is dropped: cancelled with the reason, so it leaves Manual Payments and Weekly Shipping and stays on record.
    late = Shipment.objects.for_company(company).filter(
        status__in=('draft', 'ready', 'held'), locked_at__isnull=True, authorization__isnull=False,
    ).select_related('company', 'patient', 'authorization')
    stats['parcels_dropped'] = len(drop_past_end(list(late), 'not paid or sent before then', actor=actor, request=request))
    # Holding is separate from reminders: paused, revoked or expired treatment
    # may need a safety hold even when no reminder can be assigned to a doctor.
    shipments = Shipment.objects.for_company(company).filter(status__in=('draft', 'ready', 'held')).select_related(
        'patient', 'authorization__company', 'authorization__patient', 'authorization__product', 'authorization__prescribed_by',
        'subscription__authorization__company', 'subscription__authorization__patient', 'subscription__authorization__product',
        'subscription__authorization__prescribed_by',
    )
    for shipment in shipments.iterator(chunk_size=100):
        authorization = shipment.authorization or (shipment.subscription.authorization if shipment.subscription else None)
        if authorization is None:
            continue
        # A parcel planned for a later step of a starting plan is checked against that step on its own date.
        day = max(today, shipment.scheduled_for) if authorization.plan_key else today
        authorization = step_in_effect(authorization, day)
        if authorization.company_id == company.pk and authorization.patient_id == shipment.patient_id and authorization_is_current(authorization, on_date=day):
            continue
        reason = 'Treatment authorisation is not currently valid. A doctor must review it before dispatch.'
        if shipment.status == Shipment.Status.HELD and (shipment.hold_reason == reason or shipment.hold_reason.startswith(PAID_PAST_END)):
            continue  # Already held: for this, or as paid for but past the prescription's end (drop_past_end).
        shipment.status, shipment.hold_reason = Shipment.Status.HELD, reason
        shipment.save(update_fields=('status', 'hold_reason', 'updated_at'))
        record_audit(company=company, actor=actor, patient=shipment.patient, action='review_reminder.shipment_held',
                     target=shipment, request=request, metadata={'authorization_id': authorization.pk})
        stats['shipments_held'] += 1
    return stats
