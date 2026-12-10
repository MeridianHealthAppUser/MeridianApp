"""A clean slate for go-live (James, 5 Dec 2026): every test record goes, and one account stays, the practice's Super
Admin. On the live database that is drjczech@meridianhealth.co.za, the default; a local or demo database names its own
with --keep (the demo seeders' Super Admin is joshua.czech@meridianhealth.co.za). Run with `manage.py
reset_for_go_live` (a dry run, the default) and then `manage.py reset_for_go_live --dry-run=false`.

Removed: every other user (doctors, practice admins, patients' logins) with their memberships and invites; every
patient and lead with everything about them (screenings, consents, prescriptions, subscriptions, invoices, payments,
appointments, notes, tasks, blood tests, files, messages, emails sent); the medicine catalogue and starting plans,
suppliers, purchase orders and stock; pharmacy orders and shipments; payouts and activity reports; demo-data records;
sessions and the admin log; and any practice other than this deployment's (SINGLE_PRACTICE_SLUG).

Kept (James, 5 Dec 2026): Josh's account, his Super Admin membership and his own calendar (working hours, time off,
special days); the practice and its setup (practice settings, screening questions and BMI rules, the Terms and
Conditions and Privacy Policy, email journeys, review rules, record labels); and Insights' history (the figures from
before the app, and the notes on its charts).

The change log is append-only (the signed proposal's Section 3.3; care migration 0072). Its entries are all about test
records, so the reset removes them too (James, 5 Dec 2026), through the same database switch the demo-data clear uses,
and writes one new entry recording the reset. The stored objects of the removed patient files are deleted from
storage once the database changes have committed.

Every model is listed below as removed, kept or partly kept. A model added later stops the reset until someone lists
it, so nothing new is removed or left behind by default. The reset runs in one transaction and checks its own result
before committing. A dry run rehearses it the same way and rolls it back, so it proves the deletes will succeed.
"""
from collections import defaultdict
from dataclasses import dataclass, field

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, models, transaction

# The live database's Super Admin (James, 5 Dec 2026).
KEEP_EMAIL = 'drjczech@meridianhealth.co.za'
ACTION = 'go_live.reset'

USER = 'accounts.user'
COMPANY = 'practices.company'
MEMBERSHIP = 'practices.companymembership'
CHANGE_LOG = 'care.auditevent'

# Removed in full, in the groups the dry run lists them under.
REMOVED = {
    'Staff, logins and invites': ('care.companyinvite', 'sessions.session', 'admin.logentry'),
    'Patients and leads': (
        'practices.patient', 'care.lead', 'care.screeningquestionnaire', 'care.consentrecord', 'care.callbackrequest',
        'care.helprequest', 'care.administrativefollowup', 'care.patientcommunicationpreference', 'care.deliveryaddress',
        'care.clinicianassignment', 'care.patientevent', 'care.patientdatarequest', 'care.patientdatarequestreply',
        'care.patientmedicalprofile', 'care.patientmedicalprofilerevision', 'care.patientclinicalsummary',
        'care.patientsummaryedit', 'care.weightentry', 'care.legacyrecord',
    ),
    'Prescriptions and clinical records': (
        'care.treatmentauthorization', 'care.authorizationreviewreminder', 'care.clinicalencounter', 'care.clinicalnote',
        'care.clinicaltask', 'care.tasktagassignment', 'care.clinicalnotetagassignment', 'care.labrequest',
        'care.labresult', 'care.bloodresult', 'care.pathcarerequestform', 'care.patientfile', 'care.compoundingrecord',
    ),
    'Appointments and calls': (
        'care.appointment', 'care.appointmentproposal', 'care.latefollowupchange', 'care.appointmentstartreminder',
        'care.availabilityslot', 'video.callsession', 'video.callparticipant',
    ),
    'Messages and emails sent': (
        'care.messagethread', 'care.messagethreadparticipant', 'care.patientmessage', 'care.teamthread',
        'care.teamthreadmember', 'care.teammessage', 'care.emaildelivery',
    ),
    'Subscriptions, billing and payouts': (
        'care.patientsubscription', 'care.subscriptiondiscount', 'care.subscriptioncycle', 'care.invoice',
        'care.invoiceline', 'care.payment', 'care.consultcheckout', 'care.debitmandate', 'care.payoutrun',
        'care.doctorpayoutline', 'care.doctoractivitystatement', 'care.activityreport',
    ),
    'Catalogue, suppliers and stock': (
        'care.medicationproduct', 'care.medicationdose', 'care.dosepricechange', 'care.startingplan',
        'care.startingplanstep', 'care.supplier', 'care.supplierproduct', 'care.purchaseorder', 'care.purchaseorderitem',
        'care.stockmovement', 'care.pharmacyorder', 'care.pharmacyorderitem',
    ),
    'Shipping': ('care.shipment', 'care.shipmentitem'),
    'Demo data records': ('practices.demodataset',),
}
# The practice's setup, Insights' history and the dispatch list from before the app: this practice's rows are kept,
# any other practice's go.
SETUP = (
    'care.practicesettings', 'care.consentdocument', 'care.screeningformversion', 'care.screeningquestion',
    'care.reviewrule', 'care.emailjourney', 'care.recordtag', 'care.insightfigure', 'care.insightnote',
    'care.earlierdispatchlist',
)
# A clinician's own calendar: Josh's in this practice is kept, everyone else's goes.
CALENDAR = ('care.doctorworkingpattern', 'care.doctortimeoff', 'care.doctorspecialday')
# Django's own tables, which describe the app rather than hold its data.
FRAMEWORK = ('auth.permission', 'auth.group', 'contenttypes.contenttype')

