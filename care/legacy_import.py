"""Legacy patients (James and Dr Czech, 9 Dec 2026): the practice's patients from before the app, kept in Zoho behind
the WordPress site, brought in from the cleaned workbook ("Meridian - Legacy Patients (cleaned).xlsx") so that their
parcels, suppliers and procurement run in the app with everyone else's. Run it with `manage.py
import_legacy_patients` (a dry run, the default). The workbook holds patients' health information: it never goes in the
repository.

Who comes in: only people who became patients (Dr Czech), that is with a consult note (the Consult log sheet, split
from Zoho's Plan column), a Background or Lab results, and whose Import status is Ready to import. Enquiries only, test
rows and rows still marked Needs review stay out. The workbook was split into four files for Dr Czech to check against
Zoho before import (9 Dec 2026): file 1 holds the enquiries only, files 2–4 the patients in Zoho's order. A file with
the practice's Checked? column brings in only the people marked Correct there (--include-unchecked, for trying it
locally, also takes those not checked yet; never those marked Needs correction).

What each person becomes:
- a Patient with no login (No App Access) and is_legacy set, with the Legacy ref as their record number, the email for
  their invite as contact email, Mr or Ms from Sex (as for new patients), ID, date of birth and phone;
- a LegacyRecord holding what has no other place (the staff-only Legacy Record card);
- the clinical summary: height, start and goal weight, medical & surgical history, allergies, chronic medication, and
  planned surgery under surgical history;
- the start weight, on the first consult day;
- the delivery address, when it was split cleanly (Parsed – check) and is complete. A partial address, or none for
  someone on medication, goes on a separate sheet for Dr Czech to review (write_address_review), and is brought in
  once reviewed (import_reviewed_addresses);
- a clinical note for each Consult log entry, the Background and the Lab results, tagged Legacy. They have no author:
  the Zoho initials start the note (James). Each is dated on its consult day, so the log reads in order;
- their Prescribing doctor: Zoho's Last clinician, when they are JC, JB or AVN and that person is an active clinician
  in the app (CLINICIANS). Patients already brought in get theirs with assign_legacy_doctors.

Not made: Leads (they would set off the email journeys, and count again in Insights' sources, which the historical
figures already cover), appointments (they would count as bookings and in the doctors' monthly report), or timeline
events (the patient sees those once they have a login).
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, transaction
from django.utils import timezone

from practices.models import Patient

from .addresses import _clean as clean_address
from .patient_assignment import active_doctors, record_clinician_history
from .models import (PROVINCES, ClinicalNote, ClinicalNoteTagAssignment, DeliveryAddress, LegacyRecord,
                     PatientClinicalSummary, RecordTag, WeightEntry)
from .services import record_audit

PATIENTS_SHEET, LOG_SHEET, REVIEW_SHEET = 'Patients', 'Consult log', 'Addresses to review'
READY = 'Ready to import'
TAG = 'Legacy'
# Shown in place of an author on the notes brought over: they have none in the app (James, 9 Dec 2026).
LEGACY_AUTHOR = 'From Zoho'
# The note on the start weight brought over, which marks it Legacy on the record's History (James, 10 Dec 2026).
START_WEIGHT_NOTE = 'Start weight, from Zoho'
LOCAL = ZoneInfo('Africa/Johannesburg')
# Consults before the first month of Dr Czech's historical figures, or after today, are listed to check: the workbook
# found two dates that look like typos (5 Aug 2020 and 12 Oct 2024).
FIRST_EXPECTED = date(2024, 11, 1)

STAGES = {
    'patient - on medication': LegacyRecord.Stage.ON_MEDICATION,
    'patient - stopped / lost contact': LegacyRecord.Stage.STOPPED,
    'consulted - not on our medication': LegacyRecord.Stage.CONSULTED_ELSEWHERE,
    'consulted': LegacyRecord.Stage.CONSULTED,
    'enquiry only': LegacyRecord.Stage.ENQUIRY,
}
# Zoho's "From?" as the screening's How did you hear about us? labels. Google is Search Results (James, 9 Dec 2026):
# nothing says it was a sponsored link. Others (poster, doctor referral, other) are kept as written.
HEARD_FROM = {'google': 'Google (Search Results)', 'ai overview': 'AI Overview', 'word of mouth': 'Word of Mouth',
              'facebook': 'Facebook', 'instagram': 'Instagram'}
TITLES = {'male': Patient.Title.MR, 'female': Patient.Title.MS}
NOTE_TYPES = {'zoom': ClinicalNote.NoteType.CONSULT, 'in person': ClinicalNote.NoteType.CONSULT,
              'phone': ClinicalNote.NoteType.PHONE, 'whatsapp': ClinicalNote.NoteType.PHONE}
PROVINCE_CODES = {**{code.casefold(): code for code, _ in PROVINCES}, **{name.casefold(): code for code, name in PROVINCES}}
ADDRESS_FIELDS = (('recipient', 'Recipient'), ('business', 'Business / complex'), ('street', 'Street'),
                  ('suburb', 'Suburb'), ('city', 'City / town'), ('province', 'Province'),
                  ('postal_code', 'Postal code'))
REVIEW_COLUMNS = ('Legacy ref', 'Patient', 'Legacy stage', 'Why it needs a look', 'Address as entered',
                  'Alternate address (Zoho)') + tuple(label for _, label in ADDRESS_FIELDS) + ('Contact number',)

# Why someone was left out, as the summary lists them.
SKIP_TEST = 'Test row'
SKIP_ENQUIRY = 'No consult note, background or lab results (enquiry only)'
SKIP_REVIEW = 'Still Needs review in the workbook'
SKIP_UNCHECKED = 'Not checked by the practice yet (Checked? is blank)'
SKIP_CORRECTION = 'Marked Needs correction by the practice'
CHECKED = 'Checked?'
SKIP_IMPORTED = 'Already imported'
SKIP_IN_APP = 'Already a patient in the app'

# Zoho's initials for the clinicians who work in the app (James, 9 Dec 2026). A patient's Last clinician becomes their
# Prescribing doctor when that person is an active clinician here, found by surname and first initial (how the initials
# are made), so the import does nothing for them where they don't exist, as locally. Other initials in Zoho (KDG, NJ,
# SM, RPHS, RHS) aren't mapped: those patients have none until a Super Admin chooses one or a doctor writes their
# prescription (care.patient_assignment), and until then only Super Admins open their records.
CLINICIANS = {'JC': 'Joshua Czech', 'JB': 'James Beningfield', 'AVN': 'Anli van Niekerk'}  # As named on live.


# Reading the workbook

def text(value):
    """One line of text, single-spaced."""
    return ' '.join(str(value).split()) if value is not None else ''


def body_text(value):
    """Text kept as its lines, each tidied, without empty lines at either end."""
    if value is None:
        return ''
    return '\n'.join(' '.join(line.split()) for line in str(value).strip().splitlines()).strip()


def day(value):
    """A date written YYYY-MM-DD, or None when there's none. One that can't be (such as month 13) stops that person
    coming in, listed with why, and the rest go on."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', text(value)[:10])
    if not match:
        return None
    try:
        return date(*map(int, match.groups()))
    except ValueError:
        raise ValidationError(f'“{text(value)[:10]}” isn’t a real date. Correct it in the workbook.') from None


