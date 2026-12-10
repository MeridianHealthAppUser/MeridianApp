"""A read-only clinical record; every source retains its real practice boundary.

The timeline index is a database UNION, so pagination does not load the full
history. Rendered rows are fetched in source batches. PDF content and arbitrary
audit metadata are never selected. Private notes and unsigned encounters are
deliberately absent, including from the export.
"""

from datetime import datetime, time, timedelta
from itertools import islice
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Case, CharField, Exists, F, OuterRef, Q, Value, When
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView

from care.models import (
    AuditEvent, ClinicalEncounter, ClinicalNote, ClinicalNoteTagAssignment, ConsentRecord, LabRequest, LabResult,
    PatientEvent, PatientMedicalProfile, PatientMedicalProfileRevision,
    PatientSubscription, TreatmentAuthorization, WeightEntry,
)
from care.legacy_import import LEGACY_AUTHOR, START_WEIGHT_NOTE, TAG as LEGACY_TAG
from care.prescriptions import started, with_plan_ends
from care.services import record_audit
from practices.models import CompanyMembership, Patient
from practices.tenancy import multi_practice_enabled, scope_queryset
from .patient_care_forms import PROFILE_FIELDS
from .record_forms import ClinicalRecordFilterForm, RECORD_CATEGORIES, RECORD_PURPOSES, ScopedPatientDirectoryFilterForm
from .record_access import (
    RecordAccessDenied, label_access, limited_by_assignment, openable_patients, require_record_view,
)
from .views import StaffCompanyRequiredMixin


RECORD_TIMEZONE = ZoneInfo('Africa/Johannesburg')
HISTORY_SUPER_ADMIN_ONLY = 'A patient’s History and record exports are available to Super Admins only.'
# The record timeline lists changes only. Views, downloads and exports are still
# audited and appear in privacy access history, but not in the clinical History.
ACCESS_AUDIT_LABELS = {
    'patient.record_viewed': 'Patient record viewed',
    'patient.clinical_record_viewed': 'Clinical record viewed',
    'patient.clinical_record_exported': 'Clinical record exported',
    'lab_result.downloaded': 'Blood test report downloaded',
    'message.thread_viewed': 'Secure conversation viewed',
    'team_thread.viewed': 'Team conversation viewed',
    'blood_result.report_viewed': 'Blood result report viewed',
}
AUDIT_LABELS = {
    'patient.contact_updated': 'Contact details updated',
    'patient.details_updated': 'Patient details updated',
    'patient.doctor_assigned': 'Prescribing doctor changed',
    'weight_entry.created': 'Weight entry recorded',
    'appointment.created': 'Appointment created',
    'appointment.patient_booked': 'Appointment booked by patient',
    'patient.account_created': 'Patient login created',
    'patient.record_created': 'Patient record created',
    'lead.converted': 'Enquiry converted to patient',
    'consultation.signed': 'Consultation signed',
    'lab_request.created': 'Blood test requested',
    'lab_result.uploaded': 'Blood test report uploaded',
    'blood_result.recorded': 'Blood result recorded',
    'lab_request.done': 'Blood tests marked done by the patient',
    'lab_request.done_undone': 'Blood tests marked as not done',
    'lab_request.reviewed': 'Blood test report reviewed',
    'treatment.authorized': 'Treatment authorization recorded',
    'subscription.enrolled_local': 'Subscription started',
    'shipment.created': 'Shipment created',
    'shipment.locked': 'Shipment contents locked',
    'shipment.dispatched': 'Shipment dispatched',
    'pharmacy_order.submitted': 'Pharmacy order requested',
    'pharmacy_order.accepted': 'Pharmacy order accepted',
    'pharmacy_order.cancelled': 'Pharmacy order cancelled',
    # Legacy patients (care.legacy_import, care.legacy_invites), for reference (James, 10 Dec 2026).
    'patient.legacy_imported': 'Brought over from Zoho',
    'patient.invited': 'Invited to the app',
    'patient.joined_app': 'Joined the app',
}