# Where the partly kept models are listed.
PARTLY_KEPT_GROUPS = {
    USER: 'Staff, logins and invites', MEMBERSHIP: 'Staff, logins and invites',
    **{label: 'Appointments and calls' for label in CALENDAR},
    COMPANY: 'Other practices', **{label: 'Other practices' for label in SETUP},
}


class ResetRefused(Exception):
    """The reset can't go ahead safely. Nothing was changed."""


def _listed():
    labels = [label for group in REMOVED.values() for label in group]
    labels += [*SETUP, *CALENDAR, *FRAMEWORK, USER, COMPANY, MEMBERSHIP, CHANGE_LOG]
    duplicates = sorted({label for label in labels if labels.count(label) > 1})
    if duplicates:
        raise ResetRefused(f'Listed twice in care.go_live_reset: {", ".join(duplicates)}.')
    return set(labels)


def check_every_model_is_listed():
    present = {model._meta.label_lower for model in apps.get_models()}
    listed = _listed()
    unknown, gone = sorted(present - listed), sorted(listed - present)
    if unknown:
        raise ResetRefused('These tables are not listed in care.go_live_reset as removed or kept, so nothing was '
                           f'changed: {", ".join(unknown)}.')
    if gone:
        raise ResetRefused(f'care.go_live_reset lists tables that no longer exist: {", ".join(gone)}.')


def removed_rows(label, keeper, company):
    """The rows of one model that the reset removes."""
    rows = apps.get_model(label)._base_manager.all()
    if label == USER:
        return rows.exclude(pk=keeper.pk)
    if label == COMPANY:
        return rows.exclude(pk=company.pk)
    if label == MEMBERSHIP:
        return rows.exclude(user=keeper, company=company)
    if label in CALENDAR:
        return rows.exclude(clinician=keeper, company=company)
    if label in SETUP:
        return rows.exclude(company=company)
    if label in FRAMEWORK:
        return rows.none()
    return rows


def kept_rows(label, keeper, company):
    model = apps.get_model(label)
    return model._base_manager.exclude(pk__in=removed_rows(label, keeper, company).values('pk'))


@dataclass
class ResetPlan:
    keeper: object
    company: object
    removing: dict = field(default_factory=dict)      # label -> rows
    keeping: dict = field(default_factory=dict)       # label -> rows, for the kept and partly kept models
    cleared: list = field(default_factory=list)       # (label, field name, rows) on kept rows whose link goes
    change_log_entries: int = 0
    file_keys: list = field(default_factory=list)
    order: list = field(default_factory=list)         # labels, deleted in this order
    loops: list = field(default_factory=list)         # (label, field name) emptied first to break a loop

    def groups(self):
        """{group: [(label, rows)]} for the rows being removed, in the order the groups are listed."""
        grouped = defaultdict(list)
        for group, labels in REMOVED.items():
            grouped[group] = [(label, self.removing.get(label, 0)) for label in labels]
        for label, group in PARTLY_KEPT_GROUPS.items():
            grouped[group].append((label, self.removing.get(label, 0)))
        return grouped

    @property
    def total(self):
        return sum(self.removing.values())


