import calendar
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

from accounts.views import FIRST_PASSWORD_SESSION_KEY
from care.availability import SAST
from care.checkout import (
    BOOKING_DAYS, CONSULT_MINUTES, can_check_out, checkout_identity, complete_checkout, consultation_slots, is_test_code,
    open_days, quote_for,
)
from care.forms import TEXT_NONE, EligibilityQuestionnaireForm, custom_field_name
from care.intake import notice_fingerprint, practice_notices, save_intake
from care.models import Lead, PracticeSettings, ScreeningFormVersion, ScreeningQuestionnaire
from care.screening import answered_version, live_version, questions_by_key
from practices.services import ACTIVE_PATIENT_COMPANY_SESSION_KEY
from practices.tenancy import enabled_companies, multi_practice_enabled, scope_queryset
from .checkout_forms import CHECKOUT_SLOT_MAX_AGE, CheckoutDateForm, CheckoutForm, make_checkout_slot, read_checkout_slot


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

    No payment provider is connected: card and EFT cannot be submitted. Only the
    configured test code brings the total to R0 and runs the full conversion.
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
            return open_days(company, start, start.replace(day=calendar.monthrange(start.year, start.month)[1]))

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
        slots = []
        if day is not None and owner:
            for slot in consultation_slots(lead.company, day):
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
        context.update(
            form=form, slots=slots, slot_groups=list(groups.values()), quote=quote, identity=identity,
            code_applied=bool(code.strip()) and is_test_code(code),
            pay_enabled=bool(quote and quote.total == 0 and slots and identity in ('new_account', 'signed_in')),
            consult_minutes=CONSULT_MINUTES,
            slot_expiry_minutes=CHECKOUT_SLOT_MAX_AGE // 60,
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
        return self.render_checkout(context, CheckoutForm(lead=self.lead))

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
        try:
            clinician_id, starts_at = read_checkout_slot(form.cleaned_data['slot'], self.lead, request.session.get(OWNER_KEY))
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
        if not request.user.is_authenticated:
            login(request, result.user)
        request.session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = result.patient.company_id
        if result.account_created:
            request.session[FIRST_PASSWORD_SESSION_KEY] = True
        when = timezone.localtime(result.appointment.starts_at, SAST)
        messages.success(request, (
            f'Your initial consultation with {result.appointment.clinician.full_name} is booked for '
            f'{when:%d %B %Y at %H:%M}. The test code covered the fee, so no money was taken.'
        ))
        # A new login chooses its password next, already signed in: no email link to follow (1 Dec 2026).
        return self.leave_for('accounts:password-set' if result.account_created else 'portal:patient-dashboard')
