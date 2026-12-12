"""The email journeys' pages (care.journeys): Settings > Email journeys for Super Admins, the communications log under
Administration, and the public unsubscribe page a journey email links to."""

import logging
import re

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from care import journey_html
from care.journeys import SERVICE_TRACKS, Member, default_journeys, render as render_journey, render_html, unsubscribe
from care.models import EmailDelivery, EmailJourney
from care.services import record_audit
from practices.models import CompanyMembership

from .filter_menus import TickedChoiceField, list_tools, ticked_sections, without_all
from .views import StaffCompanyRequiredMixin

logger = logging.getLogger(__name__)
Design = EmailJourney.Design


class JourneyForm(forms.ModelForm):
    """One journey email. Its design is simple text (a message and a button in the Meridian layout) or an email
    designed in Mailchimp, uploaded as its .html (care.journey_html). An upload replaces the HTML in the box, which
    can then be touched up. Saving it switched on needs every placeholder in it to be one the app fills in."""

    html_file = forms.FileField(
        label='Upload the .html file', required=False,
        widget=forms.ClearableFileInput(attrs={'accept': '.html,.htm,text/html'}),
        help_text='In Mailchimp, export the email as HTML and upload the file here. It replaces the HTML below.')

    class Meta:
        model = EmailJourney
        fields = ('name', 'track', 'delay_days', 'subject_template', 'design', 'body_template', 'button', 'html_template', 'is_active')
        labels = {'name': 'Name (for the practice)', 'is_active': 'Send this email'}
        widgets = {'body_template': forms.Textarea(attrs={'rows': 8}), 'design': forms.RadioSelect,
                   'html_template': forms.Textarea(attrs={'rows': 14, 'spellcheck': 'false', 'autocomplete': 'off',
                                                          'class': 'journey-code'})}
        help_texts = {'delay_days': 'Counted from the day the person joins the track.',
                      'subject_template': '{first_name} is replaced with the person’s first name. '
                                          'An uploaded email’s subject isn’t in its file, so type it here.',
                      'html_template': 'Small wording changes can be made here. For anything else, change the email in '
                                       'Mailchimp and upload it again.'}

    def __init__(self, *args, action='save', **kwargs):
        super().__init__(*args, **kwargs)
        self.action = action
        self.removed = []

    def clean(self):
        data = super().clean()
        upload = data.get('html_file')
        if upload:
            try:
                data['html_template'] = journey_html.read_upload(upload)
            except forms.ValidationError as error:
                self.add_error('html_file', error)
        source = data.get('html_template') or ''
        if source.strip():
            # Whatever the design, what is kept has no scripts in it.
            data['html_template'], self.removed = journey_html.clean(source)
        design = data.get('design')
        if design == Design.HTML:
            if not (data.get('html_template') or '').strip():
                self.add_error('html_template', 'Upload the email’s .html file, or paste its HTML here.')
            elif not journey_html.looks_like_html(data.get('html_template', '')):
                self.add_error('html_template', 'This doesn’t look like an email’s HTML. Upload the .html file Mailchimp gives you.')
            elif self.action == 'save' and data.get('is_active'):
                unknown = journey_html.placeholders(data['html_template'])[1]
                if unknown:
                    self.add_error('is_active', 'Patients would see these placeholders as they are typed: '
                                   f'{", ".join(unknown)}. Take them out (in Mailchimp or in the HTML above), or save the '
                                   'email switched off.')
        elif design == Design.TEXT and not (data.get('body_template') or '').strip():
            self.add_error('body_template', 'Write the message, or choose Uploaded HTML.')
        return data


def _framed(html):
    """The email for the preview frame: its links open in a new tab, as the frame runs nothing itself."""
    base = '<base target="_blank">'
    head = re.search(r'<head\b[^>]*>', html, re.I)
    return f'{html[:head.end()]}{base}{html[head.end():]}' if head else base + html


