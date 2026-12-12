"""One patient workspace; each request renders one permission-scoped section."""

from urllib.parse import urlencode

from django import forms
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.db.models.fields.json import KeyTextTransform
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from care.forms import ClinicalNoteForm, ClinicalTaskForm
from care.models import (
    Appointment, AuditEvent, ClinicalEncounter, ClinicalTask, LabRequest,
    PatientSubscription, Payment, PharmacyOrder, RecordTag, Shipment,
)
from care.patient_details import can_edit_details
from care.services import record_audit
from care.task_services import visible_tasks
from practices.models import CompanyMembership, Patient
from .clinical_tasks import attach_clinical_task_links
from .filter_menus import choice_section, filter_menu
from .people_tags import in_join_order
from .record_access import require_record_view
from .realtime_context import is_realtime_snapshot
from .record_weight import record_weight_tab_context, weight_log_context
from .views import StaffCompanyRequiredMixin
from .workflow_context import make_workflow_context


TABS = (
    ('overview', 'Overview'), ('history', 'History'), ('appointments', 'Appointments'),
    ('consultations', 'Consultations'), ('blood-tests', 'Blood Results'), ('notes', 'Notes'),
    ('weights', 'Weight'), ('messages', 'Messages'), ('tasks', 'Tasks'),
    ('payments', 'Payments'), ('treatment', 'Treatment'), ('deliveries', 'Dispatch History'),
)
CLINICAL_TABS = {'consultations', 'blood-tests', 'notes', 'treatment'}
# The Tasks tab's Status filter says "Complete" for Done, as its status tags do (task_status.html; James, 5 Dec 2026).
TASK_STATUS_CHOICES = [(value, 'Complete' if value == ClinicalTask.Status.DONE else label)
                       for value, label in ClinicalTask.Status.choices]
# Doctors (the Clinician role) work from the Overview: they also see Blood results, Treatment (James, 26 Nov 2026: the
# patient's subscriptions with their weekly timelines, and their non-prescription orders) and, for their own patients,
# Messages. Appointments and Consultations, theirs from 29 Nov, were taken away again on 11 Dec 2026 (Dr Czech via
# James): doctors find appointments on the Calendar, and write consultation notes from the appointment's page or as a
# note on the Overview's log. Super Admins still see both tabs.
CLINICIAN_TABS = {'overview', 'blood-tests', 'treatment', 'messages'}
OPERATIONAL_AUDIT_LABELS = {
    'appointment.created': 'Appointment booked', 'appointment.patient_booked': 'Appointment booked by patient',
    'appointment.status_changed': 'Appointment status changed', 'appointment.proposal.accepted': 'Appointment time changed',
    'appointment.time_changed': 'Appointment time changed', 'appointment.changed': 'Appointment type or length changed',
    'patient.contact_updated': 'Patient contact details updated', 'patient.doctor_assigned': 'Prescribing doctor changed',
    'patient.details_updated': 'Patient details updated',
    'shipment.created': 'Delivery prepared',
    'shipment.locked': 'Delivery contents locked', 'shipment.dispatched': 'Delivery dispatched',
    'pharmacy_order.submitted': 'Supply request submitted', 'pharmacy_order.accepted': 'Supply request accepted',
    'pharmacy_order.cancelled': 'Supply request cancelled',
    'patient.account_created': 'Patient login created', 'patient.record_created': 'Patient record created',
    'lead.converted': 'Enquiry converted to patient',
    # Legacy patients (care.legacy_import, care.legacy_invites), for reference (James, 10 Dec 2026).
    'patient.legacy_imported': 'Brought over from Zoho', 'patient.invited': 'Invited to the app',
    'patient.joined_app': 'Joined the app',
}

# Status changes share one action; the status it recorded picks the label.
APPOINTMENT_STATUS_LABELS = {
    'cancelled': 'Appointment cancelled', 'completed': 'Appointment completion recorded',
    'no_show': 'Appointment non-attendance recorded',
}


def workspace_url(patient, tab='overview', **query):
    """A record tab's address. A list value repeats its name, one for each filter ticked."""
    return f'{reverse("portal:patient-detail", args=[patient.pk])}?{urlencode({"tab": tab, **query}, doseq=True)}'


def shows_tab(membership, user, patient, tab):
    """Doctors (the Clinician role) see the Overview, Blood results, Treatment and, only as the patient's Prescribing
    doctor, Messages: another doctor's conversations with the patient aren't theirs to read. Super Admins see every tab.
    Practice administrators don't open records (portal.record_access)."""
    if tab in CLINICAL_TABS and not membership.has_clinical_access:
        return False
    if membership.role != CompanyMembership.Role.DOCTOR:
        return True
    return tab in CLINICIAN_TABS and (tab != 'messages' or patient.assigned_doctor_id == user.pk)


