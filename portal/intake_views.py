import calendar
import logging
import secrets
import uuid

from datetime import date, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from accounts.views import FIRST_PASSWORD_SESSION_KEY
from care.availability import SAST
from care.billing import money
from care.checkout import (
    BOOKING_DAYS, CONSULT_MINUTES, HOLD_MINUTES, PAYMENT_UNAVAILABLE, CheckoutResult, book_paid_checkout, can_check_out,
    card_checkout_available, checkout_identity, complete_checkout, consultation_slots, finish_card_checkout, is_test_code,
    open_card_checkout, open_days, paid_card_checkout, quote_for, refresh_card_checkout, start_card_checkout,
)
from care.forms import TEXT_NONE, EligibilityQuestionnaireForm, custom_field_name
from care.intake import notice_fingerprint, practice_notices, save_intake
from care.models import ConsultCheckout, Lead, PracticeSettings, ScreeningFormVersion, ScreeningQuestionnaire
from care.payment_providers import PATIENT_RETRY, provider_named
from care.screening import answered_version, live_version, questions_by_key
from practices.services import ACTIVE_PATIENT_COMPANY_SESSION_KEY
from practices.tenancy import company_is_enabled, enabled_companies, multi_practice_enabled, scope_queryset
from .checkout_forms import CheckoutDateForm, CheckoutForm, make_checkout_slot, read_checkout_slot


logger = logging.getLogger(__name__)
TOKEN_SALT = 'meridian.public-intake.v1'
TOKEN_MAX_AGE = 24 * 60 * 60
OWNER_KEY = 'public_intake_owner'
LEAD_KEY = 'public_intake_lead_id'


def questionnaire_embedded(request):
    """Shown inside another site's page, the practice's WordPress screening page (docs/WORDPRESS_EMBED.md).

    Browsers mark every load inside a frame, so each step after the first stays embedded without carrying ?embed=1.
    """
    return request.headers.get('Sec-Fetch-Dest') in ('iframe', 'frame') or request.GET.get('embed') == '1'


def allow_questionnaire_framing(response):
    """Let the configured sites frame this page; the rest of the app keeps X-Frame-Options: DENY."""
    if settings.QUESTIONNAIRE_FRAME_ANCESTORS:
        response['Content-Security-Policy'] = ' '.join(("frame-ancestors 'self'", *settings.QUESTIONNAIRE_FRAME_ANCESTORS))
        response.xframe_options_exempt = True
    patch_vary_headers(response, ('Sec-Fetch-Dest',))
    return response


@method_decorator(never_cache, name='dispatch')
class PrivateIntakeView(View):
    """Anonymous health information is session-owned and never cacheable."""

    def dispatch(self, request, *args, **kwargs):
        request.questionnaire_embed = questionnaire_embedded(request)
        # The sites the embedded page may report its height to (static/js/questionnaire_embed.js).
        request.questionnaire_parent_origins = settings.QUESTIONNAIRE_FRAME_ANCESTORS
        response = super().dispatch(request, *args, **kwargs)
        # Keep the same-origin form Origin/Referer usable by CSRF checks while
        # withholding the referrer from external sites. no-referrer can cause
        # browsers to submit Origin: null on the local HTTP development site.
        response['Referrer-Policy'] = 'same-origin'
        return allow_questionnaire_framing(response)

    def leave_for(self, url_name):
        """Go to a page outside the questionnaire, such as the patient portal.

        Inside the WordPress frame the whole tab goes there: the portal never runs inside WordPress, and it refuses
        to be framed anyway.
        """
        url = reverse(url_name)
        if not self.request.questionnaire_embed:
            return redirect(url)
        return render(self.request, 'portal/questionnaire_embed_exit.html', {'exit_url': self.request.build_absolute_uri(url)})

    def owned_lead(self):
        lead_id = self.request.session.get(LEAD_KEY)
        if not lead_id:
            raise Http404('There is no questionnaire in this browser session.')
        return get_object_or_404(scope_queryset(Lead.objects.all()), pk=lead_id,
                                 company__is_active=True, submission_key__isnull=False)


