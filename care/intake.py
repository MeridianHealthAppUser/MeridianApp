"""Public enquiry capture. Payment and patient-account conversion are absent.

The mock's screening checks are for local preview only, not clinical approval.
Production submissions remain pending until a reviewed clinical workflow exists.
"""

import hashlib
import json

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from practices.models import Company
from practices.tenancy import company_is_enabled

from .models import ConsentDocument, ConsentRecord, Lead, ScreeningFormVersion, ScreeningQuestionnaire
from .screening import overall_outcome, screening_findings
from .services import record_audit


# The Terms and Conditions and the Privacy Policy (Dr Czech, 26 Nov 2026), accepted together with one tick.
CONSENT_KINDS = ConsentDocument.QUESTIONNAIRE_KINDS
DRAFT_VERSION = 'draft-demo-2026-09'


def practice_notices(company):
    documents = []
    for kind in CONSENT_KINDS:
        document = ConsentDocument.objects.for_company(company).filter(
            kind=kind, is_active=True, effective_from__lte=timezone.localdate(),
        ).order_by('-effective_from', '-created_at', '-pk').first()
        if document:
            documents.append({'kind': kind, 'document_id': document.pk, 'version': document.version,
                              'title': document.title, 'body': document.body})
        elif settings.DEBUG:
            documents.append({
                'kind': kind, 'document_id': None, 'version': DRAFT_VERSION,
                'title': 'Draft privacy policy' if kind == 'service' else 'Draft terms and conditions',
                'body': (
                    f'Demo notice for {company.name}: your contact details and answers are saved as an enquiry '
                    'for the authorised practice team. Submission does not create a login or patient account. '
                    'This draft must be replaced with approved practice terms before live intake.'
                    if kind == 'service' else
                    'You consent to assessment by video consultation. A physical examination is not possible '
                    'by video, and a prescription is not guaranteed. This is draft demonstration wording.'
                ),
            })
    return documents


def notice_fingerprint(documents):
    return hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()


def screening_outcome(version, answers):
    """What the screening leads to, from the practice's rules in Screening Setup (James, 28 Nov 2026): each answer's
    outcome and the BMI rules (care.screening.screening_findings). A decline wins, then a doctor's review; otherwise the
    person may book. Returns (status, reasons the person sees, rules version, findings)."""
    if version is None:
        return Lead.ScreeningStatus.PENDING, [], 'no-screening-version', []
    findings = screening_findings(version, answers)
    outcome = overall_outcome(findings)
    status = {ScreeningFormVersion.Outcome.DECLINE: Lead.ScreeningStatus.DECLINED,
              ScreeningFormVersion.Outcome.REVIEW: Lead.ScreeningStatus.REFERRED}.get(outcome, Lead.ScreeningStatus.CLEARED)
    reasons = list(dict.fromkeys(f['reason'] for f in findings if f['reason']))
    return status, reasons, f'screening-v{version.number}', findings


def save_intake(*, form, submission_key, expected_notices, request=None):
    """Persist only an enquiry, with atomic consent capture and replay handling."""
    if not form.is_valid():
        raise ValidationError('Correct the questionnaire before submitting.')
    data = form.cleaned_data
    company = data['practice']
    with transaction.atomic():
        company = Company.objects.select_for_update().filter(pk=company.pk).first()
        if company is None or not company.is_active or not company_is_enabled(company):
            raise ValidationError('This practice is no longer accepting enquiries.')
        if form.version is not None and form.version.company_id != company.pk:
            raise ValidationError('This questionnaire belongs to a different practice. Reload it before submitting.')
        documents = practice_notices(company)
        if len(documents) != len(CONSENT_KINDS) or notice_fingerprint(documents) != expected_notices:
            raise ValidationError('The practice notices have changed or are unavailable. Reload the questionnaire and read them before accepting again.')
        answers = form.cleaned_answers()
        status, reasons, rules_version, flags = screening_outcome(form.version, answers)
        values = {field: data[field] for field in ('first_name', 'last_name', 'email', 'phone', 'id_number')}
        answers.update(screening_reasons=reasons, screening_rules_version=rules_version, consent_snapshot=documents,
                       flags=flags, form_version=form.version.number if form.version is not None else None)
        values.update(bmi=answers['bmi'], screening_status=status, screening_flagged=bool(flags))
        lead = Lead.objects.select_for_update().filter(submission_key=submission_key).first()
        created = lead is None
        if created:
            try:
                with transaction.atomic():
                    lead = Lead.objects.create(company=company, submission_key=submission_key, **values)
            except IntegrityError:
                # The unique submission key also handles two concurrent posts.
                lead = Lead.objects.select_for_update().get(submission_key=submission_key)
                created = False
        if lead.company_id != company.pk:
            raise ValidationError('This enquiry belongs to another practice. Start a new questionnaire to choose a different practice.')
        if lead.converted_patient_id or lead.stage in (Lead.Stage.CONVERTED, Lead.Stage.CLOSED):
            raise ValidationError('This enquiry can no longer be changed through the public form.')
        questionnaire = ScreeningQuestionnaire.objects.for_company(company).filter(lead=lead, stage=1).first()
        changed = created or questionnaire is None or questionnaire.answers != answers or any(
            str(getattr(lead, field)) != str(value) for field, value in values.items()
        )
        if not changed:
            return lead
        for field, value in values.items():
            setattr(lead, field, value)
        lead.stage = Lead.Stage.QUESTIONNAIRE
        lead.full_clean()
        lead.save()
        ScreeningQuestionnaire.objects.update_or_create(
            company=company, lead=lead, stage=1,
            defaults={'status': ScreeningQuestionnaire.Status.SUBMITTED, 'answers': answers, 'form_version': form.version,
                      'submitted_at': timezone.now(), 'reviewed_by': None, 'clinical_notes': ''},
        )
        for document in documents:
            # A single checked acceptance covers these two displayed notices;
            # it never silently creates marketing consent or an account. Each keeps the exact wording accepted.
            ConsentRecord.objects.get_or_create(
                company=company, lead=lead, consent_type=document['kind'],
                document_id=document['document_id'], document_version=document['version'], accepted=True,
                defaults={'accepted_at': timezone.now(), 'source': 'public-questionnaire',
                          'document_title': document['title'], 'document_text': document['body'],
                          'document_hash': hashlib.sha256(document['body'].encode('utf-8')).hexdigest(),
                          'ip_address': (request.META.get('REMOTE_ADDR') or None) if request else None},
            )
        record_audit(company=company, actor=None, action='lead.created' if created else 'lead.updated',
                     target=lead, request=request, metadata={'screening_status': status, 'stage': lead.stage})
        if answers.get('wants_call') == 'yes':
            # Would you like us to call you? Yes please: on the Please call list, as Please Call Me was (30 Nov 2026).
            from .followups import request_callback
            request_callback(lead=lead, phone=lead.phone)
        return lead