def _checks(journey, html, removed):
    """What the practice should know before the email goes out: each {'tone', 'title', 'items'}."""
    source = journey.html_template
    checks = []
    pictures = journey_html.check_pictures(journey_html.picture_urls(html))
    broken = [picture for picture in pictures if not picture['ok']]
    if broken:
        checks.append({'tone': 'warn', 'title': f'{len(broken)} of {len(pictures)} picture{pluralize(len(pictures))} can’t be '
                       'loaded. Patients would see a gap: check the picture in Mailchimp and upload the email again.',
                       'items': [f'{picture["name"]}: {picture["problem"]}' for picture in broken]})
    elif pictures:
        checks.append({'tone': 'ok', 'title': f'All {len(pictures)} picture{pluralize(len(pictures))} load. They stay on '
                       'Mailchimp, so keep them there.', 'items': []})
    found, unknown = journey_html.placeholders(source)
    if unknown:
        checks.append({'tone': 'error', 'title': 'Not filled in, so patients would see these as typed. The email can’t be '
                       'switched on until they are taken out:', 'items': unknown})
    filled = [tag for tag in found if not tag.startswith(('*|IF:', '*|IFNOT:', '*|ELSEIF:'))]
    if filled:
        names = {**{f'*|{tag}|*': label for tag, label in journey_html.MAILCHIMP_TAGS.items()}, '{first_name}': 'first name'}
        checks.append({'tone': 'ok', 'title': 'Placeholders filled in:', 'items': [
            f'{tag} → {names.get(tag) or journey_html.BREVO_TAGS.get(_brevo_name(tag), "filled in")}' for tag in filled]})
    if journey.track in SERVICE_TRACKS:
        checks.append({'tone': 'ok', 'title': 'Payment emails go to everyone, so the app adds no unsubscribe line.', 'items': []})
    elif journey_html.has_unsubscribe(source):
        checks.append({'tone': 'ok', 'title': 'Its unsubscribe links go to the app’s unsubscribe page.', 'items': []})
    else:
        checks.append({'tone': 'ok', 'title': 'The file has no unsubscribe link, so the app adds its line at the foot.', 'items': []})
    size = journey_html.size_bytes(html)
    if size > journey_html.GMAIL_CLIP_BYTES:
        checks.append({'tone': 'warn', 'title': f'{size // 1024} KB: Gmail cuts off emails over about 100 KB and hides the '
                       'rest behind “View entire message”. Use fewer or smaller sections.', 'items': []})
    else:
        checks.append({'tone': 'ok', 'title': f'{max(1, size // 1024)} KB, under Gmail’s 100 KB limit.', 'items': []})
    checks.append({'tone': 'ok', 'title': f'Replies go to {settings.SUPPORT_EMAIL}.', 'items': []})
    if removed:
        checks.append({'tone': 'ok', 'title': 'Taken out of the file:', 'items': removed})
    return checks


def _brevo_name(tag):
    match = re.match(r'\{\{\s*([\w.]+)', tag)
    return match.group(1) if match else ''


@method_decorator(never_cache, name='dispatch')
class JourneyListView(LoginRequiredMixin, StaffCompanyRequiredMixin, View):
    """Settings > Email journeys: each track and its emails, in the order they go. Super Admins only."""

    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        if self.membership.role != CompanyMembership.Role.SUPER_ADMIN:
            raise PermissionDenied('Only a Super Admin can change the email journeys.')
        default_journeys(self.company)
        journeys = list(EmailJourney.objects.filter(company=self.company))
        tracks = [{'value': value, 'label': label, 'emails': [journey for journey in journeys if journey.track == value]}
                  for value, label in EmailJourney.Track.choices]
        return render(request, 'portal/email_journeys.html', dict(
            company=self.company, active_membership=self.membership, nav_section='email_journeys', page_title='Email Journeys',
            tracks=tracks, active_count=sum(1 for journey in journeys if journey.is_active)))