def staff_memberships(actor, *, clinical=False):
    queryset = CompanyMembership.objects.filter(
        user=actor, user__is_active=True, is_active=True, company__is_active=True,
        role__in=CompanyMembership.Role.values,
    ).select_related('company')
    if clinical:
        queryset = queryset.filter(Q(role=CompanyMembership.Role.SUPER_ADMIN) | Q(**{'clinician_type__in': CompanyMembership.CLINICIAN_TYPES}))
    return {membership.company_id: membership for membership in scope_queryset(queryset)}


def scoped_source(model, patients):
    """Checking both IDs also rejects malformed imported cross-tenant rows."""
    return scope_queryset(model.objects.filter(patient_id__in=[patient.pk for patient in patients],
                                                company_id=F('patient__company_id')))


def safe_profile_answers(answers):
    if not isinstance(answers, dict):
        return []
    return [{'key': key, 'label': label, 'answer': answers[key]} for key, label, _ in PROFILE_FIELDS
            if isinstance(answers.get(key), str) and answers[key].strip()]


def patient_directory_context(view):
    """A broader directory never turns a foreign practice row into a local URL."""
    memberships = staff_memberships(view.request.user)
    data = view.request.GET.copy()
    data.setdefault('scope', 'current')
    scope_all = data['scope'] == 'all'
    companies = [member.company for member in memberships.values()] if scope_all else [view.company]
    form = ScopedPatientDirectoryFilterForm(data, company=view.company, companies=companies)
    queryset = Patient.objects.filter(company__in=companies, is_active=True).select_related(
        'user', 'assigned_doctor', 'company',
    ).order_by('last_name', 'first_name', 'company__name', 'pk')
    # Clinicians see only their own patients: assigned to them now or before, or booked with them as cover.
    # So there is no clinician to filter by.
    own_patients_only = limited_by_assignment(view.membership)
    if own_patients_only:
        queryset = openable_patients(queryset, view.request.user)
        del form.fields['clinician']
    patient_count = queryset.count()
    filters = {}
    if form.is_valid():
        query, clinician = form.cleaned_data['q'], form.cleaned_data.get('clinician')
        for term in query.split():
            queryset = queryset.filter(
                Q(first_name__icontains=term) | Q(last_name__icontains=term)
                | Q(id_number__icontains=term) | Q(user__email__icontains=term) | Q(contact_email__icontains=term)
                | Q(medical_record_number__icontains=term),
            )
        if clinician:
            queryset = queryset.filter(assigned_doctor=clinician)
        group = form.cleaned_data.get('group', '')
        if group:
            queryset = queryset.filter(**{'new': {'is_legacy': False}, 'legacy': {'is_legacy': True},
                                          'no_access': {'user__isnull': True}}[group])
        filters = {'q': query, 'clinician': clinician.pk if clinician else '', 'scope': form.cleaned_data['scope'],
                   'group': group}
    else:
        queryset = queryset.none()
    context = view.paginate(queryset, **filters)
    patients = list(context['page_obj'].object_list)
    authorizations, subscriptions = {}, {}
    # The prescription in effect, not a starting plan's later step saved ahead; it expires when its plan ends.
    for authorization in started(scoped_source(TreatmentAuthorization, patients).filter(
        product__company_id=F('company_id'),
    )).select_related('product').order_by('-starts_on', '-created_at', '-pk'):
        authorizations.setdefault(authorization.patient_id, authorization)
    with_plan_ends(list(authorizations.values()))
    for subscription in scoped_source(PatientSubscription, patients).order_by('-created_at', '-pk'):
        subscriptions.setdefault(subscription.patient_id, subscription)
    from care.followups import patients_waiting_for_a_call
    calling = patients_waiting_for_a_call(view.company, patients)
    for patient in patients:
        patient.record_authorization = authorizations.get(patient.pk)
        patient.record_subscription = subscriptions.get(patient.pk)
        patient.in_current_practice = patient.company_id == view.company.pk
        # A phone beside the name while their Please Call Me task is open (James, 5 Dec 2026).
        patient.wants_call = patient.pk in calling
    if own_patients_only:
        label_access(patients, view.request.user)  # "Covering" or "Past patient" beside those who aren't theirs now.
    context.update(filter_form=form, patients=patients, patient_count=patient_count, own_patients_only=own_patients_only,
                   directory_all_practices=scope_all, directory_company_count=len(companies))
    context.update(directory_search_context(form, data))
    return context


