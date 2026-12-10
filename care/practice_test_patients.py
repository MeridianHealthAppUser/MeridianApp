"""Test patients on the live site for Dr Czech to try starting plans on, and removing them after his testing (James,
10 Dec 2026). Run with `manage.py add_test_patients` and `manage.py remove_test_patients`: both are dry runs unless
--dry-run=false, and a dry run rehearses everything in a transaction and rolls it back.

add_test_patients:
- removes the Please Call lead ttp@test.com ("Tirzepatide Test-Patient") and everything about it;
- adds five patients with logins: Tirzepatide Test-User and Wegovy Test-User, to try starting plans on, and Test
  User1, User2 and User3, for anything else. Each has Dr Czech as Prescribing doctor, mock details (date of birth,
  phone, height, start and goal weight) and a delivery address marked TEST PATIENT - DO NOT SHIP;
- brings in three mock legacy patients, Zoho User1, User2 and User3, through the legacy import (care.legacy_import),
  as if from Zoho: no login, a Legacy Record card, notes tagged Legacy.
Their emails are on example.com, a domain kept for examples that receives no mail. Passwords are made when it runs for
real and shown once: none is kept in the code, which is in a public repository. --new-passwords gives the test logins
that already exist new ones.

remove_test_patients removes them again with everything recorded about them since: their logins, records,
prescriptions, subscriptions, payments, parcels, appointments, notes, tasks, messages, emails sent, files and their
change-log entries, any lead with one of their emails or ttp@test.com, and anything else that points back at those.

Nothing else is ever removed: staff and their logins, the catalogue, starting plans, suppliers, stock, purchase orders,
the practice's setup and other patients stay. A record that isn't one of these but points at one keeps its record and
loses only the link, when that link can simply empty (a doctor's time slot booked by a test patient); if it can't, the
removal stops and changes nothing. So does a test record that points at anything outside them (another patient's
record, say), and a login that is staff's or belongs to another patient is never removed. A run checks its result
before committing.

The change log is append-only (the signed proposal's Section 3.3). Its entries about these test records go with them,
as the demo-data clear's do, through the same database switch (care.demo_data._delete_log_entries), and one new entry
records each run.
"""
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from practices.models import Company, CompanyMembership, Patient

from .addresses import _clean as clean_address
from .go_live_reset import KEEP_EMAIL, ResetRefused, _deletion_order
from .models import AuditEvent, DeliveryAddress, PatientClinicalSummary, PatientFile, WeightEntry
from .patient_assignment import record_clinician_history
from .services import record_audit

ADDED, REMOVED = 'test_patients.added', 'test_patients.removed'
# Dr Czech, the test patients' Prescribing doctor: the live database's Super Admin (care.go_live_reset).
DOCTOR_EMAIL = KEEP_EMAIL
# The Please Call lead James asked to go (10 Dec 2026).
OLD_LEAD_EMAILS = ('ttp@test.com',)
MAX_ROWS = 10000


@dataclass(frozen=True)
class AppPatient:
    first_name: str
    last_name: str
    email: str
    title: str
    born: date
    phone: str
    height_cm: str
    start_weight_kg: str
    goal_weight_kg: str
    use: str

    @property
    def name(self):
        return f'{self.first_name} {self.last_name}'


APP_PATIENTS = (
    AppPatient('Tirzepatide', 'Test-User', 'tirzepatide.test-user@example.com', Patient.Title.MR, date(1984, 3, 14),
               '000 000 0001', '178', '104.5', '88', 'Starting plans (Tirzepatide)'),
    AppPatient('Wegovy', 'Test-User', 'wegovy.test-user@example.com', Patient.Title.MS, date(1989, 7, 22),
               '000 000 0002', '165', '92', '72', 'Starting plans (Wegovy / Semaglutide)'),
    AppPatient('Test', 'User1', 'test.user1@example.com', Patient.Title.MS, date(1979, 11, 2),
               '000 000 0003', '170', '88', '75', 'Anything'),
    AppPatient('Test', 'User2', 'test.user2@example.com', Patient.Title.MR, date(1975, 5, 30),
               '000 000 0004', '183', '112', '95', 'Anything'),
    AppPatient('Test', 'User3', 'test.user3@example.com', Patient.Title.MS, date(1993, 1, 18),
               '000 000 0005', '160', '81', '66', 'Anything'),
)
# On the Weekly shipping list and the parcel slips, so no test parcel is sent.
TEST_ADDRESS = {'business': 'TEST PATIENT - DO NOT SHIP', 'street': '1 Test Street', 'suburb': 'Gardens',
                'city': 'Cape Town', 'province': 'WC', 'postal_code': '8001'}


