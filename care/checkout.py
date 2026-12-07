"""Initial-consultation checkout and lead conversion.

The fee is paid by card on Peach's form (4 Dec 2026) while Peach Payments is the payment provider and has its keys
(card_checkout_available). start_card_checkout holds the chosen time and makes a ConsultCheckout; the screening's card
page opens Peach's form for it; settle_card_checkout applies Peach's answer. Paid, the consultation is booked at once:
login, patient record, booking, invoice and payment. If the time was taken while they paid, the payment waits for them
to choose another (book_paid_checkout, no second payment), and the enquiry goes on the Please call list in case they
don't come back.

The configured CHECKOUT_TEST_CODE still settles the consultation at R0 with no card (complete_checkout), for testing.
Without Peach it is the only way through. Instant EFT stays hidden (James, 1 Dec 2026).
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from practices.models import CompanyMembership, Patient
from practices.tenancy import company_is_enabled

from .availability import SAST, open_slots_for_day
from .sa_id import birth_date_from_id
from .billing import billed_to, money
from .followups import close_callbacks
from .models import (
    Appointment, AvailabilitySlot, CallbackRequest, ConsentRecord, ConsultCheckout, Invoice, InvoiceLine, Lead, Payment,
    PatientEvent, PracticeSettings, ScreeningQuestionnaire,
)
from .notifications import queue as notify
from .payment_providers import Collection, consult_reference, provider_named
from .peach import CHECKOUT_PREFIX
from .scheduling import ensure_clinician_available, ensure_patient_available
from .services import record_audit


logger = logging.getLogger(__name__)
CONSULT_MINUTES = 30
BOOKING_DAYS = 90
# How long a time stays held from other enquiries while someone pays for it (Peach's card form lasts 30 minutes).
HOLD_MINUTES = 15
PAYMENT_UNAVAILABLE = 'Online payment is not connected yet, so no payment was taken. Your enquiry is still saved.'
ACCOUNT_EXISTS = 'An account already uses this email address. Sign in with it, then return to this checkout.'
TIME_TAKEN = 'This time is no longer available. Choose another time.'


def card_checkout_available():
    """Whether the consultation fee is paid by card: Peach Payments is the payment provider and has its keys."""
    return settings.PAYMENT_PROVIDER == 'peach' and bool(settings.PEACH_ENTITY_ID and settings.PEACH_ACCESS_TOKEN)


def can_check_out(lead, questionnaire):
    """Booking is open to anyone the practice's screening rules let continue (Screening Setup), on every site since
    28 Nov 2026, not only with DEBUG on. Paying still needs the test code until card payment is connected."""
    return bool(questionnaire and lead.screening_status == Lead.ScreeningStatus.CLEARED and
                lead.stage not in (Lead.Stage.CONVERTED, Lead.Stage.CLOSED) and not lead.converted_patient_id)


def is_test_code(code):
    expected = settings.CHECKOUT_TEST_CODE
    if not expected or not isinstance(code, str):
        return False
    return secrets.compare_digest(code.strip().casefold().encode(), expected.casefold().encode())


@dataclass(frozen=True)
class Quote:
    fee: Decimal
    discount: Decimal = Decimal('0.00')
    code: str = ''

    @property
    def total(self):
        return self.fee - self.discount


def quote_for(pricing, code=''):
    """The initial-consultation price. No fee is invented for an unconfigured practice."""
    if pricing is None:
        return None
    fee = pricing.initial_consult_fee
    if is_test_code(code):
        return Quote(fee=fee, discount=fee, code=settings.CHECKOUT_TEST_CODE)
    return Quote(fee=fee)


def checkout_identity(lead, user):
    """Which login a conversion would use. It never takes over someone else's account."""
    if user is not None and user.is_authenticated:
        if user.email.casefold() != lead.email.casefold():
            return 'other_account'
        if Patient.objects.filter(company_id=lead.company_id, user=user).exists():
            return 'already_patient'
        return 'signed_in'
    if get_user_model().objects.filter(email__iexact=lead.email).exists():
        return 'sign_in_required'
    return 'new_account'


def held_times(company, lead=None):
    """(doctor id, start) of each time another enquiry is paying for now (not this lead's own): no one else can book it
    for HOLD_MINUTES."""
    held = ConsultCheckout.objects.filter(company=company, status=ConsultCheckout.Status.PENDING,
                                          created_at__gte=timezone.now() - timedelta(minutes=HOLD_MINUTES))
    if lead is not None:
        held = held.exclude(lead=lead)
    return set(held.values_list('clinician_id', 'starts_at'))


