"""Journey emails designed in Mailchimp and uploaded whole (care.journey_html; James and Dr Czech, 12 Dec 2026): the
tidy-up of an upload, filling in placeholders, the plain-text part, the picture check, sending, and the edit page's
Preview and Send Test to Me."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from practices.models import CompanyMembership
from practices.services import ACTIVE_COMPANY_SESSION_KEY, ACTIVE_PATIENT_COMPANY_SESSION_KEY

from . import journey_html
from .journeys import Member, send_due
from .models import EmailDelivery, EmailJourney, SubscriptionCycle
from .test_billing import BillingFixture

Track = EmailJourney.Track

# What Mailchimp's download looks like, cut down: Outlook's button in a comment, the hidden preview text, the "view in
# browser" link, merge tags, a picture, the footer's links, and the script the download page adds at the end.
MAILCHIMP = '''<!DOCTYPE html><html xmlns:v="urn:schemas-microsoft-com:vml"><head><title>*|MC:SUBJECT|*</title></head>
<body><!--*|IF:MC_PREVIEW_TEXT|*--><span class="mcnPreviewText" style="display:none;">*|MC_PREVIEW_TEXT|*</span><!--*|END:IF|*-->
<p><a href="*|ARCHIVE|*">View this email in your browser</a></p>
<p>Hi *|FNAME|*,</p><p>Starting is the hardest part.</p>
<!--[if mso]><v:roundrect href="https://www.meridianhealth.co.za/online-appointment/" arcsize="10%"><center>Book</center></v:roundrect><![endif]-->
<a href="https://www.meridianhealth.co.za/online-appointment/" onclick="track()">Book Your Consultation</a>
<img src="https://mcusercontent.com/abc/images/doctor.png" alt="Dr Marchant">
<p>Copyright (C) *|CURRENT_YEAR|* *|LIST:COMPANY|*. You can <a href="*|UPDATE_PROFILE|*">update your preferences</a>
or <a href="*|UNSUB|*">unsubscribe</a>.</p>
<script type="text/javascript" src="/5tJNHbHn/0PC"></script></body></html>'''


def member(first_name='Thandi', last_name='Mokoena', track=Track.SCREENED):
    return Member(track, None, 'preview', 'thandi@example.test', first_name, last_name=last_name)


def render(source, *, first_name='Thandi', unsubscribe='https://app.test/unsubscribe/x/', add_footer=True):
    return journey_html.render(journey_html.clean(source)[0], member(first_name), subject='Starting is the hardest part',
                               company_name='Meridian Health', unsubscribe=unsubscribe, add_footer=add_footer)


class UploadedEmailTests(SimpleTestCase):
    def test_an_upload_loses_its_scripts_but_keeps_outlooks_buttons(self):
        html, removed = journey_html.clean(MAILCHIMP + '<iframe src="https://x.test"></iframe><a href="javascript:alert(1)">x</a>')
        self.assertNotIn('<script', html)
        self.assertNotIn('<iframe', html)
        self.assertNotIn('onclick', html)
        self.assertNotIn('javascript:', html)
        self.assertIn('<!--[if mso]><v:roundrect', html)
        self.assertIn('*|FNAME|*', html)
        self.assertEqual(len(removed), 2)
        self.assertIn('1 script', removed[0])
        self.assertEqual(journey_html.clean('<p>Hello *|FNAME|*</p>'), ('<p>Hello *|FNAME|*</p>', []))

    def test_mailchimp_placeholders_are_filled_in(self):
        html = render(MAILCHIMP)
        self.assertIn('<title>Starting is the hardest part</title>', html)
        self.assertIn('Hi Thandi,', html)
        self.assertNotIn('View this email in your browser', html)
        self.assertNotIn('mcnPreviewText', html)  # No preview text: its hidden block goes.
        self.assertIn('Meridian Health. You can', html)
        self.assertEqual(html.count('href="https://app.test/unsubscribe/x/"'), 2)  # Unsubscribe and preferences.
        self.assertEqual(journey_html.placeholders(html), ([], []))
        self.assertEqual(html.count('Unsubscribe</a> from them'), 0)  # It had its own link: no second one.
        # Without a first name, as Mailchimp's greeting would read.
        self.assertIn('Hi there,', render(MAILCHIMP, first_name=''))
        # A name is text, never HTML.
        self.assertIn('Hi &lt;b&gt;Bo,', render(MAILCHIMP, first_name='<b>Bo'))

    def test_brevo_and_the_apps_own_placeholders(self):
        source = ('<html><body><p>Hi {{ contact.FIRSTNAME | default : "friend" }} {{ contact.LASTNAME }}, {first_name}.</p>'
                  '<a href="{{ mirror }}">Web version</a><a href="{{ unsubscribe }}">Unsubscribe</a></body></html>')
        html = render(source)
        self.assertIn('Hi Thandi Mokoena, Thandi.', html)
        self.assertNotIn('Web version', html)
        self.assertIn('href="https://app.test/unsubscribe/x/"', html)
        self.assertIn('Hi friend', render(source, first_name=''))

    def test_conditions_and_unknown_placeholders(self):
        source = ('<p>*|IF:FNAME|*Hi *|FNAME|**|ELSE:|*Hello*|END:IF|*</p>'
                  '<p>*|IFNOT:LNAME|*no surname*|END:IF|*</p><p>*|FORWARD|* {{ params.CODE }} {% if contact.X %}</p>')
        html = render(source)
        self.assertIn('<p>Hi Thandi</p>', html)
        self.assertNotIn('no surname', html)
        self.assertIn('<p>Hello</p>', render(source, first_name=''))
        found, unknown = journey_html.placeholders(source)
        self.assertEqual(unknown, ['*|FORWARD|*', '{{ params.CODE }}', '{% if contact.X %}'])
        self.assertIn('*|IF:FNAME|*', found)
        self.assertIn('*|FORWARD|*', html)  # Left as it is, which is why it blocks switching the email on.

    def test_a_file_without_an_unsubscribe_link_gets_the_apps(self):
        html = render('<html><body><p>Hi *|FNAME|*</p></body></html>')
        self.assertIn('Unsubscribe</a> from them at any time', html)
        self.assertLess(html.index('Unsubscribe</a>'), html.index('</body>'))
        self.assertNotIn('Unsubscribe</a>', render('<p>Hi</p>', add_footer=False))

    def test_the_plain_text_part(self):
        text = journey_html.to_text(render(MAILCHIMP), unsubscribe='https://app.test/unsubscribe/x/')
        self.assertIn('Hi Thandi,', text)
        self.assertIn('Book Your Consultation (https://www.meridianhealth.co.za/online-appointment/)', text)
        self.assertNotIn('Starting is the hardest part\n\nStarting', text)  # The <title> isn't repeated.
        self.assertEqual(text.count('Book'), 1)  # Outlook's copy of the button isn't in it.
        self.assertIn('unsubscribe (https://app.test/unsubscribe/x/)', text)
        self.assertNotIn('Unsubscribe from these emails', text)  # The link is in it already.
        self.assertIn('Unsubscribe from these emails', journey_html.to_text('<p>Hi</p>', unsubscribe='https://app.test/u/'))

    def test_the_pictures_it_loads(self):
        source = ('<img src="https://a.test/1.png"><img src="https://a.test/1.png"><td background="https://a.test/2.jpg">'
                  '<v:fill src="https://a.test/3.png"/><div style="background-image:url(\'https://a.test/4.gif\')"></div>'
                  '<img src="*|FNAME|*">')
        self.assertEqual(journey_html.picture_urls(source),
                         ['https://a.test/1.png', 'https://a.test/2.jpg', 'https://a.test/3.png', 'https://a.test/4.gif'])
        answers = {'https://a.test/ok.png': (200, 'image/png'), 'https://a.test/gone.png': (404, 'text/html'),
                   'https://a.test/page.png': (200, 'text/html')}
        with mock.patch.object(journey_html, 'fetch_picture', side_effect=answers.get):
            results = journey_html.check_pictures([*answers, 'http://a.test/plain.png', 'data:image/png;base64,AAAA', 'cid:logo'])
        self.assertEqual([result['ok'] for result in results], [True, False, False, False, False, False])
        self.assertIn('404', results[1]['problem'])
        self.assertIn('isn’t a picture', results[2]['problem'])
        self.assertIn('secure', results[3]['problem'])
        self.assertIn('Built into the file', results[4]['problem'])
        self.assertIn('Not a web address', results[5]['problem'])

    def test_the_picture_check_only_tries_public_addresses(self):
        def resolve(address):
            return lambda *args, **kwargs: [(2, 1, 6, '', (address, 0))]

        for address, public in (('127.0.0.1', False), ('10.1.2.3', False), ('169.254.169.254', False), ('104.18.1.1', True)):
            with self.subTest(address=address), mock.patch('socket.getaddrinfo', resolve(address)):
                self.assertEqual(journey_html._public('example.test'), public)
        self.assertIsNone(journey_html.fetch_picture('https://mcusercontent.com/a.png'))  # Never from the test run.


class UploadedEmailSendingTests(BillingFixture):
    def journey(self, track, source=MAILCHIMP):
        return EmailJourney.objects.create(company=self.company, track=track, delay_days=0, name=f'Designed {track}',
                                           subject_template='Starting is the hardest part, {first_name}', design='html',
                                           html_template=journey_html.clean(source)[0], is_active=True)

    def test_an_uploaded_email_goes_whole_with_the_unsubscribe(self):
        journey = self.journey(Track.EARLY)
        self.assertEqual(send_due(self.company), 1)
        message = mail.outbox[-1]
        self.assertEqual(message.subject, 'Starting is the hardest part, Nadia')
        html = message.alternatives[0][0]
        self.assertIn('Hi Nadia,', html)
        self.assertNotIn('Please do not reply', html)  # Not inside the Meridian layout.
        self.assertIn('/email/unsubscribe/', html)
        self.assertIn('List-Unsubscribe', message.extra_headers)
        self.assertEqual(message.reply_to, ['support@meridianhealth.co.za'])
        self.assertIn('Hi Nadia,', message.body)
        self.assertEqual(EmailDelivery.objects.get(journey=journey).status, 'sent')

    def test_a_payment_email_has_no_unsubscribe_line_added(self):
        self.journey(Track.PAYMENT_FAILED, '<html><body><p>Hi *|FNAME|*, your payment is outstanding.</p></body></html>')
        SubscriptionCycle.objects.create(company=self.company, patient=self.patient, subscription=self.plan, cycle_number=1,
                                         starts_on=self.today, due_on=self.today, amount='3295', attempts=1)
        self.assertEqual(send_due(self.company), 1)
        message = mail.outbox[-1]
        self.assertNotIn('Unsubscribe', message.alternatives[0][0])
        self.assertNotIn('Unsubscribe', message.body)
        self.assertNotIn('List-Unsubscribe', message.extra_headers)


class UploadedEmailPageTests(BillingFixture):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.super_admin = get_user_model().objects.create_user(email='journey-designer@example.test', first_name='Joshua')
        CompanyMembership.objects.create(company=cls.company, user=cls.super_admin, role='super_admin')
        cls.journey = EmailJourney.objects.create(
            company=cls.company, track=Track.SCREENED, delay_days=1, name='Book your consultation',
            subject_template='Your consultation is waiting', body_template='Book a time.', button='questionnaire')

    def setUp(self):
        self.client.force_login(self.super_admin)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session[ACTIVE_PATIENT_COMPANY_SESSION_KEY] = self.company.pk
        session.save()
        self.url = reverse('portal:email-journey-edit', args=[self.journey.pk])

    def post(self, action, source=MAILCHIMP, *, upload=True, **fields):
        data = {'name': self.journey.name, 'track': self.journey.track, 'delay_days': 1,
                'subject_template': 'Starting is the hardest part', 'design': 'html', 'body_template': self.journey.body_template,
                'button': '', 'html_template': '' if upload else source, 'action': action, **fields}
        if upload:
            data['html_file'] = SimpleUploadedFile('starting.html', source.encode(), content_type='text/html')
        return self.client.post(self.url, data)

    def test_preview_shows_an_upload_without_saving_it(self):
        page = self.post('preview')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'They aren’t saved yet')
        self.assertContains(page, 'sandbox="allow-popups allow-popups-to-escape-sandbox"')
        self.assertContains(page, 'Hi Joshua,')  # In the frame, escaped into its srcdoc.
        framed = page.context['preview']['html']
        self.assertTrue(framed.startswith('<!DOCTYPE html><html xmlns:v="urn:schemas-microsoft-com:vml"><head><base target="_blank">'))
        self.assertNotIn('View this email in your browser', framed)
        self.assertContains(page, 'All 1 picture load')
        self.assertContains(page, '*|FNAME|* → first name')
        self.assertContains(page, 'Replies go to support@meridianhealth.co.za')
        self.assertContains(page, 'Taken out of the file')
        # The upload is now in the HTML box, without its script, ready to save.
        box = page.context['form'].initial['html_template']
        self.assertIn('*|FNAME|*', box)
        self.assertNotIn('<script', box)
        self.journey.refresh_from_db()
        self.assertEqual((self.journey.design, self.journey.html_template), ('text', ''))

    def test_saving_an_upload_switched_on(self):
        response = self.post('save', is_active='on')
        self.assertRedirects(response, reverse('portal:email-journeys'), fetch_redirect_response=False)
        self.journey.refresh_from_db()
        self.assertEqual(self.journey.design, 'html')
        self.assertTrue(self.journey.is_active)
        self.assertNotIn('<script', self.journey.html_template)
        self.assertEqual(self.journey.body_template, 'Book a time.')  # Kept, for switching back.
        self.assertContains(self.client.get(reverse('portal:email-journeys')), 'Uploaded HTML')
        page = self.client.get(self.url)
        self.assertContains(page, 'srcdoc=')
        self.assertNotContains(page, 'They aren’t saved yet')

    def test_unknown_placeholders_keep_it_switched_off(self):
        source = MAILCHIMP.replace('Starting is', '*|FORWARD|* Starting is')
        page = self.post('save', source, is_active='on')
        self.assertEqual(page.status_code, 400)
        self.assertContains(page, 'Patients would see these placeholders as they are typed: *|FORWARD|*', status_code=400)
        self.journey.refresh_from_db()
        self.assertEqual(self.journey.design, 'text')
        self.assertRedirects(self.post('save', source), reverse('portal:email-journeys'), fetch_redirect_response=False)
        self.assertContains(self.client.get(self.url), 'Not filled in, so patients would see these as typed')

    def test_send_test_to_me(self):
        page = self.post('test', upload=False)
        self.assertContains(page, 'Test sent to journey-designer@example.test')
        message = mail.outbox[-1]
        self.assertEqual((message.to, message.subject), (['journey-designer@example.test'], '[Test] Starting is the hardest part'))
        self.assertIn('Hi Joshua,', message.alternatives[0][0])
        self.assertFalse(EmailDelivery.objects.exists())  # A test isn't logged against anyone.
        self.journey.refresh_from_db()
        self.assertEqual(self.journey.design, 'text')
        # A simple text email can be tested too.
        self.client.post(self.url, {'name': self.journey.name, 'track': self.journey.track, 'delay_days': 1,
                                    'subject_template': 'Plain', 'design': 'text', 'body_template': 'Words.', 'action': 'test'})
        self.assertEqual(mail.outbox[-1].subject, '[Test] Plain')
        with override_settings(EMAIL_ENABLED=False):
            self.assertContains(self.post('test', upload=False), 'Emails are switched off on this server')

    def test_a_picture_that_cant_be_loaded(self):
        with mock.patch.object(journey_html, 'fetch_picture', return_value=(404, 'text/html')):
            page = self.post('preview')
            self.assertContains(page, '1 of 1 picture can’t be loaded')
            self.assertContains(page, 'doctor.png: Not found (the server answered 404).')
            response = self.post('save')
        self.assertRedirects(response, reverse('portal:email-journeys'), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse('portal:email-journeys')), 'can’t be loaded. Open it to see which.')

    def test_what_each_design_needs(self):
        page = self.post('save', '<p>no tags here', upload=False, html_template='just some words')
        self.assertContains(page, 'doesn’t look like an email’s HTML', status_code=400)
        page = self.client.post(self.url, {'name': 'x', 'track': Track.SCREENED, 'delay_days': 0, 'subject_template': 'S',
                                           'design': 'html', 'action': 'save'})
        self.assertContains(page, 'Upload the email’s .html file, or paste its HTML here.', status_code=400)
        page = self.client.post(self.url, {'name': 'x', 'track': Track.SCREENED, 'delay_days': 0, 'subject_template': 'S',
                                           'design': 'text', 'body_template': ' ', 'action': 'save'})
        self.assertContains(page, 'Write the message, or choose Uploaded HTML.', status_code=400)
        page = self.client.post(self.url, {'name': 'x', 'track': Track.SCREENED, 'delay_days': 0, 'subject_template': 'S',
                                           'design': 'html', 'action': 'save',
                                           'html_file': SimpleUploadedFile('email.pdf', b'%PDF', content_type='application/pdf')})
        self.assertContains(page, 'Upload the email’s .html file (in Mailchimp: export the email as HTML).', status_code=400)

    def test_only_super_admins(self):
        self.client.force_login(self.admin)
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session.save()
        self.assertEqual(self.post('preview').status_code, 403)
        self.assertEqual(self.post('test').status_code, 403)
        self.assertFalse(mail.outbox)