def number(value):
    try:
        return Decimal(str(value).replace(',', '.')).quantize(Decimal('0.1')) if text(value) else None
    except (InvalidOperation, ValueError):
        return None


def key(value):
    return text(value).replace('–', '-').replace('—', '-').casefold()


def _rows(sheet):
    """The sheet's rows as dicts, from the row holding 'Legacy ref' (the Patients sheet has a band of groups above)."""
    header = None
    for values in sheet.iter_rows(values_only=True):
        if header is None:
            if 'Legacy ref' in [text(value) for value in values]:
                header = [text(value) for value in values]
            continue
        row = dict(zip(header, values))
        if text(row.get('Legacy ref')):
            yield row


def read_workbook(path):
    """(people, consult log entries by Legacy ref) from the cleaned workbook."""
    from openpyxl import load_workbook

    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except (OSError, ValueError, KeyError) as error:
        raise ValidationError(f'That workbook can’t be opened: {error}') from None
    missing = [name for name in (PATIENTS_SHEET, LOG_SHEET) if name not in book.sheetnames]
    if missing:
        raise ValidationError(f'The workbook has no {" or ".join(missing)} sheet.')
    people = list(_rows(book[PATIENTS_SHEET]))
    log = defaultdict(list)
    for entry in _rows(book[LOG_SHEET]):
        log[text(entry['Legacy ref'])].append(entry)
    book.close()
    return people, log


