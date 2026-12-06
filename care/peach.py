"""Peach Payments (care.payment_providers): cards only, through Peach's card API (COPYandPAY and server-to-server).

- Keeping a card (a card "debit order"): the patient enters their card in Peach's form on the app's card page (card
  details go straight to Peach). The form makes a zero-rand check of the card, marked as the cardholder's own first
  transaction (standingInstruction INITIAL, CIT) so their bank can ask them to approve it (3-D Secure), and keeps the
  card (createRegistration). The app keeps Peach's registration id, that first transaction's id and a label such as
  "Visa ···4242".
- Each period: the app charges the kept card (POST /v1/registrations/{id}/payments) as the practice's own charge
  (REPEATED, MIT, naming the first transaction) on Peach's recurring entity. Peach answers at once: paid, failed with
  its reason, or pending. (Until 4 Dec 2026 the card was kept without a check and the first period was charged as the
  cardholder's from the server; Peach refuses that, as the patient isn't there for 3-D Secure: 200.300.404.)
- Once-off payments (a non-prescription request, or a failed debit paid now): a payment checkout in the same form.
- The initial-consultation fee, straight after the screening (4 Dec 2026): a payment checkout in the same form, on a
  screening page, for a ConsultCheckout (reference MHC…): there's no patient yet. Paid, it books the consultation.
- Webhooks: Peach encrypts them (AES-256-GCM) with the webhook secret; PAYMENT ones settle a payment by its
  merchantTransactionId.

Peach doesn't offer DebiCheck, so a patient can only choose a card. Peach's documentation, and the public sandbox
credentials it publishes, were used to write and check this (developer.peachpayments.com, October 2026). Peach steers
new merchants to its newer Orchestration API: if the practice's account is set up there instead, this adapter's calls
change (the flow doesn't).
"""

import json
import logging
import re
from decimal import Decimal
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError
from django.urls import reverse

from .demo_safety import block_demo_billing

from .payment_providers import (
    PATIENT_RETRY, Approval, Collection, Notice, ProviderUnavailable, consult_reference, http_call, mandate_reference,
    payment_reference, record_id, return_url, webhook_secret,
)

# Peach's result codes (developer.peachpayments.com/docs/dashboard-response-codes).
SUCCESS = re.compile(r'^(000\.000\.|000\.100\.1|000\.[36]|000\.400\.[1][12]0)')
SUCCESS_FOR_REVIEW = re.compile(r'^(000\.400\.0[^3]|000\.400\.100)')
PENDING = re.compile(r'^(000\.200|800\.400\.5|100\.400\.500)')
# The issuer says not to try again (for example 700.601.021, recurring payment cancelled by the cardholder).
DO_NOT_RETRY = re.compile(r'^(700\.600|700\.601)')
CHECKOUT_PREFIX = 'checkout:'
logger = logging.getLogger(__name__)
BRANDS = 'VISA MASTER AMEX'
CURRENCY = 'ZAR'
# How the practice charges a kept card: a series at a fixed interval (every 4 weeks) whose amount can change with the
# prescription (Peach: recurringType STANDING_ORDER is "variable amounts at a fixed frequency").
STANDING_INSTRUCTION = {'standingInstruction.type': 'RECURRING', 'standingInstruction.recurringType': 'STANDING_ORDER'}


def outcome(code):
    """'paid', 'pending' or 'failed' for a Peach result code."""
    code = str(code or '')
    if SUCCESS.match(code) or SUCCESS_FOR_REVIEW.match(code):
        return 'paid'
    if PENDING.match(code):
        return 'pending'
    return 'failed'


def _reason(response):
    result = response.get('result') or {}
    description = str(result.get('description') or 'The card payment was declined.')
    # The whole answer behind a refusal, for the server's log: the result code, and 3-D Secure's own error, which names
    # what it refused (4 Dec 2026: the account's merchant name, threeDSRequestorName, was over 3-D Secure's 40 letters).
    secure = response.get('threeDSecure') or {}
    logger.warning('Peach Payments refused %s: %s %s%s', response.get('merchantTransactionId') or response.get('id') or 'a request',
                   result.get('code') or 'no code', description,
                   f" (3-D Secure {secure.get('errorCode')}: {secure.get('errorDescription')})" if secure.get('errorCode') else '')
    # "invalid or missing parameter" (200.300.404) on its own doesn't say which: Peach lists them alongside.
    problems = [f"{error.get('name')}: {error.get('message')}" for error in result.get('parameterErrors') or []
                if isinstance(error, dict) and error.get('name')]
    if problems:
        description += ' (' + '; '.join(problems) + ')'
    if DO_NOT_RETRY.match(str(result.get('code') or '')):
        description += ' The bank says not to try this card again: ask the patient for another.'
    return description[:300]