def consultation_slots(company, day, limit=100, lead=None, held=None):
    # The initial consultation decides treatment, so only doctors are bookable here. A time someone else is paying for
    # is left out.
    doctors = get_user_model().objects.filter(
        is_active=True, company_memberships__company=company, company_memberships__is_active=True,
        company_memberships__clinician_type__in=CompanyMembership.PRESCRIBER_TYPES,
    ).distinct()
    held = held_times(company, lead) if held is None else held
    slots = open_slots_for_day(company=company, clinicians=doctors, day=day, duration_minutes=CONSULT_MINUTES,
                               limit=limit + len(held))
    return [slot for slot in slots if (slot.clinician_id, slot.starts_at) not in held][:limit]


def open_days(company, first, last, lead=None):
    """The days from first to last (inclusive, within the booking window) with a free consultation time, for the
    booking calendar (1 Dec 2026)."""
    today = timezone.localdate()
    first, last = max(first, today), min(last, today + timedelta(days=BOOKING_DAYS))
    held = held_times(company, lead)
    days = []
    day = first
    while day <= last:
        if consultation_slots(company, day, limit=1, held=held):
            days.append(day)
        day += timedelta(days=1)
    return days


@dataclass(frozen=True)
class CheckoutResult:
    user: object
    patient: Patient
    appointment: Appointment
    payment: Payment
    account_created: bool


def _create_login(lead):
    """A new login with no password yet: they choose one straight after paying, already signed in (Dr Czech, 1 Dec
    2026; accounts.views.AccountPasswordSetView), and the welcome email links there too."""
    User = get_user_model()
    if User.objects.filter(email__iexact=lead.email).exists():
        raise ValidationError(ACCOUNT_EXISTS)
    user = User(email=User.objects.normalize_email(lead.email), first_name=lead.first_name, last_name=lead.last_name)
    user.set_unusable_password()
    try:
        with transaction.atomic():
            user.save()
    except IntegrityError:
        raise ValidationError(ACCOUNT_EXISTS) from None
    return user


TITLE_FOR_SEX = {'male': Patient.Title.MR, 'female': Patient.Title.MS}


def _create_patient(company, lead, user, clinician):
    if Patient.objects.filter(company=company, user=user).exists():
        raise ValidationError('You already have a patient record at this practice. Book from your patient portal instead.')
    if lead.id_number and Patient.objects.filter(company=company, id_number=lead.id_number).exists():
        raise ValidationError('A patient record with this ID or passport number already exists. Contact the practice to link it to your login.')
    # The clinician of the first booking becomes the patient's assigned clinician.
    questionnaire = lead.questionnaires.filter(stage=1).first()
    answers = (questionnaire.answers or {}) if questionnaire else {}
    # Screenings before 30 Nov 2026 asked Title; since then Sex gives Mr or Ms, and no answer leaves it blank (James,
    # 7 Dec 2026).
    title = answers.get('title', '')
    if title not in Patient.Title.values:
        title = TITLE_FOR_SEX.get(answers.get('gender'), '')
    # Read from a South African ID number when it matches the age given in screening; otherwise left blank.
    screened_on = timezone.localdate(questionnaire.submitted_at) if questionnaire and questionnaire.submitted_at else None
    patient = Patient(company=company, user=user, first_name=lead.first_name, last_name=lead.last_name, title=title,
                      date_of_birth=birth_date_from_id(lead.id_number, age=answers.get('age'), on=screened_on),
                      id_number=lead.id_number, phone=lead.phone, assigned_doctor=clinician)
    patient.full_clean()
    try:
        with transaction.atomic():
            patient.save()
    except IntegrityError:
        raise ValidationError('A patient record with these details already exists. Contact the practice.') from None
    return patient


def _lock_users(*ids):
    """Identity locks first, in a stable order, as every booking service does."""
    ids = sorted({pk for pk in ids if pk})
    return {row.pk: row for row in get_user_model().objects.select_for_update().filter(pk__in=ids).order_by('pk')}


def _bookable(lead):
    """The enquiry, locked, and its practice, while it can still be booked online."""
    lead = Lead.objects.select_for_update().get(pk=lead.pk)
    company = lead.company
    if not company.is_active or not company_is_enabled(company):
        raise ValidationError('This practice is no longer accepting appointments.')
    questionnaire = ScreeningQuestionnaire.objects.for_company(company).filter(lead=lead, stage=1).first()
    if not can_check_out(lead, questionnaire):
        raise ValidationError('This enquiry can no longer be booked online. The practice will contact you.')
    return lead, company