# Choosing who comes in

@dataclass
class Selection:
    people: list = field(default_factory=list)
    skipped: dict = field(default_factory=lambda: defaultdict(list))


def imported_refs(company):
    return set(LegacyRecord.objects.for_company(company).values_list('legacy_ref', flat=True))


def became_patient(person, log):
    """A consult note, a Background or Lab results: more than the questionnaire (Dr Czech, 9 Dec 2026)."""
    ref = text(person['Legacy ref'])
    return bool(log.get(ref) or body_text(person.get('Background')) or body_text(person.get('Lab results')))


def select_people(people, log, *, refs=(), limit=None, imported=frozenset(), include_unchecked=False):
    """Who became a patient and is ready (and, in a file the practice checks, was checked Correct), in Legacy ref
    order; and who is left out and why. Those already brought in don't count towards the limit, so each run with
    --limit takes the next batch."""
    selection = Selection()
    wanted = {ref.strip().upper() for ref in refs if ref.strip()}
    checking = bool(people) and CHECKED in people[0]
    for person in sorted(people, key=lambda row: text(row['Legacy ref'])):
        ref = text(person['Legacy ref'])
        if wanted and ref.upper() not in wanted:
            continue
        status = key(person.get('Import status'))
        if ref in imported:
            selection.skipped[SKIP_IMPORTED].append(ref)
        elif status.startswith('exclude'):
            selection.skipped[SKIP_TEST].append(ref)
        elif not became_patient(person, log):
            selection.skipped[SKIP_ENQUIRY].append(ref)
        elif checking and key(person.get(CHECKED)).startswith('needs'):
            selection.skipped[SKIP_CORRECTION].append(ref)
        elif checking and not key(person.get(CHECKED)).startswith('correct') and not include_unchecked:
            selection.skipped[SKIP_UNCHECKED].append(ref)
        elif status != READY.casefold():
            selection.skipped[SKIP_REVIEW].append(ref)
        else:
            selection.people.append(person)
    if limit:
        selection.people = selection.people[:limit]
    return selection


# Bringing people in

@dataclass
class ImportResult:
    imported: list = field(default_factory=list)  # (ref, stage)
    notes: int = 0
    weights: int = 0
    addresses: int = 0
    address_review: list = field(default_factory=list)  # rows for the review sheet
    skipped: dict = field(default_factory=lambda: defaultdict(list))
    failed: list = field(default_factory=list)  # (ref, why)
    warnings: list = field(default_factory=list)  # (ref, what)
    odd_dates: list = field(default_factory=list)  # (ref, date)
    doctors: dict = field(default_factory=dict)  # initials: DoctorMatch
    last_clinicians: Counter = field(default_factory=Counter)  # Zoho's Last clinician of each person brought in


@dataclass
class DoctorMatch:
    name: str
    user: object = None
    problem: str = ''