# What the patient is told when their bank or Peach turns a card down, by Peach's result code (James, 4 Dec 2026: Peach's
# own wording, such as "Authentication failed due to invalid message format", meant nothing to a patient). Peach's
# wording stays on the record for the practice (Billing) and in the log. The first that matches is used.
PATIENT_REASONS = (
    (re.compile(r'^(100\.390|800\.400\.2)'), 'Your bank couldn’t confirm it. Try again, or use another card.'),
    (re.compile(r'^100\.396\.101'), 'It was cancelled before it finished. Try again when you’re ready.'),
    (re.compile(r'^100\.100\.303'), 'The card has expired. Please use another card.'),
    (re.compile(r'^(800\.100\.(151|153|157)|100\.100)'),
     'The card details didn’t match. Check the card number, expiry date and CVV, and try again.'),
    (re.compile(r'^800\.100\.(155|162)'),
     'Your bank declined it: the card may not have enough funds, or may be over its limit. Try again later, or use another card.'),
    (re.compile(r'^(700\.60[01]|800\.100\.(159|160|165|168|170|171))'), 'Your bank says this card can’t be used. Please use another card.'),
    (re.compile(r'^800\.100'), 'Your bank declined it. Try again, or use another card. Your bank can tell you why.'),
    (re.compile(r'^(900\.|999\.|800\.[56]|600\.1|800\.800\.[48]|000\.400\.030)'),
     'Our payment provider had a problem. Try again in a few minutes.'),
)


def _patient_reason(response):
    code = str((response.get('result') or {}).get('code') or '')
    return next((text for pattern, text in PATIENT_REASONS if pattern.match(code)), PATIENT_RETRY)


