"""Reversible, practice-scoped archiving that retains clinical and financial history."""
from datetime import datetime, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from care.models import (
    AdministrativeFollowUp, Appointment, AuditEvent, ClinicalEncounter, ClinicalTask, CompoundingRecord,
    DebitMandate, DosePriceChange, HelpRequest, Invoice, LabRequest, MedicationDose, MedicationProduct,
    PatientDataRequest, PatientSubscription, Payment, PharmacyOrder, PharmacyOrderItem, PurchaseOrder,
    PurchaseOrderItem, Shipment, ShipmentItem, StartingPlan, StartingPlanStep, StockMovement,
    SubscriptionCycle, TreatmentAuthorization,
)
from care.services import record_audit
from .management_services import require_super_admin
from .models import Company, CompanyMembership, Patient
from .tenancy import require_enabled_company


ARCHIVE_KINDS = {
    'patients': Patient,
    'products': MedicationProduct,
    'doses': MedicationDose,
    'plans': StartingPlan,
    'doctors': CompanyMembership,
    'practice-admins': CompanyMembership,
}
_STAFF_ROLES = {'doctors': CompanyMembership.Role.DOCTOR,
                'practice-admins': CompanyMembership.Role.PRACTICE_ADMIN}
_OPEN_TASKS = (ClinicalTask.Status.OPEN, ClinicalTask.Status.IN_PROGRESS)
_CLOSED_SHIPMENTS = (Shipment.Status.DELIVERED, Shipment.Status.CANCELLED)


def _model(kind):
    try:
        return ARCHIVE_KINDS[kind]
    except (KeyError, TypeError):
        raise ValidationError('Choose a supported record type.')


def archive_queryset(company, kind):
    """All eligible active and archived records, always restricted to one enabled practice."""
    model = _model(kind)
    require_enabled_company(company)
    records = model.objects.filter(company=company)
    if kind in _STAFF_ROLES:
        return records.filter(role=_STAFF_ROLES[kind]).select_related('user')
    return records


def _scoped_record(company, kind, record):
    model = _model(kind)
    require_enabled_company(company)
    if not isinstance(record, model) or not record.pk or record.company_id != company.pk:
        raise ValidationError('Choose a record in this practice.')
    # Blocker inspection also supports a Super Admin clinician losing clinical
    # access through the existing roles editor. Archive mutations are stricter.
    current = model.objects.filter(company=company, pk=record.pk).first()
    if current is None:
        raise ValidationError('This record is no longer available in this practice.')
    return current


def _open_orders(company):
    return PharmacyOrder.objects.filter(company=company).exclude(status=PharmacyOrder.Status.CANCELLED).exclude(
        status=PharmacyOrder.Status.ACCEPTED, shipment__status__in=_CLOSED_SHIPMENTS).exclude(
        status=PharmacyOrder.Status.DRAFT, items__isnull=True)


def _unfinished_appointments(company, **filters):
    from care.availability import _appointment_end

    return Appointment.objects.filter(company=company, status=Appointment.Status.BOOKED, **filters).annotate(
        archive_ends_at=_appointment_end()).filter(archive_ends_at__gt=timezone.now())


