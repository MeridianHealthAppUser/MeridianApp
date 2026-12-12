"""Legacy patients pay the practice directly (Dr Czech and James, 10 Dec 2026).

Patients brought over from Zoho (care.legacy_import) paid by EFT on the old WordPress site, and they carry on paying the
practice directly, by EFT or another way. Their prescription parcels wait on Shipping > Manual Payments, off the Weekly
shipping list, until the practice administrator confirms each payment: one payment for one parcel, how it was paid
(EFT unless she says otherwise) and an optional reference (no proof of payment).
Confirming records the payment against the parcel (care.billing.record_manual_payment) and, when she picks another
shipping day, moves the parcel there with the parcels after it (care.operations.change_parcel), as happens when a card
payment comes late. The parcel then joins Weekly shipping as a draft on its day, and goes through Mark ready and
Confirm & lock as every other parcel does.

A legacy patient pays this way until they add a card in the app: from then on their card pays, as everyone else's
does, starting with the first parcel their manual payments haven't paid for (care.billing.approve_mandate).
"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .models import DebitMandate, Payment, PatientSubscription, Shipment


UNDISPATCHED = (Shipment.Status.DRAFT, Shipment.Status.READY, Shipment.Status.HELD)
WAITING = 'Waiting for the patient’s payment. Confirm it on Shipping > Manual Payments, and the parcel joins Weekly shipping.'
GONE = 'This parcel isn’t waiting for a payment any more. Reload the list.'
# How a payment confirmed on Manual Payments was paid (Payment.Method), as the Paid by choice offers it.
METHODS = ((Payment.Method.EFT, 'EFT'), (Payment.Method.CASH, 'Cash'), (Payment.Method.CARD, 'Card machine'),
           (Payment.Method.OTHER, 'Other'))
# How many shipping days Confirm Payment offers, from the first one the parcel can still make.
SHIP_DAY_CHOICES = 8


def _live_mandates():
    from .billing import LIVE_MANDATES

    return DebitMandate.objects.filter(status__in=LIVE_MANDATES).exclude(
        subscription__status=PatientSubscription.Status.CANCELLED)


def pays_manually(patient):
    """A legacy patient with no card saved in the app: their parcels wait for a payment the practice confirms."""
    return bool(patient.is_legacy) and not _live_mandates().filter(patient_id=patient.pk).exists()


def paid_by_practice():
    """A parcel with a payment the practice recorded against it (one confirmed on Manual Payments, or one recorded on
    Weekly shipping): for Exists() on a Shipment queryset."""
    return Exists(Payment.objects.filter(shipment_id=OuterRef('pk'), status=Payment.Status.PAID))


def awaiting_payment(parcels):
    """Of parcels, the ones waiting for a manual payment: a legacy patient's prescription parcel (care.prescriptions.course_parcels)
    that isn't locked or sent, isn't paid, while the patient has no card saved."""
    from .prescriptions import course_parcels

    waiting = course_parcels(parcels.filter(patient__is_legacy=True, status__in=UNDISPATCHED, locked_at__isnull=True))
    return waiting.exclude(paid_by_practice()).exclude(Exists(_live_mandates().filter(patient_id=OuterRef('patient_id'))))


def without_awaiting_payment(parcels, company):
    """Weekly shipping's parcels: everything but the ones waiting for a manual payment, which wait on Manual
    Payments instead."""
    return parcels.exclude(pk__in=awaiting_payment(Shipment.objects.filter(company=company)).values('pk'))


def manual_payment_reason(shipment):
    """Why a parcel can't be marked ready or locked yet: '' unless it is waiting for a manual payment."""
    if not shipment.patient.is_legacy:
        return ''
    return WAITING if awaiting_payment(Shipment.objects.filter(pk=shipment.pk)).exists() else ''


def parcel_price(shipment):
    """What one parcel costs, to fill in the payment: its dose's price on its day (care.dose_prices), for the weeks the
    parcel lasts. A dose billed and sent every 4 weeks costs its price; one priced per 4 weeks but sent every 5 costs
    5/4 of it. None without a price."""
    authorization = shipment.authorization
    if authorization is None:
        return None
    dose = authorization.dose if authorization.dose_id else None
    if dose is None:
        return authorization.product.price
    from .dose_prices import price_for

    price = price_for(dose, shipment.scheduled_for)
    if price is None:
        return None
    billed, sent = dose.billing_weeks or 4, dose.dispatch_weeks or 4
    if billed == sent:
        return price
    return (Decimal(price) * sent / billed).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _parcel_before(shipment):
    from .prescriptions import course_parcels

    return course_parcels(Shipment.objects.filter(
        company_id=shipment.company_id, patient_id=shipment.patient_id, scheduled_for__lt=shipment.scheduled_for,
    ).exclude(pk=shipment.pk).exclude(status=Shipment.Status.CANCELLED)).order_by(
        '-scheduled_for', '-pk').values_list('scheduled_for', flat=True).first()


