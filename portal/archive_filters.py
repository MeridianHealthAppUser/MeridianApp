"""One set of archive filters for the visible tables and complete Excel exports."""
from django import forms
from django.db.models import Q
from django.http import Http404, QueryDict

from care.models import MedicationProduct
from practices.archiving import archive_queryset
from practices.models import CompanyMembership
from .filter_menus import TickedChoiceField, ticked_sections


ARCHIVE_TABS = (
    ('patients', 'Patients', ('patients',)),
    ('catalogue', 'Catalogue', ('products', 'doses', 'plans')),
    ('doctors', 'Doctors', ('doctors',)),
    ('practice-admins', 'Practice Admins', ('practice-admins',)),
)
KIND_LABELS = {'patients': 'Patients', 'products': 'Products', 'doses': 'Doses', 'plans': 'Starting plans',
               'doctors': 'Doctors', 'practice-admins': 'Practice Admins'}


def _data(data):
    if hasattr(data, 'getlist'):
        return data.copy()
    result = QueryDict('', mutable=True)
    for key, value in (data or {}).items():
        result.setlist(key, list(value) if isinstance(value, (tuple, list)) else [value])
    return result


class ArchiveFilterForm(forms.Form):
    q = forms.CharField(label='Search archived records', max_length=200, required=False)

    def __init__(self, data, *, company, tab):
        super().__init__(_data(data))
        if tab == 'patients':
            clinicians = CompanyMembership.objects.filter(company=company,
                clinician_type__in=CompanyMembership.CLINICIAN_TYPES).select_related('user').order_by(
                    'user__last_name', 'user__first_name', 'user__email', 'pk')
            self.fields['doctor'] = TickedChoiceField(label='Assigned clinician', choices=[
                ('unassigned', 'Unassigned'), *[(str(member.user_id), member.user.full_name) for member in clinicians]])
        elif tab == 'catalogue':
            self.fields['record_type'] = TickedChoiceField(label='Record type', choices=[
                (kind, KIND_LABELS[kind]) for kind in ('products', 'doses', 'plans')])
            self.fields['category'] = TickedChoiceField(label='Category', choices=MedicationProduct.Category.choices)
        elif tab == 'doctors':
            self.fields['clinician_type'] = TickedChoiceField(label='Clinician type',
                choices=CompanyMembership.ClinicianType.choices)
        if tab in ('doctors', 'practice-admins'):
            self.fields['account_status'] = TickedChoiceField(label='Account status',
                choices=(('enabled', 'Enabled'), ('disabled', 'Disabled')))


def archive_filter_sections(form, data):
    names = [name for name, field in form.fields.items() if isinstance(field, TickedChoiceField)]
    return ticked_sections(form, _data(data), names, icons={'doctor': 'person', 'clinician_type': 'person',
        'record_type': 'list', 'category': 'type', 'account_status': 'status'})


def _search(records, kind, words):
    fields = {
        'patients': ('first_name', 'last_name', 'medical_record_number', 'user__email'),
        'products': ('name', 'strength'),
        'doses': ('pen__name', 'pen__strength'),
        'plans': ('medicine', 'name', 'then_dose__pen__name', 'then_dose__pen__strength'),
        'doctors': ('user__first_name', 'user__last_name', 'user__email'),
        'practice-admins': ('user__first_name', 'user__last_name', 'user__email'),
    }[kind]
    category_field = {'products': 'category', 'doses': 'pen__category', 'plans': 'then_dose__pen__category'}.get(kind)
    for word in words:
        match = Q()
        for field in fields:
            match |= Q(**{field + '__icontains': word})
        if category_field:
            categories = [value for value, label in MedicationProduct.Category.choices if word.casefold() in str(label).casefold()]
            match |= Q(**{category_field + '__in': categories})
        records = records.filter(match)
    return records


def archive_querysets(company, tab, data):
    """Return a bound, validated form and ordered (kind, label, queryset) sections."""
    selected = next((item for item in ARCHIVE_TABS if item[0] == tab), None)
    if selected is None:
        raise Http404('Choose an archive category.')
    form = ArchiveFilterForm(data, company=company, tab=tab)
    valid = form.is_valid()
    filters = form.cleaned_data
    kinds = selected[2]
    if tab == 'catalogue' and filters.get('record_type'):
        kinds = tuple(kind for kind in kinds if kind in filters['record_type'])
    sections = []
    for kind in kinds:
        records = archive_queryset(company, kind).filter(is_active=False)
        if kind == 'patients':
            records = records.select_related('user').order_by('last_name', 'first_name', 'pk')
            doctors = filters.get('doctor', [])
            if doctors:
                match = Q(assigned_doctor_id__in=[value for value in doctors if value != 'unassigned'])
                if 'unassigned' in doctors:
                    match |= Q(assigned_doctor__isnull=True)
                records = records.filter(match)
        elif kind in ('doctors', 'practice-admins'):
            records = records.select_related('user').order_by('user__last_name', 'user__first_name', 'pk')
            if filters.get('clinician_type'):
                records = records.filter(clinician_type__in=filters['clinician_type'])
            statuses = filters.get('account_status', [])
            if len(set(statuses)) == 1:
                records = records.filter(user__is_active=statuses[0] == 'enabled')
        elif kind == 'products':
            records = records.order_by('name', 'strength', 'pk')
        elif kind == 'doses':
            records = records.select_related('pen').order_by('pen__name', 'amount_mg', 'pk')
        else:
            records = records.select_related('then_dose__pen').order_by('medicine', 'name', 'pk')
        categories = filters.get('category', [])
        if categories:
            field = {'products': 'category', 'doses': 'pen__category', 'plans': 'then_dose__pen__category'}[kind]
            records = records.filter(**{field + '__in': categories})
        records = _search(records, kind, filters.get('q', '').split()) if valid else records.none()
        sections.append((kind, KIND_LABELS[kind], records))
    return form, sections