def _billing_blockers(company, subscriptions, *, patient=None, products=None):
    reasons = []
    if subscriptions.exclude(status=PatientSubscription.Status.CANCELLED).exists():
        reasons.append('Cancel or complete all subscriptions, including paused subscriptions, before archiving.')
    cycles = SubscriptionCycle.objects.filter(company=company, subscription__in=subscriptions)
    if patient is not None:
        cycles = SubscriptionCycle.objects.filter(company=company, patient=patient)
    if cycles.filter(status__in=(SubscriptionCycle.Status.PENDING, SubscriptionCycle.Status.FAILED)).exists():
        reasons.append('Resolve pending or failed billing periods before archiving.')
    # Match billing's four-week fallback for older cycles with no saved end date.
    today = timezone.localdate()
    current_paid = Q(ends_on__gte=today) | Q(ends_on__isnull=True, starts_on__gte=today - timedelta(days=27))
    if cycles.filter(current_paid, status=SubscriptionCycle.Status.PAID).exists():
        reasons.append('Wait until current and future paid billing periods have ended before archiving.')
    payments = Payment.objects.filter(company=company)
    invoices = Invoice.objects.filter(company=company)
    if patient is not None:
        payments, invoices = payments.filter(patient=patient), invoices.filter(patient=patient)
    else:
        financial_links = Q(subscription__in=subscriptions) | Q(subscription_cycle__in=cycles)
        if products is not None:
            financial_links |= Q(pharmacy_order__items__product__in=products,
                                 pharmacy_order__items__company=company)
            financial_links |= Q(shipment__items__product__in=products, shipment__items__company=company)
        payments = payments.filter(financial_links)
        invoices = invoices.filter(Q(subscription_cycle__in=cycles) | Q(payment__in=payments))
    if payments.filter(status=Payment.Status.PENDING).exists():
        reasons.append('Resolve pending payments before archiving.')
    if invoices.filter(status__in=(Invoice.Status.DRAFT, Invoice.Status.ISSUED)).exists():
        reasons.append('Resolve draft or unpaid invoices before archiving.')
    mandates = DebitMandate.objects.filter(company=company)
    mandates = mandates.filter(patient=patient) if patient is not None else mandates.filter(subscription__in=subscriptions)
    if mandates.filter(status__in=(DebitMandate.Status.PENDING, DebitMandate.Status.UPDATE_NEEDED)).exists():
        reasons.append('Resolve pending payment approvals before archiving.')
    return reasons


def _clinical_blockers(company, *, patient=None, clinician=None):
    reasons = []
    filters = {'patient': patient} if patient is not None else {'clinician': clinician}
    if ClinicalEncounter.objects.filter(company=company, **filters).exclude(status=ClinicalEncounter.Status.SIGNED).exists():
        reasons.append('Complete and sign unfinished consultations before archiving.')
    filters = {'patient': patient} if patient is not None else {'requested_by': clinician}
    if LabRequest.objects.filter(company=company, **filters).exclude(status=LabRequest.Status.REVIEWED).exists():
        reasons.append('Complete outstanding blood tests and result reviews before archiving.')
    filters = {'patient': patient} if patient is not None else {'clinician': clinician}
    if CompoundingRecord.objects.filter(company=company, **filters,
        status__in=(CompoundingRecord.Status.DRAFT, CompoundingRecord.Status.READY)).exists():
        reasons.append('Complete or cancel unfinished compounding requests before archiving.')
    filters = {'patient': patient} if patient is not None else {'assigned_to': clinician}
    if ClinicalTask.objects.filter(company=company, status__in=_OPEN_TASKS, **filters).exists():
        reasons.append('Complete or reassign open tasks before archiving.')
    return reasons


def _live_authorizations(authorizations):
    return authorizations.filter(status__in=(TreatmentAuthorization.Status.ACTIVE, TreatmentAuthorization.Status.PAUSED),
                                 expires_on__gte=timezone.localdate())


def _subscriptions_for_authorizations(company, authorizations):
    keys = authorizations.exclude(plan_key__isnull=True).values('plan_key')
    return PatientSubscription.objects.filter(company=company).filter(
        Q(authorization__in=authorizations) | Q(authorization__company=company, authorization__plan_key__in=keys))


def _catalogue_authorizations(company, kind, record):
    authorizations = TreatmentAuthorization.objects.filter(company=company)
    if kind == 'products':
        return authorizations.filter(product=record)
    if kind == 'doses':
        return authorizations.filter(dose=record)
    # Prescriptions retain their own steps, rather than a template FK. Only the
    # actual initiation audit connects a template to those immutable records.
    ids = set()
    for audit in AuditEvent.objects.filter(company=company, action='prescription.initiated',
                                           metadata__starting_plan_id=record.pk).only('target_id', 'metadata'):
        steps = audit.metadata.get('steps', [])
        if isinstance(steps, list):
            ids.update(value for value in steps if type(value) is int)
        if audit.target_id.isdigit():
            ids.add(int(audit.target_id))
    initiated = authorizations.filter(pk__in=ids)
    keys = initiated.exclude(plan_key__isnull=True).values('plan_key')
    return authorizations.filter(Q(pk__in=ids) | Q(plan_key__in=keys))


