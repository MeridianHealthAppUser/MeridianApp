"""Inviting legacy patients to the app (James and Dr Czech, 9 Dec 2026).

Legacy patients come over from Zoho without a login (care.legacy_import). A Super Admin or practice administrator
sends each an invite, one at a time from the Legacy Patients tab or the record's Legacy Record card, or to everyone
ticked on that tab. The email links to a page (portal.legacy_join_views) where the patient checks the details we have
from WordPress and adds what's missing (title, date of birth, ID number, mobile number and, if they're on our
medication, a delivery address), chooses a password and accepts the Terms and Conditions and Privacy Policy. That
makes their login and links it to their record: they've joined ("converted to access user"), and the Legacy tag stays.

The link carries the patient's id and a signature over it, the practice and the email it was sent to, so a link sent
to an address since corrected stops working. It works for INVITE_DAYS days and stops once they've joined. Every login
needs its own email, so an invite isn't sent to an email that someone already signs in with, or that another patient
of the practice has too (some legacy patients share one with a partner or a parent).

Before they join, the app emails them nothing else: its emails go to a login. The courier's parcel tracking emails go
to their email on file (care.courier), which James asked for (9 Dec 2026); payment emails are sent by hand if needed.
Blood test forms wait until they've joined (James, 10 Dec 2026): a patient restarting treatment is invited first, and
their forms then go to their login's email as anyone's do (care.pathcare).
"""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from practices.models import Company, CompanyMembership, Patient

from .emails import build_email, site_link
from .models import ConsentRecord, EmailDelivery, LegacyRecord
from .services import record_audit

logger = logging.getLogger(__name__)

INVITE_SALT = 'meridian.legacy-invite.v1'
INVITE_DAYS = 14
EMAIL_KIND = 'legacy_invite'
SUBJECT = 'Join the Meridian Health App'
INVITING_ROLES = (CompanyMembership.Role.PRACTICE_ADMIN, CompanyMembership.Role.SUPER_ADMIN)
NOT_INVITING = 'Only a practice administrator or Super Admin can invite patients to the app.'
NOT_INVITED, INVITED, FAILED, EXPIRED, JOINED = 'not_invited', 'invited', 'email_failed', 'expired', 'joined'
STATUS_LABELS = {NOT_INVITED: 'Not Invited', INVITED: 'Invited', FAILED: 'Email Failed', EXPIRED: 'Link Expired',
                 JOINED: 'Joined'}
ACCOUNT_EXISTS = ('Someone already signs in with this email, so it can’t be used for your login. Please ask the practice '
                  'to send your invite to another email.')


def can_invite(membership):
    return membership is not None and membership.is_active and membership.role in INVITING_ROLES


def normalised_email(value):
    return ''.join(str(value or '').split()).lower()


# The link

def _signer(patient):
    return signing.TimestampSigner(salt=f'{INVITE_SALT}:{patient.company_id}:{normalised_email(patient.contact_email)}')


def invite_token(patient):
    """The signature part of the link: when it was made and the signature (the patient's id is in the address)."""
    return _signer(patient).sign(str(patient.pk)).split(':', 1)[1]


def invite_url(patient):
    return site_link('portal:legacy-join', patient.pk, invite_token(patient))


def link_problem(patient, token):
    """What's wrong with this patient's link: None, 'invalid', 'expired' or 'joined'."""
    if not patient.contact_email or not isinstance(token, str) or len(token) > 200:
        return 'invalid'
    try:
        value = _signer(patient).unsign(f'{patient.pk}:{token}', max_age=timedelta(days=INVITE_DAYS))
    except signing.SignatureExpired:
        return JOINED if patient.user_id else 'expired'
    except signing.BadSignature:
        return 'invalid'
    if value != str(patient.pk):
        return 'invalid'
    return JOINED if patient.user_id else None


def patient_from_invite(patient_id, token):
    """The patient a link is for, and what's wrong with it: None, 'invalid', 'expired' or 'joined'."""
    patient = Patient.objects.filter(pk=patient_id, is_active=True, is_legacy=True, company__is_active=True).select_related(
        'company', 'user').first()
    problem = 'invalid' if patient is None else link_problem(patient, token)
    return (None, problem) if problem == 'invalid' else (patient, problem)


# Where each legacy patient is

def with_email_status(records):
    """LegacyRecords with invite_email_status: how the latest invite email went (queued, sent, failed or not sent),
    or '' when none was sent."""
    latest = EmailDelivery.objects.filter(company_id=OuterRef('company_id'), patient_id=OuterRef('patient_id'),
                                          kind=EMAIL_KIND).order_by('-created_at', '-pk').values('status')[:1]
    return records.annotate(invite_email_status=Coalesce(Subquery(latest), Value('')))


def latest_email_status(record):
    if not hasattr(record, 'invite_email_status'):
        record.invite_email_status = EmailDelivery.objects.filter(
            company_id=record.company_id, patient_id=record.patient_id, kind=EMAIL_KIND,
        ).order_by('-created_at', '-pk').values_list('status', flat=True).first() or ''
    return record.invite_email_status