class QuestionnaireBookingLinkView(PrivateIntakeView):
    """The link a lead is emailed from Please Call Me (care.booking_links, 6 Dec 2026): it opens the last step of their
    screening, the calendar, the free times and payment, in whatever browser they use. The address carries the lead's
    id and a signature over it; this browser then holds their screening as if they had just finished it, so booking
    makes them a patient from their answers. A link that's wrong or past its time says so, and once they've booked
    it sends them to sign in."""

    http_method_names = ('get', 'head', 'options')
    template_name = 'portal/questionnaire_link_invalid.html'

    def get(self, request, lead_id, token):
        from care.booking_links import BOOKING_LINK_DAYS, lead_from_booking_link

        lead, problem = lead_from_booking_link(lead_id, token)
        if lead is not None and lead.converted_patient_id:
            messages.info(request, 'You’ve already booked your consultation. Sign in to see it.')
            return self.leave_for('accounts:login')
        if problem or not company_is_enabled(lead.company):
            return render(request, self.template_name, {'expired': problem == 'expired', 'days': BOOKING_LINK_DAYS,
                                                        'support_email': settings.SUPPORT_EMAIL},
                          status=410 if problem == 'expired' else 404)
        request.session[LEAD_KEY] = lead.pk
        request.session.setdefault(OWNER_KEY, secrets.token_urlsafe(32))
        # Cleared to book: the booking page. Otherwise the result page says why not.
        return redirect('portal:questionnaire-checkout')


class OldQuestionnaireAddressView(View):
    """The questionnaire moved from /questionnaire/ to /screening/, matching the practice website's Screening page.
    Old links and bookmarks land on the same step with their query string, and a form sent from a page opened before
    the move goes on with its answers (307 keeps it a POST)."""

    def new_address(self, step):
        query = self.request.META.get('QUERY_STRING', '')
        return reverse('portal:questionnaire') + step + (f'?{query}' if query else '')

    def get(self, request, step=''):
        return HttpResponseRedirect(self.new_address(step))

    def post(self, request, step=''):
        response = HttpResponseRedirect(self.new_address(step))
        response.status_code = 307
        return response

