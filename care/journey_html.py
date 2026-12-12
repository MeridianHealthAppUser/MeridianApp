"""Journey emails designed outside the app (James and Dr Czech, 11–12 Dec 2026). Dr Czech builds an email in Mailchimp,
downloads its .html and uploads it under Settings > Email Journeys. The file is the whole email (its own banner,
buttons, photos and footer), so it is sent as it is, not inside the Meridian layout (templates/emails/base.html).

What happens to a file:
- On upload (clean): scripts, frames, forms and event handlers are taken out. The download page adds a <script> to
  the file. Comments stay, because Outlook's buttons are drawn in <!--[if mso]> comments (VML). This is a tidy-up,
  not the security boundary: in the app the email is only ever shown in a sandboxed frame that runs no scripts, and
  email apps run none either.
- When it is sent (render): Mailchimp's merge tags (*|FNAME|*), Brevo's ({{ contact.FIRSTNAME }}) and the app's own
  {first_name} are filled in. Unsubscribe and "update your preferences" go to the app's unsubscribe page, and the
  "View this email in your browser" link is taken out, as there is no web copy. A file without an unsubscribe link
  gets the app's line at the foot (not for payment emails, which have none). The plain-text part is made from it.
- Pictures stay where Mailchimp keeps them (James, 12 Dec 2026): the email links to them, and each person's email
  app loads them when it is opened. check_pictures tells the practice which of them can't be loaded.
"""

import html as html_lib
import ipaddress
import re
import socket
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

MAX_UPLOAD_BYTES = 1024 * 1024
# Gmail cuts an email off after about 102 KB of HTML and shows "[Message clipped] View entire message".
GMAIL_CLIP_BYTES = 100 * 1024
PICTURE_TIMEOUT = 5
MAX_PICTURES = 40

_TAG = re.compile(r'<[a-zA-Z][^>]*>')
_REMOVED_ELEMENTS = re.compile(r'<(script|iframe|object|embed|applet|frameset|frame)\b[^>]*>.*?</\1\s*>', re.I | re.S)
_REMOVED_TAGS = re.compile(r'</?(?:script|iframe|object|embed|applet|frameset|frame|form|base)\b[^>]*>', re.I)
_REFRESH = re.compile(r'<meta\b[^>]*http-equiv\s*=\s*["\']?refresh[^>]*>', re.I)
_HANDLER = re.compile(r'\s+on[a-z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', re.I)
_SCRIPT_URL = re.compile(
    r'''((?:href|src|action|background|formaction)\s*=\s*["']?)\s*(?:(?:javascript|vbscript)\s*:|data\s*:\s*text/html)[^"'\s>]*''', re.I)

# Mailchimp: *|FNAME|*, and conditions *|IF:FNAME|* ... *|ELSE:|* ... *|END:IF|*.
_MERGE = re.compile(r'\*\|([^|*]{1,80})\|\*')
_CONDITION = re.compile(r'\*\|(IF|IFNOT|ELSEIF):([^|*]{1,80})\|\*|\*\|(ELSE|END):(?:IF)?\|\*')
# Brevo: {{ contact.FIRSTNAME }}, {{ contact.FIRSTNAME | default : "there" }}, {{ unsubscribe }}; and {% if %} blocks.
_BREVO = re.compile(r'\{\{\s*([\w.]+)\s*(?:\|\s*default\s*:\s*(["\'])(.*?)\2\s*)?\}\}')
_BREVO_BLOCK = re.compile(r'\{%.*?%\}', re.S)
_OWN = '{first_name}'
_ARCHIVE_LINK = re.compile(
    r'<a\b[^>]*\bhref\s*=\s*["\']\s*(?:\*\|ARCHIVE\|\*|\{\{\s*mirror\s*\}\})\s*["\'][^>]*>.*?</a\s*>', re.I | re.S)
_UNSUBSCRIBE_TAGS = ('UNSUB',)
_BREVO_UNSUBSCRIBE = ('unsubscribe',)