def patient_workspace_context(request, company, membership, patient, tab='overview'):
    from .record_access import CHANGE, COVER, READ, cover_appointment, record_access

    # A clinician assigned to this patient before reads the record; one covering an appointment also writes notes.
    access = record_access(membership, request.user, patient)
    changeable = access == CHANGE
    # A page under a tab this person doesn't see (a consultation, an appointment) sits under the Overview.
    section = tab if shows_tab(membership, request.user, patient, tab) else 'overview'
    return dict(
        can_change_record=changeable, can_write_notes=access in (CHANGE, COVER),
        record_read_only=access == READ,
        record_cover_appointment=cover_appointment(patient, request.user) if access == COVER else None,
        patient_workspace=True, workspace_base_template='portal/patient_workspace_base.html',
        workspace_patient=patient, workspace_tab=tab, workspace_url=workspace_url(patient, tab),
        workspace_tabs=[dict(name=name, label=label, url=workspace_url(patient, name), active=name == section)
                        for name, label in TABS if shows_tab(membership, request.user, patient, name)],
        workspace_return_url=workspace_url(patient, section), workspace_return_label=f'Back to {dict(TABS)[section]}',
        is_super_admin=membership.role == CompanyMembership.Role.SUPER_ADMIN,
        can_edit_details=can_edit_details(membership),
        patient=patient, company=company, active_membership=membership, nav_section='record',
        is_doctor=membership.is_prescriber, is_clinician=membership.is_clinician, can_view_clinical_notes=membership.has_clinical_access,
        can_add_clinical_note=membership.is_clinician and access in (CHANGE, COVER),
    )


def hidden_tab_destination(request, patient, tab):
    """Where a link to a tab a doctor doesn't see goes: a conversation opens in Patient messages if they're in it,
    anything else on the Overview."""
    thread = request.GET.get('thread', '')
    if tab == 'messages' and thread.isascii() and thread.isdecimal() and len(thread) <= 19:
        return f'{reverse("portal:staff-inbox")}?{urlencode({"thread": thread})}'
    return workspace_url(patient)


def age(born, today=None):
    """Whole years since the date of birth, or None when it isn't recorded."""
    if born is None:
        return None
    today = today or timezone.localdate()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def scoped(model, company, patient):
    return model.objects.for_company(company).filter(patient=patient, patient__company=company, patient__is_active=True)


class WorkspaceFilterForm(forms.Form):
    """The Filters menu over a record table: a section per field, with any number of its choices ticked."""

    def __init__(self, *args, sections=(), **kwargs):
        super().__init__(*args, **kwargs)
        for section in sections:
            self.fields[section.name] = forms.MultipleChoiceField(
                label=section.label, required=False, choices=section.choices, widget=forms.CheckboxSelectMultiple)


class FilterSection:
    """One section of the Filters menu: the query name, its label and icon, the field it filters, and its choices."""

    def __init__(self, name, label, lookup, choices, icon='status'):
        self.name, self.label, self.lookup, self.icon = name, label, lookup, icon
        self.choices = [(str(value), text) for value, text in choices]


def doctor_filter(queryset, field='clinician', label='Doctor'):
    """Everyone who appears in this table for this patient, by name."""
    from django.contrib.auth import get_user_model

    people = get_user_model().objects.filter(pk__in=queryset.order_by().values(field)).order_by('first_name', 'last_name', 'pk')
    return FilterSection('doctor', label, field, [(person.pk, person.full_name) for person in people], icon='person')


