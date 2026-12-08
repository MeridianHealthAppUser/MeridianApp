"""Small write services that preserve tenant checks and an audit trail."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from practices.models import Company, CompanyMembership
from practices.tenancy import require_enabled_company, scope_queryset

from .models import AuditEvent, ClinicalTask, MessageThread, PatientEvent, PatientMessage
from .notifications import queue as notify


def _has_staff_access(user, company_id):
    return bool(getattr(user, 'is_active', False)) and scope_queryset(CompanyMembership.objects.filter(
        user=user, user__is_active=True, company_id=company_id, company__is_active=True, is_active=True,
    )).exists()


def request_ip_address(request):
    if request is None:
        return None
    return request.META.get('REMOTE_ADDR') or None


# Reading rather than changing: views, downloads and exports. These are kept only when the
# practice turns on "Store view log on database", and are never shown in the app.
ACCESS_ACTIONS = frozenset({
    'patient.record_viewed', 'patient.clinical_record_viewed', 'patient.clinical_record_exported',
    'message.thread_viewed', 'team_thread.viewed', 'lab_result.downloaded', 'compounding.summary_viewed', 'follow_up.viewed',
    'lead.viewed', 'privacy.request_viewed', 'activity_statement.exported', 'dispatch.history_exported',
    'metrics.exported', 'pathcare_form.viewed', 'blood_result.report_viewed', 'dispatch.earlier_downloaded',
})


def view_log_enabled(company):
    from .models import PracticeSettings

    return bool(PracticeSettings.objects.filter(company=company).values_list('store_view_log', flat=True).first())


def record_audit(*, company, actor, action, target=None, patient=None, request=None, metadata=None):
    """Log a non-sensitive operational event without serialising clinical content."""
    if action in ACCESS_ACTIONS and not view_log_enabled(company):
        return None
    return AuditEvent.objects.create(
        company=company,
        actor=actor if getattr(actor, 'is_authenticated', False) else None,
        patient=patient,
        action=action,
        target_type=target._meta.label_lower if target is not None else '',
        target_id=str(target.pk) if target is not None else '',
        metadata=metadata or {},
        ip_address=request_ip_address(request),
    )


@transaction.atomic
def post_patient_message(*, thread, sender, body, request=None):
    """Append a message and update only metadata on the thread's timeline."""
    # Archiving and new operational writes share the practice lock. Reload the
    # patient beneath it so an old conversation cannot add work to an archive.
    Company.objects.select_for_update().get(pk=thread.company_id)
    thread = MessageThread.objects.select_for_update(of=('self',)).select_related('patient', 'company').get(
        pk=thread.pk, company_id=thread.company_id)
    require_enabled_company(thread.company)
    if not thread.patient.is_active or thread.patient.company_id != thread.company_id:
        raise PermissionDenied('This patient is archived. New messages cannot be added.')
    owns_record = (
        sender.is_active and thread.patient.is_active and thread.company.is_active
        and thread.patient.user_id == sender.pk
    )
    # Staff write only in conversations they take part in; there is no practice-wide access.
    if not owns_record and not (_has_staff_access(sender, thread.company_id) and thread.participant_links.filter(user=sender).exists()):
        raise PermissionDenied('You do not have access to this conversation.')
    if thread.is_closed:
        raise ValidationError('This conversation is closed. Please start a new one.')
    if not body.strip() or len(body.strip()) > 5000:
        raise ValidationError('Enter a message between 1 and 5,000 characters.')
    message = PatientMessage(company=thread.company, thread=thread, sender=sender, body=body.strip())
    message.full_clean()
    message.save()
    thread.last_message_at = timezone.now()
    thread.save(update_fields=('last_message_at', 'updated_at'))
    # A staff member who replies has read the conversation, as in team conversations; the others' read state is theirs.
    thread.participant_links.filter(user=sender).update(last_read_at=message.created_at)
    event = PatientEvent.objects.create(
        company=thread.company,
        patient=thread.patient,
        category=PatientEvent.Category.MESSAGE,
        title='New secure message',
        detail='A message was added to the secure conversation.',
        occurred_at=message.created_at,
        source_type=message._meta.label_lower,
        source_id=str(message.pk),
        is_patient_visible=True,
    )
    record_audit(
        company=thread.company,
        actor=sender,
        patient=thread.patient,
        action='message.sent',
        target=message,
        request=request,
        metadata={'thread_id': thread.pk, 'event_id': event.pk},
    )
    notify('patient_message', message.pk)
    return message


@transaction.atomic
def complete_task(*, task: ClinicalTask, actor, note='', request=None):
    """Mark a task done. A Please Call Me task's Confirm Called also takes the caller's note, and records the call."""
    from practices.models import Company
    from .followups import finish_call_with_task, is_call_task, record_call_on_task
    from .task_services import _staff_membership, _validate_record_actor

    company = Company.objects.select_for_update().get(pk=task.company_id)
    membership = _staff_membership(company, actor)
    task = ClinicalTask.objects.select_for_update().get(pk=task.pk, company_id=task.company_id)
    _validate_record_actor(task, actor, membership)
    if task.status == ClinicalTask.Status.DONE:
        return task
    if task.status == ClinicalTask.Status.CANCELLED:
        raise ValidationError('A cancelled task cannot be completed.')
    call = is_call_task(task)
    if call:
        record_call_on_task(task, actor, note)
    else:
        task.mark_done()
    record_audit(
        company=task.company,
        actor=actor,
        patient=task.patient,
        action='task.completed',
        target=task,
        request=request,
    )
    from .privacy import finish_request_with_task

    finish_request_with_task(task=task, actor=actor, request=request)
    if call:
        finish_call_with_task(task=task, actor=actor, note=note, request=request)
    return task