def directory_search_context(form, data):
    """The directory's search at the top right of its table, as in Messages, with a Filters menu before it for whoever
    can filter by clinician (and, with several practices, choose which practices to search)."""
    from .filter_menus import choice_section, fields_section, filter_menu

    from .record_forms import PATIENT_GROUPS

    search = data.get('q', '')
    kept = {'group': data.get('group', '')}
    sections = [choice_section('group', 'Patients', PATIENT_GROUPS, [kept['group']], icon='person', pick=True, default='',
                               errors=form['group'].errors)]
    if 'clinician' in form.fields:
        kept['clinician'] = data.get('clinician', '')
        people = [('', 'All clinicians')] + [(person.pk, person.full_name) for person in form.fields['clinician'].queryset]
        sections.append(choice_section('clinician', 'Clinician', people, [kept['clinician']], icon='person', pick=True,
                                       default='', errors=form['clinician'].errors))
    if multi_practice_enabled():
        kept['scope'] = data.get('scope', 'current')
        sections.append(fields_section('scope', 'Practices', [form['scope']], icon='practice', count=int(kept['scope'] == 'all')))
    directory = reverse('portal:patient-list')
    filters = urlencode({key: value for key, value in kept.items() if value})
    return dict(
        search=search, search_hidden=kept, search_action=directory,
        search_clear_url=f'{directory}?{filters}' if filters else directory,
        filter_menu=filter_menu(action=directory, hidden=[('q', search)], form=form, label='Filter patients', sections=sections,
                                clear_url=f'{directory}?{urlencode({"q": search})}' if search else directory) if sections else None,
    )