def paginated(request, patient, tab, queryset, choices=(), filters=None):
    if filters is None:
        filters = [FilterSection('status', 'Status', 'status', choices)] if choices else []
    data = request.GET.copy()
    for section in filters:
        # "all" is what the old status filter sent for no filter.
        data.setlist(section.name, [value for value in request.GET.getlist(section.name) if value != 'all'])
    form = WorkspaceFilterForm(data, sections=filters)
    selected = []
    if form.is_valid():
        for section in filters:
            values = form.cleaned_data[section.name]
            if values:
                queryset = queryset.filter(**{f'{section.lookup}__in': values})
                selected.append((section.name, values))
    else:
        queryset = queryset.none()
    page = Paginator(queryset, 20).get_page(request.GET.get('page'))
    query = {name: values for name, values in selected}
    menu = filter_menu(
        action=reverse('portal:patient-detail', args=[patient.pk]), hidden=[('tab', tab)], form=form,
        clear_url=workspace_url(patient, tab), label=f'Filter {dict(TABS)[tab].lower()}',
        sections=[choice_section(section.name, section.label, section.choices, data.getlist(section.name),
                                 icon=section.icon, errors=form[section.name].errors) for section in filters],
    ) if filters else None
    return dict(
        workspace_filter=form if filters else None, filter_menu=menu,
        workspace_page=page, page_obj=page,
        rows=list(page.object_list), workspace_row_count=page.paginator.count,
        workspace_previous_url=workspace_url(patient, tab, **query, page=page.previous_page_number()) if page.has_previous() else '',
        workspace_next_url=workspace_url(patient, tab, **query, page=page.next_page_number()) if page.has_next() else '',
    )


def consultations(company, membership, patient, actor):
    visible = Q(status=ClinicalEncounter.Status.SIGNED)
    if membership.is_clinician:
        visible |= Q(clinician=actor)
    return scoped(ClinicalEncounter, company, patient).filter(visible).select_related('clinician').defer('clinical_summary').order_by('-occurred_at', '-pk')


def workspace_messages(request, company, membership, patient, **overrides):
    """The Messages tab: conversations with the patient."""
    from .record_messages import record_messages_context

    raw = request.GET.get('thread')
    if raw is not None and not overrides.get('reply_thread_id'):
        # A link to a conversation that isn't well formed, or that you aren't in, isn't found.
        value = str(raw)
        if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) < 2**63:
            raise Http404
    context = record_messages_context(request, company, membership, patient, **overrides)
    if raw is not None and not overrides.get('reply_thread_id') and context['record_thread'] is None:
        raise Http404
    return context