# What each Mailchimp merge tag becomes. A tag not listed here is left as it is and flagged before the email can be
# switched on, so no one is sent "*|SOMETHING|*".
MAILCHIMP_TAGS = {
    'FNAME': 'first name', 'LNAME': 'last name', 'EMAIL': 'email address',
    'MC:SUBJECT': 'subject', 'MC_PREVIEW_TEXT': 'preview text (left empty)',
    'ARCHIVE': '“View this email in your browser” (taken out)', 'CURRENT_YEAR': 'year', 'DATE:Y': 'year',
    'LIST:COMPANY': 'practice name', 'LIST:NAME': 'practice name', 'LIST:DESCRIPTION': 'why they get these emails',
    'UNSUB': 'unsubscribe link', 'UPDATE_PROFILE': 'unsubscribe link',
    'REWARDS': 'Mailchimp badge (left empty)', 'REWARDS_TEXT': 'Mailchimp badge (left empty)',
}
BREVO_TAGS = {
    'contact.FIRSTNAME': 'first name', 'contact.PRENOM': 'first name', 'contact.LASTNAME': 'last name',
    'contact.NOM': 'last name', 'contact.EMAIL': 'email address',
    'unsubscribe': 'unsubscribe link', 'update_profile': 'unsubscribe link',
    'mirror': '“View this email in your browser” (taken out)',
}

_BLOCK_END = re.compile(r'</(?:p|div|h[1-6]|tr|li|table|blockquote|center|ul|ol)\s*>', re.I)


def read_upload(upload):
    """The text of an uploaded .html file, or a ValidationError in the practice's words."""
    name = (upload.name or '').lower()
    if not name.endswith(('.html', '.htm')):
        raise ValidationError('Upload the email’s .html file (in Mailchimp: export the email as HTML).')
    if upload.size > MAX_UPLOAD_BYTES:
        raise ValidationError('This file is over 1 MB, too big for an email. Check it’s the email’s .html file.')
    raw = upload.read()
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise ValidationError('This file can’t be read as text. Download the email’s .html from Mailchimp again.')


def clean(source):
    """The email with scripts, frames, forms and event handlers taken out. Returns (html, what was taken out)."""
    removed = []
    scripts = len(re.findall(r'<script\b', source, re.I))
    if scripts:
        removed.append(f'{scripts} script{"s" if scripts != 1 else ""} (the download page adds one; emails can’t run them)')
    html = _REMOVED_ELEMENTS.sub('', source)
    html = _REMOVED_TAGS.sub('', html)
    html = _REFRESH.sub('', html)

    def tidy(match):
        tag = _HANDLER.sub('', match.group(0))
        return _SCRIPT_URL.sub(lambda part: f'{part.group(1)}#', tag)

    tidied = _TAG.sub(tidy, html)
    others = re.sub(r'<script\b[^>]*>.*?</script\s*>|</?script\b[^>]*>', '', source, flags=re.I | re.S)
    if tidied.strip() != others.strip():
        removed.append('code that only runs in a browser (frames, forms or event handlers), which emails don’t use')
    return tidied.strip(), removed


def looks_like_html(text):
    return bool(re.search(r'<(?:html|body|table|div|p|td|center)\b', text or '', re.I))


def _known(tag):
    return tag in MAILCHIMP_TAGS


def placeholders(html):
    """(found, unknown): the placeholders in the email, each once, in the order they first appear."""
    found, unknown = [], []

    def note(text, known):
        if text not in found and text not in unknown:
            (found if known else unknown).append(text)

    for match in _CONDITION.finditer(html):
        if match.group(1):
            note(match.group(0), _known(match.group(2).strip()))
    for match in _MERGE.finditer(html):
        tag = match.group(1).strip()
        if re.fullmatch(r'(?:IF|IFNOT|ELSEIF):.*|(?:ELSE|END):(?:IF)?', tag):
            continue
        note(match.group(0), _known(tag))
    for match in _BREVO.finditer(html):
        note(match.group(0), match.group(1) in BREVO_TAGS)
    for match in _BREVO_BLOCK.finditer(html):
        note(match.group(0), False)
    if _OWN in html:
        note(_OWN, True)
    return found, unknown


def _resolve_conditions(html, values):
    """Mailchimp's *|IF:TAG|* blocks, kept or dropped by whether TAG has a value. Nested blocks work; a block left
    open runs to the end."""
    out, stack, position = [], [], 0  # stack: [showing now, a branch already shown, parent showing]
    showing = True
    for match in _CONDITION.finditer(html):
        if showing:
            out.append(html[position:match.start()])
        position = match.end()
        kind = match.group(1) or match.group(3)
        tag = (match.group(2) or '').strip()
        truth = bool(values.get(tag))
        if kind in ('IF', 'IFNOT'):
            branch = truth if kind == 'IF' else not truth
            stack.append([branch, branch, showing])
            showing = showing and branch
        elif not stack:
            continue  # An ELSE or END:IF with no IF: dropped.
        elif kind == 'ELSEIF':
            frame = stack[-1]
            frame[0] = truth and not frame[1]
            frame[1] = frame[1] or truth
            showing = frame[2] and frame[0]
        elif kind == 'ELSE':
            frame = stack[-1]
            frame[0] = not frame[1]
            frame[1] = True
            showing = frame[2] and frame[0]
        else:  # END
            showing = stack.pop()[2]
    if showing:
        out.append(html[position:])
    return ''.join(out)