def _legacy(ref, first, last, sex, born, email, phone, stage, heard, first_consult, last_consult, height, start, goal,
            notes):
    """A row as the legacy workbook's Patients sheet has it (care.legacy_import), and its Consult log entries."""
    row = {
        'Legacy ref': ref, 'Legacy stage': stage, 'First name': first, 'Last name': last, 'Sex': sex,
        'Date of birth': born, 'ID / passport number': '', 'Mobile (local)': phone, 'Email': email,
        'Meds from us?': 'Yes' if stage.startswith('Patient') else 'No', 'Heard about us': heard, 'Clinicians': 'JC',
        'Last clinician': 'JC', 'First consult': first_consult, 'Last consult': last_consult,
        'Height (cm)': height, 'Start weight (kg)': start, 'Goal weight (kg)': goal,
        'Background': 'Mock legacy patient for testing the app. Not a real person.',
        'Address check': 'Parsed - check', 'Recipient': f'{first} {last}', 'Business / complex': TEST_ADDRESS['business'],
        'Street': TEST_ADDRESS['street'], 'Suburb': TEST_ADDRESS['suburb'], 'City / town': TEST_ADDRESS['city'],
        'Province': 'Western Cape', 'Postal code': TEST_ADDRESS['postal_code'],
    }
    log = [{'Date': on, 'Channel': channel, 'Clinician': 'JC', 'Note': note} for on, channel, note in notes]
    return row, log


LEGACY_PATIENTS = (
    _legacy('MH-ZOHO-TEST-1', 'Zoho', 'User1', 'Female', date(1981, 4, 9), 'zoho.user1@example.com', '000 000 0006',
            'Patient - on medication', 'Google', date(2025, 3, 12), date(2025, 11, 20), '168', '96', '74', [
                (date(2025, 3, 12), 'Zoom', 'Test note (mock data). First consult: start Semaglutide 0.25 mg weekly.'),
                (date(2025, 11, 20), 'Phone', 'Test note (mock data). Doing well on 1 mg weekly, down 12 kg.')]),
    _legacy('MH-ZOHO-TEST-2', 'Zoho', 'User2', 'Male', date(1977, 9, 25), 'zoho.user2@example.com', '000 000 0007',
            'Patient - stopped / lost contact', 'Facebook', date(2025, 5, 6), date(2025, 7, 1), '185', '118', '95', [
                (date(2025, 5, 6), 'Zoom', 'Test note (mock data). First consult: start Tirzepatide 2.5 mg weekly.'),
                (date(2025, 7, 1), 'WhatsApp', 'Test note (mock data). Stopping for now, cost.')]),
    _legacy('MH-ZOHO-TEST-3', 'Zoho', 'User3', 'Female', date(1990, 12, 3), 'zoho.user3@example.com', '000 000 0008',
            'Consulted', 'Word of mouth', date(2025, 9, 18), date(2025, 9, 18), '162', '84', '68', [
                (date(2025, 9, 18), 'In person', 'Test note (mock data). Consulted; to think about starting.')]),
)
LEGACY_REFS = tuple(row['Legacy ref'] for row, _ in LEGACY_PATIENTS)
TEST_EMAILS = tuple(patient.email for patient in APP_PATIENTS) + tuple(row['Email'] for row, _ in LEGACY_PATIENTS)