def workspace_tab_context(request, company, membership, patient, tab, **overrides):
    if tab not in dict(TABS):
        raise Http404
    if tab in CLINICAL_TABS and not membership.has_clinical_access:
        raise PermissionDenied('This clinical section is restricted to clinicians and practice Super Admins.')
    if not shows_tab(membership, request.user, patient, tab):
        # A form sent from a tab a doctor doesn't see comes back on the Overview.
        tab = 'overview'
    context = patient_workspace_context(request, company, membership, patient, tab)
    context['page_title'] = dict(TABS)[tab]
    if tab == 'overview' and membership.has_clinical_access:
        # Clinicians and Super Admins get the clinical Overview: log, prescription, weight and summary data.
        from .record_overview import record_overview_context

        dialog = overrides.get('open_dialog') or request.GET.get('prescription', '') or ('note' if request.GET.get('note') == 'new' else '')
        context.update(record_overview_context(request, company, membership, patient, log_filter=request.GET.get('log', 'clinical'),
                                               open_dialog=dialog if dialog in ('initiate', 'renew', 'change', 'note') else ''))
        if context['can_add_clinical_note']:
            from care.forms import LogNoteForm

            context['log_note_form'] = overrides.get('log_note_form') or LogNoteForm(
                company=company, patient=patient, author=request.user, auto_id='log_note_%s')
        # Log Weight, on the Weight card: doctors work from the Overview, as they have no Weight tab.
        context.update(weight_log_context(request, company, membership, patient, overrides.get('weight_log_form')))
    if tab == 'overview':
        # Conversations live on the Messages tab, not here.
        # Existing integrations may request this token before their dedicated
        # legacy booking POST. No form or booking list is rendered on Overview.
        context['legacy_appointment_context'] = make_workflow_context(request, company, 'legacy-staff-booking', patient)
        context['patient_age'] = age(patient.date_of_birth)
    elif tab == 'appointments':
        # The patient's appointments as Calendar's Appointments tab lists them (portal/staff_appointments.py),
        # in the format of their own My Appointments: Upcoming and Past, with Filters and each row's actions.
        from .staff_appointments import staff_appointment_list

        context.update(staff_appointment_list(
            request, company, membership, scoped(Appointment, company, patient),
            action_url=reverse('portal:patient-detail', args=[patient.pk]), hidden=[('tab', tab)], show_patient=False))
        from .appointment_detail_views import staff_booking_form
        # Book an appointment, beside Filters, for whoever can change the record.
        context.update(appointment_book_url=f'{reverse("portal:appointment-book")}?{urlencode({"patient": patient.pk})}'
                       if context['can_change_record'] else '',
                       appointment_form=staff_booking_form(company, patient=patient, membership=membership),
                       legacy_appointment_context=request.POST.get('workflow_context', '') if request.method == 'POST' else make_workflow_context(request, company, 'legacy-staff-booking', patient))
    elif tab == 'consultations':
        encounters = consultations(company, membership, patient, request.user)
        context.update(paginated(request, patient, tab, encounters, filters=[
            FilterSection('status', 'Status', 'status', ClinicalEncounter.Status.choices), doctor_filter(encounters)]))
    elif tab == 'blood-tests':
        # Results recorded by hand (most are read on the PathCare portal), then the blood test requests.
        from .blood_result_views import blood_results_context

        context.update(blood_results_context(request, company, membership, patient, context, **overrides))
        if membership.is_prescriber and context['can_change_record']:
            # A doctor requests blood tests here too, in a dialog that comes back to this tab.
            from .record_overview import bloods_context

            context.update(bloods_context(request, company, patient))
        context.update(paginated(request, patient, tab, scoped(LabRequest, company, patient).select_related('requested_by').defer('result_summary').order_by('-requested_on', '-pk'), LabRequest.Status.choices))
    elif tab == 'notes':
        # Signed consult notes and general notes, newest first: the same list as Patient notes in a conversation.
        from .patient_notes import PatientNotes, note_entry
        notes = PatientNotes(company, membership, patient, request.user)
        context.update(paginated(request, patient, tab, notes))
        from care.tag_forms import ClinicalNoteTagsForm
        failed_note_id = overrides.get('failed_note_tag_id')
        if failed_note_id and not any(note.pk == failed_note_id for note in context['rows']):
            failed_note = notes.notes.filter(pk=failed_note_id, author=request.user).first()
            if failed_note:
                context['rows'].append(note_entry(failed_note))
        for note in context['rows']:
            if note.kind == 'note' and context['can_add_clinical_note'] and note.author_id == request.user.pk:
                note.tags_form = overrides['note_tags_form'] if note.pk == overrides.get('failed_note_tag_id') else ClinicalNoteTagsForm(company=company, instance=note)
        context['notes'] = context['rows']
        context['note_form'] = ClinicalNoteForm(company=company, patient=patient, author=request.user) if context['can_add_clinical_note'] else None
    elif tab == 'weights':
        context.update(record_weight_tab_context(request, company, membership, patient))
        context.update(weight_log_context(request, company, membership, patient, overrides.get('weight_log_form'), 'weights'))
        # "Show in log" on a consult note, and setting a goal weight, happen on the Overview.
        context['consult_log_url'] = workspace_url(patient, 'overview')
        for key, number in (('record_weight_previous_url', 'previous_page_number'), ('record_weight_next_url', 'next_page_number')):
            if context[key]:
                context[key] = workspace_url(patient, 'weights', weight_page=getattr(context['record_weight_page'], number)()) + '#weights'
    elif tab == 'messages':
        context.update(workspace_messages(request, company, membership, patient, **overrides))
    elif tab == 'tasks':
        tasks = scoped(ClinicalTask, company, patient).select_related('assigned_to', 'created_by', 'encounter_signing', 'lab_review_request', 'compounding_record', 'authorization_reminder', 'callback_request').prefetch_related(Prefetch('tags', queryset=RecordTag.objects.for_company(company))).order_by('-created_at', '-pk')
        context.update(paginated(request, patient, tab, tasks, TASK_STATUS_CHOICES))
        context['tasks'] = attach_clinical_task_links(context['rows'], request.user, membership)
        from .patient_action_context import workspace_destination
        for task in context['tasks']:
            task.workspace_can_edit = membership.role != 'doctor' or request.user.pk in (task.assigned_to_id, task.created_by_id)
            task.workspace_workflow_url = workspace_destination(request, task.workflow_url, force=True) if task.workflow_url else ''
        context['task_form'] = ClinicalTaskForm(company=company, patient=patient)
    elif tab == 'payments':
        context.update(paginated(request, patient, tab, scoped(Payment, company, patient).only('pk', 'amount', 'due_on', 'paid_at', 'status').order_by('-due_on', '-pk'), Payment.Status.choices))
    elif tab == 'treatment':
        # The patient's orders (James, 26 Nov 2026): Subscriptions and Non-prescription requests as Patient orders lists
        # them, without the Patient column, each subscription with its weekly timeline.
        from care.treatment import other_treatments
        from .treatment_views import _plans, prepare_subscription_rows

        context.update(
            orders_tab='requests' if request.GET.get('orders') == 'requests' else 'subscriptions',
            treatment_plans=list(prepare_subscription_rows(_plans(company, patient), company, payments=False)),
            treatment_requests=list(scoped(PharmacyOrder, company, patient).exclude(status=PharmacyOrder.Status.DRAFT)
                                    .select_related('patient', 'shipment').prefetch_related('items').order_by('-submitted_at', '-pk')),
            can_read_clinical=membership.has_clinical_access,
            # A request's own page is the practice administrators' (Operations): a doctor sees its items and address.
            orders_readonly=not membership.is_admin,
            other_treatments_offered=other_treatments(company).exists(),
        )
    elif tab == 'deliveries':
        from .dispatch_history import DISPATCHED_STATUSES, history_queryset, prepare_history_shipments

        queryset = history_queryset(scoped(Shipment, company, patient))
        context.update(paginated(request, patient, tab, queryset,
            [(value, label) for value, label in Shipment.Status.choices if value in DISPATCHED_STATUSES]))
        context['rows'] = prepare_history_shipments(context['rows'], company, workspace=True, can_open=membership.is_admin)
    elif tab == 'history':
        # Administrative users get typed audit labels, never arbitrary clinical
        # events, metadata, IP addresses, note text, reports, or private profiles.
        rows = scoped(AuditEvent, company, patient).filter(action__in=OPERATIONAL_AUDIT_LABELS).annotate(
            new_status=KeyTextTransform('to', 'metadata'),
        ).only('pk', 'created_at', 'action').order_by('-created_at', '-pk')
        context.update(paginated(request, patient, tab, rows))
        for row in context['rows']:
            row.workspace_label = (APPOINTMENT_STATUS_LABELS.get(row.new_status) if row.action == 'appointment.status_changed' else None) \
                or OPERATIONAL_AUDIT_LABELS[row.action]
    context.update(overrides)
    return context