class QuestionnaireView(PrivateIntakeView):
    http_method_names = ('get', 'post', 'head', 'options')

    def notice_context(self):
        return [{'practice_id': company.pk, 'name': company.name, 'documents': practice_notices(company),
                 'version_id': live_version(company).pk}
                for company in enabled_companies().order_by('name')]

    def make_token(self, key, notices):
        owner = self.request.session.setdefault(OWNER_KEY, secrets.token_urlsafe(32))
        return signing.dumps({'key': str(key), 'owner': owner,
                              'notices': {str(item['practice_id']): notice_fingerprint(item['documents']) for item in notices},
                              'versions': {str(item['practice_id']): item['version_id'] for item in notices}},
                             salt=TOKEN_SALT, compress=True)

    def read_token(self):
        """The signed token posted with the form. Raises BadSignature when it is bad, tampered, expired or another browser's."""
        payload = signing.loads(self.request.POST.get('submission_token', ''), salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
        owner = self.request.session.get(OWNER_KEY)
        if not owner or not secrets.compare_digest(str(payload.get('owner', '')), owner):
            raise signing.BadSignature('Different browser session.')
        return payload

    @staticmethod
    def version_for(practice_id, payload):
        """The version this practice showed the patient: published or superseded, and the practice's own."""
        statuses = (ScreeningFormVersion.Status.PUBLISHED, ScreeningFormVersion.Status.SUPERSEDED)
        try:
            if 'versions' not in payload:
                # A token issued before versions existed: every form then was Version 1 (signature and owner still checked).
                version = ScreeningFormVersion.objects.filter(company_id=int(practice_id), number=1, status__in=statuses).first()
            else:
                version = ScreeningFormVersion.objects.filter(
                    pk=payload['versions'][str(practice_id)], company_id=int(practice_id), status__in=statuses).first()
        except (KeyError, TypeError, ValueError, AttributeError):
            version = None
        if version is None:
            raise signing.BadSignature('Unknown screening version.')
        return version

    def render_form(self, form, *, editing, notices):
        selected = form['practice'].value()
        return render(self.request, 'portal/questionnaire.html', {
            'form': form, 'editing': editing, 'selected_practice_id': str(selected or ''),
            'consent_documents_by_practice': notices,
        })

    @staticmethod
    def default_company():
        companies = enabled_companies()
        return companies.filter(slug='meridian-health').first() if multi_practice_enabled() else companies.first()

    @classmethod
    def company_for(cls, practice_id):
        """The enabled practice with this pk, else the default practice (None when no practice exists)."""
        company = enabled_companies().filter(pk=practice_id).first() if str(practice_id or '').isdigit() else None
        return company or cls.default_company()

    def get(self, request, *args, **kwargs):
        editing = request.GET.get('edit') == '1'
        lead = self.owned_lead() if editing else None
        notices = self.notice_context()
        initial = {}
        company = None
        if lead:
            if lead.converted_patient_id or lead.stage in (Lead.Stage.CONVERTED, Lead.Stage.CLOSED):
                raise Http404('This enquiry is no longer editable.')
            company = lead.company
            version = live_version(company)
            initial.update({field: getattr(lead, field) for field in ('first_name', 'last_name', 'email', 'phone', 'id_number')})
            questionnaire = ScreeningQuestionnaire.objects.for_company(lead.company).filter(lead=lead, stage=1).first()
            if questionnaire:
                # Free text saved as None, because it was left blank, is blank again to change.
                blank = lambda value: '' if value == TEXT_NONE else value  # noqa: E731
                initial.update({key: blank(value) for key, value in questionnaire.answers.items()
                                if key in EligibilityQuestionnaireForm.base_fields})
                current = questions_by_key(version)
                initial.update({custom_field_name(key): blank(value) for key, value in questionnaire.answers.get('custom', {}).items()
                                if key in current})
            initial.update(practice=lead.company_id, service_consent=False)
        else:
            choices = {str(item['practice_id']) for item in notices}
            requested = request.GET.get('practice')
            if not multi_practice_enabled() and requested is not None and requested not in choices:
                raise Http404('This practice is not available.')
            company = self.company_for(requested if requested in choices else None)
            initial['practice'] = company.pk if company else None
            version = live_version(company) if company else None
        initial['submission_token'] = self.make_token(lead.submission_key if lead else uuid.uuid4(), notices)
        form = EligibilityQuestionnaireForm(initial=initial, version=version, bound_practice=lead.company if lead else None)
        return self.render_form(form, editing=editing, notices=notices)

    def post(self, request, *args, **kwargs):
        editing = request.GET.get('edit') == '1'
        lead = self.owned_lead() if editing else None
        company = lead.company if lead else self.company_for(request.POST.get('practice'))
        try:
            payload = self.read_token()
            version = self.version_for(company.pk if company else None, payload)
        except signing.BadSignature:
            payload, version = None, live_version(company) if company else None
        form = EligibilityQuestionnaireForm(request.POST, version=version, bound_practice=lead.company if lead else None)
        notices = self.notice_context()
        if form.is_valid() and payload is not None:
            try:
                if version is None or form.cleaned_data['practice'].pk != version.company_id:
                    raise signing.BadSignature('Version belongs to another practice.')
                submission_key = uuid.UUID(payload['key'])
                if lead and submission_key != lead.submission_key:
                    raise signing.BadSignature('Different enquiry.')
                expected = payload['notices'].get(str(form.cleaned_data['practice'].pk))
                saved = save_intake(form=form, submission_key=submission_key, expected_notices=expected, request=request)
            except (signing.BadSignature, ValueError, KeyError, TypeError):
                form.add_error(None, 'This questionnaire has expired or belongs to another browser. Reload it before submitting.')
            except ValidationError as error:
                form.add_error(None, ' '.join(error.messages))
            else:
                request.session[LEAD_KEY] = saved.pk
                return redirect('portal:questionnaire-result')
        elif payload is None:
            form.is_valid()
            form.add_error(None, 'This questionnaire has expired or belongs to another browser. Reload it before submitting.')
        return self.render_form(form, editing=editing, notices=notices)


def treatment_pricing(company):
    """Each medicine's starting plan with its doses' prices, and how often parcels go out across those doses."""
    from care.starting_plans import published_prices

    prices = published_prices(company)
    weeks = sorted({row['dose'].dispatch_weeks for medicine in prices for row in medicine['rows']})
    if not weeks:
        ships = ''
    elif len(weeks) == 1:
        ships = 'Every week' if weeks[0] == 1 else f'Every {weeks[0]} weeks'
    else:
        ships = f'Every {weeks[0]} to {weeks[-1]} weeks, by dose'
    return {'treatment_prices': prices, 'treatment_ships': ships}


class QuestionnaireResultView(PrivateIntakeView):
    """After the form. Cleared for a consultation: straight on to booking, the message and the calendar (Dr Czech, 1 Dec
    2026). Otherwise the fail message, or that the practice has the enquiry."""

    http_method_names = ('get', 'head', 'options')
    template_name = 'portal/questionnaire_result.html'

    def get_context(self):
        lead = self.owned_lead()
        questionnaire = ScreeningQuestionnaire.objects.for_company(lead.company).filter(lead=lead, stage=1).first()
        return {
            'lead': lead, 'company': lead.company, 'questionnaire': questionnaire,
            'pricing': PracticeSettings.objects.for_company(lead.company).first(),
            'can_continue': can_check_out(lead, questionnaire),
            'declined': lead.screening_status == Lead.ScreeningStatus.DECLINED,
            'decline_message': answered_version(questionnaire).decline_message if questionnaire else '',
        }

    def get(self, request, *args, **kwargs):
        context = self.get_context()
        if context['lead'].converted_patient_id:
            return self.leave_for('portal:patient-dashboard')
        if context['can_continue']:
            return redirect('portal:questionnaire-checkout')
        return render(request, self.template_name, context)


def month_start(value):
    """The first of the month a ?month=YYYY-MM names, or None."""
    try:
        year, month = (int(part) for part in str(value or '').split('-'))
        return date(year, month, 1)
    except (TypeError, ValueError):
        return None


class QuestionnaireCheckoutView(QuestionnaireResultView):
    """Book and pay for the initial consultation: the message, a month calendar of the days with free times, the times
    of the chosen day, then payment (Dr Czech, 1 Dec 2026). A new login chooses its password after paying.

    With Peach Payments set up, Continue to Payment holds the time and opens Peach's card form on the next page
    (QuestionnaireCardPayView, 4 Dec 2026); card details never come here. The test code still brings the total to R0
    and books with no card. Without Peach it's the only way through.
    """

    http_method_names = ('get', 'post', 'head', 'options')
    template_name = 'portal/questionnaire_checkout.html'
    calendar_template = 'portal/includes/booking_calendar.html'

    def calendar(self, source):
        """The month on show, its days with free times, and the chosen day. With no day or month asked for, the first
        day with free times this month, or next month."""
        company = self.lead.company
        today = timezone.localdate()
        first_month, last_month = today.replace(day=1), (today + timedelta(days=BOOKING_DAYS)).replace(day=1)
        day = None
        if source.get('date'):
            date_form = CheckoutDateForm({'date': source.get('date')})
            day = date_form.cleaned_data['date'] if date_form.is_valid() else None
        month = day.replace(day=1) if day else month_start(source.get('month'))
        month = min(max(month or first_month, first_month), last_month)

        def free_days(start):
            return open_days(company, start, start.replace(day=calendar.monthrange(start.year, start.month)[1]), lead=self.lead)

        free = free_days(month)
        if day is None and not source.get('month'):
            if not free and month < last_month:
                month = (month + timedelta(days=32)).replace(day=1)
                free = free_days(month)
            day = free[0] if free else None
        free = set(free)
        weeks = [[{'date': cell, 'in_month': cell.month == month.month, 'open': cell in free and cell.month == month.month,
                   'selected': cell == day} for cell in week]
                 for week in calendar.Calendar(firstweekday=0).monthdatescalendar(month.year, month.month)]
        return {
            'month': month, 'weeks': weeks, 'day': day, 'month_has_times': bool(free),
            'prev_month': (month - timedelta(days=1)).replace(day=1) if month > first_month else None,
            'next_month': (month + timedelta(days=32)).replace(day=1) if month < last_month else None,
        }

    def render_checkout(self, context, form):
        request = self.request
        lead = self.lead
        source = request.POST if request.method == 'POST' else request.GET
        context.update(self.calendar(source))
        day = context['day']
        owner = request.session.get(OWNER_KEY)
        selected = None
        if form.is_bound and form.data.get('slot'):
            try:
                selected = read_checkout_slot(form.data.get('slot'), lead, owner)
            except ValidationError:
                pass
        # Their last card payment: a failure just now keeps its time chosen, to try again (4 Dec 2026).
        last = lead.consult_checkouts.first()
        recent = last is not None and last.updated_at >= timezone.now() - timedelta(minutes=HOLD_MINUTES)
        card_failed = last if recent and last.status == ConsultCheckout.Status.FAILED else None
        # Peach sent them back without an answer yet (QuestionnaireCheckoutDoneView); not when they just left its form.
        card_pending = last if (request.method == 'GET' and request.GET.get('payment') == 'pending' and last is not None
                                and last.status == ConsultCheckout.Status.PENDING) else None
        if selected is None and card_failed is not None and day == timezone.localdate(card_failed.starts_at, SAST):
            selected = (card_failed.clinician_id, card_failed.starts_at)
        slots = []
        if day is not None and owner:
            for slot in consultation_slots(lead.company, day, lead=lead):
                slots.append({
                    'token': make_checkout_slot(lead, owner, slot), 'starts_at': slot.starts_at, 'clinician': slot.clinician,
                    'selected': selected == (slot.clinician_id, slot.starts_at),
                })
        # Each doctor's free times together, as the staff Calendar's Available Time shows them (James, 1 Dec 2026).
        groups = {}
        for slot in slots:
            groups.setdefault(slot['clinician'].pk, {'clinician': slot['clinician'], 'slots': []})['slots'].append(slot)
        code = form.data.get('discount_code', '') if form.is_bound else ''
        quote = quote_for(context['pricing'], code)
        identity = checkout_identity(lead, request.user)
        card_ready = card_checkout_available()
        paid_checkout = paid_card_checkout(lead)
        context.update(
            form=form, slots=slots, slot_groups=list(groups.values()), quote=quote, identity=identity,
            code_applied=bool(code.strip()) and is_test_code(code), card_ready=card_ready, paid_checkout=paid_checkout,
            paid_amount=money(paid_checkout.amount) if paid_checkout else '', card_failed=card_failed,
            card_failed_reason=(card_failed.patient_reason or PATIENT_RETRY) if card_failed else '',
            card_pending=card_pending if paid_checkout is None else None,
            hold_minutes=HOLD_MINUTES,
            pay_enabled=bool(quote and slots and identity in ('new_account', 'signed_in')
                             and (quote.total == 0 or card_ready or paid_checkout)),
            consult_minutes=CONSULT_MINUTES,
            login_url=f'{reverse("accounts:login")}?{urlencode({"next": request.get_full_path()})}',
        )
        # Another month or day from the calendar: only the calendar, swapped in place (static/js/questionnaire_booking.js).
        if request.method == 'GET' and request.GET.get('partial') == 'calendar':
            return render(request, self.calendar_template, context)
        return render(request, self.template_name, context)

    def checkout_context(self):
        context = self.get_context()
        self.lead = context['lead']
        if self.lead.converted_patient_id:
            return context, self.leave_for('portal:patient-dashboard')
        if not context['can_continue']:
            return context, redirect('portal:questionnaire-result')
        return context, None

    def get(self, request, *args, **kwargs):
        context, response = self.checkout_context()
        if response:
            return response
        # Back on this page with a card payment still waiting (they left Peach's form, or its answer never came): ask
        # Peach again. Paid, it's booked now, and the next step signs them in.
        if request.GET.get('partial') != 'calendar':
            waiting = self.lead.consult_checkouts.filter(
                status=ConsultCheckout.Status.PENDING, created_at__gte=timezone.now() - timedelta(hours=1),
            ).exclude(provider_reference='').first()
            if waiting is not None:
                try:
                    waiting = refresh_card_checkout(waiting, request=request)
                except ValidationError:
                    pass
                if waiting.status == ConsultCheckout.Status.BOOKED:
                    return redirect('portal:questionnaire-checkout-done', pk=waiting.pk, key=waiting.return_key)
        return self.render_checkout(context, CheckoutForm(lead=self.lead))

    def booked(self, result, card):
        """Booked: signed in (a new login chooses its password next, with no email link to follow, 1 Dec 2026), and
        what they're told on the next page."""
        request = self.request
        if not request.user.is_authenticated:
            login(request, result.user)
        request.session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = result.patient.company_id
        if result.account_created:
            request.session[FIRST_PASSWORD_SESSION_KEY] = True
        when = timezone.localtime(result.appointment.starts_at, SAST)
        paid = (f'Your {money(result.payment.amount)} payment went through.' if card
                else 'The test code covered the fee, so no money was taken.')
        messages.success(request, (
            f'Your initial consultation with {result.appointment.clinician.full_name} is booked for '
            f'{when:%d %B %Y at %H:%M}. {paid}'
        ))
        return self.leave_for('accounts:password-set' if result.account_created else 'portal:patient-dashboard')

    def post(self, request, *args, **kwargs):
        context, response = self.checkout_context()
        if response:
            return response
        paying = request.POST.get('action') == 'pay'
        form = CheckoutForm(request.POST, lead=self.lead, paying=paying)
        if not form.is_valid():
            return self.render_checkout(context, form)
        code = form.cleaned_data['discount_code']
        if code.strip() and not is_test_code(code):
            form.add_error('discount_code', 'This code is not valid.')
            return self.render_checkout(context, form)
        if not paying:
            return self.render_checkout(context, form)
        # Already paid by card, with the time taken meanwhile: this books the new time, with no second payment. A test
        # code books at R0. Otherwise Peach's card form, on the next page.
        paid = paid_card_checkout(self.lead)
        try:
            clinician_id, starts_at = read_checkout_slot(form.cleaned_data['slot'], self.lead, request.session.get(OWNER_KEY))
            if paid is not None:
                result = book_paid_checkout(checkout=paid, clinician_id=clinician_id, starts_at=starts_at, request=request)
            elif not (code.strip() and is_test_code(code)) and card_checkout_available():
                start_card_checkout(lead=self.lead, user=request.user, clinician_id=clinician_id, starts_at=starts_at,
                                    request=request)
                return redirect('portal:questionnaire-checkout-pay')
            else:
                result = complete_checkout(
                    lead=self.lead, user=request.user, clinician_id=clinician_id, starts_at=starts_at, code=code,
                    request=request,
                )
        except ValidationError as error:
            if Lead.objects.filter(pk=self.lead.pk, converted_patient__isnull=False).exists():
                return self.leave_for('portal:patient-dashboard')  # A concurrent submit already converted it.
            for message in error.messages:
                form.add_error(None, message)
            return self.render_checkout(context, form)
        return self.booked(result, card=paid is not None)


class QuestionnaireCardPayView(QuestionnaireResultView):
    """Peach's card form for the consultation fee (4 Dec 2026), after Continue to Payment held the time: a screening
    page, so it also works inside the WordPress frame. Card details go straight to Peach. Each visit prepares a fresh
    form; Peach sends them on to QuestionnaireCheckoutReturnView."""

    http_method_names = ('get', 'head', 'options')
    template_name = 'portal/questionnaire_pay.html'

    def get(self, request, *args, **kwargs):
        context = self.get_context()
        lead = context['lead']
        if lead.converted_patient_id:
            return self.leave_for('portal:patient-dashboard')
        checkout = open_card_checkout(lead)
        if checkout is None:
            messages.info(request, f'We hold your time for {HOLD_MINUTES} minutes while you pay. Choose a time again.')
            return redirect('portal:questionnaire-checkout')
        when = timezone.localtime(checkout.starts_at, SAST)
        back_url = f"{reverse('portal:questionnaire-checkout')}?{urlencode({'date': f'{when:%Y-%m-%d}'})}"
        provider = provider_named(checkout.provider)
        try:
            if provider is None or not hasattr(provider, 'card_form'):
                raise ValidationError(PAYMENT_UNAVAILABLE)
            form = provider.card_form('consult', checkout)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            return redirect(back_url)
        context.update(checkout=checkout, form=form, provider=provider, amount=money(checkout.amount), when=when,
                       clinician=checkout.clinician, consult_minutes=CONSULT_MINUTES, hold_minutes=HOLD_MINUTES,
                       back_url=back_url)
        return render(request, self.template_name, context)


def _checkout_with_key(pk, key):
    checkout = get_object_or_404(ConsultCheckout.objects.select_related('lead', 'payment__appointment__patient__user'), pk=pk)
    if not secrets.compare_digest(checkout.return_key.encode(), str(key).encode()):
        raise Http404('This payment link isn’t valid.')
    return checkout


@method_decorator(csrf_exempt, name='dispatch')
class QuestionnaireCheckoutReturnView(PrivateIntakeView):
    """Where Peach's card form sends them back, inside the WordPress frame too. It may come without the session cookie
    (from Peach's page, after their bank's), so it needs none: the address names the payment and carries its key, and
    what it sends isn't trusted. Peach is asked how it went; paid, the consultation is booked here. Then a page of ours
    moves on to QuestionnaireCheckoutDoneView, which has the session again to sign them in. (Peach may post back, so
    this isn't CSRF-checked; it changes nothing Peach didn't confirm.)"""

    http_method_names = ('get', 'post', 'head', 'options')

    def get(self, request, pk, key):
        checkout = _checkout_with_key(pk, key)
        try:
            finish_card_checkout(checkout, request=request)
        except ValidationError as error:
            logger.warning('Couldn’t check consultation payment %s with the provider: %s', checkout.pk, ' '.join(error.messages))
        return render(request, 'portal/questionnaire_checkout_return.html', {
            'next_url': reverse('portal:questionnaire-checkout-done', args=[checkout.pk, checkout.return_key]),
        })

    post = get


class QuestionnaireCheckoutDoneView(QuestionnaireCheckoutView):
    """After Peach's answer. Booked: signed in and on to choosing a password (a new login) or the portal, as with the
    test code. Otherwise back to the booking page, which says what happened: not paid, still being confirmed, or paid
    with the time taken (they choose another and don't pay again)."""

    http_method_names = ('get', 'head', 'options')
    # Signing a new login in from here only while it's fresh, as the welcome email's password link.
    SIGN_IN_HOURS = 1

    def get(self, request, pk, key):
        checkout = _checkout_with_key(pk, key)
        if request.session.get(LEAD_KEY) != checkout.lead_id:
            # Not the browser that paid (or it lost the cookie): booked, they sign in with the welcome email's link.
            if checkout.status == ConsultCheckout.Status.BOOKED:
                messages.success(request, 'Your consultation is booked and paid. Check your email for the link to choose '
                                          'your password, then sign in.')
                return self.leave_for('accounts:login')
            raise Http404('There is no questionnaire in this browser session.')
        if checkout.status != ConsultCheckout.Status.BOOKED:
            back = reverse('portal:questionnaire-checkout')
            if checkout.status == ConsultCheckout.Status.FAILED:
                back += f"?{urlencode({'date': timezone.localdate(checkout.starts_at, SAST).isoformat()})}"
            elif checkout.status == ConsultCheckout.Status.PENDING:
                back += '?payment=pending'
            return redirect(back)
        payment = checkout.payment
        appointment = payment.appointment
        user = appointment.patient.user
        if request.user.is_authenticated:
            if request.user.pk != user.pk:
                return self.leave_for('portal:patient-dashboard')
        elif user.has_usable_password() or checkout.updated_at < timezone.now() - timedelta(hours=self.SIGN_IN_HOURS):
            messages.success(request, 'Your consultation is booked and paid. Sign in to see it.')
            return self.leave_for('accounts:login')
        if request.session.get('consult_checkout_done') == checkout.pk:
            return self.leave_for('accounts:password-set' if not user.has_usable_password() else 'portal:patient-dashboard')
        request.session['consult_checkout_done'] = checkout.pk
        return self.booked(CheckoutResult(user=user, patient=appointment.patient, appointment=appointment, payment=payment,
                                          account_created=not user.has_usable_password()), card=True)