# What can be removed: a person's records, never the practice's own (the catalogue, suppliers, stock, purchase
# orders, staff, setup), which a removal leaves alone or stops at.
REMOVABLE = frozenset({
    'accounts.user', 'admin.logentry',
    'practices.patient', 'care.lead', 'care.screeningquestionnaire', 'care.consentrecord', 'care.callbackrequest',
    'care.helprequest', 'care.administrativefollowup', 'care.patientcommunicationpreference', 'care.deliveryaddress',
    'care.clinicianassignment', 'care.patientevent', 'care.patientdatarequest', 'care.patientdatarequestreply',
    'care.patientmedicalprofile', 'care.patientmedicalprofilerevision', 'care.patientclinicalsummary',
    'care.patientsummaryedit', 'care.weightentry', 'care.legacyrecord',
    'care.treatmentauthorization', 'care.authorizationreviewreminder', 'care.clinicalencounter', 'care.clinicalnote',
    'care.clinicaltask', 'care.tasktagassignment', 'care.clinicalnotetagassignment', 'care.labrequest',
    'care.labresult', 'care.bloodresult', 'care.pathcarerequestform', 'care.patientfile', 'care.compoundingrecord',
    'care.appointment', 'care.appointmentproposal', 'care.latefollowupchange', 'care.appointmentstartreminder',
    'video.callsession', 'video.callparticipant',
    'care.messagethread', 'care.messagethreadparticipant', 'care.patientmessage', 'care.teamthread',
    'care.teamthreadmember', 'care.teammessage', 'care.emaildelivery',
    'care.patientsubscription', 'care.subscriptiondiscount', 'care.subscriptioncycle', 'care.invoice',
    'care.invoiceline', 'care.payment', 'care.consultcheckout', 'care.debitmandate',
    'care.shipment', 'care.shipmentitem', 'care.pharmacyorder', 'care.pharmacyorderitem', 'care.stockmovement',
})
# Links a record has to something that is its own, followed as well as the links back to the people: a Please Call
# request's call becomes a task (care.followups).
OWNED = {'care.callbackrequest': ('task',)}
USER, PATIENT, CHANGE_LOG = 'accounts.user', 'practices.patient', 'care.auditevent'


class Refused(Exception):
    """It can't go ahead safely. Nothing was changed."""


def find_practice():
    if getattr(settings, 'MULTI_PRACTICE_ENABLED', False):
        raise Refused('This deployment serves several practices (MULTI_PRACTICE_ENABLED); these test patients are for '
                      'a single-practice deployment. Nothing was changed.')
    company = Company.objects.filter(slug=settings.SINGLE_PRACTICE_SLUG).first()
    if company is None:
        raise Refused(f'There is no practice "{settings.SINGLE_PRACTICE_SLUG}" (SINGLE_PRACTICE_SLUG). Nothing was changed.')
    return company


def find_doctor(company, email=DOCTOR_EMAIL):
    doctor = get_user_model().objects.filter(email__iexact=email.strip(), is_active=True).first()
    if doctor is None or not CompanyMembership.objects.filter(
            user=doctor, company=company, is_active=True, clinician_type__in=CompanyMembership.PRESCRIBER_TYPES).exists():
        raise Refused(f'{email} is not an active doctor of {company.name}. Pass --doctor with the Prescribing doctor\'s '
                      'email. Nothing was changed.')
    return doctor


# Removing

@dataclass
class RemovalPlan:
    company: object
    emails: tuple
    refs: tuple
    rows: dict = field(default_factory=dict)          # label -> set of pks
    kept_logins: list = field(default_factory=list)   # emails of logins left in place, and why
    cleared: list = field(default_factory=list)       # (label, field name, rows): links emptied on records kept
    change_log: list = field(default_factory=list)    # change-log entry ids
    file_keys: list = field(default_factory=list)
    order: list = field(default_factory=list)
    loops: list = field(default_factory=list)

    @property
    def counts(self):
        return {label: len(pks) for label, pks in sorted(self.rows.items()) if pks}

    @property
    def total(self):
        return sum(self.counts.values())

    def people(self):
        """The patients and leads being removed, by name, for the dry run."""
        patients = Patient._base_manager.filter(pk__in=self.rows.get(PATIENT, ())).select_related('user')
        from .models import Lead
        leads = Lead._base_manager.filter(pk__in=self.rows.get('care.lead', ()))
        return ([f'Patient {patient} ({patient.email or patient.medical_record_number})' for patient in patients]
                + [f'Lead {lead} ({lead.email})' for lead in leads])


def _model(label):
    return apps.get_model(label)


def _matching(column, values):
    match = Q()
    for value in values:
        match |= Q(**{f'{column}__iexact': value})
    return match