class RecordTimeline:
    def __init__(self, *, patients, memberships, filters, current_company):
        self.patients = patients
        self.records = {patient.pk: patient for patient in patients}
        self.companies = {patient.company_id: patient.company for patient in patients}
        self.current_company = current_company
        self.filters = filters
        doctor_companies = [company_id for company_id, member in memberships.items() if member.is_clinician]
        event_category = Case(
            When(category='clinical', then=Value('clinical')),
            When(category__in=('medication', 'delivery'), then=Value('supply')),
            When(category='appointment', then=Value('appointments')),
            default=Value('system'), output_field=CharField(),
        )
        # Only explicitly shared events enter this record. Typed sources below
        # add the clinical content; opaque internal event text is not a backdoor
        # to another doctor's drafts, private notes or task descriptions.
        # Messages are not part of the record history; conversations stay with the people in them.
        events = scoped_source(PatientEvent, patients).filter(is_patient_visible=True).exclude(category=PatientEvent.Category.MESSAGE)
        notes = scoped_source(ClinicalNote, patients).filter(is_private=False, signed_encounter__isnull=True)
        encounters = scoped_source(ClinicalEncounter, patients).filter(status=ClinicalEncounter.Status.SIGNED)
        labs = scoped_source(LabRequest, patients)
        results = scoped_source(LabResult, patients).filter(
            lab_request__patient_id=F('patient_id'), lab_request__company_id=F('company_id'),
        ).defer('sha256')
        revisions = scoped_source(PatientMedicalProfileRevision, patients).filter(
            company_id__in=doctor_companies, profile__patient_id=F('patient_id'),
            profile__company_id=F('company_id'),
        )
        self.sources = {
            'event': (events, 'occurred_at', event_category),
            'note': (notes.select_related('author'), 'created_at', Value('clinical')),
            'consultation': (encounters.select_related('clinician', 'signed_by'), 'occurred_at', Value('clinical')),
            'lab_request': (labs.select_related('requested_by'), 'created_at', Value('clinical')),
            'lab_review': (labs.filter(status=LabRequest.Status.REVIEWED, reviewed_at__isnull=False).select_related('reviewed_by'), 'reviewed_at', Value('clinical')),
            'lab_result': (results.select_related('uploaded_by'), 'created_at', Value('clinical')),
            'profile': (revisions.select_related('saved_by'), 'created_at', Value('clinical')),
            'consent': (scoped_source(ConsentRecord, patients), 'created_at', Value('system')),
            'authorization': (scoped_source(TreatmentAuthorization, patients).filter(
                product__company_id=F('company_id'),
            ).select_related('product', 'prescribed_by'), 'created_at', Value('supply')),
            'weight': (scoped_source(WeightEntry, patients).select_related('recorded_by'), 'created_at', Value('clinical')),
            'audit': (scoped_source(AuditEvent, patients).filter(action__in=AUDIT_LABELS).select_related('actor').defer('metadata', 'ip_address'), 'created_at', Value('system')),
        }

    def index(self, *, before=None):
        querysets = []
        for kind, (queryset, date_field, category) in self.sources.items():
            # Viewing a record itself adds an audit entry. Retaining this cutoff
            # on pagination/export prevents that new entry shifting every page.
            queryset = queryset.filter(created_at__lte=self.filters['snapshot']).order_by().annotate(
                timeline_at=F(date_field), timeline_kind=Value(kind, output_field=CharField()),
                timeline_id=F('pk'), timeline_category=category,
            )
            # Rows created earlier can become visible only after a later sign or
            # review. Do not let those later transitions enter an older snapshot.
            if kind == 'consultation':
                queryset = queryset.filter(Q(signed_at__lte=self.filters['snapshot']) | Q(signed_at__isnull=True))
            elif kind == 'lab_review':
                queryset = queryset.filter(reviewed_at__lte=self.filters['snapshot'])
            if before is not None:
                older = Q(**{f'{date_field}__lt': before['at']}) | Q(**{date_field: before['at'], 'pk__lt': before['id']})
                if kind > before['kind']:
                    older |= Q(**{date_field: before['at'], 'pk': before['id']})
                queryset = queryset.filter(older)
            if self.filters['category'] != 'all':
                queryset = queryset.filter(timeline_category=self.filters['category'])
            if self.filters.get('date_from'):
                start = timezone.make_aware(datetime.combine(self.filters['date_from'], time.min), RECORD_TIMEZONE)
                queryset = queryset.filter(**{f'{date_field}__gte': start})
            if self.filters.get('date_to'):
                end = timezone.make_aware(datetime.combine(self.filters['date_to'] + timedelta(days=1), time.min), RECORD_TIMEZONE)
                queryset = queryset.filter(**{f'{date_field}__lt': end})
            querysets.append(queryset.values('timeline_at', 'timeline_kind', 'timeline_id', 'timeline_category'))
        return querysets[0].union(*querysets[1:], all=True).order_by('-timeline_at', '-timeline_id', 'timeline_kind')

    def render_rows(self, index_rows):
        rows = list(index_rows)
        ids = {}
        for row in rows:
            ids.setdefault(row['timeline_kind'], []).append(row['timeline_id'])
        objects = {kind: {obj.pk: obj for obj in self.source_objects(kind, keys)} for kind, keys in ids.items()}
        result = []
        for row in rows:
            obj = objects[row['timeline_kind']].get(row['timeline_id'])
            if obj is not None:
                result.append(self.render_row(row, obj))
        return result

    def source_objects(self, kind, keys):
        queryset = self.sources[kind][0].filter(pk__in=keys)
        if kind == 'note':
            # Notes brought over from Zoho (care.legacy_import) are tagged Legacy, as in the Overview's log (James,
            # 10 Dec 2026), and have no author in the app.
            queryset = queryset.annotate(is_legacy=Exists(ClinicalNoteTagAssignment.objects.filter(
                note=OuterRef('pk'), tag__name__iexact=LEGACY_TAG)))
        return queryset

    def render_row(self, row, obj):
        kind = row['timeline_kind']
        entry = {
            'id': obj.pk, 'kind': kind, 'at': row['timeline_at'],
            'category': row['timeline_category'], 'category_label': dict(RECORD_CATEGORIES)[row['timeline_category']],
            'company_id': obj.company_id, 'company_name': self.companies[obj.company_id].name,
            'patient_id': obj.patient_id, 'title': '', 'detail': '', 'actor': '', 'url': '', 'answers': [],
        }
        current = obj.company_id == self.current_company.pk
        if kind == 'event':
            entry.update(title=obj.title, detail=obj.detail)
        elif kind == 'note':
            # From Zoho: tagged Legacy and with no author (a note written in the app always has one).
            legacy = getattr(obj, 'is_legacy', False) and obj.author_id is None
            entry.update(title=obj.get_note_type_display(), detail=obj.body, legacy=legacy,
                         actor=obj.author.full_name if obj.author else LEGACY_AUTHOR if legacy else 'Recorded clinician')
        elif kind == 'consultation':
            entry.update(title='Signed consultation', detail=obj.clinical_summary,
                         actor=obj.signed_by.full_name if obj.signed_by else obj.clinician.full_name,
                         signed_at=obj.signed_at)
            if current:
                entry['url'] = reverse('portal:clinical-consultation-detail', args=[obj.pk])
        elif kind == 'lab_request':
            entry.update(title=f'Blood test requested: {obj.panel_name}', actor=obj.requested_by.full_name,
                         detail=f'Requested {obj.requested_on.isoformat()}.' + (f' Due {obj.due_on.isoformat()}.' if obj.due_on else ''))
            if current:
                entry['url'] = reverse('portal:clinical-lab-detail', args=[obj.pk])
        elif kind == 'lab_review':
            entry.update(title=f'Blood test reviewed: {obj.panel_name}', detail=obj.result_summary,
                         actor=obj.reviewed_by.full_name if obj.reviewed_by else 'Recorded clinician')
            if current:
                entry['url'] = reverse('portal:clinical-lab-detail', args=[obj.pk])
        elif kind == 'lab_result':
            entry.update(title='Blood test report uploaded', detail=f'{obj.filename} · {obj.size} bytes',
                         actor=obj.uploaded_by.full_name)
            if current:
                entry['url'] = reverse('portal:clinical-lab-detail', args=[obj.lab_request_id])
        elif kind == 'profile':
            entry.update(title=f'Self-reported medical profile · version {obj.revision}',
                         detail='Patient-provided history, not a clinical assessment.',
                         actor=obj.saved_by.full_name if obj.saved_by else 'Patient',
                         answers=safe_profile_answers(obj.answers))
        elif kind == 'consent':
            entry.update(title=obj.get_consent_type_display(), detail=(
                f'{"Accepted" if obj.accepted else "Not accepted"} · version {obj.document_version}'
            ), accepted_at=obj.accepted_at)
        elif kind == 'authorization':
            entry.update(title=f'Treatment authorization: {obj.product}', actor=obj.prescribed_by.full_name,
                         detail=f'{obj.max_dose} · {obj.quantity_per_cycle} per cycle · {obj.starts_on.isoformat()} to {obj.expires_on.isoformat()} · {obj.get_status_display()}')
        elif kind == 'weight':
            # The start weight brought over from Zoho (care.legacy_import) is tagged Legacy, like its notes.
            legacy = obj.recorded_by_id is None and obj.note == START_WEIGHT_NOTE
            entry.update(title=f'Weight recorded: {obj.weight_kg} kg',
                         detail=f'Measured {obj.recorded_on.isoformat()}.', legacy=legacy,
                         actor=obj.recorded_by.full_name if obj.recorded_by else LEGACY_AUTHOR if legacy else 'Recorded user')
        elif kind == 'audit':
            entry.update(title=AUDIT_LABELS[obj.action], actor=obj.actor.full_name if obj.actor else 'System',
                         detail='Change recorded in this practice’s audit trail.',
                         legacy=obj.action == 'patient.legacy_imported')
        return entry


