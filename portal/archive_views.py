"""Super Admin archive lists and explicit, signed archive/restore actions."""
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from practices.archiving import ARCHIVE_KINDS, archive_blockers, archive_queryset, restore_blockers, set_record_archived
from practices.management_views import ManagementView
from .archive_display import archive_record_name as record_name, archive_record_detail as record_detail
from .archive_filters import ARCHIVE_TABS, archive_filter_sections, archive_querysets
from .filter_menus import list_tools
from .workflow_context import make_workflow_context, validate_workflow_context


def archive_tab(kind):
    return 'catalogue' if kind in ('products', 'doses', 'plans') else kind


def archive_url(kind, **params):
    return reverse('portal:archived-records') + '?' + urlencode({'tab': archive_tab(kind), **params})


def management_url(kind, record):
    route = {'patients': 'patient-details-edit', 'products': 'ops-product-detail',
             'doses': 'ops-dose-detail', 'plans': 'ops-starting-plan-detail',
             'doctors': 'management-membership-edit', 'practice-admins': 'management-membership-edit'}[kind]
    return reverse('portal:' + route, args=[record.pk])


class ArchiveConfirmForm(forms.Form):
    confirm = forms.BooleanField(label='I confirm this change.')


class ArchivedRecordsView(ManagementView):
    nav_section = 'archived_records'
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        tab = request.GET.get('tab', 'patients')
        form, querysets = archive_querysets(self.company, tab, request.GET)
        valid = form.is_valid()
        search = form.cleaned_data['q'] if valid else ''
        sections = []
        for kind, label, records in querysets:
            page_key = kind + '-page'
            page = Paginator(records, 25).get_page(request.GET.get(page_key))
            items = [dict(name=record_name(kind, record), detail=record_detail(kind, record),
                          restore_url=reverse('portal:archive-action', args=[kind, record.pk])) for record in page]
            query = request.GET.copy()
            query['tab'] = tab
            query.pop(page_key, None)
            previous_url = next_url = None
            if page.has_previous():
                query[page_key] = page.previous_page_number()
                previous_url = '?' + query.urlencode()
            if page.has_next():
                query[page_key] = page.next_page_number()
                next_url = '?' + query.urlencode()
            sections.append(dict(kind=kind, label=label, items=items, page=page,
                                 previous_url=previous_url, next_url=next_url))
        action = reverse('portal:archived-records')
        tools = list_tools(action=action, data=request.GET, sections=archive_filter_sections(form, request.GET),
                           label='Filter archived records', form=form,
                           placeholder={'patients': 'Patient name, record number or email',
                               'catalogue': 'Product, strength or category',
                               'doctors': 'Doctor name or email', 'practice-admins': 'Name or email'}[tab])
        tools['search_hidden']['tab'] = tab
        tools['search_clear_url'] = action + '?' + urlencode(tools['search_hidden'])
        tools['filter_menu']['hidden'].append(('tab', tab))
        tools['filter_menu']['clear_url'] = archive_url(tab, q=search) if search else archive_url(tab)
        export_query = request.GET.copy()
        for key in list(export_query):
            if key not in form.fields:
                export_query.pop(key)
        export_query['tab'] = tab
        tools['table_export_url'] = reverse('portal:archived-records-export') + '?' + export_query.urlencode()
        count = sum(section['page'].paginator.count for section in sections)
        tools['count_label'] = f'{count} record' + ('' if count == 1 else 's')
        tabs = [dict(label=label, url=archive_url(key), active=key == tab) for key, label, _ in ARCHIVE_TABS]
        return render(request, 'portal/archived_records.html', self.context(
            page_title='Archived Records', archive_tabs=tabs, archive_tab=tab, sections=sections,
            filter_form=form, **tools), status=200 if valid else 400)


class ArchivedRecordsExportView(ManagementView):
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        from care.services import record_audit
        from care.table_export import table_workbook
        from .archive_exports import archive_table

        try:
            table = archive_table(request, self.company)
            output, count = table_workbook(table.title, table.headings, table.rows, widths=table.widths)
        except ValidationError as error:
            return HttpResponse(' '.join(error.messages), status=400, content_type='text/plain')
        try:
            if request.method != 'HEAD':
                record_audit(company=self.company, actor=request.user, action='archive.exported', request=request,
                             metadata={'tab': request.GET.get('tab', 'patients'), 'rows': count})
            return FileResponse(output, as_attachment=True, filename='archived-records.xlsx',
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except Exception:
            output.close()
            raise


class ArchiveActionView(ManagementView):
    nav_section = 'archived_records'
    http_method_names = ('get', 'post', 'head', 'options')

    def get_record(self, kind, pk):
        if kind not in ARCHIVE_KINDS:
            raise Http404('Choose a supported record type.')
        return get_object_or_404(archive_queryset(self.company, kind), pk=pk)

    def display(self, request, kind, record, action, form, status=200):
        blockers = (archive_blockers(self.company, kind, record) if action == 'archive'
                    else restore_blockers(self.company, kind, record))
        token = (request.POST.get('workflow_context', '') if request.method == 'POST'
                 else make_workflow_context(request, self.company, f'{action}-{kind}', record))
        fragment = request.headers.get('X-Archive-Dialog') == '1'
        response = render(request, 'portal/includes/archive_confirmation_dialog.html' if fragment else 'portal/archive_action.html', self.context(
            page_title=f'{action.title()} {record_name(kind, record)}', record=record,
            record_name=record_name(kind, record), record_detail=record_detail(kind, record),
            archive_action=action, blockers=blockers, form=form, workflow_context=token,
            action_url=reverse('portal:archive-action', args=[kind, record.pk]),
            cancel_url=management_url(kind, record) if record.is_active else archive_url(kind)), status=status)
        from django.utils.cache import patch_vary_headers
        patch_vary_headers(response, ('X-Archive-Dialog',))
        return response

    def get(self, request, kind, pk):
        record = self.get_record(kind, pk)
        return self.display(request, kind, record, 'archive' if record.is_active else 'restore', ArchiveConfirmForm())

    def post(self, request, kind, pk):
        record = self.get_record(kind, pk)
        action = request.POST.get('action')
        if action not in ('archive', 'restore'):
            raise Http404('Choose archive or restore.')
        form = ArchiveConfirmForm(request.POST)
        try:
            intent = validate_workflow_context(request, self.company, f'{action}-{kind}', record)
            if form.is_valid():
                updated = set_record_archived(company=self.company, actor=request.user, kind=kind, record=record,
                    archived=action == 'archive', expected_updated_at=intent['updated'], request=request)
                messages.success(request, f'{record_name(kind, updated)} {"archived" if action == "archive" else "restored"}.')
                return redirect(archive_url(kind))
        except ValidationError as error:
            form.add_error(None, error)
        return self.display(request, kind, record, action, form, status=400)
