"""Shipping > Manual Payments (Dr Czech and James, 10 Dec 2026): legacy patients' parcels waiting for a payment the practice
confirms (EFT or another way), one row per patient with the next parcel to pay for, and Confirm Payment on each
(care.manual_payments). Below, the payments confirmed lately. For practice administrators and Super Admins."""

from datetime import date, timedelta
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from care.billing import money
from care.manual_payments import (METHODS, awaiting_payment, confirm_manual_payment, default_ship_day, parcel_price,
                                  ship_days, too_late_text)
from care.models import Payment
from care.operations import delivery_problem
from care.parcels import first_shipping_day, order_cutoff_text
from care.prescriptions import course_end

from .filter_menus import list_tools
from .operations_views import OperationsView
from .record_access import no_records
from .workflow_context import make_workflow_context, validate_workflow_context


# The payments confirmed lately, below the list: this many days back.
RECENT_DAYS = 30


class ConfirmPaymentForm(forms.Form):
    amount = forms.DecimalField(label='Amount received (R)', min_value=Decimal('0.01'), max_value=Decimal('100000'),
                                max_digits=10, decimal_places=2)
    method = forms.ChoiceField(label='Paid by', choices=METHODS, initial=Payment.Method.EFT)
    reference = forms.CharField(label='Reference', required=False, max_length=120)
    ship_on = forms.TypedChoiceField(label='Ships on', coerce=date.fromisoformat)

    def __init__(self, *args, days, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['ship_on'].choices = [(day.isoformat(), date_format(day, 'D, j M Y')) for day in days]


def _method_text(payment):
    payment.method_text = dict(METHODS).get(payment.method, payment.get_method_display())
    return payment


def day_text(day):
    return date_format(day, 'D, j M')


class ManualPaymentsView(OperationsView):
    nav_section, page_title = 'manual', 'Manual Payments'
    # Which sub-tab: 'waiting' (the parcels to pay for) or 'confirmed' (ManualPaymentsConfirmedView).
    view = 'waiting'
    http_method_names = ('get', 'head', 'options')

    def waiting(self):
        return awaiting_payment(self.shipments()).order_by('patient__last_name', 'patient__first_name', 'patient_id',
                                                       'scheduled_for', 'pk')

    def rows(self, query):
        """One row per patient: their first parcel waiting for a payment, with how many more wait after it."""
        parcels = self.waiting()
        if query:
            for word in query.split()[:4]:
                parcels = parcels.filter(Q(patient__first_name__icontains=word) | Q(patient__last_name__icontains=word))
        rows, seen = [], {}
        for parcel in parcels:
            if parcel.patient_id in seen:
                first = seen[parcel.patient_id]
                first.later_count += 1
                first.later_until = parcel.scheduled_for
                continue
            parcel.later_count, parcel.later_until = 0, None
            seen[parcel.patient_id] = parcel
            rows.append(parcel)
        # The parcel due first, first: anything overdue, then the coming shipping days.
        return sorted(rows, key=lambda parcel: (parcel.scheduled_for, parcel.patient.last_name, parcel.pk))

    def describe(self, request, parcel, *, form=None, errors=()):
        now_day = first_shipping_day(timezone.now(), self.company)
        parcel.due_text = (f'Pay by {order_cutoff_text(parcel.scheduled_for, self.company)}'
                           if parcel.scheduled_for >= now_day else
                           f'Its order cut-off has passed: the first it can make now is {day_text(now_day)}')
        parcel.overdue = parcel.scheduled_for < now_day
        parcel.price = parcel_price(parcel)
        parcel.lines = list(parcel.items.all())
        parcel.address_problem = delivery_problem(parcel)
        parcel.days = ship_days(parcel)
        parcel.default_day = default_ship_day(parcel, parcel.days)
        # No shipping day left before the prescription ends: nothing to confirm, and the 05:00 check drops it.
        parcel.ends_on = parcel.authorization and course_end(parcel.authorization)
        parcel.too_late = too_late_text(parcel) if not parcel.days else ''
        if parcel.too_late:
            parcel.due_text = (f'Too late: the prescription ends {day_text(parcel.ends_on)}, before it could go out. '
                               'The 05:00 check takes it off this list' if parcel.ends_on else parcel.too_late)
        # The amount as the number field takes it ("3295.00"), never localised ("3295,00").
        parcel.confirm_form = form or ConfirmPaymentForm(days=parcel.days, initial={
            'amount': f'{parcel.price:.2f}' if parcel.price is not None else '', 'method': Payment.Method.EFT,
            'ship_on': parcel.default_day.isoformat() if parcel.default_day else ''})
        parcel.confirm_errors = list(errors)
        parcel.confirm_context = (request.POST.get('workflow_context', '') if form is not None
                                  else make_workflow_context(request, self.company, 'manual-payment-confirm', parcel))
        return parcel

    def tabs(self):
        """The page's two sub-tabs (James, 10 Dec 2026): the parcels waiting, and the payments confirmed lately."""
        return [dict(label='Waiting for Payment', url=reverse('portal:ops-manual-payments'), active=self.view == 'waiting'),
                dict(label='Confirmed', url=reverse('portal:ops-manual-payments-confirmed'), active=self.view == 'confirmed')]

    def confirmed(self, query):
        since = timezone.now() - timedelta(days=RECENT_DAYS)
        payments = Payment.objects.for_company(self.company).filter(
            kind=Payment.Kind.MANUAL, method__in=dict(METHODS), status=Payment.Status.PAID, created_at__gte=since,
            shipment__isnull=False, patient__is_legacy=True,
        ).select_related('patient', 'shipment', 'recorded_by').order_by('-created_at', '-pk')
        for word in query.split()[:4]:
            payments = payments.filter(Q(patient__first_name__icontains=word) | Q(patient__last_name__icontains=word))
        return payments

    def display(self, request, *, open_pk=None, form=None, errors=(), status=200):
        query = ' '.join(request.GET.get('q', '').split())[:80]
        pagination = request.GET.copy()
        pagination.pop('page', None)
        context = dict(view=self.view, payment_tabs=self.tabs(), query=query, open_pk=open_pk, recent_days=RECENT_DAYS,
                       pagination_query=pagination.urlencode(), patient_links=not no_records(self.membership),
                       here=request.get_full_path())
        if self.view == 'confirmed':
            payments = self.confirmed(query)
            page = Paginator(payments, 50).get_page(request.GET.get('page'))
            for payment in page.object_list:
                _method_text(payment)
            count = page.paginator.count
            tools = list_tools(action=reverse('portal:ops-manual-payments-confirmed'), data=request.GET, sections=[],
                               label='Search confirmed payments', placeholder='Patient name')
            tools.update(count_label=f'{count} payment{"" if count == 1 else "s"}')
        else:
            rows = self.rows(query)
            now_day = first_shipping_day(timezone.now(), self.company)
            page = Paginator(rows, 50).get_page(request.GET.get('page'))
            for parcel in page.object_list:
                mine = parcel.pk == open_pk
                self.describe(request, parcel, form=form if mine else None, errors=errors if mine else ())
            tools = list_tools(action=reverse('portal:ops-manual-payments'), data=request.GET, sections=[],
                               label='Search manual payments', placeholder='Patient name')
            tools.update(count_label=f'{len(rows)} patient{"" if len(rows) == 1 else "s"} waiting')
            context.update(waiting_count=len(rows),
                           overdue_count=sum(1 for parcel in rows if parcel.scheduled_for < now_day))
        tools.update(filter_menu=None, table_export_url='')
        return render(request, 'portal/operations_manual_payments.html', self.context(**tools, **context,
            page_obj=page, is_paginated=page.has_other_pages()), status=status)

    def get(self, request):
        return self.display(request)


class ManualPaymentsConfirmedView(ManualPaymentsView):
    """The Confirmed sub-tab: legacy patients' manual payments recorded in the last RECENT_DAYS days."""
    view = 'confirmed'


class ManualPaymentConfirmView(ManualPaymentsView):
    http_method_names = ('post',)

    def post(self, request, pk):
        parcel = get_object_or_404(self.shipments(), pk=pk)
        days = ship_days(parcel)
        form = ConfirmPaymentForm(request.POST, days=days)
        try:
            with transaction.atomic():
                validate_workflow_context(request, self.company, 'manual-payment-confirm', parcel)
                if not form.is_valid():
                    raise ValidationError([message for errors in form.errors.values() for message in errors])
                payment, moved = confirm_manual_payment(company=self.company, actor=request.user, shipment=parcel,
                                             amount=form.cleaned_data['amount'], method=form.cleaned_data['method'],
                                             reference=form.cleaned_data['reference'],
                                             ship_on=form.cleaned_data['ship_on'], request=request)
        except ValidationError as error:
            if not awaiting_payment(self.shipments().filter(pk=pk)).exists():
                messages.error(request, ' '.join(error.messages))
                return redirect(reverse('portal:ops-manual-payments'))
            return self.display(request, open_pk=parcel.pk, form=form, errors=error.messages, status=400)
        parcel.refresh_from_db()
        text = f'Payment of {money(payment.amount)} ({dict(METHODS)[payment.method]}) confirmed for {parcel.patient}. Their parcel is on Weekly Shipping for {day_text(parcel.scheduled_for)}'
        if moved and moved['parcels']:
            text += f', and the {moved["parcels"]} parcel{"s" if moved["parcels"] != 1 else ""} after it moved with it'
        text += '.'
        if moved and moved.get('dropped'):
            count = len(moved['dropped'])
            text += (f' The prescription still ends on {date_format(moved["ends_on"], "j M Y")}, so {count} later parcel'
                     f'{"s" if count != 1 else ""} past it {"were" if count != 1 else "was"} dropped.')
        messages.success(request, text)
        target = request.POST.get('next', '')
        return redirect(target if target.startswith('/') and not target.startswith('//') else reverse('portal:ops-manual-payments'))
