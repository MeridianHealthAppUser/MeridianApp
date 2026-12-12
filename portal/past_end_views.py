"""Past Prescription End, a button on Weekly Shipping as Lead History is on Leads (James, 12 Dec 2026): the record of the parcels that couldn't go out by the end of
their prescription, which never moves (care.prescriptions.drop_past_end). Those not paid for were dropped: cancelled,
so they leave Manual Payments and Weekly Shipping, and listed here with why and when. Those the patient had already
paid for are held instead, and listed first, for a doctor to renew the prescription or the practice to refund the
patient. Read-only. For practice administrators and Super Admins, as Manual Payments is."""

from datetime import date

from django.core.paginator import Paginator
from django.db.models import CharField, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.shortcuts import render
from django.urls import reverse

from care.models import AuditEvent, Shipment
from care.prescriptions import PAID_PAST_END, PAST_END, course_end

from .filter_menus import list_tools
from .operations_views import OperationsView
from .record_access import no_records

DROPPED, PAID_HELD = 'shipment.dropped_past_end', 'shipment.paid_past_end'


def _audits(action, parcels):
    """The latest audit entry of action for each of parcels: {shipment pk: AuditEvent}."""
    found = {}
    for event in AuditEvent.objects.filter(action=action, target_type='care.shipment',
                                           target_id__in=[str(parcel.pk) for parcel in parcels]).select_related('actor').order_by('created_at'):
        found[int(event.target_id)] = event
    return found


def _why(reason):
    """The part of a dropped parcel's reason after "After the prescription’s end on 14 Dec 2026: ", as a sentence."""
    why = reason.split(': ', 1)[1] if ': ' in reason else ''
    return f'{why[:1].upper()}{why[1:]}.' if why else ''


def _describe(parcel, event):
    parcel.lines = list(parcel.items.all())
    ends = (event.metadata or {}).get('prescription_ends_on') if event else None
    parcel.ends_on = date.fromisoformat(ends) if ends else (course_end(parcel.authorization) if parcel.authorization_id else None)
    parcel.why = _why(parcel.hold_reason)
    parcel.on = event.created_at if event else parcel.updated_at
    # Nobody's name: the 05:00 check, or a payment coming in (or not), did it.
    parcel.by = event.actor.titled_name if event and event.actor else 'Automatically'
    return parcel


class PastEndView(OperationsView):
    # Not a tab of its own (James): Weekly Shipping's, whose button opens it.
    nav_section, page_title = 'shipping', 'Past Prescription End'
    http_method_names = ('get', 'head', 'options')

    def parcels(self, query):
        parcels = self.shipments().select_related('authorization')
        for word in query.split()[:4]:
            parcels = parcels.filter(Q(patient__first_name__icontains=word) | Q(patient__last_name__icontains=word))
        return parcels

    def get(self, request):
        query = ' '.join(request.GET.get('q', '').split())[:80]
        parcels = self.parcels(query)
        held = list(parcels.filter(status=Shipment.Status.HELD, hold_reason__startswith=PAID_PAST_END).order_by('scheduled_for', 'pk'))
        events = _audits(PAID_HELD, held)
        held = [_describe(parcel, events.get(parcel.pk)) for parcel in held]
        # Newest first, by when each was dropped (its audit entry).
        dropped_at = AuditEvent.objects.filter(action=DROPPED, target_type='care.shipment',
                                               target_id=Cast(OuterRef('pk'), CharField())).order_by('-created_at').values('created_at')[:1]
        dropped = parcels.filter(status=Shipment.Status.CANCELLED, hold_reason__startswith=PAST_END).annotate(
            dropped_at=Subquery(dropped_at)).order_by('-dropped_at', '-updated_at', '-pk')
        page = Paginator(dropped, 50).get_page(request.GET.get('page'))
        events = _audits(DROPPED, page.object_list)
        rows = [_describe(parcel, events.get(parcel.pk)) for parcel in page.object_list]
        count = page.paginator.count
        tools = list_tools(action=reverse('portal:ops-past-end'), data=request.GET, sections=[],
                           label='Search parcels past the prescription end', placeholder='Patient name')
        tools.update(filter_menu=None, table_export_url='',
                     count_label=f'{count} parcel{"" if count == 1 else "s"} dropped')
        pagination = request.GET.copy()
        pagination.pop('page', None)
        return render(request, 'portal/operations_past_end.html', self.context(
            **tools, query=query, held=held, rows=rows, page_obj=page, is_paginated=page.has_other_pages(),
            pagination_query=pagination.urlencode(), patient_links=not no_records(self.membership)))