def history_filters(form, patient):
    """The History tab's Filters menu: pick one Activity, a date range and, with several practices, which records."""
    from .filter_menus import choice_section, fields_section, filter_menu
    from .patient_workspace import workspace_url

    data = form.data
    sections = [
        choice_section('category', 'Activity', form.fields['category'].choices, [data.get('category') or 'all'],
                       icon='type', pick=True, default='all', errors=form['category'].errors),
        fields_section('dates', 'Date', [form['date_from'], form['date_to']],
                       count=int(bool(data.get('date_from') or data.get('date_to')))),
    ]
    if multi_practice_enabled():
        sections.insert(0, fields_section('scope', 'Practices', [form['scope'], form['reason']], icon='practice',
                                          count=int(data.get('scope') == 'all')))
    return filter_menu(action=reverse('portal:patient-detail', args=[patient.pk]), hidden=[('tab', 'history')], form=form,
                       clear_url=workspace_url(patient, 'history'), label='Filter patient history', sections=sections)


class ClinicalRecordAccessMixin(LoginRequiredMixin, StaffCompanyRequiredMixin):
    http_method_names = ('get', 'head', 'options')

    def resolve_record(self, filter_data=None):
        if not self.membership.has_clinical_access:
            raise PermissionDenied('Clinical records are available to clinicians and Super Admins only.')
        self.patient = get_object_or_404(
            Patient.objects.select_related('user', 'company', 'assigned_doctor'),
            pk=self.kwargs['pk'], company=self.company, is_active=True,
        )
        require_record_view(self.membership, self.request.user, self.patient)
        # History and its JSON/Excel exports are Super Admin only (14 Oct 2026): a doctor goes to the Overview.
        if self.membership.role != CompanyMembership.Role.SUPER_ADMIN:
            from .patient_workspace import workspace_url
            raise RecordAccessDenied(HISTORY_SUPER_ADMIN_ONLY, workspace_url(self.patient))
        data = self.request.GET.copy() if filter_data is None else filter_data.copy()
        data.setdefault('scope', 'current')
        data.setdefault('category', 'all')
        self.filter_form = ClinicalRecordFilterForm(data)
        self.memberships = staff_memberships(self.request.user, clinical=True)
        self.records = [self.patient]
        self.valid_filters = self.filter_form.is_valid()
        if self.valid_filters and self.filter_form.cleaned_data['scope'] == 'all' and self.patient.user_id:
            self.records = list(Patient.objects.filter(
                user_id=self.patient.user_id, company_id__in=self.memberships, is_active=True,
            ).select_related('company', 'assigned_doctor', 'user').order_by('company__name', 'pk'))
        self.filters = self.filter_form.cleaned_data if self.valid_filters else {}
        self.timeline = RecordTimeline(patients=self.records, memberships=self.memberships,
                                       filters=self.filters, current_company=self.company) if self.valid_filters else None

    def audit_access(self, action):
        if self.request.method != 'GET' or not self.valid_filters:
            return
        for patient in self.records:
            record_audit(company=patient.company, actor=self.request.user, patient=patient, target=patient,
                         action=action, request=self.request, metadata={
                             'source_patient_id': self.patient.pk, 'scope': self.filters['scope'],
                             'reason': self.filters.get('reason', '') if self.filters['scope'] == 'all' else '',
                         })

    def query_string(self):
        return urlencode({key: value.isoformat() if hasattr(value, 'isoformat') else value
                          for key, value in self.filters.items() if value})

    def sidebar(self):
        patient = self.patient
        authorization = started(scoped_source(TreatmentAuthorization, [patient]).filter(
            product__company_id=F('company_id'),
        )).select_related('product', 'prescribed_by').order_by('-starts_on', '-created_at', '-pk').first()
        if authorization:
            authorization.is_current = (authorization.status == TreatmentAuthorization.Status.ACTIVE
                                        and authorization.starts_on <= timezone.localdate() <= authorization.expires_on)
        consents = []
        seen = set()
        for consent in scoped_source(ConsentRecord, [patient]).order_by('-created_at', '-pk'):
            if consent.consent_type not in seen:
                consents.append(consent)
                seen.add(consent.consent_type)
        weights = list(scoped_source(WeightEntry, [patient]).order_by('-recorded_on', '-pk')[:5])
        profile = None
        if self.membership.is_clinician:
            profile = scoped_source(PatientMedicalProfile, [patient]).first()
        return {'authorization': authorization, 'record_consents': consents, 'record_weights': weights,
                'medical_profile': profile, 'profile_answers': safe_profile_answers(profile.answers) if profile else []}