@method_decorator(never_cache, name='dispatch')
class JourneyEditView(LoginRequiredMixin, StaffCompanyRequiredMixin, View):
    """One journey email. Preview shows the changes without saving them, and Send Test to Me emails them to the
    Super Admin; both use their own name. An uploaded design is previewed in a sandboxed frame that runs nothing,
    with the checks (pictures, placeholders, size) above it."""

    http_method_names = ('get', 'post', 'head', 'options')
    ACTIONS = ('save', 'preview', 'test')

    def journey(self, pk):
        if self.membership.role != CompanyMembership.Role.SUPER_ADMIN:
            raise PermissionDenied('Only a Super Admin can change the email journeys.')
        return get_object_or_404(EmailJourney.objects.filter(company=self.company), pk=pk) if pk else None

    def sample(self, request, track):
        user = request.user
        return Member(track, None, 'preview', user.email, user.first_name or 'Nadia', last_name=user.last_name or '')

    def preview(self, request, journey, removed=()):
        sample = self.sample(request, journey.track)
        if journey.design == Design.HTML:
            if not journey.html_template.strip():
                return None
            subject, html, _ = render_html(journey, sample)
            return {'design': 'html', 'subject': subject, 'html': _framed(html), 'checks': _checks(journey, html, removed)}
        if not journey.body_template.strip():
            return None
        message = render_journey(journey, sample)
        return {'design': 'text', 'subject': message.subject, 'body': message.body}

    def display(self, request, journey, form, status=200, *, draft=None, removed=()):
        shown = draft if draft is not None else journey
        groups = {name: [form[field] for field in fields] for name, fields in (
            ('common', ('name', 'track', 'delay_days', 'subject_template', 'design')), ('text', ('body_template', 'button')),
            ('html', ('html_file', 'html_template')), ('end', ('is_active',)))}
        return render(request, 'portal/email_journey_form.html', dict(
            company=self.company, active_membership=self.membership, nav_section='email_journeys', page_title='Email Journey',
            journey=journey, form=form, fields=groups, unsaved=draft is not None,
            preview=self.preview(request, shown, removed) if shown is not None else None), status=status)

    def get(self, request, pk=None):
        journey = self.journey(pk)
        initial = {'track': request.GET.get('track')} if journey is None and request.GET.get('track') in EmailJourney.Track.values else None
        return self.display(request, journey, JourneyForm(instance=journey, initial=initial))

    def post(self, request, pk=None):
        journey = self.journey(pk)
        action = request.POST.get('action') if request.POST.get('action') in self.ACTIONS else 'save'
        form = JourneyForm(request.POST, request.FILES, instance=journey or EmailJourney(company=self.company), action=action)
        if not form.is_valid():
            return self.display(request, self.journey(pk), form, status=400)
        if action != 'save':
            # Nothing is saved: the page shows what was entered (an upload now in the HTML box) and its preview.
            draft = form.instance
            if action == 'test':
                self.send_test(request, draft)
            shown = JourneyForm(instance=self.journey(pk), initial={field: form.cleaned_data.get(field) for field in JourneyForm.Meta.fields})
            return self.display(request, self.journey(pk), shown, draft=draft, removed=form.removed)
        saved = form.save()
        record_audit(company=self.company, actor=request.user, action='journey.updated' if journey else 'journey.created',
                     target=saved, request=request, metadata={'changed_fields': form.changed_data, 'active': saved.is_active,
                                                              'design': saved.design})
        messages.success(request, f'“{saved.name}” saved{" and switched on" if saved.is_active else ", switched off"}.')
        if saved.design == Design.HTML:
            _, html, _ = render_html(saved, self.sample(request, saved.track))
            broken = [picture for picture in journey_html.check_pictures(journey_html.picture_urls(html)) if not picture['ok']]
            if broken:
                messages.warning(request, f'{len(broken)} picture{pluralize(len(broken))} in “{saved.name}” can’t be loaded. '
                                 'Open it to see which.')
        return redirect('portal:email-journeys')

    def send_test(self, request, draft):
        """The email as entered, to the Super Admin's own address only, marked as a test. It isn't logged against
        anyone, as no patient gets it."""
        if not settings.EMAIL_ENABLED or not request.user.email:
            messages.error(request, 'Emails are switched off on this server, so the test can’t be sent.')
            return
        message = render_journey(draft, self.sample(request, draft.track))
        message.subject = f'[Test] {message.subject}'
        message.to = [request.user.email]
        try:
            message.send(fail_silently=False)
        except Exception as error:  # The mail server refused it.
            logger.warning('Test journey email could not be sent (%s).', type(error).__name__)
            messages.error(request, 'The test email couldn’t be sent. Try again in a moment.')
            return
        messages.success(request, f'Test sent to {request.user.email}. The preview below is what you sent.')