def _decrypt(key, iv, sealed):
    """Open a webhook sealed with AES-GCM. Peach's webhook guide speaks of the whole 64-character secret (AES-256);
    its decryption samples use the first half of it (AES-128). Both are tried: GCM's tag means only the right key opens
    it, so a forged webhook fails either way."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        return AESGCM(key).decrypt(iv, sealed, None)
    except InvalidTag:
        if len(key) != 32:
            raise
        return AESGCM(key[:16]).decrypt(iv, sealed, None)


def _label(response):
    brand = {'MASTER': 'Mastercard', 'VISA': 'Visa', 'AMEX': 'Amex'}.get(response.get('paymentBrand'), response.get('paymentBrand') or 'Card')
    last4 = (response.get('card') or {}).get('last4Digits')
    return f'{brand} ···{last4}' if last4 else brand


class PeachProvider:
    name = 'peach'
    label = 'Peach Payments'
    hosted = True
    methods = ('card',)

    def _configured(self):
        if not (settings.PEACH_ENTITY_ID and settings.PEACH_ACCESS_TOKEN):
            raise ValidationError('Peach Payments isn’t set up: add PEACH_ENTITY_ID and PEACH_ACCESS_TOKEN to the app’s settings.')

    def _call(self, method, path, data=None, *, recurring=False):
        """Peach's answer as JSON. A decline is an answer (HTTP 400 with its result code), not an error."""
        self._configured()
        entity = settings.PEACH_RECURRING_ENTITY_ID if recurring else settings.PEACH_ENTITY_ID
        token = settings.PEACH_RECURRING_ACCESS_TOKEN if recurring else settings.PEACH_ACCESS_TOKEN
        headers = {'Authorization': f'Bearer {token}'}
        url = f'{settings.PEACH_API_URL}{path}'
        if method in ('GET', 'DELETE'):
            url += f'?{urlencode({"entityId": entity, **(data or {})})}'
            _, response = http_call(method, url, headers=headers)
        else:
            _, response = http_call(method, url, headers=headers, form={'entityId': entity, **(data or {})})
        if not isinstance(response, dict) or 'result' not in response:
            raise ProviderUnavailable('Peach Payments sent an answer without a result.')
        return response

    # The card page: Peach's form, on the app's page

    def card_form(self, kind, record):
        """Prepare Peach's card form for a debit order (keep the card), a payment (pay once) or the initial-consultation
        fee ('consult', a ConsultCheckout), and say how the app's card page shows it. The checkout is kept on the record
        until the patient comes back."""
        if kind == 'mandate':
            # A zero-rand check of the card while the patient is here to approve it with their bank, marked as their
            # own first transaction of the series, and the card kept for the practice's later charges (Peach's
            # card-on-file guide: the first, cardholder-initiated transaction goes through COPYandPAY).
            data = {'integrity': 'true', 'amount': '0.00', 'currency': CURRENCY, 'paymentType': 'PA', 'createRegistration': 'true',
                    'merchantTransactionId': mandate_reference(record), 'standingInstruction.mode': 'INITIAL',
                    'standingInstruction.source': 'CIT', **STANDING_INSTRUCTION}
        else:
            data = {'integrity': 'true', 'amount': f'{Decimal(record.amount):.2f}', 'currency': CURRENCY, 'paymentType': 'DB',
                    'merchantTransactionId': consult_reference(record) if kind == 'consult' else payment_reference(record)}
        # Only the patient sees this page, so they're told plainly; what Peach said goes in the log.
        try:
            response = self._call('POST', '/v1/checkouts', data)
        except ProviderUnavailable as error:
            logger.warning('Peach Payments couldn’t be reached for the card form: %s', error)
            raise ValidationError('We couldn’t reach our payment provider. Try again in a minute.') from None
        checkout = response.get('id')
        if not checkout or outcome(response['result'].get('code')) == 'failed':
            _reason(response)
            raise ValidationError('We couldn’t open the card form just now. Try again in a minute. If it keeps happening, '
                                  'message your care team.')
        record.provider_reference = f'{CHECKOUT_PREFIX}{checkout}'
        record.save(update_fields=('provider_reference', 'updated_at'))
        return {
            'script': f'{settings.PEACH_API_URL}/v1/paymentWidgets.js?checkoutId={checkout}',
            'integrity': response.get('integrity', ''),
            'action': return_url(kind, record),
            'brands': BRANDS,
        }

    def _checkout(self, record):
        reference = record.provider_reference
        if not reference.startswith(CHECKOUT_PREFIX):
            raise ValidationError('This card form has expired. Start again.')
        return reference.removeprefix(CHECKOUT_PREFIX)

    # Debit orders (a kept card)

    @block_demo_billing('mandate')
    def start_mandate(self, mandate):
        if mandate.method != 'card':
            raise ValidationError('Peach Payments takes cards only. Choose a card.')
        return reverse('portal:patient-card-form', args=['mandate', mandate.pk])

    @block_demo_billing('mandate')
    def finish_mandate(self, mandate, params):
        """How the card check went. Passed, Peach has kept the card (registrationId) and names the first transaction,
        which every later charge refers to."""
        try:
            response = self._call('GET', f'/v1/checkouts/{self._checkout(mandate)}/payment')
        except ProviderUnavailable:
            return Approval('pending')
        state = outcome(response['result'].get('code'))
        if state == 'paid':
            if not response.get('registrationId'):
                return Approval('declined', reason='Peach Payments checked the card but didn’t keep it. Try again, or use another card.',
                                patient_reason='Something went wrong on our payment provider’s side. Try again, or use another card.')
            instruction = response.get('standingInstruction') or {}
            details = response.get('resultDetails') or {}
            first = instruction.get('initialTransactionId') or details.get('CardholderInitiatedTransactionID') or ''
            return Approval('approved', reference=response['registrationId'], account_label=_label(response),
                            initial_transaction=str(first))
        if state == 'pending':
            return Approval('pending')
        return Approval('declined', reason=_reason(response), patient_reason=_patient_reason(response))

    @block_demo_billing('payment', 'mandate')
    def collect(self, payment, mandate):
        """Charge the kept card: the practice's own charge in the series the patient approved when they saved the card
        (that first transaction was theirs), on Peach's recurring entity. No 3-D Secure: the patient isn't here."""
        data = {
            'amount': f'{Decimal(payment.amount):.2f}', 'currency': CURRENCY, 'paymentType': 'DB',
            'merchantTransactionId': payment_reference(payment), **STANDING_INSTRUCTION,
            'standingInstruction.mode': 'REPEATED', 'standingInstruction.source': 'MIT',
        }
        if mandate.provider_initial_transaction:
            data['standingInstruction.initialTransactionId'] = mandate.provider_initial_transaction
        try:
            response = self._call('POST', f'/v1/registrations/{mandate.provider_reference}/payments', data, recurring=True)
        except ProviderUnavailable:
            # Not known whether the card was charged: Peach's webhook settles it.
            return Collection('pending', reason='Peach Payments didn’t answer; waiting for its confirmation.')
        state = outcome(response['result'].get('code'))
        return Collection(state, response.get('id', ''), '' if state != 'failed' else _reason(response))

    def _payments_named(self, reference):
        """(state, record) for each charge Peach has with this reference, from its transaction search on both
        entities."""
        records = []
        for recurring in (True, False):
            response = self._call('GET', '/v3/query', {'merchantTransactionId': reference}, recurring=recurring)
            records += [record for record in response.get('records') or [] if record.get('paymentType', 'DB') == 'DB']
            if settings.PEACH_RECURRING_ENTITY_ID == settings.PEACH_ENTITY_ID:
                break
        return [(outcome((record.get('result') or {}).get('code')), record) for record in records]

    @block_demo_billing('payment')
    def check_payment(self, payment):
        """What happened to a charge Peach didn't answer at the time (it timed out): Peach's transaction search by
        the payment's reference, on both entities. Nothing found means it never reached Peach, so it wasn't taken."""
        states = self._payments_named(payment_reference(payment))
        for wanted in ('paid', 'pending'):
            match = next((record for state, record in states if state == wanted), None)
            if match is not None:
                return Collection(wanted, match.get('id', ''))
        if states:
            return Collection('failed', states[-1][1].get('id', ''), _reason(states[-1][1]))
        return Collection('failed', reason='Peach has no record of this charge, so it wasn’t taken.')

    @block_demo_billing('mandate')
    def cancel_mandate(self, mandate):
        """Ask Peach to forget the card."""
        if mandate.provider_reference and not mandate.provider_reference.startswith(CHECKOUT_PREFIX):
            try:
                self._call('DELETE', f'/v1/registrations/{mandate.provider_reference}')
            except (ProviderUnavailable, ValidationError):
                pass  # The debit order is cancelled here either way; the card can't be charged without it.

    # Once-off card payments

    @block_demo_billing('payment')
    def start_checkout(self, payment):
        return reverse('portal:patient-card-form', args=['payment', payment.pk])

    @block_demo_billing('payment')
    def finish_checkout(self, payment, params):
        try:
            response = self._call('GET', f'/v1/checkouts/{self._checkout(payment)}/payment')
        except ProviderUnavailable:
            return Collection('pending')
        state = outcome(response['result'].get('code'))
        if state != 'failed':
            return Collection(state, response.get('id', ''))
        return Collection(state, response.get('id', ''), _reason(response), patient_reason=_patient_reason(response))

    # The initial-consultation fee, after the screening

    def check_consult(self, checkout):
        """Whether the consultation fee was paid under its reference in any of its card forms: the one open now may not
        be the one they paid in (they reloaded it, or paid in another tab). Paid, or pending: nothing found isn't a
        failure, as they may still be on the form."""
        try:
            states = self._payments_named(consult_reference(checkout))
        except ProviderUnavailable:
            return Collection('pending')
        paid = next((record for state, record in states if state == 'paid'), None)
        return Collection('paid', paid.get('id', '')) if paid is not None else Collection('pending')

    # Webhooks

    def read_webhook(self, request):
        """Decrypt a webhook (AES-GCM with the webhook secret; the IV and tag in headers, the body in hex, maybe
        wrapped as {"encryptedBody": ...}). A PAYMENT one settles the payment it names; others are ignored."""
        from cryptography.exceptions import InvalidTag

        body = request.body.decode(errors='replace').strip()
        wrapper = None
        if body.startswith('{'):
            try:
                wrapper = json.loads(body)
            except ValueError:
                raise ValidationError('The webhook couldn’t be decrypted.') from None
            # Adding the address in Peach's dashboard first sends a plain {"verificationCode": "…"} and wants a 200
            # back (4 Dec 2026: the app answered 400, so Peach wouldn't add it). It comes before there is a secret and
            # changes nothing, so it's answered as it is; the code goes in the log in case the dashboard asks for it.
            if isinstance(wrapper, dict) and 'verificationCode' in wrapper and 'encryptedBody' not in wrapper:
                code = re.sub(r'[^A-Za-z0-9-]', '', str(wrapper['verificationCode']))[:64]
                logger.warning('Peach Payments checked the webhook address (verification code %s).', code)
                return []
        secret = webhook_secret(self.name)
        if not secret:
            raise ValidationError('No webhook secret is set.')
        try:
            if wrapper is not None:
                body = wrapper['encryptedBody']
            key, iv = bytes.fromhex(secret), bytes.fromhex(request.headers.get('X-Initialization-Vector', ''))
            tag = bytes.fromhex(request.headers.get('X-Authentication-Tag', ''))
            event = json.loads(_decrypt(key, iv, bytes.fromhex(body) + tag))
        except (ValueError, KeyError, TypeError, InvalidTag):
            raise ValidationError('The webhook couldn’t be decrypted.') from None
        if not isinstance(event, dict) or event.get('type') != 'PAYMENT':
            return []
        payload = event.get('payload') or {}
        payment_id = record_id(payload.get('merchantTransactionId'), 'MHP')
        consult_id = record_id(payload.get('merchantTransactionId'), 'MHC')
        if payment_id is None and consult_id is None:
            return []
        state = outcome((payload.get('result') or {}).get('code'))
        return [Notice(Collection(state, str(payload.get('id', '')), '' if state != 'failed' else _reason(payload),
                                  patient_reason='' if state != 'failed' else _patient_reason(payload)),
                       payment_id=payment_id, consult_id=consult_id)]