def _roots(company, emails, refs):
    User = get_user_model()
    rows = defaultdict(set)
    if emails:
        rows[USER].update(User._base_manager.filter(_matching('email', emails)).values_list('pk', flat=True))
        for label, column in (('care.lead', 'email'), ('care.emaildelivery', 'recipient_email'),
                              ('care.callbackrequest', 'email')):
            rows[label].update(_model(label)._base_manager.filter(company=company).filter(
                _matching(column, emails)).values_list('pk', flat=True))
    rows[PATIENT].update(Patient._base_manager.filter(company=company).filter(
        Q(user_id__in=rows[USER]) | Q(is_legacy=True, medical_record_number__in=refs)).values_list('pk', flat=True))
    return rows


def _removable_login(user):
    """Why a login linked to a test record must stay, or '' when it can go with it."""
    if user.is_staff or user.is_superuser or CompanyMembership.objects.filter(user=user).exists():
        return 'a staff login'
    return ''


def plan_removal(company, *, emails, refs):
    """Everything to remove for these emails and legacy refs, checked; raises Refused if it can't be done safely."""
    rows, kept = _roots(company, emails, refs), {}
    User = get_user_model()
    pending, scanned = deque(label for label, pks in rows.items() if pks), defaultdict(set)
    while pending:
        label = pending.popleft()
        new = rows[label] - scanned[label]
        if not new:
            continue
        scanned[label].update(new)
        model = _model(label)
        found = defaultdict(set)
        for relation in model._meta.related_objects:
            related = relation.related_model._meta.label_lower
            if relation.many_to_many or related not in REMOVABLE:
                continue  # Kept records pointing here are checked below.
            found[related].update(relation.related_model._base_manager.filter(
                **{f'{relation.field.name}__in': new}).values_list('pk', flat=True))
        for name in OWNED.get(label, ()):
            target = model._meta.get_field(name).remote_field.model._meta.label_lower
            found[target].update(model._base_manager.filter(pk__in=new, **{f'{name}__isnull': False}).values_list(name, flat=True))
        if label == PATIENT:
            found[USER].update(Patient._base_manager.filter(pk__in=new, user__isnull=False).values_list('user_id', flat=True))
        for target, pks in found.items():
            if target == USER:
                for user in User._base_manager.filter(pk__in=pks - rows[USER] - set(kept)):
                    reason = _removable_login(user)
                    if reason:
                        kept[user.pk] = f'{user.email} ({reason})'
                pks = pks - set(kept)
            unseen = pks - rows[target]
            if unseen:
                rows[target].update(unseen)
                pending.append(target)
        if sum(map(len, rows.values())) > MAX_ROWS:
            raise Refused(f'More than {MAX_ROWS} records are linked to the test patients. Nothing was changed.')
    for pk in list(rows[USER]):
        user = User._base_manager.get(pk=pk)
        reason = _removable_login(user)
        if reason:
            raise Refused(f'{user.email} is {reason}, not a test patient\'s, so nothing was changed.')
    rows = {label: pks for label, pks in rows.items() if pks}
    plan = RemovalPlan(company=company, emails=tuple(emails), refs=tuple(refs), rows=rows,
                       kept_logins=sorted(kept.values()))
    _check_closed(plan)
    _check_kept(plan)
    plan.change_log = _change_log_entries(plan)
    plan.file_keys = list(PatientFile._base_manager.filter(pk__in=rows.get('care.patientfile', ())).exclude(
        storage_key='').values_list('storage_key', flat=True))
    try:
        plan.order, plan.loops = _deletion_order(sorted(rows))
    except ResetRefused as error:
        raise Refused(str(error)) from None
    return plan


def _check_closed(plan):
    """Each record being removed is this practice's, and points only at others being removed (or at staff, the
    catalogue and the practice's setup, which stay): never at another patient's record."""
    for label, pks in plan.rows.items():
        model = _model(label)
        if any(f.name == 'company' for f in model._meta.concrete_fields):
            if model._base_manager.filter(pk__in=pks).exclude(company_id=plan.company.pk).exists():
                raise Refused(f'Some {label} records linked to the test patients belong to another practice. Nothing '
                              'was changed.')
        for model_field in model._meta.concrete_fields:
            if not model_field.is_relation:
                continue
            target = model_field.remote_field.model._meta.label_lower
            if target not in REMOVABLE or target == USER:
                continue
            outside = model._base_manager.filter(pk__in=pks, **{f'{model_field.name}__isnull': False}).exclude(
                **{f'{model_field.name}__in': plan.rows.get(target, set())})
            if outside.exists():
                raise Refused(f'A {label} record linked to the test patients also points at a {target} record that '
                              f'isn\'t theirs ({model_field.name}), so nothing was changed.')