def find_keeper(email=KEEP_EMAIL):
    if getattr(settings, 'MULTI_PRACTICE_ENABLED', False):
        raise ResetRefused('This deployment serves several practices (MULTI_PRACTICE_ENABLED). The go-live reset is for '
                           'a single-practice deployment. Nothing was changed.')
    from practices.models import Company, CompanyMembership
    company = Company.objects.filter(slug=settings.SINGLE_PRACTICE_SLUG).first()
    if company is None:
        raise ResetRefused(f'There is no practice "{settings.SINGLE_PRACTICE_SLUG}" (SINGLE_PRACTICE_SLUG). Nothing was changed.')
    users = list(get_user_model()._base_manager.filter(email__iexact=email))
    if len(users) != 1:
        raise ResetRefused(f'Expected exactly one account for {email}, found {len(users)}. Nothing was changed.')
    keeper = users[0]
    if not keeper.is_active:
        raise ResetRefused(f'{email} is not an active account. Nothing was changed.')
    if not CompanyMembership.objects.filter(user=keeper, company=company, is_active=True,
                                            role=CompanyMembership.Role.SUPER_ADMIN).exists():
        raise ResetRefused(f'{email} is not an active Super Admin of {company.name}. Nothing was changed.')
    return keeper, company


def _deletion_order(labels):
    """Children before the rows they point at, so PROTECT links stay enforced. A loop of links (a record pointing at
    one like it, or two models pointing at each other) is broken by emptying a nullable link first; a loop that can't
    be broken that way stops the reset."""
    graph = {label: set() for label in labels}  # label -> labels it points at
    links = defaultdict(list)                   # (from, to) -> [field]
    for label in labels:
        for model_field in apps.get_model(label)._meta.concrete_fields:
            if not model_field.is_relation:
                continue
            target = model_field.remote_field.model._meta.label_lower
            if target in graph:
                graph[label].add(target)
                links[(label, target)].append(model_field)
    loops = []
    for component in _strongly_connected(graph):
        members = set(component)
        looped = len(members) > 1 or component[0] in graph[component[0]]
        if not looped:
            continue
        for source in members:
            for target in set(graph[source]) & members:
                for model_field in links[(source, target)]:
                    if not model_field.null:
                        raise ResetRefused(f'{source}.{model_field.name} links {source} and {target} in a loop that '
                                           'cannot be broken. Nothing was changed.')
                    loops.append((source, model_field.name))
                graph[source].discard(target)
    # Whatever nothing points at any more can go.
    pointed_at = defaultdict(int)
    for source, targets in graph.items():
        for target in targets:
            pointed_at[target] += 1
    ready = sorted(label for label in labels if not pointed_at[label])
    order = []
    while ready:
        label = ready.pop(0)
        order.append(label)
        for target in sorted(graph[label]):
            pointed_at[target] -= 1
            if not pointed_at[target]:
                ready.append(target)
    if len(order) != len(labels):
        raise ResetRefused('The tables could not be put in a safe order to delete. Nothing was changed.')
    return order, loops


def _strongly_connected(graph):
    index, low, on_stack, stack, components, counter = {}, {}, set(), [], [], [0]

    def visit(node):
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for target in graph[node]:
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return components


def plan_reset(email=KEEP_EMAIL):
    check_every_model_is_listed()
    keeper, company = find_keeper(email)
    plan = ResetPlan(keeper=keeper, company=company)
    listed = _listed() - {CHANGE_LOG} - set(FRAMEWORK)
    for label in sorted(listed):
        plan.removing[label] = removed_rows(label, keeper, company).count()
    for label in (*SETUP, *CALENDAR, USER, COMPANY, MEMBERSHIP):
        plan.keeping[label] = kept_rows(label, keeper, company).count()
    # A kept row can't point at a removed one unless the link simply empties (SET_NULL).
    for label in plan.keeping:
        kept = kept_rows(label, keeper, company)
        for model_field in apps.get_model(label)._meta.concrete_fields:
            if not model_field.is_relation:
                continue
            target = model_field.remote_field.model._meta.label_lower
            if target not in plan.removing or not plan.removing[target]:
                continue
            rows = kept.filter(**{f'{model_field.name}__in': removed_rows(target, keeper, company).values('pk')}).count()
            if not rows:
                continue
            if model_field.remote_field.on_delete is not models.SET_NULL:
                raise ResetRefused(f'{rows} kept {label} row(s) point at {target} rows being removed '
                                   f'({model_field.name}). Nothing was changed.')
            plan.cleared.append((label, model_field.name, rows))
    from .models import PatientFile
    plan.change_log_entries = _count_change_log()
    plan.file_keys = list(PatientFile._base_manager.exclude(storage_key='').values_list('storage_key', flat=True))
    plan.order, plan.loops = _deletion_order([label for label, rows in plan.removing.items() if rows])
    return plan