def _catalogue_blockers(company, kind, record):
    authorizations = _catalogue_authorizations(company, kind, record)
    reasons = []
    if _live_authorizations(authorizations).exists():
        reasons.append('End or replace current and future prescriptions using this record before archiving.')
    subscriptions = _subscriptions_for_authorizations(company, authorizations)
    products = MedicationProduct.objects.filter(company=company, pk=record.pk) if kind == 'products' else None
    reasons.extend(_billing_blockers(company, subscriptions, products=products))
    shipments = Shipment.objects.filter(company=company).exclude(status__in=_CLOSED_SHIPMENTS)
    if kind == 'products':
        has_shipments = ShipmentItem.objects.filter(company=company, product=record, shipment__in=shipments).exists()
        if MedicationDose.objects.filter(company=company, pen=record, is_active=True).exists():
            reasons.append('Archive active doses that use this product before archiving the product.')
        on_hand = StockMovement.objects.filter(company=company, product=record).aggregate(total=Sum('quantity'))['total'] or 0
        if on_hand:
            reasons.append(f'Reconcile stock on hand to zero before archiving this product (currently {on_hand}).')
    else:
        has_shipments = shipments.filter(Q(authorization__in=authorizations) |
                                         Q(subscription__in=subscriptions)).exists()
    if has_shipments:
        reasons.append('Complete or cancel open shipments using this record before archiving.')
    if kind == 'products':
        if PharmacyOrderItem.objects.filter(company=company, product=record, order__in=_open_orders(company)).exists():
            reasons.append('Complete or cancel open pharmacy requests using this product before archiving.')
        if PurchaseOrderItem.objects.filter(company=company, product=record,
            purchase_order__company=company, purchase_order__status=PurchaseOrder.Status.OPEN,
            quantity_received__lt=F('quantity')).exists():
            reasons.append('Receive or cancel outstanding purchase orders for this product before archiving.')
    if kind == 'doses':
        if StartingPlan.objects.filter(company=company, is_active=True).filter(
            Q(then_dose=record) | Q(steps__company=company, steps__dose=record)).exists():
            reasons.append('Archive active starting plans that use this dose before archiving the dose.')
        if DosePriceChange.objects.filter(company=company, dose=record, applied_at__isnull=True,
                                          cancelled_at__isnull=True).exists():
            reasons.append('Apply or cancel scheduled price changes before archiving this dose.')
    return reasons


def archive_blockers(company, kind, record):
    """Human-readable unfinished-work reasons; completed historical references never block."""
    record = _scoped_record(company, kind, record)
    if kind in ('products', 'doses', 'plans'):
        return _catalogue_blockers(company, kind, record)
    if kind == 'patients':
        subscriptions = PatientSubscription.objects.filter(company=company, patient=record)
        reasons = _billing_blockers(company, subscriptions, patient=record)
        if _live_authorizations(TreatmentAuthorization.objects.filter(company=company, patient=record)).exists():
            reasons.append('End or replace current and future prescriptions before archiving this patient.')
        if Shipment.objects.filter(company=company, patient=record).exclude(status__in=_CLOSED_SHIPMENTS).exists():
            reasons.append('Complete or cancel all open shipments before archiving this patient.')
        if _open_orders(company).filter(patient=record).exists():
            reasons.append('Complete or cancel open pharmacy requests before archiving this patient.')
        if _unfinished_appointments(company, patient=record).exists():
            reasons.append('Complete or cancel current and future booked appointments before archiving.')
        reasons.extend(_clinical_blockers(company, patient=record))
        if HelpRequest.objects.filter(company=company, patient=record, status=HelpRequest.Status.OPEN).exists():
            reasons.append('Resolve open help requests before archiving this patient.')
        if PatientDataRequest.objects.filter(company=company, patient=record,
            status__in=(PatientDataRequest.Status.OPEN, PatientDataRequest.Status.IN_REVIEW)).exists():
            reasons.append('Resolve open information requests before archiving this patient.')
        if AdministrativeFollowUp.objects.filter(company=company, subscription__in=subscriptions,
                                                 status=AdministrativeFollowUp.Status.OPEN).exists():
            reasons.append('Complete outstanding administrative follow-ups before archiving this patient.')
        return reasons
    user = record.user
    reasons = []
    if kind == 'doctors':
        if Patient.objects.filter(company=company, assigned_doctor=user, is_active=True).exists():
            reasons.append('Reassign active patients before archiving this clinician.')
        if _unfinished_appointments(company, clinician=user).exists():
            reasons.append('Complete, cancel or reassign current and future booked appointments before archiving.')
        authorizations = TreatmentAuthorization.objects.filter(company=company, prescribed_by=user)
        if _live_authorizations(authorizations).exists():
            reasons.append('Transfer or end current and future prescriptions before archiving this clinician.')
        if _subscriptions_for_authorizations(company, authorizations).exclude(
            status=PatientSubscription.Status.CANCELLED).exists():
            reasons.append('Transfer prescriptions linked to ongoing subscriptions before archiving this clinician.')
        reasons.extend(_clinical_blockers(company, clinician=user))
    elif ClinicalTask.objects.filter(company=company, assigned_to=user, status__in=_OPEN_TASKS).exists():
        reasons.append('Complete or reassign open tasks before archiving this administrator.')
    if AdministrativeFollowUp.objects.filter(company=company, assigned_to=user,
                                             status=AdministrativeFollowUp.Status.OPEN).exists():
        reasons.append('Complete or reassign outstanding administrative follow-ups before archiving.')
    return reasons