def legacy_doctors(company):
    """Who each of CLINICIANS' initials is in the app: the one active clinician in the practice with that surname and
    first initial, or nobody (and why) when there is none or more than one."""
    matches = {}
    for initials, name in CLINICIANS.items():
        first, surname = name.split(' ', 1)
        found = list(active_doctors(company).filter(last_name__iexact=surname, first_name__istartswith=first[0])[:2])
        problem = ('' if len(found) == 1 else 'isn’t an active clinician in the app' if not found
                   else 'matches more than one clinician in the app')
        matches[initials] = DoctorMatch(name, found[0] if len(found) == 1 else None, problem)
    return matches


def _last_clinician(person, doctors):
    """Zoho's Last clinician (initials), and who they are in the app, if anyone."""
    initials = text(person.get('Last clinician')).upper()
    match = doctors.get(initials)
    return initials, match.user if match else None


def _record_doctor(company, patient, doctor, initials, actor):
    """The history row and audit entry that come with a Prescribing doctor (as checkout's), saying it came from Zoho."""
    record_clinician_history(patient, doctor)
    record_audit(company=company, actor=actor, patient=patient, action='patient.doctor_assigned', target=patient,
                 metadata={'previous_doctor_id': None, 'doctor_id': doctor.pk, 'source': 'legacy_import',
                           'zoho_initials': initials})


def legacy_tag(company):
    tag = RecordTag.objects.for_company(company).filter(name__iexact=TAG).first()
    return tag or RecordTag.objects.create(company=company, name=TAG)


def _already_in_app(company, person):
    """A patient who signed up in the app (or was brought in already) with the same ID number or email."""
    id_number = text(person.get('ID / passport number'))
    if id_number and Patient.objects.filter(company=company, id_number=id_number).exists():
        return 'same ID number'
    email = text(person.get('Email'))
    if email and Patient.objects.filter(company=company, user__email__iexact=email).exists():
        return 'same email'
    return ''


def _phone(person):
    return text(person.get('Mobile (local)')) or text(person.get('Mobile (+27)'))


def _answer(person, question, column):
    """A Yes/No clinical field: its text, or nothing when Zoho had no answer."""
    return '' if key(person.get(question)) in ('', 'not recorded') else body_text(person.get(column))


def _heard_from(value):
    parts = [part.strip() for part in text(value).split(',') if part.strip()]
    return ', '.join(HEARD_FROM.get(part.casefold(), part) for part in parts)[:200]


def _address_values(person):
    values = {name: text(person.get(column)) for name, column in ADDRESS_FIELDS}
    values['province'] = PROVINCE_CODES.get(values['province'].casefold(), values['province'])
    values['phone'] = _phone(person)
    return values


def _review_row(person, reason, values=None):
    values = values or _address_values(person)
    return {'Legacy ref': text(person['Legacy ref']), 'Patient': f'{text(person.get("First name"))} {text(person.get("Last name"))}',
            'Legacy stage': text(person.get('Legacy stage')), 'Why it needs a look': reason,
            'Address as entered': body_text(person.get('Address as entered')),
            'Alternate address (Zoho)': body_text(person.get('Alternate address (Zoho)')),
            **{label: values[name] for name, label in ADDRESS_FIELDS}, 'Contact number': values['phone']}


def _moment(on, step=0):
    """Midday on that day, plus or minus a few minutes, so the notes of one day keep their order."""
    return datetime.combine(on, time(12), tzinfo=LOCAL) + timedelta(minutes=step)