def _fee(company, code=''):
    quote = quote_for(PracticeSettings.objects.for_company(company).first(), code)
    if quote is None:
        raise ValidationError('The practice has not set its consultation fee yet, so booking is unavailable.')
    return quote


def _free_time(company, lead, locked, clinician_id, starts_at):
    """The doctor and their free slot at this time, for this enquiry. Raises if either is gone, or someone else is
    paying for it."""
    clinician = locked.get(clinician_id)
    if clinician is None or not clinician.is_active or not CompanyMembership.objects.filter(
        user=clinician, company=company, is_active=True, clinician_type__in=CompanyMembership.PRESCRIBER_TYPES,
    ).exists():
        raise ValidationError('This doctor is no longer available. Choose another time.')
    if not isinstance(starts_at, datetime) or timezone.is_naive(starts_at) or starts_at <= timezone.now():
        raise ValidationError('Choose a future consultation time.')
    day = timezone.localdate(starts_at, SAST)
    if day > timezone.localdate(timezone.now(), SAST) + timedelta(days=BOOKING_DAYS):
        raise ValidationError(f'Choose a consultation within the next {BOOKING_DAYS} days.')
    if (clinician_id, starts_at) in held_times(company, lead):
        raise ValidationError(TIME_TAKEN)
    slots = open_slots_for_day(company=company, clinicians=[clinician], day=day, duration_minutes=CONSULT_MINUTES, limit=1000)
    slot = next((slot for slot in slots if slot.starts_at == starts_at), None)
    if slot is None:
        raise ValidationError(TIME_TAKEN)
    ensure_clinician_available(company=company, clinician=clinician, starts_at=starts_at, duration_minutes=CONSULT_MINUTES)
    return clinician, slot


def _signed_in_account(lead, locked, user_id):
    account = locked.get(user_id)
    if account is None or not account.is_active:
        raise ValidationError('Your account is no longer active.')
    if account.email.casefold() != lead.email.casefold():
        raise ValidationError('You are signed in with a different email address from this enquiry. Sign out, then return to this checkout.')
    return account


def _require_time(clinician_id):
    if type(clinician_id) is not int or clinician_id <= 0:
        raise ValidationError('Choose an available consultation time.')