def _check_kept(plan):
    """A record that stays may point at one being removed only if that link simply empties."""
    for model in apps.get_models():
        label = model._meta.label_lower
        if label in REMOVABLE or label == CHANGE_LOG:
            continue
        for model_field in model._meta.concrete_fields:
            if not model_field.is_relation:
                continue
            target = model_field.remote_field.model._meta.label_lower
            if not plan.rows.get(target):
                continue
            count = model._base_manager.filter(**{f'{model_field.name}__in': plan.rows[target]}).count()
            if not count:
                continue
            if model_field.remote_field.on_delete is not models.SET_NULL:
                raise Refused(f'{count} {label} record(s) that stay point at the test patients\' {target} records '
                              f'({model_field.name}), so nothing was changed.')
            plan.cleared.append((label, model_field.name, count))


def _change_log_entries(plan):
    """Entries about the records being removed: their patient or actor is one, or the record they are about. Never
    the entries recording these commands' own runs."""
    about = Q(patient_id__in=plan.rows.get(PATIENT, ())) | Q(actor_id__in=plan.rows.get(USER, ()))
    for label, pks in plan.rows.items():
        about |= Q(target_type=label, target_id__in=[str(pk) for pk in pks])
    return list(AuditEvent.objects.filter(company=plan.company).filter(about).exclude(
        action__in=(ADDED, REMOVED)).values_list('pk', flat=True))


def run_removal(plan):
    """Remove what the plan lists, inside the caller's transaction, and check the result. Returns {label: rows}."""
    from .demo_data import _delete_log_entries

    fresh = plan_removal(plan.company, emails=plan.emails, refs=plan.refs)
    if fresh.rows != plan.rows or sorted(fresh.change_log) != sorted(plan.change_log):
        raise Refused('The records changed since the plan was made. Run the dry run again. Nothing was changed.')
    _delete_log_entries(plan.change_log)
    for label, field_name in plan.loops:
        _model(label)._base_manager.filter(pk__in=plan.rows[label]).exclude(
            **{f'{field_name}__isnull': True}).update(**{field_name: None})
    for label in plan.order:
        _model(label)._base_manager.filter(pk__in=plan.rows[label]).delete()
    left = [label for label, pks in plan.rows.items() if _model(label)._base_manager.filter(pk__in=pks).exists()]
    if left or AuditEvent.objects.filter(pk__in=plan.change_log).exists():
        raise Refused(f'Some records were left that should have gone ({", ".join(left) or "change log"}). Nothing was '
                      'changed.')
    return plan.counts


def delete_files_after_commit(keys, result):
    """The stored objects of the removed patient files, once the database changes have committed."""
    def delete():
        from .patient_files import get_storage

        storage = get_storage()
        for key in keys:
            try:
                storage.delete(key)
                result['files_deleted'] += 1
            except Exception:
                result['files_failed'] += 1

    if keys:
        transaction.on_commit(delete)


def remove_test_patients(plan, *, commit):
    """remove_test_patients: everything in the plan, with one change-log entry recording it. Rolled back unless
    commit."""
    result = {'removed': {}, 'change_log': len(plan.change_log), 'files_deleted': 0, 'files_failed': 0}
    with transaction.atomic():
        result['removed'] = run_removal(plan)
        record_audit(company=plan.company, actor=None, action=REMOVED, metadata={
            'removed': result['removed'], 'change_log_entries_removed': len(plan.change_log),
            'run_by': 'manage.py remove_test_patients'})
        if not commit:
            transaction.set_rollback(True)
        else:
            delete_files_after_commit(plan.file_keys, result)
    return result


# Adding

def make_password():
    """Readable, and strong enough for the practice's password rules."""
    return 'Meridian-' + '-'.join(secrets.token_hex(2) for _ in range(3))


@dataclass
class AddResult:
    removed: dict = field(default_factory=dict)
    change_log_removed: int = 0
    added: list = field(default_factory=list)        # AppPatient
    already: list = field(default_factory=list)      # AppPatient
    legacy_added: list = field(default_factory=list)  # refs
    legacy_already: list = field(default_factory=list)
    passwords: dict = field(default_factory=dict)    # email -> password