def _notes(person, entries, today, result):
    """(note type, body, when) for each note: Background, Lab results and undated entries first (before the first
    dated consult), then each dated entry on its day."""
    ref = text(person['Legacy ref'])
    dated, undated = [], []
    for entry in entries:
        note = body_text(entry.get('Note'))
        if not note:
            continue
        on = day(entry.get('Date'))
        channel = text(entry.get('Channel'))
        heading = ' · '.join(part for part in (text(entry.get('Clinician')).upper(), channel,
                                               '' if on else 'Undated in Zoho') if part)
        kind = NOTE_TYPES.get(channel.casefold(), ClinicalNote.NoteType.GENERAL)
        (dated if on else undated).append((on, kind, f'{heading}\n{note}' if heading else note))
        if on and not FIRST_EXPECTED <= on <= today:
            result.odd_dates.append((ref, on))
    dated.sort(key=lambda item: item[0])
    notes, per_day = [], defaultdict(int)
    for on, kind, body in dated:
        notes.append((kind, body, _moment(on, per_day[on])))
        per_day[on] += 1
    first = dated[0][0] if dated else day(person.get('First consult'))
    before = [(ClinicalNote.NoteType.GENERAL, f'Background\n{body_text(person.get("Background"))}'),
              (ClinicalNote.NoteType.GENERAL, f'Lab results\n{body_text(person.get("Lab results"))}')]
    before = [note for note, column in zip(before, ('Background', 'Lab results')) if body_text(person.get(column))]
    before += [(kind, body) for _, kind, body in undated]
    anchor = _moment(first) if first else timezone.now().astimezone(LOCAL).replace(second=0, microsecond=0)
    for position, (kind, body) in enumerate(before):
        notes.append((kind, body, anchor - timedelta(minutes=len(before) - position)))
    return notes


def _summary(company, patient, person, ref, result):
    values = {'height_cm': number(person.get('Height (cm)')), 'start_weight_kg': number(person.get('Start weight (kg)')),
              'goal_weight_kg': number(person.get('Goal weight (kg)'))}
    limits = {'height_cm': (80, 260), 'start_weight_kg': (30, 350), 'goal_weight_kg': (40, 250)}
    for name, (low, high) in limits.items():
        if values[name] is not None and not low <= values[name] <= high:
            result.warnings.append((ref, f'{name.replace("_", " ")} {values[name]} left out (outside {low}–{high})'))
            values[name] = None
    planned = _answer(person, 'Planned surgery?', 'Planned surgeries') if key(person.get('Planned surgery?')) == 'yes' else ''
    summary = PatientClinicalSummary(
        company=company, patient=patient, **values,
        medical_history=_answer(person, 'Medical / surgical history?', 'Medical & surgical history'),
        surgical_history=f'Planned: {planned}' if planned else '',
        allergies=_answer(person, 'Allergies?', 'Allergies'),
        chronic_medication=_answer(person, 'Chronic medication?', 'Chronic medication'))
    summary.full_clean()
    summary.save()
    return values['start_weight_kg']