def _convert(*, company, lead, account, account_created, clinician, slot, starts_at, quote, checkout=None, request=None):
    """Make the enquiry a booked patient: their record, the consultation, its invoice and payment, the events they see,
    and the emails. The payment is what Peach took for a card payment (checkout), or the test code's R0."""
    patient = _create_patient(company, lead, account, clinician)
    from .patient_assignment import record_clinician_history
    record_clinician_history(patient, clinician)
    ensure_patient_available(patient=patient, starts_at=starts_at, duration_minutes=CONSULT_MINUTES)

    appointment = Appointment(company=company, patient=patient, clinician=clinician, starts_at=starts_at,
                              duration_minutes=CONSULT_MINUTES, appointment_type=Appointment.Type.INITIAL)
    appointment.full_clean()
    appointment.save()
    if slot.pk is not None:
        AvailabilitySlot.objects.filter(pk=slot.pk, company=company, is_booked=False, appointment__isnull=True).update(
            is_booked=True, appointment=appointment, updated_at=timezone.now(),
        )

    today = timezone.localdate()
    invoice = Invoice(company=company, patient=patient, invoice_number=f'IC-{appointment.pk:06d}', issued_on=today,
                      due_on=today, subtotal=quote.fee, total=quote.total, status=Invoice.Status.PAID,
                      billed_to=billed_to(patient))
    invoice.full_clean()
    invoice.save()
    lines = [(f'Initial consultation · {CONSULT_MINUTES} minutes', quote.fee)]
    if quote.discount:
        lines.append((f'Discount · test code {quote.code}', -quote.discount))
    for description, amount in lines:
        line = InvoiceLine(company=company, invoice=invoice, description=description, quantity=1,
                           unit_amount=amount, line_total=amount)
        line.full_clean()
        line.save()
    if checkout is None:
        payment = Payment(company=company, patient=patient, appointment=appointment, invoice=invoice, amount=quote.total,
                          due_on=today, paid_at=timezone.now(), status=Payment.Status.PAID,
                          provider_reference=f'test-code:{quote.code}')
        paid_text = f'The R{quote.fee} initial consultation fee was discounted in full with a test code. No money was collected.'
    else:
        payment = Payment(company=company, patient=patient, appointment=appointment, invoice=invoice, amount=checkout.amount,
                          due_on=today, paid_at=checkout.paid_at or timezone.now(), status=Payment.Status.PAID,
                          kind=Payment.Kind.CONSULTATION, method=Payment.Method.CARD, provider=checkout.provider,
                          provider_reference=checkout.provider_reference, checkout=True)
        paid_text = f'{money(checkout.amount)} paid by card for your initial consultation.'
    payment.full_clean()
    payment.save()

    when = timezone.localtime(starts_at, SAST)
    PatientEvent.objects.create(
        company=company, patient=patient, category=PatientEvent.Category.APPOINTMENT, title='Initial consultation booked',
        detail=f'{CONSULT_MINUTES}-minute initial consultation with {clinician.full_name} on {when:%d %B %Y at %H:%M}.',
        source_type=appointment._meta.label_lower, source_id=str(appointment.pk), is_patient_visible=True,
    )
    PatientEvent.objects.create(
        company=company, patient=patient, category=PatientEvent.Category.PAYMENT,
        title='Consultation payment recorded' if checkout is None else 'Consultation payment received', detail=paid_text,
        source_type=payment._meta.label_lower, source_id=str(payment.pk), is_patient_visible=True,
    )
    # The enquiry's accepted notices now also belong to the patient and login.
    ConsentRecord.objects.filter(company=company, lead=lead, patient__isnull=True).update(
        user=account, patient=patient, updated_at=timezone.now(),
    )
    lead.converted_patient = patient
    lead.stage = Lead.Stage.CONVERTED
    lead.full_clean()
    lead.save(update_fields=('converted_patient', 'stage', 'updated_at'))
    close_callbacks(lead)

    record_audit(company=company, actor=account, patient=patient, target=patient, request=request,
                 action='patient.account_created' if account_created else 'patient.record_created',
                 metadata={'source': 'questionnaire.checkout', 'user_id': account.pk, 'lead_id': lead.pk})
    record_audit(company=company, actor=account, patient=patient, action='appointment.patient_booked',
                 target=appointment, request=request, metadata={'source': 'questionnaire.checkout'})
    record_audit(company=company, actor=account, patient=patient, action='patient.doctor_assigned', target=patient,
                 request=request, metadata={'previous_doctor_id': None, 'doctor_id': clinician.pk,
                                            'source': 'questionnaire.checkout', 'appointment_id': appointment.pk})
    converted = {'appointment_id': appointment.pk, 'invoice_id': invoice.pk, 'payment_id': payment.pk,
                 'test_code': checkout is None, 'account_created': account_created}
    if checkout is not None:
        converted['consult_checkout_id'] = checkout.pk
    record_audit(company=company, actor=account, patient=patient, action='lead.converted', target=lead, request=request,
                 metadata=converted)
    if account_created:
        notify('welcome', account.pk)
    notify('appointment_booked', appointment.pk, account.pk)
    return CheckoutResult(user=account, patient=patient, appointment=appointment, payment=payment,
                          account_created=account_created)


@transaction.atomic
def complete_checkout(*, lead, user, clinician_id, starts_at, code, request=None):
    """Convert a cleared lead with the test code, which brings the fee to R0: no card.

    Every write happens here or not at all: a failed booking leaves no login,
    patient, invoice or payment behind.
    """
    if not is_test_code(code):
        raise ValidationError(PAYMENT_UNAVAILABLE)
    _require_time(clinician_id)
    signed_in = user is not None and user.is_authenticated
    locked = _lock_users(clinician_id, user.pk if signed_in else None)
    lead, company = _bookable(lead)
    quote = _fee(company, code)
    if quote.total != 0:
        raise ValidationError(PAYMENT_UNAVAILABLE)
    clinician, slot = _free_time(company, lead, locked, clinician_id, starts_at)
    if signed_in:
        account, account_created = _signed_in_account(lead, locked, user.pk), False
    else:
        account, account_created = _create_login(lead), True
    return _convert(company=company, lead=lead, account=account, account_created=account_created, clinician=clinician,
                    slot=slot, starts_at=starts_at, quote=quote, request=request)


# Paying by card (Peach's form), 4 Dec 2026