def ship_days(shipment):
    """The shipping days Confirm Payment offers for a parcel: from the first whose order cut-off is still to come
    (care.parcels.first_shipping_day), and after the parcel before it, for SHIP_DAY_CHOICES weeks; and its own day
    when that is still possible, even further off. The first is where it goes by default when its own day has passed
    its cut-off. None after the last day of its prescription, which never moves (James, 12 Dec 2026): when that leaves
    none, the parcel can't go out any more, and the 05:00 check drops it (care.prescriptions.drop_past_end)."""
    from .parcels import first_shipping_day, shipping_day_from, shipping_weekday
    from .prescriptions import course_end

    start = first_shipping_day(timezone.now(), shipment.company_id)
    before = _parcel_before(shipment)
    if before is not None and start <= before:
        start = shipping_day_from(before + timedelta(days=1), shipping_weekday(shipment.company_id))
    days = [start + timedelta(weeks=week) for week in range(SHIP_DAY_CHOICES)]
    planned = shipment.scheduled_for
    if planned >= start and planned not in days:
        days.append(planned)
    end = course_end(shipment.authorization) if shipment.authorization_id else None
    return sorted(day for day in days if end is None or day <= end)


def default_ship_day(shipment, days=None):
    days = ship_days(shipment) if days is None else days
    if not days:
        return None
    return shipment.scheduled_for if shipment.scheduled_for in days else days[0]


def too_late_text(shipment):
    """Why Confirm Payment offers no shipping day for a parcel (ship_days is empty)."""
    from django.utils.formats import date_format

    from .prescriptions import course_end

    end = course_end(shipment.authorization) if shipment.authorization_id else None
    when = f'ends on {date_format(end, "j M Y")}' if end else 'has ended'
    return f'The prescription {when}, so this parcel can’t go out any more. A doctor must renew it first.'


@transaction.atomic
def confirm_manual_payment(*, company, actor, shipment, amount, method=Payment.Method.EFT, reference='', ship_on=None,
                           request=None):
    """The practice confirms a legacy patient's payment for one parcel (paid by method, one of METHODS): it is recorded
    against the parcel, and the parcel goes on
    ship_on (one of ship_days; its own day by default), the parcels after it moving by the same weeks (any that would
    then go after the prescription's end are dropped). Returns
    (payment, moved): moved as care.prescriptions.move_with_later_parcels gives it, or None."""
    from .billing import record_manual_payment
    from .operations import _lock_company, change_parcel

    if method not in dict(METHODS):
        raise ValidationError('Choose how it was paid.')
    company = _lock_company(company, actor, shipping=True)
    shipment = Shipment.objects.select_for_update(of=('self',)).select_related(
        'company', 'patient', 'authorization__dose', 'authorization__product').filter(pk=shipment.pk, company=company).first()
    if shipment is None or not awaiting_payment(Shipment.objects.filter(pk=shipment.pk)).exists():
        raise ValidationError(GONE)
    days = ship_days(shipment)
    if not days:
        raise ValidationError(too_late_text(shipment))
    ship_on = ship_on or default_ship_day(shipment, days)
    if ship_on not in days:
        raise ValidationError('Choose one of the shipping days offered.')
    moved = None
    if ship_on != shipment.scheduled_for:
        shipment = change_parcel(shipment=shipment, actor=actor, scheduled_for=ship_on, with_later=True, request=request,
                                 quantities={item.pk: item.quantity for item in shipment.items.all()})
        moved = shipment.moved_with_later
    payment = record_manual_payment(company=company, actor=actor, amount=amount, method=method,
                                    reference=reference, shipment=shipment, from_shipping=True, request=request)
    return payment, moved


def card_starts_on(subscription):
    """For a patient adding their first card while parcels they paid for another way (a legacy patient's manual payments) are
    still to go out: the day the card's first period starts, so no parcel is paid for twice
    (care.billing.approve_mandate). That is the first parcel after the last one paid, or, when none is planned yet,
    the day the last one paid for runs out. None when no parcel waiting to go out was paid that way: the card starts
    as anyone's does."""
    from .prescriptions import course_parcels

    parcels = course_parcels(Shipment.objects.filter(
        company_id=subscription.company_id, patient_id=subscription.patient_id, status__in=UNDISPATCHED))
    last_paid = parcels.filter(paid_by_practice()).select_related('authorization__dose').order_by('-scheduled_for', '-pk').first()
    if last_paid is None:
        return None
    unpaid = parcels.exclude(paid_by_practice()).filter(scheduled_for__gt=last_paid.scheduled_for).order_by(
        'scheduled_for').values_list('scheduled_for', flat=True).first()
    if unpaid is not None:
        return unpaid
    dose = last_paid.authorization.dose if last_paid.authorization_id and last_paid.authorization.dose_id else None
    return last_paid.scheduled_for + timedelta(weeks=(dose.dispatch_weeks if dose and dose.dispatch_weeks else 4))
