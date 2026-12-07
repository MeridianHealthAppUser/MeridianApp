"""A link to book the initial consultation, emailed to a lead from Please Call Me (James, 6 Dec 2026).

After calling someone who asked for a call, staff press Send Booking Link & Confirm Call. The lead is emailed a link to
the last step of their screening: the calendar, the free times and payment (portal.intake_views.QuestionnaireCheckoutView).
Booking there turns the lead into a patient from their screening answers, as finishing the screening does.

The link carries the lead's id and a signature over it, the practice and the lead's email address, so ids can't be
guessed into someone else's screening, and a link sent to an address that has since been corrected stops working. It
works for BOOKING_LINK_DAYS days and stops once they have booked.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from .emails import build_email, site_link
from .models import EmailDelivery, Lead, ScreeningQuestionnaire

logger = logging.getLogger(__name__)

BOOKING_LINK_SALT = 'meridian.lead-booking-link.v1'
BOOKING_LINK_DAYS = 14
EMAIL_KIND = 'booking_link'
SUBJECT = 'Book Your Meridian Health Consultation'


def _signer(lead):
    return signing.TimestampSigner(salt=f'{BOOKING_LINK_SALT}:{lead.company_id}:{lead.email.strip().casefold()}')


def booking_link_token(lead):
    """The signature part of the link: when it was made and the signature (the lead's id is in the address already)."""
    return _signer(lead).sign(str(lead.pk)).split(':', 1)[1]


def booking_link_url(lead):
    return site_link('portal:questionnaire-booking-link', lead.pk, booking_link_token(lead))


def lead_from_booking_link(lead_id, token):
    """The lead a link is for, and what's wrong with it: None, 'invalid' or 'expired'."""
    lead = Lead.objects.filter(pk=lead_id, company__is_active=True, submission_key__isnull=False).select_related('company').first()
    if lead is None or not lead.email or not isinstance(token, str) or len(token) > 200:
        return None, 'invalid'
    try:
        value = _signer(lead).unsign(f'{lead.pk}:{token}', max_age=timedelta(days=BOOKING_LINK_DAYS))
    except signing.SignatureExpired:
        return lead, 'expired'
    except signing.BadSignature:
        return None, 'invalid'
    if value != str(lead.pk):
        return None, 'invalid'
    return lead, None


def booking_link_problem(lead, *, has_questionnaire=None):
    """Why no booking link can go to this lead, or None when one can. has_questionnaire saves a query when a list has
    already looked."""
    if lead is None:
        return 'There are no screening answers with this request, so there’s no booking link to send.'
    if lead.converted_patient_id or lead.stage == Lead.Stage.CONVERTED:
        return 'They’ve already booked, so they’re a patient now.'
    if lead.screening_status == Lead.ScreeningStatus.DECLINED:
        return 'They didn’t pass the screening, so they can’t book a consultation.'
    if lead.stage == Lead.Stage.CLOSED:
        return 'Their enquiry is closed, so there’s no booking link to send.'
    if lead.screening_status != Lead.ScreeningStatus.CLEARED:
        return 'Their screening isn’t cleared for booking, so there’s no booking link to send.'
    if has_questionnaire is None:
        has_questionnaire = ScreeningQuestionnaire.objects.filter(company_id=lead.company_id, lead=lead, stage=1).exists()
    if not has_questionnaire:
        return 'There are no screening answers with this request, so there’s no booking link to send.'
    if not lead.email:
        return 'There’s no email address for them, so there’s no booking link to send.'
    if not settings.EMAIL_ENABLED:
        return 'Email isn’t set up on this site, so the booking link can’t be sent.'
    return None


def queue_booking_link(lead):
    """Log the email against the lead, then send it once the change is saved (in the background when a worker runs)."""
    delivery = EmailDelivery.objects.create(company_id=lead.company_id, lead=lead, recipient_email=lead.email,
                                            kind=EMAIL_KIND, subject=SUBJECT, status='queued')
    from .tasks import send_booking_link_email

    def send():
        try:
            send_booking_link_email.delay(delivery.pk)
        except Exception:  # The queue can't be reached; the call is still confirmed and the log shows it queued.
            logger.exception('Could not queue the booking link email %s.', delivery.pk)

    transaction.on_commit(send)
    return delivery


def booking_link_email(lead):
    return build_email(to=lead.email, subject=SUBJECT, template='booking_link', context={
        'greeting': lead.first_name, 'url': booking_link_url(lead), 'days': BOOKING_LINK_DAYS,
    })


def deliver_booking_link(delivery_id):
    """Send a logged booking link email, unless it has gone already or they've booked meanwhile."""
    delivery = EmailDelivery.objects.select_related('lead').get(pk=delivery_id, kind=EMAIL_KIND)
    lead = delivery.lead
    if delivery.status == 'sent' or lead is None:
        return
    if lead.converted_patient_id:
        EmailDelivery.objects.filter(pk=delivery.pk).update(status='not sent')
        return
    message = booking_link_email(lead)
    message.send(fail_silently=False)
    EmailDelivery.objects.filter(pk=delivery.pk).update(status='sent', sent_at=timezone.now(), recipient_email=lead.email)


def mark_booking_link_failed(delivery_id):
    EmailDelivery.objects.filter(pk=delivery_id, kind=EMAIL_KIND).exclude(status='sent').update(status='failed')
