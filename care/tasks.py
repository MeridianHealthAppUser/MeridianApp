"""Celery tasks."""

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def send_pathcare_form_email(self, form_id):
    """Email a PathCare form to the patient, retrying a failed send three times before marking it failed."""
    from .pathcare import deliver, mark_failed

    try:
        deliver(form_id)
    except Exception as error:  # Any mail-server or connection error.
        if self.request.retries < self.max_retries and not self.request.is_eager:
            raise self.retry(exc=error)
        mark_failed(form_id)


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def send_notification(self, kind, object_id, recipient_id=None, actor_id=None):
    """Without a recipient, work out who to email and send each their own (care/notifications.py); with one, send
    that person's email, retrying a failed send three times. A failure is logged and never reaches the page."""
    from .notifications import deliver, recipients

    try:
        if recipient_id is None:
            for user_id in recipients(kind, object_id, actor_id):
                send_notification.delay(kind, object_id, recipient_id=user_id, actor_id=actor_id)
        else:
            deliver(kind, object_id, recipient_id, actor_id)
    except Exception as error:  # Any mail-server or connection error, or the object is gone.
        if self.request.retries < self.max_retries and not self.request.is_eager:
            raise self.retry(exc=error)
        logger.exception('The %s email about %s was not sent.', kind, object_id)


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def send_legacy_invite_email(self, delivery_id):
    """Email a legacy patient their invite to the app (care/legacy_invites.py), retrying a failed send three times
    before marking it failed in the communications log."""
    from .legacy_invites import deliver_invite, mark_invite_failed

    try:
        deliver_invite(delivery_id)
    except Exception as error:  # Any mail-server or connection error.
        if self.request.retries < self.max_retries and not self.request.is_eager:
            raise self.retry(exc=error)
        logger.exception('The legacy invite email %s was not sent.', delivery_id)
        mark_invite_failed(delivery_id)


@shared_task(bind=True, max_retries=3, default_retry_delay=120)
def send_booking_link_email(self, delivery_id):
    """Email a lead the link to book their consultation (care/booking_links.py), retrying a failed send three times
    before marking it failed in the communications log."""
    from .booking_links import deliver_booking_link, mark_booking_link_failed

    try:
        deliver_booking_link(delivery_id)
    except Exception as error:  # Any mail-server or connection error.
        if self.request.retries < self.max_retries and not self.request.is_eager:
            raise self.retry(exc=error)
        logger.exception('The booking link email %s was not sent.', delivery_id)
        mark_booking_link_failed(delivery_id)
