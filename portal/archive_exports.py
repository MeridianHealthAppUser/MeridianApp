"""The full authorised archive selection as a literal-text Excel table."""
from django.core.exceptions import ValidationError

from practices.management_services import require_super_admin
from .archive_display import archive_record_detail, archive_record_name
from .archive_filters import archive_querysets
from .export_support import ExportTable


def archive_table(request, company):
    require_super_admin(request.user, company)
    form, sections = archive_querysets(company, tab=request.GET.get('tab', 'patients'), data=request.GET)
    if not form.is_valid():
        raise ValidationError('Correct the archive filters before exporting.')

    def rows():
        for kind, label, records in sections:
            for record in records.iterator(chunk_size=1000):
                yield (label, archive_record_name(kind, record), archive_record_detail(kind, record))

    return ExportTable('Archived Records', ('Record type', 'Record', 'Details'), rows(), widths=(23, 48, 52))