@method_decorator(never_cache, name='dispatch')
class ClinicalRecordView(ClinicalRecordAccessMixin, TemplateView):
    template_name = 'portal/record_detail.html'

    def get_context_data(self, **kwargs):
        self.resolve_record()
        context = super().get_context_data(**kwargs)
        page = Paginator(self.timeline.index() if self.timeline else [], 20).get_page(self.request.GET.get('page'))
        query = self.query_string()
        context.update(company=self.company, active_membership=self.membership, nav_section='record',
                       page_title='Clinical Record', patient=self.patient, filter_form=self.filter_form,
                       records=self.records, cross_practice=len(self.records) > 1,
                       page_obj=page, is_paginated=page.has_other_pages(), pagination_query=query,
                       timeline_entries=self.timeline.render_rows(page.object_list) if self.timeline else [],
                       export_url=f'{reverse("portal:staff-patient-record-export", args=[self.patient.pk])}?{query}' if self.valid_filters else '',
                       care_purpose=dict(RECORD_PURPOSES).get(self.filters.get('reason', ''), ''),
                       is_doctor=self.membership.is_prescriber, is_clinician=self.membership.is_clinician)
        if self.valid_filters:
            from .record_history import timeline_links
            context.update(timeline_links(self, list(page.object_list), has_next=page.has_next()))
            context.update(self.sidebar())
        from .patient_workspace import patient_workspace_context
        context.update(patient_workspace_context(self.request, self.company, self.membership, self.patient, 'history'))
        context['filter_menu'] = history_filters(self.filter_form, self.patient)
        self.audit_access('patient.clinical_record_viewed')
        return context