def open_card_checkout(lead):
    """The lead's payment waiting on Peach's form and still holding its time, or None."""
    return ConsultCheckout.objects.filter(lead=lead, status=ConsultCheckout.Status.PENDING,
                                          created_at__gte=timezone.now() - timedelta(minutes=HOLD_MINUTES)).first()


def paid_card_checkout(lead):
    """The lead's card payment that went through but isn't booked yet (its time was taken while they paid), or None."""
    return ConsultCheckout.objects.filter(lead=lead, status=ConsultCheckout.Status.PAID, payment__isnull=True).first()


@transaction.atomic
def start_card_checkout(*, lead, user, clinician_id, starts_at, request=None):
    """Hold the chosen time for HOLD_MINUTES and make the payment Peach's card form takes (a ConsultCheckout).
    Everything that would stop the booking afterwards is checked first, so no one pays for a consultation that can't
    be booked."""
    if not card_checkout_available():
        raise ValidationError(PAYMENT_UNAVAILABLE)
    _require_time(clinician_id)
    signed_in = user is not None and user.is_authenticated
    locked = _lock_users(clinician_id, user.pk if signed_in else None)
    lead, company = _bookable(lead)
    if paid_card_checkout(lead) is not None:
        raise ValidationError('Your payment has already gone through. Choose a time and book it.')
    quote = _fee(company)
    if quote.total <= 0:
        raise ValidationError('There is nothing to pay for this consultation.')
    clinician, _ = _free_time(company, lead, locked, clinician_id, starts_at)
    account = None
    if signed_in:
        account = _signed_in_account(lead, locked, user.pk)
        if Patient.objects.filter(company=company, user=account).exists():
            raise ValidationError('You already have a patient record at this practice. Book from your patient portal instead.')
    elif get_user_model().objects.filter(email__iexact=lead.email).exists():
        raise ValidationError(ACCOUNT_EXISTS)
    if lead.id_number and Patient.objects.filter(company=company, id_number=lead.id_number).exists():
        raise ValidationError('A patient record with this ID or passport number already exists. Contact the practice to link it to your login.')
    checkout = ConsultCheckout.objects.create(company=company, lead=lead, clinician=clinician, starts_at=starts_at,
                                              user=account, amount=quote.total, provider=settings.PAYMENT_PROVIDER)
    record_audit(company=company, actor=account, action='lead.consult_payment_started', target=checkout, request=request,
                 metadata={'lead_id': lead.pk, 'amount': str(quote.total), 'clinician_id': clinician.pk})
    return checkout


@transaction.atomic
def book_paid_checkout(*, checkout, clinician_id=None, starts_at=None, request=None):
    """Book the consultation a card payment paid for: at the time chosen when paying, or another they chose after that
    one was taken (they don't pay again)."""
    first = ConsultCheckout.objects.get(pk=checkout.pk)
    clinician_id = clinician_id or first.clinician_id
    starts_at = starts_at or first.starts_at
    _require_time(clinician_id)
    locked = _lock_users(clinician_id, first.user_id)
    checkout = ConsultCheckout.objects.select_for_update().get(pk=checkout.pk)
    if checkout.status == ConsultCheckout.Status.BOOKED or checkout.payment_id:
        raise ValidationError('This payment has already booked a consultation.')
    if checkout.status != ConsultCheckout.Status.PAID:
        raise ValidationError('This payment hasn’t gone through.')
    lead, company = _bookable(checkout.lead)
    clinician, slot = _free_time(company, lead, locked, clinician_id, starts_at)
    if checkout.user_id:
        account, account_created = _signed_in_account(lead, locked, checkout.user_id), False
    else:
        account, account_created = _create_login(lead), True
    result = _convert(company=company, lead=lead, account=account, account_created=account_created, clinician=clinician,
                      slot=slot, starts_at=starts_at, quote=Quote(fee=checkout.amount), checkout=checkout, request=request)
    checkout.status, checkout.payment, checkout.clinician, checkout.starts_at = (
        ConsultCheckout.Status.BOOKED, result.payment, clinician, starts_at)
    checkout.save(update_fields=('status', 'payment', 'clinician', 'starts_at', 'updated_at'))
    return result