def _count_change_log():
    from .models import AuditEvent
    table = connection.ops.quote_name(AuditEvent._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT COUNT(*) FROM {table}')
        return cursor.fetchone()[0]


def _clear_change_log():
    """Every change-log entry goes, with the reset's own entry written after (James, 5 Dec 2026). On Postgres the
    append-only trigger lets these deletes through only while meridian.demo_log_purge is on, for this transaction alone
    (care migration 0072); it is switched off again straight after."""
    from .models import AuditEvent
    table = connection.ops.quote_name(AuditEvent._meta.db_table)
    postgres = connection.vendor == 'postgresql'
    with connection.cursor() as cursor:
        if postgres:
            cursor.execute("SELECT set_config('meridian.demo_log_purge', 'on', true)")
        cursor.execute(f'DELETE FROM {table}')
        removed = cursor.rowcount
        if postgres:
            cursor.execute("SELECT set_config('meridian.demo_log_purge', 'off', true)")
    return removed


@dataclass
class ResetResult:
    removed: dict
    change_log_entries: int
    files_deleted: int = 0
    files_failed: int = 0
    committed: bool = False


def run_reset(plan, *, commit):
    """Remove everything the plan lists, in one transaction. Without commit it is rolled back at the end: a rehearsal
    that proves every delete succeeds and the result checks out. The stored file objects go only once a committed
    reset is in the database."""
    from .patient_files import get_storage
    from .services import record_audit
    keeper, company = plan.keeper, plan.company
    with transaction.atomic():
        # Look again inside the transaction: the plan must still be what was shown.
        fresh = plan_reset(keeper.email)
        if fresh.removing != plan.removing or fresh.keeping != plan.keeping:
            raise ResetRefused('The data changed since the plan was made. Run the dry run again. Nothing was changed.')
        log_entries = _clear_change_log()
        for label, field_name in plan.loops:
            removed_rows(label, keeper, company).exclude(**{f'{field_name}__isnull': True}).update(**{field_name: None})
        removed = {}
        for label in plan.order:
            removed_rows(label, keeper, company).delete()
            removed[label] = plan.removing[label]
        # The result, checked before it can commit.
        left = {label: removed_rows(label, keeper, company).count() for label in plan.removing}
        left = {label: rows for label, rows in left.items() if rows}
        if left:
            raise ResetRefused(f'Rows were left that should have gone ({left}). Nothing was changed.')
        kept = {label: kept_rows(label, keeper, company).count() for label in plan.keeping}
        if kept != plan.keeping:
            raise ResetRefused('Kept rows changed during the reset. Nothing was changed.')
        if _count_change_log():
            raise ResetRefused('The change log was not cleared. Nothing was changed.')
        record_audit(company=company, actor=None, action=ACTION, metadata={
            'kept_account': keeper.email, 'removed': {label: rows for label, rows in removed.items() if rows},
            'change_log_entries_removed': log_entries, 'stored_files': len(plan.file_keys),
            'run_by': 'manage.py reset_for_go_live',
        })
        result = ResetResult(removed=removed, change_log_entries=log_entries)
        if not commit:
            transaction.set_rollback(True)
            return result

        def delete_files():
            result.committed = True
            storage = get_storage()
            if storage is None:
                result.files_failed = len(plan.file_keys)
                return
            for key in plan.file_keys:
                try:
                    storage.delete(key)
                    result.files_deleted += 1
                except Exception:
                    result.files_failed += 1

        transaction.on_commit(delete_files)
    return result