def _bring_in(company, person, entries, tag, today, result, actor):
    ref = text(person['Legacy ref'])
    longest = LegacyRecord._meta.get_field('legacy_ref').max_length
    if len(ref) > longest:
        raise ValidationError(f'The Legacy ref is longer than {longest} characters.')
    stage = STAGES.get(key(person.get('Legacy stage')))
    if stage is None:
        raise ValidationError(f'Legacy stage “{text(person.get("Legacy stage"))}” isn’t one the import knows.')
    initials, doctor = _last_clinician(person, result.doctors)
    patient = Patient(
        company=company, is_legacy=True, medical_record_number=ref, assigned_doctor=doctor,
        first_name=text(person.get('First name')),
        last_name=text(person.get('Last name')), title=TITLES.get(key(person.get('Sex')), ''),
        date_of_birth=day(person.get('Date of birth')), id_number=text(person.get('ID / passport number')),
        phone=_phone(person), contact_email=text(person.get('Email')).lower())
    patient.full_clean()
    patient.save()
    if doctor is not None:
        _record_doctor(company, patient, doctor, initials, actor)
    dated = sorted(on for on in (day(entry.get('Date')) for entry in entries) if on)
    first_consult = day(person.get('First consult')) or (dated[0] if dated else None)
    LegacyRecord.objects.create(
        company=company, patient=patient, legacy_ref=ref, stage=stage,
        meds_from_us=text(person.get('Meds from us?'))[:20], heard_from=_heard_from(person.get('Heard about us')),
        sex=text(person.get('Sex'))[:10], other_numbers=text(person.get('Other numbers'))[:200],
        clinicians=text(person.get('Clinicians'))[:100], consult_entries=len(entries),
        first_consult_on=first_consult, last_consult_on=day(person.get('Last consult')) or (dated[-1] if dated else None),
        address_check=text(person.get('Address check'))[:30], address_as_entered=body_text(person.get('Address as entered')),
        alternate_address=body_text(person.get('Alternate address (Zoho)')), flags=text(person.get('Flags'))[:500],
        zoho_rows=text(person.get('Zoho rows'))[:500])
    start_weight = _summary(company, patient, person, ref, result)
    if start_weight is not None and first_consult:
        WeightEntry.objects.create(company=company, patient=patient, recorded_on=first_consult, weight_kg=start_weight,
                                   note=START_WEIGHT_NOTE)
        result.weights += 1
    # The address: saved when it was split cleanly and is complete; otherwise on the review sheet for Dr Czech.
    values = _address_values(person)
    check = key(person.get('Address check'))
    if check.startswith('parsed'):
        try:
            DeliveryAddress.objects.create(company=company, patient=patient, **clean_address(values))
            result.addresses += 1
        except ValidationError as error:
            result.address_review.append(_review_row(person, f'Not saved: {" ".join(error.messages)}', values))
    elif check.startswith('partial'):
        result.address_review.append(_review_row(person, 'Only partly split from Zoho', values))
    elif stage == LegacyRecord.Stage.ON_MEDICATION:
        result.address_review.append(_review_row(person, 'On medication, no address in Zoho', values))
    # The notes, dated after saving: created_at is set when a row is first written.
    notes = _notes(person, entries, today, result)
    made = ClinicalNote.objects.bulk_create([
        ClinicalNote(company=company, patient=patient, note_type=kind, body=body) for kind, body, _ in notes])
    for note, (_, _, when) in zip(made, notes):
        note.created_at = when
    ClinicalNote.objects.bulk_update(made, ['created_at'])
    ClinicalNoteTagAssignment.objects.bulk_create([
        ClinicalNoteTagAssignment(company=company, note=note, tag=tag) for note in made])
    result.notes += len(made)
    record_audit(company=company, actor=actor, patient=patient, action='patient.legacy_imported', target=patient,
                 metadata={'legacy_ref': ref, 'notes': len(made)})
    result.imported.append((ref, stage))
    result.last_clinicians[initials] += 1


def import_people(company, people, log, *, actor=None, today=None):
    """Bring the chosen people in. Each one is all or nothing: a person who can't be saved is listed and the rest go
    on. The caller decides whether to keep it (see the command's dry run)."""
    today = today or timezone.localdate()
    result = ImportResult(doctors=legacy_doctors(company))
    tag = legacy_tag(company)
    for person in people:
        ref = text(person['Legacy ref'])
        if (LegacyRecord.objects.filter(company=company, legacy_ref=ref).exists()
                or Patient.objects.filter(company=company, medical_record_number=ref).exists()):
            result.skipped[SKIP_IMPORTED].append(ref)
            continue
        clash = _already_in_app(company, person)
        if clash:
            result.skipped[SKIP_IN_APP].append(f'{ref} ({clash})')
            continue
        try:
            with transaction.atomic():
                _bring_in(company, person, log.get(ref, []), tag, today, result, actor)
        except (ValidationError, IntegrityError, DataError) as error:  # DataError: a value too long for its column.
            messages = error.messages if isinstance(error, ValidationError) else [str(error)]
            result.failed.append((ref, ' '.join(messages)))
    return result


@dataclass
class DoctorResult:
    doctors: dict = field(default_factory=dict)  # initials: DoctorMatch
    last_clinicians: Counter = field(default_factory=Counter)  # of the patients who had no Prescribing doctor
    skipped: dict = field(default_factory=lambda: defaultdict(list))