def _values(member, *, subject, company_name, unsubscribe):
    first = member.first_name or ''
    last = getattr(member, 'last_name', '') or ''
    year = str(timezone.localdate().year)
    return {
        'FNAME': first, 'LNAME': last, 'EMAIL': member.email or '', 'MC:SUBJECT': subject, 'MC_PREVIEW_TEXT': '',
        'ARCHIVE': '', 'CURRENT_YEAR': year, 'DATE:Y': year, 'LIST:COMPANY': company_name, 'LIST:NAME': company_name,
        'LIST:DESCRIPTION': f'You get these emails about your care with {company_name}.',
        'UNSUB': unsubscribe, 'UPDATE_PROFILE': unsubscribe, 'REWARDS': '', 'REWARDS_TEXT': '',
        'contact.FIRSTNAME': first, 'contact.PRENOM': first, 'contact.LASTNAME': last, 'contact.NOM': last,
        'contact.EMAIL': member.email or '', 'unsubscribe': unsubscribe, 'update_profile': unsubscribe, 'mirror': '',
    }


def has_unsubscribe(html):
    return any(f'*|{tag}|*' in html for tag in _UNSUBSCRIBE_TAGS) or any(
        match.group(1) in _BREVO_UNSUBSCRIBE for match in _BREVO.finditer(html))


def _footer(unsubscribe):
    link = html_lib.escape(unsubscribe, quote=True)
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            '<td align="center" style="padding:16px 24px 24px;font-family:Arial,Helvetica,sans-serif;font-size:12px;'
            'line-height:1.5;color:#70838d;">You get these emails about your care with us. '
            f'<a href="{link}" style="color:#1d4a5e;">Unsubscribe</a> from them at any time; emails about '
            'appointments, messages and payments still come.</td></tr></table>')


def render(source, member, *, subject, company_name, unsubscribe, add_footer=True):
    """The email for one person, as HTML: placeholders filled in, the "view in browser" link taken out and, when the
    file has no unsubscribe link of its own and add_footer (not for payment emails), the app's at the foot."""
    values = _values(member, subject=subject, company_name=company_name, unsubscribe=unsubscribe or '')
    html = _resolve_conditions(source, values)
    html = _ARCHIVE_LINK.sub('', html)
    greeting = member.first_name or 'there'

    def mailchimp(match):
        tag = match.group(1).strip()
        if tag not in values:
            return match.group(0)
        value = greeting if tag == 'FNAME' else values[tag]
        return html_lib.escape(value, quote=True)

    def brevo(match):
        name, fallback = match.group(1), match.group(3)
        if name not in values:
            return match.group(0)
        value = values[name] or (fallback if fallback is not None else (greeting if name in ('contact.FIRSTNAME', 'contact.PRENOM') else ''))
        return html_lib.escape(value, quote=True)

    html = _MERGE.sub(mailchimp, html)
    html = _BREVO.sub(brevo, html)
    html = html.replace(_OWN, html_lib.escape(greeting))
    if add_footer and unsubscribe and not has_unsubscribe(source):
        footer = _footer(unsubscribe)
        closing = re.search(r'</body\s*>', html, re.I)
        html = f'{html[:closing.start()]}{footer}{html[closing.start():]}' if closing else html + footer
    return html