def _record_doctor(company, patient, doctor):
    """The history row and change-log entry that come with a Prescribing doctor, as at checkout."""
    record_clinician_history(patient, doctor)
    record_audit(company=company, actor=None, patient=patient, action='patient.doctor_assigned', target=patient,
                 metadata={'previous_doctor_id': None, 'doctor_id': doctor.pk, 'source': 'test_patients'})


def _add_app_patient(company, doctor, spec, today):
    User = get_user_model()
    password = make_password()
    user = User(email=User.objects.normalize_email(spec.email), first_name=spec.first_name, last_name=spec.last_name)
    validate_password(password, user)
    user.set_password(password)
    user.save()
    patient = Patient(company=company, user=user, title=spec.title, first_name=spec.first_name,
                      last_name=spec.last_name, date_of_birth=spec.born, phone=spec.phone, city=TEST_ADDRESS['city'],
                      assigned_doctor=doctor)
    patient.full_clean()
    patient.save()
    _record_doctor(company, patient, doctor)
    summary = PatientClinicalSummary(company=company, patient=patient, height_cm=spec.height_cm,
                                     start_weight_kg=spec.start_weight_kg, goal_weight_kg=spec.goal_weight_kg)
    summary.full_clean()
    summary.save()
    WeightEntry.objects.create(company=company, patient=patient, recorded_on=today, weight_kg=spec.start_weight_kg,
                               note='Start weight (test patient)')
    DeliveryAddress.objects.create(company=company, patient=patient,
                                   **clean_address({**TEST_ADDRESS, 'recipient': spec.name, 'phone': spec.phone}))
    return password


def add_test_patients(company, doctor, *, commit, new_passwords=False, today=None):
    """add_test_patients: the ttp@test.com lead goes, then the test patients come in (those not already here). Rolled
    back unless commit; the passwords are only worth showing when it commits."""
    from .legacy_import import import_people

    User = get_user_model()
    today = today or timezone.localdate()
    result = AddResult()
    with transaction.atomic():
        plan = plan_removal(company, emails=OLD_LEAD_EMAILS, refs=())
        if plan.total:
            result.removed, result.change_log_removed = run_removal(plan), len(plan.change_log)
            if commit:
                delete_files_after_commit(plan.file_keys, {'files_deleted': 0, 'files_failed': 0})
        for spec in APP_PATIENTS:
            user = User.objects.filter(email__iexact=spec.email).first()
            if user is None:
                result.passwords[spec.email] = _add_app_patient(company, doctor, spec, today)
                result.added.append(spec)
                continue
            if not Patient.objects.filter(company=company, user=user).exists() or _removable_login(user):
                raise Refused(f'{spec.email} is already a login that isn\'t a test patient\'s. Nothing was changed.')
            result.already.append(spec)
            if new_passwords:
                password = make_password()
                validate_password(password, user)
                user.set_password(password)
                user.save(update_fields=['password'])
                result.passwords[spec.email] = password
        people = [row for row, _ in LEGACY_PATIENTS]
        log = {row['Legacy ref']: entries for row, entries in LEGACY_PATIENTS}
        imported = import_people(company, people, log, actor=None, today=today)
        if imported.failed:
            raise Refused('A mock legacy patient couldn\'t be brought in: '
                          + '; '.join(f'{ref}: {why}' for ref, why in imported.failed) + '. Nothing was changed.')
        result.legacy_added = [ref for ref, _ in imported.imported]
        result.legacy_already = sorted({ref for refs in imported.skipped.values() for ref in refs})
        # Zoho's JC is Dr Czech when his name matches (care.legacy_import.legacy_doctors); otherwise he is set here.
        for patient in Patient.objects.filter(company=company, medical_record_number__in=result.legacy_added,
                                              assigned_doctor__isnull=True):
            Patient.objects.filter(pk=patient.pk).update(assigned_doctor=doctor, updated_at=timezone.now())
            _record_doctor(company, patient, doctor)
        record_audit(company=company, actor=None, action=ADDED, metadata={
            'patients': [spec.email for spec in result.added], 'legacy_refs': result.legacy_added,
            'new_passwords': sorted(result.passwords) if new_passwords else [], 'removed': result.removed,
            'run_by': 'manage.py add_test_patients'})
        if not commit:
            transaction.set_rollback(True)
    return result