def restore_blockers(company, kind, record):
    """Explain unavailable dependencies before a restore, using current scoped records."""
    record = _scoped_record(company, kind, record)
    if kind in _STAFF_ROLES:
        if not record.user.is_active:
            return ['A globally inactive account cannot be restored from a practice.']
    elif kind == 'patients' and record.assigned_doctor_id:
        if not CompanyMembership.objects.filter(company=company, user_id=record.assigned_doctor_id,
            user__is_active=True, is_active=True, clinician_type__in=CompanyMembership.CLINICIAN_TYPES).exists():
            return ['Restore this patient’s assigned clinician before restoring the patient.']
    elif kind == 'doses':
        if not MedicationProduct.objects.filter(company=company, pk=record.pen_id, is_active=True,
                                                requires_authorisation=True).exists():
            return ['Restore this dose’s product before restoring the dose.']
        if MedicationDose.objects.filter(company=company, pen__name=record.pen.name, amount_mg=record.amount_mg,
            frequency=record.frequency, is_active=True).exclude(pk=record.pk).exists():
            return ['This medicine already offers an active dose with the same amount and frequency. '
                    'Archive the replacement dose before restoring this one.']
    elif kind == 'plans':
        from care.starting_plans import check_plan

        steps = list(StartingPlanStep.objects.filter(company=company, plan=record).select_related('dose__pen'))
        try:
            if record.steps.exclude(company=company).exists():
                raise ValidationError('Every starting plan step must belong to this practice.')
            if any(dose.pen.company_id != company.pk for dose in [record.then_dose, *(step.dose for step in steps)]):
                raise ValidationError('Every starting plan product must belong to this practice.')
            check_plan(company=company, medicine=record.medicine,
                steps=[(step.dose, step.weeks) for step in steps], then_dose=record.then_dose,
                default_weeks=record.default_weeks)
        except ValidationError as error:
            return ['Restore or correct the plan’s doses and products before restoring the plan.', *error.messages]
    return []


@transaction.atomic
def set_record_archived(*, company, actor, kind, record, archived, expected_updated_at=None, request=None):
    """Archive or restore one eligible record, never delete or rewrite related history."""
    company = Company.objects.select_for_update().filter(pk=company.pk).first()
    if company is None:
        raise PermissionDenied('The selected practice is no longer available.')
    require_super_admin(actor, company)
    if type(archived) is not bool:
        raise ValidationError('Choose whether to archive or restore this record.')
    _scoped_record(company, kind, record)
    record = archive_queryset(company, kind).select_for_update().filter(pk=record.pk).first()
    if record is None:
        raise ValidationError('This record cannot be archived or restored in this section.')
    if expected_updated_at is not None:
        expected = expected_updated_at.isoformat() if isinstance(expected_updated_at, datetime) else expected_updated_at
        if record.updated_at.isoformat() != expected:
            raise ValidationError('This record changed in another tab. Reload before archiving or restoring it.')
    if record.is_active == (not archived):
        return record
    blockers = archive_blockers(company, kind, record) if archived else restore_blockers(company, kind, record)
    if blockers:
        raise ValidationError(blockers)
    record.is_active = not archived
    record.save(update_fields=('is_active', 'updated_at'))
    record_audit(company=company, actor=actor, action='record.archived' if archived else 'record.restored',
        target=record, request=request, metadata={'kind': kind, 'previous_active': archived,
                                               'is_active': not archived})
    return record