def invite_status(patient, record, now=None):
    """Not invited, invited (the link still works), email failed (the latest invite couldn't be emailed: send it
    again), link expired, or joined."""
    if patient.user_id:
        return JOINED
    if record is None or record.invited_at is None:
        return NOT_INVITED
    if latest_email_status(record) == 'failed':
        return FAILED
    return INVITED if record.invited_at > (now or timezone.now()) - timedelta(days=INVITE_DAYS) else EXPIRED


def link_valid_until(record):
    return record.invited_at + timedelta(days=INVITE_DAYS) if record and record.invited_at else None


def status_filter(statuses, now=None):
    """A filter for the ticked statuses, on LegacyRecords given with_email_status."""
    since = (now or timezone.now()) - timedelta(days=INVITE_DAYS)
    no_login, failed = Q(patient__user__isnull=True), Q(invite_email_status='failed')
    parts = {NOT_INVITED: no_login & Q(invited_at__isnull=True), INVITED: no_login & Q(invited_at__gt=since) & ~failed,
             FAILED: no_login & Q(invited_at__isnull=False) & failed,
             EXPIRED: no_login & Q(invited_at__lte=since) & ~failed, JOINED: Q(patient__user__isnull=False)}
    query = Q(pk__in=[])
    for status in statuses:
        query |= parts[status]
    return query


def invite_problem(patient, email=None):
    """Why no invite can go to this patient at this email (theirs on file when not given), or None when one can."""
    email = normalised_email(patient.contact_email if email is None else email)
    if not patient.is_legacy or not patient.is_active:
        return 'Only legacy patients are invited to the app.'
    if patient.user_id:
        return 'They’ve already joined the app.'
    if not email:
        return 'There’s no email address for them. Add one to send the invite.'
    try:
        validate_email(email)
    except ValidationError:
        return 'Enter a valid email address, such as name@example.com.'
    if get_user_model().objects.filter(email__iexact=email).exists():
        return 'Someone already signs in with this email. Each login needs its own email, so use another one.'
    other = Patient.objects.filter(company_id=patient.company_id, is_active=True).filter(
        Q(contact_email__iexact=email) | Q(user__email__iexact=email)).exclude(pk=patient.pk).first()
    if other is not None:
        return (f'{other} has this email too. Each login needs its own email, so use another one for one of them '
                'before inviting.')
    if not settings.EMAIL_ENABLED:
        return 'Email isn’t set up on this site, so the invite can’t be sent.'
    return None


# Sending

def _require_inviter(company, actor):
    membership = CompanyMembership.objects.filter(company=company, user=actor, user__is_active=True, is_active=True).first()
    if not (company.is_active and can_invite(membership)):
        raise PermissionDenied(NOT_INVITING)


@transaction.atomic
def send_invite(*, company, patient, actor, email=None, request=None):
    """Email the patient their invite, first saving a corrected email when one is given. Sending it again sends a new
    link; the earlier one keeps working until it runs out. Returns the logged email."""
    _require_inviter(company, actor)
    patient = Patient.objects.select_for_update().filter(pk=patient.pk, company=company).first()
    record = LegacyRecord.objects.select_for_update().filter(company=company, patient=patient).first()
    if patient is None or record is None:
        raise ValidationError('Only legacy patients are invited to the app.')
    email = normalised_email(patient.contact_email if email is None else email)
    problem = invite_problem(patient, email)
    if problem:
        raise ValidationError(problem)
    if email != patient.contact_email:
        patient.contact_email = email
        patient.save(update_fields=('contact_email', 'updated_at'))
        record_audit(company=company, actor=actor, patient=patient, action='patient.contact_updated', target=patient,
                     request=request, metadata={'changed_fields': ['contact_email'], 'source': 'legacy_invite'})
    resent = record.invited_at is not None
    record.invited_at, record.invited_by = timezone.now(), actor
    record.save(update_fields=('invited_at', 'invited_by', 'updated_at'))
    delivery = EmailDelivery.objects.create(company=company, patient=patient, recipient_email=email, kind=EMAIL_KIND,
                                            subject=SUBJECT, status='queued')
    record_audit(company=company, actor=actor, patient=patient, action='patient.invited', target=patient,
                 request=request, metadata={'resent': resent, 'email_delivery_id': delivery.pk})
    from .tasks import send_legacy_invite_email

    def send():
        try:
            send_legacy_invite_email.delay(delivery.pk)
        except Exception:  # The queue can't be reached: marked failed, so the list shows Email Failed to send again.
            logger.exception('Could not queue the legacy invite email %s.', delivery.pk)
            mark_invite_failed(delivery.pk)

    transaction.on_commit(send)
    return delivery


@dataclass
class InviteResult:
    sent: list = field(default_factory=list)  # patients
    not_sent: list = field(default_factory=list)  # (patient, why)