def render_workspace_form_error(request, company, membership, patient, name, form, **extra):
    tab = {'appointment_form': 'appointments', 'task_form': 'tasks', 'note_form': 'notes',
           'note_tags_form': 'notes', 'message_form': 'messages', 'thread_form': 'messages'}[name]
    context = workspace_tab_context(request, company, membership, patient, tab, **{name: form, 'failed_form': name}, **extra)
    return render(request, 'portal/patient_workspace.html', context)


@method_decorator(never_cache, name='dispatch')
class RecordConversationSearchView(LoginRequiredMixin, StaffCompanyRequiredMixin, View):
    """The record's conversation list for a search typed on its Messages tab, without the rest of the
    record. Only conversations the staff member is in are listed and none is opened, so nothing is
    marked read and the record view isn't logged again for each letter typed."""

    http_method_names = ('get', 'head', 'options')

    def get(self, request, pk):
        from .record_messages import record_messages_context

        patient = get_object_or_404(Patient.objects.for_company(self.company), pk=pk, is_active=True)
        require_record_view(self.membership, request.user, patient)
        context = record_messages_context(request, self.company, self.membership, patient, list_only=True)
        return render(request, 'portal/includes/record_conversation_list.html', context)


@method_decorator(never_cache, name='dispatch')
class PatientWorkspaceView(LoginRequiredMixin, StaffCompanyRequiredMixin, View):
    http_method_names = ('get', 'head', 'options')

    def get(self, request, pk):
        patient = get_object_or_404(Patient.objects.for_company(self.company).select_related('user', 'assigned_doctor'), pk=pk, is_active=True)
        require_record_view(self.membership, request.user, patient)
        tab = request.GET['tab'] if 'tab' in request.GET else ('messages' if 'thread' in request.GET else 'weights' if 'weight_page' in request.GET else 'overview')
        if tab in dict(TABS) and not (tab in CLINICAL_TABS and not self.membership.has_clinical_access) \
                and not shows_tab(self.membership, request.user, patient, tab):
            return redirect(hidden_tab_destination(request, patient, tab))
        if tab == 'history' and self.membership.has_clinical_access:
            from .record_views import ClinicalRecordView
            return ClinicalRecordView.as_view()(request, pk=pk)
        context = workspace_tab_context(request, self.company, self.membership, patient, tab)
        if request.method == 'GET' and not (tab == 'messages' and is_realtime_snapshot(request)):
            record_audit(company=self.company, actor=request.user, patient=patient, action='patient.record_viewed', target=patient,
                         request=request, metadata={'section': tab})
        return render(request, 'portal/patient_workspace.html', context)