def to_text(html, *, unsubscribe=''):
    """The plain-text part, for email apps that show no HTML and for spam filters: the words, with links after them."""
    text = re.sub(r'<head\b.*?</head\s*>', '', html, flags=re.I | re.S)
    text = re.sub(r'<(style|script|title)\b.*?</\1\s*>', '', text, flags=re.I | re.S)
    text = re.sub(r'<!--.*?-->', '', text, flags=re.S)  # Outlook-only copies of the buttons, too.
    text = re.sub(r'<(span|div|p)\b[^>]*display\s*:\s*none[^>]*>.*?</\1\s*>', '', text, flags=re.I | re.S)

    def link(match):
        url, words = match.group(1).strip(), ' '.join(re.sub(r'<[^>]+>', ' ', match.group(2)).split())
        if not url.lower().startswith(('http://', 'https://')):
            return words
        return f'{words} ({url})' if words and url not in words else url

    text = re.sub(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']*)["\'][^>]*>(.*?)</a\s*>', link, text, flags=re.I | re.S)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = _BLOCK_END.sub('\n\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = html_lib.unescape(text).replace('\xa0', ' ')
    lines, blank = [], False
    for line in text.splitlines():
        line = ' '.join(line.split())
        if line:
            lines.append(line)
            blank = False
        elif lines and not blank:
            lines.append('')
            blank = True
    body = '\n'.join(lines).strip()
    if unsubscribe and unsubscribe not in body:
        body += f'\n\nUnsubscribe from these emails (appointment, message and payment emails still come): {unsubscribe}'
    return body + '\n'


def picture_urls(html):
    """The address of every picture the email loads, each once, in order: <img>, backgrounds and Outlook's VML."""
    found = []
    patterns = (
        r'<img\b[^>]*?\bsrc\s*=\s*["\']([^"\']+)["\']',
        r'<v:(?:image|fill)\b[^>]*?\bsrc\s*=\s*["\']([^"\']+)["\']',
        r'<(?:td|table|div|body)\b[^>]*?\sbackground\s*=\s*["\']([^"\']+)["\']',
        r'background(?:-image)?\s*:[^;"\'>]*?url\(\s*["\']?([^"\')]+)["\']?\s*\)',
    )
    hits = []
    for pattern in patterns:
        hits += [(match.start(), match.group(1).strip()) for match in re.finditer(pattern, html, re.I)]
    for _, url in sorted(hits):
        url = html_lib.unescape(url)
        if url and url not in found and not _MERGE.search(url) and not _BREVO.search(url):
            found.append(url)
    return found


def _public(host):
    """Whether every address the host name points to is on the public internet (not this server or its network)."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return False
    for address in addresses:
        ip = ipaddress.ip_address(address.split('%')[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(addresses)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Each redirect is checked before it is followed (fetch_picture).


_opener = urllib.request.build_opener(_NoRedirects)


def fetch_picture(url):
    """(status, content type) for a picture's address, following up to three redirects, or None for an address that
    can't be reached. Only public web addresses are tried. The test run never goes out to the internet."""
    if getattr(settings, 'TESTING', False):
        return None
    for _ in range(4):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or not _public(parts.hostname):
            return None
        location = None
        # HEAD first; a server that doesn't answer HEAD is asked for the picture's first byte instead.
        for method, headers in (('HEAD', {}), ('GET', {'Range': 'bytes=0-0'})):
            request = urllib.request.Request(url, method=method, headers={'User-Agent': 'Meridian picture check', **headers})
            try:
                with _opener.open(request, timeout=PICTURE_TIMEOUT) as response:
                    return response.status, response.headers.get('Content-Type', '')
            except urllib.error.HTTPError as error:
                if error.code in (301, 302, 303, 307, 308) and error.headers.get('Location'):
                    location = urljoin(url, error.headers['Location'])
                    break
                if method == 'HEAD' and error.code in (403, 405, 501):
                    continue
                return error.code, error.headers.get('Content-Type', '')
            except (urllib.error.URLError, OSError, ValueError):
                return None
        if not location:
            return None
        url = location
    return None


def check_pictures(urls):
    """For each picture address: {'url', 'name', 'ok', 'problem'}. Run together, so a slow one doesn't hold up the
    rest. At most MAX_PICTURES are tried."""

    def check(url):
        name = urlsplit(url).path.rsplit('/', 1)[-1] or url
        if url.lower().startswith('data:'):
            return dict(url=url, name='A picture inside the file', ok=False,
                        problem='Built into the file. Gmail and Outlook don’t show these: add it in Mailchimp as an image.')
        if url.lower().startswith('http://'):
            insecure = 'Not a secure (https) address, so some email apps won’t show it.'
        elif not url.lower().startswith('https://'):
            return dict(url=url, name=name, ok=False, problem='Not a web address, so no email app can load it.')
        else:
            insecure = ''
        result = fetch_picture(url)
        if result is None:
            if getattr(settings, 'TESTING', False):
                return dict(url=url, name=name, ok=not insecure, problem=insecure)
            return dict(url=url, name=name, ok=False, problem='Couldn’t be reached.')
        status, content_type = result
        if status >= 400:
            return dict(url=url, name=name, ok=False, problem=f'Not found (the server answered {status}).')
        if content_type and not content_type.lower().startswith('image/'):
            return dict(url=url, name=name, ok=False, problem='This address isn’t a picture.')
        return dict(url=url, name=name, ok=not insecure, problem=insecure)

    urls = list(urls)[:MAX_PICTURES]
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(urls))) as pool:
        return list(pool.map(check, urls))


def size_bytes(html):
    return len(html.encode('utf-8'))