class EmailLogFilterForm(forms.Form):
    q = forms.CharField(label='Search emails', required=False, max_length=100)
    kind = TickedChoiceField(label='Email', choices=(
        ('journey', 'Journey emails'), ('appointment', 'Appointments'), ('patient_message', 'Messages'),
        ('payment', 'Billing'), ('welcome', 'Welcome'), ('subscription_winback', 'Win-back'), ('booking_link', 'Booking links'),
        ('legacy_invite', 'App invites')))


KIND_GROUPS = {
    'appointment': ('appointment_booked', 'appointment_moved', 'appointment_changed', 'appointment_cancelled', 'appointment_reminder'),
    'payment': ('payment_failed', 'debit_order_update', 'debit_order_request'),
}


@method_decorator(never_cache, name='dispatch')
class EmailLogView(LoginRequiredMixin, StaffCompanyRequiredMixin, View):
    """Leads and Dropouts > Emails: the communications log, every email sent to a patient or an enquiry."""

    admin_only = True
    http_method_names = ('get', 'head', 'options')

    def get(self, request):
        form = EmailLogFilterForm(without_all(request.GET, 'kind'))
        log = EmailDelivery.objects.filter(company=self.company).select_related('patient', 'lead', 'journey')
        if form.is_valid():
            kinds = [kind for group in form.cleaned_data['kind'] for kind in KIND_GROUPS.get(group, (group,))]
            if kinds:
                log = log.filter(kind__in=kinds)
            for term in form.cleaned_data['q'].split():
                log = log.filter(Q(recipient_email__icontains=term) | Q(subject__icontains=term)
                                 | Q(patient__first_name__icontains=term) | Q(patient__last_name__icontains=term)
                                 | Q(lead__first_name__icontains=term) | Q(lead__last_name__icontains=term))
        else:
            log = log.none()
        page = Paginator(log.order_by('-created_at', '-pk'), 50).get_page(request.GET.get('page'))
        query = request.GET.copy()
        query.pop('page', None)
        return render(request, 'portal/email_log.html', dict(
            company=self.company, active_membership=self.membership, nav_section='emails', page_title='Emails',
            filter_form=form, page_obj=page, is_paginated=page.has_other_pages(), pagination_query=query.urlencode(),
            count_label=f'{page.paginator.count} email{pluralize(page.paginator.count)}',
            **list_tools(action=reverse('portal:email-log'), data=request.GET, form=form, label='Filter emails',
                         sections=ticked_sections(form, request.GET, ('kind',)), placeholder='Name, email or subject')))


@method_decorator(csrf_exempt, name='dispatch')
class UnsubscribeView(View):
    """The unsubscribe link at the foot of a journey email. Opening it asks to confirm, so a mail scanner following
    links doesn't unsubscribe anyone; an email app's one-click unsubscribe POSTs straight here (RFC 8058)."""

    http_method_names = ('get', 'post', 'head', 'options')

    def get(self, request, token):
        return render(request, 'portal/email_unsubscribe.html', {'token': token, 'done': False})

    def post(self, request, token):
        person = unsubscribe(token)
        return render(request, 'portal/email_unsubscribe.html', {'token': token, 'done': person is not None,
                                                                  'invalid': person is None}, status=200 if person else 400)