@transaction.atomic
def _ask_for_a_call(checkout, reason):
    """Paid, but not booked: on the Please call list, in case they don't come back to choose another time."""
    # The return page and webhook may race to settle the same payment.
    lead = Lead.objects.select_for_update().get(pk=checkout.lead_id, company_id=checkout.company_id)
    if lead.converted_patient_id:
        return
    when = timezone.localtime(checkout.starts_at, SAST)
    note = (f'Paid {money(checkout.amount)} by card ({consult_reference(checkout)}) for an initial consultation on '
            f'{when:%-d %b at %H:%M}, but it couldn’t be booked: {reason} They can choose another time on the booking '
            'page without paying again.')[:1000]
    callback = CallbackRequest.objects.select_for_update().filter(
        company_id=checkout.company_id, lead=lead, status=CallbackRequest.Status.OPEN,
    ).first()
    if callback is None:
        CallbackRequest.objects.create(company_id=checkout.company_id, lead=lead, name=str(lead), phone=lead.phone or 'Not given',
                                       email=lead.email, note=note)
    elif note not in callback.note:
        callback.note = f'{note} {callback.note}'.strip()[:1000]
        callback.save(update_fields=('note', 'updated_at'))


def settle_card_checkout(*, checkout, collection, request=None):
    """Apply what Peach said about a consultation fee (a Collection): from the page it sends them back to, its webhook,
    or asking again. Paid, the consultation is booked now. Telling it twice changes nothing. Returns the checkout as it
    is now."""
    Status = ConsultCheckout.Status
    with transaction.atomic():
        checkout = ConsultCheckout.objects.select_for_update(of=('self',)).select_related('company').get(pk=checkout.pk)
        if collection.status == 'paid' and checkout.status in (Status.PENDING, Status.FAILED):
            # A later "paid" outweighs an earlier failure: they may have paid in another of its card forms.
            checkout.status, checkout.paid_at = Status.PAID, timezone.now()
            checkout.provider_reference = (collection.reference or checkout.provider_reference)[:120]
            checkout.failure_reason = checkout.patient_reason = ''
            checkout.save(update_fields=('status', 'paid_at', 'provider_reference', 'failure_reason', 'patient_reason',
                                         'updated_at'))
            record_audit(company=checkout.company, actor=None, action='lead.consult_paid', target=checkout, request=request,
                         metadata={'lead_id': checkout.lead_id, 'amount': str(checkout.amount)})
        elif collection.status == 'failed' and checkout.status == Status.PENDING:
            checkout.status = Status.FAILED
            checkout.failure_reason = (collection.reason or 'The card payment was not completed.')[:500]
            checkout.patient_reason = (collection.patient_reason or '')[:300]
            checkout.save(update_fields=('status', 'failure_reason', 'patient_reason', 'updated_at'))
            record_audit(company=checkout.company, actor=None, action='lead.consult_payment_failed', target=checkout,
                         request=request, metadata={'lead_id': checkout.lead_id})
    if checkout.status == Status.PAID and checkout.payment_id is None:
        try:
            book_paid_checkout(checkout=checkout, request=request)
        except ValidationError as error:
            # The time was taken (or the enquiry closed) while they paid. They choose another time on the booking page.
            reason = ' '.join(error.messages)
            logger.warning('Consultation payment %s went through but couldn’t be booked: %s', consult_reference(checkout), reason)
            _ask_for_a_call(checkout, reason)
        checkout.refresh_from_db()
    return checkout


def finish_card_checkout(checkout, request=None):
    """They're back from Peach's form: ask Peach how it went. The form they were sent from first; if that isn't paid,
    Peach's search by the payment's reference, in case they paid in another of its forms (a reload or another tab)."""
    provider = provider_named(checkout.provider)
    if provider is None or not hasattr(provider, 'check_consult'):
        raise ValidationError('Online payment is not available just now. Nothing more was taken.')
    collection = Collection('pending')
    if checkout.status in (ConsultCheckout.Status.PENDING, ConsultCheckout.Status.FAILED):
        if checkout.provider_reference.startswith(CHECKOUT_PREFIX):
            collection = provider.finish_checkout(checkout, {})
        if collection.status != 'paid':
            found = provider.check_consult(checkout)
            collection = found if found.status == 'paid' else collection
    return settle_card_checkout(checkout=checkout, collection=collection, request=request)


def refresh_card_checkout(checkout, request=None):
    """Ask Peach again about a fee still waiting: they came back to the booking page without finishing, or its answer
    never arrived. Only "paid" changes anything: they may still be on the form."""
    provider = provider_named(checkout.provider)
    if provider is None or not hasattr(provider, 'check_consult') or checkout.status != ConsultCheckout.Status.PENDING:
        return checkout
    if not checkout.provider_reference:
        return checkout
    return settle_card_checkout(checkout=checkout, collection=provider.check_consult(checkout), request=request)
