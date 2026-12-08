"""Earlier Dispatches, under Shipping > Dispatch History: the practice's dispatch list from before the app, as the CSV
was kept (care.earlier_dispatches). Seen by whoever sees Dispatch History; a Super Admin uploads it."""

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header

from care.earlier_dispatches import latest_list, search, sheet, upload_list
from care.services import record_audit
from practices.models import CompanyMembership
from .filter_menus import list_tools
from .operations_views import OperationsView
from .pagination import numbered_pagination

ROWS_PER_PAGE = 100


class EarlierDispatchSearchForm(forms.Form):
    q = forms.CharField(label='Search earlier dispatches', required=False, max_length=100)


class EarlierDispatchesPage(OperationsView):
    shipping = True
    nav_section, page_title = 'history', 'Earlier Dispatches'

    @property
    def is_super_admin(self):
        return self.membership.role == CompanyMembership.Role.SUPER_ADMIN


class EarlierDispatchesView(EarlierDispatchesPage):
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        form = EarlierDispatchSearchForm(request.GET)
        query = form.cleaned_data['q'].strip() if form.is_valid() else ''
        record = latest_list(self.company)
        columns, rows = [], []
        if record is not None:
            shown = sheet(bytes(record.content))
            columns, rows = shown.columns, search(shown.rows, query)
        page = Paginator(rows, ROWS_PER_PAGE).get_page(request.GET.get('page'))
        lines = sum(1 for row in rows if not row.heading)
        action = reverse('portal:ops-history-earlier')
        tools = list_tools(action=action, data=request.GET, sections=[], label='Search earlier dispatches',
                           placeholder='Name, dose or note')
        tools.update(filter_menu=None, table_export_url='', count_label=f'{lines:,} line{"" if lines == 1 else "s"}')
        filters = {'q': query} if query else {}
        return render(request, 'portal/operations_history_earlier.html', self.context(
            record=record, columns=columns, page_obj=page, search_form=form, query=query,
            can_upload=self.is_super_admin, upload_open=self.is_super_admin and request.GET.get('update') == 'replace',
            pagination_query=filters, **tools,
            **numbered_pagination(page, base_url=action, query=filters)))


class EarlierDispatchesUploadView(EarlierDispatchesPage):
    http_method_names = ('post', 'options')

    def post(self, request):
        if not self.is_super_admin:
            raise PermissionDenied('Only a Super Admin can upload the earlier dispatch list.')
        upload = request.FILES.get('list')
        if upload is None:
            messages.error(request, 'Choose the CSV file to upload.')
            return redirect('portal:ops-history-earlier')
        try:
            record, created = upload_list(company=self.company, actor=request.user, upload=upload, request=request)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, f'{record.filename} uploaded: {record.row_count:,} lines.' if created
                             else 'This file is already the earlier dispatch list.')
        return redirect('portal:ops-history-earlier')


class EarlierDispatchesDownloadView(EarlierDispatchesPage):
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        record = latest_list(self.company)
        if record is None:
            raise Http404('No earlier dispatch list has been uploaded.')
        if request.method != 'HEAD':
            record_audit(company=self.company, actor=request.user, action='dispatch.earlier_downloaded', target=record,
                         request=request, metadata={'rows': record.row_count})
        # The file exactly as it was uploaded, in whatever encoding the spreadsheet saved it.
        response = HttpResponse(bytes(record.content), content_type='text/csv')
        response['Content-Disposition'] = content_disposition_header(True, record.filename)
        return response