@method_decorator(never_cache, name='dispatch')
class ClinicalRecordExportView(ClinicalRecordAccessMixin, View):
    def get(self, request, *args, **kwargs):
        self.resolve_record()
        if not self.valid_filters:
            return JsonResponse({'errors': self.filter_form.errors.get_json_data()}, status=400)
        # Batch source loading avoids N+1 and never fetches lab attachment bytes.
        index = self.timeline.index().iterator(chunk_size=200)
        entries = []
        while batch := list(islice(index, 200)):
            entries.extend(self.timeline.render_rows(batch))
        for entry in entries:
            entry.pop('url', None)
        sidebar = self.sidebar()
        authorization = sidebar['authorization']
        payload = {
            'schema_version': 1, 'exported_at': timezone.now(), 'scope': self.filters['scope'],
            'care_purpose': self.filters.get('reason', ''), 'filters': self.filters,
            'source_patient_id': self.patient.pk,
            'records': [{'patient_id': patient.pk, 'company_id': patient.company_id, 'company': patient.company.name,
                         'first_name': patient.first_name, 'last_name': patient.last_name,
                         'medical_record_number': patient.medical_record_number} for patient in self.records],
            'timeline': entries,
            'current_practice_summary': {
                'company_id': self.company.pk,
                'authorization': ({'id': authorization.pk, 'product': str(authorization.product),
                                   'max_dose': authorization.max_dose, 'quantity_per_cycle': authorization.quantity_per_cycle,
                                   'starts_on': authorization.starts_on, 'expires_on': authorization.expires_on,
                                   'status': authorization.status, 'is_current': authorization.is_current} if authorization else None),
                'recent_weights': [{'id': weight.pk, 'recorded_on': weight.recorded_on, 'weight_kg': weight.weight_kg}
                                   for weight in sidebar['record_weights']],
                'consents': [{'id': consent.pk, 'type': consent.consent_type, 'version': consent.document_version,
                              'accepted': consent.accepted, 'accepted_at': consent.accepted_at}
                             for consent in sidebar['record_consents']],
                'self_reported_profile': sidebar['profile_answers'],
            },
            'exclusions': ['Private notes', 'Unsigned consultations', 'Report attachment bytes',
                           'Internal event text', 'Arbitrary audit metadata and IP addresses'],
        }
        response = JsonResponse(payload, json_dumps_params={'indent': 2})
        response['Content-Disposition'] = f'attachment; filename="patient-{self.patient.pk}-clinical-record.json"'
        response['X-Content-Type-Options'] = 'nosniff'
        self.audit_access('patient.clinical_record_exported')
        return response