def send_invites(*, company, patients, actor, request=None):
    """Invite each of the ticked patients at the email on file; one that can't be is listed with why."""
    _require_inviter(company, actor)
    result = InviteResult()
    for patient in patients:
        try:
            send_invite(company=company, patient=patient, actor=actor, request=request)
        except ValidationError as error:
            result.not_sent.append((patient, ' '.join(error.messages)))
        else:
            result.sent.append(patient)
    return result


def invite_email(patient):
    return build_email(to=patient.contact_email, subject=SUBJECT, template='legacy_invite', context={
        'greeting': patient.first_name, 'url': invite_url(patient), 'days': INVITE_DAYS,
        'support_email': settings.SUPPORT_EMAIL,
    })


def deliver_invite(delivery_id):
    """Send a logged invite, unless it has gone already, they've joined meanwhile, or their email has since changed
    (a newer invite goes to the new one)."""
    delivery = EmailDelivery.objects.select_related('patient').get(pk=delivery_id, kind=EMAIL_KIND)
    patient = delivery.patient
    if delivery.status == 'sent' or patient is None:
        return
    if patient.user_id or normalised_email(patient.contact_email) != normalised_email(delivery.recipient_email):
        EmailDelivery.objects.filter(pk=delivery.pk).update(status='not sent')
        return
    invite_email(patient).send(fail_silently=False)
    EmailDelivery.objects.filter(pk=delivery.pk).update(status='sent', sent_at=timezone.now())


def mark_invite_failed(delivery_id):
    EmailDelivery.objects.filter(pk=delivery_id, kind=EMAIL_KIND).exclude(status='sent').update(status='failed')


# Joining

def address_required(patient):
    """Patients on our medication need somewhere for their parcels; the others may add one."""
    record = getattr(patient, 'legacy_record', None)
    return record is not None and record.stage == LegacyRecord.Stage.ON_MEDICATION


INVALID_LINK = 'This invite link isn’t valid.'


def _refuse_link(problem):
    if problem == JOINED:
        raise ValidationError('You’ve already joined the app. Sign in with your email and password.')
    if problem:
        raise ValidationError('This invite link has expired. Please ask the practice to send you a new one.'
                              if problem == 'expired' else INVALID_LINK)


@transaction.atomic
def join_app(*, patient_id, token, details, address, password, notices, request=None):
    """Make the patient's login from their invite: their checked details, their delivery address when given, the
    password they chose and their acceptance of the policies the page showed (notices, the fingerprint of
    care.intake.practice_notices then). Returns the new login."""
    from .addresses import save_delivery_address
    from .intake import CONSENT_KINDS, notice_fingerprint, practice_notices
    from .patient_details import FIELDS, _clean

    patient, problem = patient_from_invite(patient_id, token)
    _refuse_link(problem)
    # The practice first, then the patient: the order every other write locks them in (care.addresses, care.clinical),
    # so joining while a Super Admin changes their doctor or address waits rather than deadlocking.
    company = Company.objects.select_for_update().filter(pk=patient.company_id, is_active=True).first()
    patient = Patient.objects.select_for_update().filter(
        pk=patient.pk, company=company, is_active=True, is_legacy=True).first() if company else None
    if patient is None:
        raise ValidationError(INVALID_LINK)
    # The link again, now nothing can change under it: an email corrected since it was sent stops it working.
    _refuse_link(link_problem(patient, token))
    current = practice_notices(company)
    if len(current) != len(CONSENT_KINDS) or notice_fingerprint(current) != notices:
        raise ValidationError('The Terms and Conditions or Privacy Policy changed while you were reading. Please read '
                              'them again before accepting.')
    values = _clean(company, patient, details)
    User = get_user_model()
    email = normalised_email(patient.contact_email)
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError(ACCOUNT_EXISTS)
    user = User(email=User.objects.normalize_email(email), first_name=values['first_name'], last_name=values['last_name'])
    user.set_password(password)
    try:
        with transaction.atomic():
            user.save()
    except IntegrityError:
        raise ValidationError(ACCOUNT_EXISTS) from None
    changed = [name for name in FIELDS if getattr(patient, name) != values[name]]
    for name in changed:
        setattr(patient, name, values[name])
    patient.user = user
    patient.save(update_fields=(*changed, 'user', 'updated_at'))
    if address is not None:
        save_delivery_address(company=company, patient=patient, actor=user, data=address, request=request)
    now = timezone.now()
    ip_address = (request.META.get('REMOTE_ADDR') or None) if request else None
    for document in current:
        # Each keeps the exact wording accepted, as the screening's acceptances do.
        ConsentRecord.objects.create(
            company=company, user=user, patient=patient, consent_type=document['kind'],
            document_id=document['document_id'], document_version=document['version'], accepted=True, accepted_at=now,
            source='legacy-invite', document_title=document['title'], document_text=document['body'],
            document_hash=hashlib.sha256(document['body'].encode('utf-8')).hexdigest(), ip_address=ip_address)
    LegacyRecord.objects.filter(company=company, patient=patient).update(joined_at=now, updated_at=now)
    record_audit(company=company, actor=user, patient=patient, action='patient.joined_app', target=patient,
                 request=request, metadata={'changed_fields': changed, 'address_given': address is not None})
    return user