def assign_legacy_doctors(company, people, *, actor=None):
    """Give the workbook's patients already brought in their Prescribing doctor from Zoho's Last clinician, as the
    import now does: for those brought in before it did, or before that clinician was in the app. A patient who has
    one by now keeps them."""
    result = DoctorResult(doctors=legacy_doctors(company))
    records = {record.legacy_ref: record for record in LegacyRecord.objects.for_company(company).filter(
        legacy_ref__in=[text(person['Legacy ref']) for person in people]).select_related('patient')}
    for person in people:
        ref = text(person['Legacy ref'])
        record = records.get(ref)
        if record is None:
            result.skipped['Not imported yet'].append(ref)
            continue
        if record.patient.assigned_doctor_id:
            result.skipped['Already has a Prescribing doctor'].append(ref)
            continue
        initials, doctor = _last_clinician(person, result.doctors)
        result.last_clinicians[initials] += 1
        if doctor is not None:
            with transaction.atomic():
                patient = Patient.objects.select_for_update().get(pk=record.patient_id)
                if patient.assigned_doctor_id is None:
                    patient.assigned_doctor = doctor
                    patient.save(update_fields=('assigned_doctor', 'updated_at'))
                    _record_doctor(company, patient, doctor, initials, actor)
    return result


# Addresses for Dr Czech to review, and bringing them in once reviewed

def write_address_review(rows, path):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    book = Workbook()
    sheet = book.active
    sheet.title = REVIEW_SHEET
    sheet.append(REVIEW_COLUMNS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    editable = PatternFill('solid', fgColor='FFF4CC')
    for row in rows:
        sheet.append([row.get(column, '') for column in REVIEW_COLUMNS])
        for cell in sheet[sheet.max_row][6:]:
            cell.fill = editable
    widths = (11, 24, 26, 34, 48, 40, 22, 22, 36, 22, 18, 9, 11, 15)
    for column, width in zip('ABCDEFGHIJKLMN', widths):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'C2'
    book.save(path)


@dataclass
class AddressResult:
    saved: list = field(default_factory=list)
    skipped: dict = field(default_factory=lambda: defaultdict(list))


def import_reviewed_addresses(company, path, *, actor=None):
    """Save the addresses Dr Czech completed on the review sheet, for legacy patients who have none yet. A row still
    missing a part is listed and left out; a patient who has an address by now keeps it."""
    from openpyxl import load_workbook

    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except (OSError, ValueError, KeyError) as error:
        raise ValidationError(f'That workbook can’t be opened: {error}') from None
    sheet = book[REVIEW_SHEET] if REVIEW_SHEET in book.sheetnames else book.worksheets[0]
    result = AddressResult()
    for row in _rows(sheet):
        ref = text(row['Legacy ref'])
        record = LegacyRecord.objects.for_company(company).filter(legacy_ref=ref).select_related('patient').first()
        if record is None:
            result.skipped['Not imported yet'].append(ref)
            continue
        if DeliveryAddress.objects.filter(company=company, patient=record.patient).exists():
            result.skipped['Already has an address'].append(ref)
            continue
        values = {name: text(row.get(column)) for name, column in ADDRESS_FIELDS}
        values['province'] = PROVINCE_CODES.get(values['province'].casefold(), values['province'])
        values['phone'] = text(row.get('Contact number')) or record.patient.phone
        try:
            with transaction.atomic():
                address = DeliveryAddress.objects.create(company=company, patient=record.patient, **clean_address(values))
                record_audit(company=company, actor=actor, patient=record.patient, action='delivery_address.saved',
                             target=address, metadata={'created': True, 'legacy_review': True})
            result.saved.append(ref)
        except ValidationError as error:
            result.skipped[' '.join(error.messages)].append(ref)
    book.close()
    return result
