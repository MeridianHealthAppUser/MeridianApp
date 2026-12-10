"""Idempotent, realistic local data for the Meridian demonstration workspace."""

import hashlib
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from practices.models import Patient

from .models import (
    Appointment,
    ClinicalEncounter,
    ClinicalNote,
    ClinicalTask,
    ConsentDocument,
    ConsentRecord,
    DoctorPayoutLine,
    EmailDelivery,
    Invoice,
    InvoiceLine,
    LabRequest,
    Lead,
    MedicationDose,
    MedicationProduct,
    MessageThread,
    PatientEvent,
    PatientSubscription,
    PayoutRun,
    DeliveryAddress,
    PracticeSettings,
    ReviewRule,
    ScreeningQuestionnaire,
    Shipment,
    ShipmentItem,
    StartingPlan,
    StartingPlanStep,
    SubscriptionCycle,
    TreatmentAuthorization,
    WeightEntry,
)
from .journeys import default_journeys
from .parcels import schedule_parcels
from .screening import live_version
from .services import post_patient_message


def _event(*, company, patient, category, title, source):
    event, _ = PatientEvent.objects.get_or_create(
        company=company,
        patient=patient,
        source_type=source._meta.label_lower,
        source_id=str(source.pk),
        defaults={
            'category': category,
            'title': title,
            'detail': '',
            'occurred_at': timezone.now(),
            'is_patient_visible': True,
        },
    )
    return event


def _message(*, thread, sender, body):
    if not thread.messages.filter(sender=sender, body=body).exists():
        post_patient_message(thread=thread, sender=sender, body=body)


# (medicine, pen, its reference price, description): the pens the dispensary sends, named, as in the practice's
# catalogue, by how much medicine each holds. A Semaglutide pen holds four weekly doses (the 4.0 mg pen, four of 1 mg).
DEMO_PENS = (
    ('Semaglutide', '1.0 mg', '1995.00', 'Four weekly doses of 0.25 mg.'),
    ('Semaglutide', '2.0 mg', '1995.00', 'Semagard. Four weekly doses of 0.5 mg.'),
    ('Semaglutide', '4.0 mg', '3295.00', 'Four weekly doses of 1 mg.'),
    ('Semaglutide', '6.8 mg', '4295.00', 'Four weekly doses of 1.7 mg.'),
    ('Semaglutide', '9.6 mg', '4685.00', 'Four weekly doses of 2.4 mg.'),
    ('Tirzepatide', '5 mg', '3295.00', 'For the 2.5 mg start (a pen lasts two weeks) and 5 mg weekly (a pen a week).'),
    ('Tirzepatide', '10 mg', '3295.00', 'For 7.5 mg and 10 mg weekly.'),
    ('Tirzepatide', '15 mg', '3295.00', 'For 12.5 mg and 15 mg weekly, the highest dose.'),
)
# (medicine, pen, weekly mg, pens per parcel, sent every N weeks, price, billed every N weeks, tier).
# Semaglutide: one pen, sent and billed every 4 weeks.
# Tirzepatide (Dr Czech, Nov 2026): 2.5 mg for the first 4 weeks (2 × 5 mg pens), then 5 mg (4 × 5 mg pens every
# 4 weeks). On a plateau the doctor steps up, to at most 15 mg. 7.5 and 12.5 mg come as 4 pens every 5 weeks and are
# billed every 5 weeks; 4 × 15 mg every 5 weeks is 60 mg for 62.5 mg of 12.5 mg doses, as Dr Czech chose. Every
# Tirzepatide dose is R3295 for now, until the practice sets its prices.
DEMO_DOSES = (
    ('Semaglutide', '1.0 mg', '0.25', 1, 4, '1995.00', 4, 'standard'),
    ('Semaglutide', '2.0 mg', '0.5', 1, 4, '1995.00', 4, 'standard'),
    ('Semaglutide', '4.0 mg', '1', 1, 4, '3295.00', 4, 'standard'),
    ('Semaglutide', '6.8 mg', '1.7', 1, 4, '4295.00', 4, 'if_necessary'),
    ('Semaglutide', '9.6 mg', '2.4', 1, 4, '4685.00', 4, 'if_necessary'),
    ('Tirzepatide', '5 mg', '2.5', 2, 4, '3295.00', 4, 'standard'),
    ('Tirzepatide', '5 mg', '5', 4, 4, '3295.00', 4, 'standard'),
    ('Tirzepatide', '10 mg', '7.5', 4, 5, '3295.00', 5, 'step_up'),
    ('Tirzepatide', '10 mg', '10', 4, 4, '3295.00', 4, 'step_up'),
    ('Tirzepatide', '15 mg', '12.5', 4, 5, '3295.00', 5, 'step_up'),
    ('Tirzepatide', '15 mg', '15', 4, 4, '3295.00', 4, 'step_up'),
)
# (medicine, [(weekly mg, weeks)], then weekly mg): Semaglutide's 24-week cycle and Tirzepatide's start.
DEMO_PLANS = (
    ('Semaglutide', [('0.25', 4), ('0.5', 4)], '1'),
    ('Tirzepatide', [('2.5', 4)], '5'),
)
# Products earlier demos made that aren't pens, and the Semaglutide pens an earlier seed named by their weekly dose:
# hidden, with their doses.
OLD_DEMO_PRODUCTS = (('Semaglutide', '1 mg'), ('Semaglutide', '2 mg'), ('Semaglutide', '4 mg'), ('Tirzepatide', '2.5 mg'),
                     ('Semaglutide', '0.25 mg'), ('Semaglutide', '0.5 mg'), ('Semaglutide', '1.7 mg'),
                     ('Semaglutide', '2.4 mg'))


def seed_demo_catalogue(company):
    for name, strength in OLD_DEMO_PRODUCTS:
        for product in MedicationProduct.objects.filter(company=company, name=name, strength=strength):
            product.is_active = False
            product.save(update_fields=('is_active', 'updated_at'))
            product.doses.update(is_active=False)
    pens = {}
    for name, strength, price, description in DEMO_PENS:
        pens[name, strength], _ = MedicationProduct.objects.update_or_create(
            company=company, name=name, strength=strength, defaults={
                'description': description or 'Demo weight-management pen.',
                'category': MedicationProduct.Category.WEIGHT_MANAGEMENT, 'price': Decimal(price),
                'allowance': 'As prescribed', 'requires_authorisation': True, 'is_active': True,
            })
    doses = {}
    for name, strength, mg, pens_per_dispatch, dispatch_weeks, price, billing_weeks, tier in DEMO_DOSES:
        doses[name, Decimal(mg)], _ = MedicationDose.objects.update_or_create(
            company=company, pen=pens[name, strength], amount_mg=Decimal(mg), frequency=MedicationDose.Frequency.WEEKLY,
            defaults={'pens_per_dispatch': pens_per_dispatch, 'dispatch_weeks': dispatch_weeks,
                      'price': Decimal(price) if price else None, 'billing_weeks': billing_weeks, 'tier': tier,
                      'is_active': True})
    # A dose an earlier seed put on one of these pens (the 1.0 mg pen once sent 1 mg weekly) is no longer offered.
    seeded = [dose.pk for dose in doses.values()]
    MedicationDose.objects.filter(company=company, pen__in=pens.values()).exclude(pk__in=seeded).update(is_active=False)
    for medicine, steps, then in DEMO_PLANS:
        # The medicine's plan is the one that ends on it. A plan the practice already named keeps its name.
        plan = StartingPlan.objects.filter(company=company, then_dose__pen__name=medicine).order_by('pk').first() or StartingPlan(
            company=company)
        plan.name, plan.then_dose, plan.default_weeks, plan.is_active = (
            plan.name or f'{medicine} standard start', doses[medicine, Decimal(then)], 24, True)
        plan.save()
        plan.steps.all().delete()
        for position, (mg, weeks) in enumerate(steps, start=1):
            StartingPlanStep.objects.create(company=company, plan=plan, position=position, dose=doses[medicine, Decimal(mg)],
                                            weeks=weeks)
    return pens, doses


# Insights' Historical data for the demo practice (James, 26 Nov 2026): Dr Czech's monthly figures from before the
# app, as the Historical data dialog holds them. Each month: new bookings, then Google, AI overview, word of mouth,
# Facebook and Instagram; None is an empty cell (the app's own count is used).
DEMO_INSIGHT_FIGURES = {
    '2024-12': (7,),
    '2025-01': (22,), '2025-02': (11,), '2025-03': (16,), '2025-04': (11,), '2025-05': (33,), '2025-06': (37,),
    '2025-07': (20,),
    '2025-08': (13, 9, None, 4, None, None),
    '2025-09': (33, 26, None, 5, 3, 1),
    '2025-10': (41, 29, None, 10, 3, None),
    '2025-11': (65, 45, None, 18, 2, 1),
    '2025-12': (53, 42, None, 10, 3, 1),
    '2026-01': (64, 52, None, 8, 2, 2),
    '2026-02': (72, 55, None, 15, 1, 2),
    '2026-03': (63, 56, None, 6, None, 2),
    '2026-04': (103, 51, None, 30, 19, 17),
    '2026-05': (59, 45, None, 10, 5, 3),
    '2026-06': (60, 43, None, 14, 4, 1),
    '2026-07': (62, 48, None, 11, 2, 2),
    '2026-08': (47, 37, None, 9, None, 2),
    '2026-09': (54, 42, None, 14, 2, None),
    '2026-10': (54, 39, None, 15, None, None),
    '2026-11': (18, 13, None, 5, None, None),
}


def seed_insight_figures(company):
    """Insights' Historical data for a demo practice. A figure the practice already has for a month and measure is
    kept as it is, so seeding again never undoes one changed in the app. Returns how many were added."""
    from .models import InsightFigure

    metrics = (InsightFigure.Metric.NEW_BOOKINGS, InsightFigure.Metric.GOOGLE, InsightFigure.Metric.AI_OVERVIEW,
               InsightFigure.Metric.WORD_OF_MOUTH, InsightFigure.Metric.FACEBOOK, InsightFigure.Metric.INSTAGRAM)
    added = 0
    for month, values in DEMO_INSIGHT_FIGURES.items():
        year, number = (int(part) for part in month.split('-'))
        for metric, value in zip(metrics, values):
            if value is not None:
                added += InsightFigure.objects.get_or_create(
                    company=company, month=date(year, number, 1), metric=metric, defaults={'value': value})[1]
    return added


def seed_demo_care(*, meridian, orion, users, nadia):
    """Populate the explicitly supplied demo practices, without external integrations."""
    today = timezone.localdate()
    sam = users['sam.marchant@meridianhealth.co.za']
    joshua = users['joshua.czech@meridianhealth.co.za']
    appointment_start = (timezone.now() + timedelta(days=5)).replace(hour=10, minute=0, second=0, microsecond=0)
    encounter_time = (timezone.now() - timedelta(days=25)).replace(hour=10, minute=0, second=0, microsecond=0)

    for company in (meridian, orion):
        if company is None:
            continue
        PracticeSettings.objects.update_or_create(
            company=company,
            defaults={
                'initial_consult_fee': Decimal('630.00'),
                'review_interval_days': 180,
                'support_email': 'support@meridianhealth.co.za',
            },
        )
        service_document, _ = ConsentDocument.objects.update_or_create(
            company=company,
            kind=ConsentDocument.Kind.SERVICE,
            version='1',
            defaults={
                'title': 'Privacy Policy',
                'body': 'Demo versioned privacy policy.',
                'content_hash': 'demo-service-2026-09',
                'is_active': True,
            },
        )
        telehealth_document, _ = ConsentDocument.objects.update_or_create(
            company=company,
            kind=ConsentDocument.Kind.TELEHEALTH,
            version='1',
            defaults={
                'title': 'Terms and Conditions',
                'body': 'Demo versioned terms and conditions.',
                'content_hash': 'demo-telehealth-2026-09',
                'is_active': True,
            },
        )
        # Dr Czech's catalogue: the pens the dispensary sends, the doses doctors prescribe and the standard starts.
        pens, doses = seed_demo_catalogue(company)
        product, dose = pens['Semaglutide', '1.0 mg'], doses['Semaglutide', Decimal('0.25')]
        ReviewRule.objects.update_or_create(
            company=company,
            name='Six-month GLP-1 review',
            defaults={
                'product_category': MedicationProduct.Category.WEIGHT_MANAGEMENT,
                'review_interval_days': 180,
                'blood_tests_required': False,
                'is_active': True,
            },
        )

        if company == meridian:
            patient = nadia
        else:
            patient, _ = Patient.objects.update_or_create(
                company=company,
                user=nadia.user,
                defaults={
                    'first_name': 'Nadia',
                    'last_name': 'Mokoena',
                    'date_of_birth': today.replace(year=today.year - 34),
                    'id_number': '9001015009087',
                    'phone': '+27 82 555 0100',
                    'city': 'Cape Town',
                    'assigned_doctor': sam,
                    'medical_record_number': 'OMH-DEMO-001',
                    'is_active': True,
                },
            )

        Patient.objects.filter(pk=patient.pk).update(
            date_of_birth=today.replace(year=today.year - 34),
            phone='+27 82 555 0100',
            city='Cape Town',
            assigned_doctor=sam,
        )
        patient.refresh_from_db()
        # Where Nadia's parcels go, and the practice's journey emails (switched off) to rewrite and switch on.
        DeliveryAddress.objects.update_or_create(company=company, patient=patient, defaults={
            'street': '12 Kloof Street', 'suburb': 'Gardens', 'city': 'Cape Town', 'province': 'WC',
            'postal_code': '8001', 'phone': '+27 82 555 0100'})
        default_journeys(company)

        for document in (service_document, telehealth_document):
            ConsentRecord.objects.get_or_create(
                company=company,
                patient=patient,
                consent_type=document.kind,
                document_version=document.version,
                defaults={
                    'user': patient.user,
                    'document': document,
                    'document_title': document.title,
                    'document_text': document.body,
                    'document_hash': hashlib.sha256(document.body.encode('utf-8')).hexdigest(),
                    'accepted': True,
                    'accepted_at': timezone.now() - timedelta(days=32),
                    'source': 'demo-seed',
                },
            )

        # The prescription this seed wrote for Nadia (its instructions say so), even if an earlier seed put it on
        # another pen, so running the seed again never gives her a second one.
        authorization = TreatmentAuthorization.objects.filter(
            company=company, patient=patient, instructions='Demo prescription instructions.',
        ).order_by('-pk').first() or TreatmentAuthorization(company=company, patient=patient)
        for field, value in {
            'product': product,
            'dose': dose,
            'prescribed_by': sam,
            'max_dose': '0.25 mg weekly',
            'quantity_per_cycle': 1,
            'starts_on': today - timedelta(days=28),
            'expires_on': today + timedelta(days=150),
            'review_interval_days': 180,
            'status': TreatmentAuthorization.Status.ACTIVE,
            'instructions': 'Demo prescription instructions.',
        }.items():
            setattr(authorization, field, value)
        authorization.save()
        subscription, _ = PatientSubscription.objects.update_or_create(
            company=company,
            patient=patient,
            plan_name='Meridian medical weight management',
            defaults={
                'authorization': authorization,
                'status': PatientSubscription.Status.ACTIVE,
                'cycle_number': 2,
                'starts_on': today - timedelta(days=28),
                'next_debit_on': today + timedelta(days=8),
                'review_due_on': today + timedelta(days=150),
            },
        )
        cycle, _ = SubscriptionCycle.objects.update_or_create(
            company=company,
            subscription=subscription,
            cycle_number=2,
            defaults={
                'patient': patient,
                'starts_on': today,
                'due_on': today + timedelta(days=8),
                'amount': Decimal('1995.00'),
                'status': SubscriptionCycle.Status.PENDING,
                'idempotency_key': f'{company.slug}-demo-cycle-2',
            },
        )
        invoice, _ = Invoice.objects.update_or_create(
            company=company,
            invoice_number=f'{company.slug.upper()[:5]}-DEMO-002',
            defaults={
                'patient': patient,
                'subscription_cycle': cycle,
                'issued_on': today,
                'due_on': today + timedelta(days=8),
                'subtotal': Decimal('1995.00'),
                'total': Decimal('1995.00'),
                'status': Invoice.Status.ISSUED,
            },
        )
        InvoiceLine.objects.update_or_create(
            company=company,
            invoice=invoice,
            description='Monthly care subscription',
            defaults={'quantity': 1, 'unit_amount': Decimal('1995.00'), 'line_total': Decimal('1995.00')},
        )
        appointment, _ = Appointment.objects.update_or_create(
            company=company,
            patient=patient,
            starts_at=appointment_start,
            defaults={
                'clinician': sam,
                'appointment_type': Appointment.Type.FOLLOW_UP,
                'duration_minutes': 15,
                'status': Appointment.Status.BOOKED,
                'video_link': 'https://zoom.us/j/demo-meridian',
            },
        )
        encounter, _ = ClinicalEncounter.objects.update_or_create(
            company=company,
            patient=patient,
            clinician=sam,
            occurred_at=encounter_time,
            defaults={
                'status': ClinicalEncounter.Status.SIGNED,
                'occurred_at': encounter_time,
                'clinical_summary': 'Initial demo consult completed.',
                'signed_at': timezone.now() - timedelta(days=25),
                'signed_by': sam,
            },
        )
        if not ClinicalNote.objects.filter(company=company, patient=patient, body='Demo care-plan note.').exists():
            ClinicalNote.objects.create(
                company=company,
                patient=patient,
                author=sam,
                note_type=ClinicalNote.NoteType.CONSULT,
                body='Demo care-plan note.',
            )
        ClinicalTask.objects.update_or_create(
            company=company,
            patient=patient,
            title='Review weight check-in',
            defaults={
                'description': 'Review the latest patient-reported weight check-in.',
                'assigned_to': sam,
                'priority': ClinicalTask.Priority.NORMAL,
                'status': ClinicalTask.Status.OPEN,
                'due_at': timezone.now() + timedelta(days=2),
            },
        )
        LabRequest.objects.update_or_create(
            company=company,
            patient=patient,
            panel_name='Baseline wellness panel',
            defaults={
                'requested_by': sam,
                'requested_on': today - timedelta(days=25),
                'due_on': today + timedelta(days=10),
                'status': LabRequest.Status.REQUESTED,
            },
        )
        for offset, kg in ((28, '96.40'), (14, '94.80'), (0, '93.60')):
            WeightEntry.objects.update_or_create(
                company=company,
                patient=patient,
                recorded_on=today - timedelta(days=offset),
                defaults={'weight_kg': Decimal(kg), 'recorded_by': patient.user, 'note': 'Demo check-in'},
            )
        thread, _ = MessageThread.objects.get_or_create(
            company=company,
            patient=patient,
            subject='Your care plan',
            defaults={'opened_by': sam},
        )
        from .messaging import add_participant
        add_participant(thread, sam)
        _message(thread=thread, sender=sam, body='Welcome, your care plan is ready in your Meridian portal.')
        shipment, _ = Shipment.objects.update_or_create(
            company=company,
            patient=patient,
            cycle_number=2,
            defaults={
                'subscription': subscription,
                'authorization': authorization,
                'scheduled_for': today + timedelta(days=9),
                'status': Shipment.Status.READY,
            },
        )
        ShipmentItem.objects.update_or_create(
            company=company,
            shipment=shipment,
            product=product,
            defaults={'dose': '0.25 mg weekly', 'quantity': 1},
        )
        ShipmentItem.objects.filter(shipment=shipment).exclude(product=product).delete()  # An earlier seed's pen.
        # The rest of Nadia's prescription, drafted on the Weekly shipping list after this parcel.
        schedule_parcels(authorization)
        EmailDelivery.objects.get_or_create(
            company=company,
            kind='appointment_booked',
            patient=patient,
            recipient_email=patient.user.email,
            defaults={'subject': 'Your appointment is booked', 'sent_at': timezone.now() - timedelta(days=1), 'status': 'sent'},
        )
        _event(company=company, patient=patient, category=PatientEvent.Category.APPOINTMENT, title='Follow-up booked', source=appointment)
        _event(company=company, patient=patient, category=PatientEvent.Category.MEDICATION, title='Treatment approved', source=authorization)
        _event(company=company, patient=patient, category=PatientEvent.Category.DELIVERY, title='Next delivery prepared', source=shipment)

    lead, _ = Lead.objects.get_or_create(
        company=meridian,
        email='prospect@example.co.za',
        defaults={
            'first_name': 'Tumi',
            'last_name': 'Dlamini',
            'phone': '+27 82 555 0199',
            'bmi': Decimal('31.20'),
            'screening_status': Lead.ScreeningStatus.CLEARED,
            'stage': Lead.Stage.BOOKING,
        },
    )
    ScreeningQuestionnaire.objects.update_or_create(
        company=meridian,
        lead=lead,
        stage=1,
        defaults={
            'status': ScreeningQuestionnaire.Status.SUBMITTED,
            'answers': {'demo': True, 'goal': 'sustainable weight management'},
            'submitted_at': timezone.now() - timedelta(days=1),
            'reviewed_by': sam,
            'form_version': live_version(meridian),
        },
    )
    payout_run, _ = PayoutRun.objects.update_or_create(
        company=meridian,
        period_start=today.replace(day=1),
        period_end=today,
        defaults={'status': PayoutRun.Status.REVIEW, 'approved_by': joshua},
    )
    DoctorPayoutLine.objects.update_or_create(
        company=meridian,
        payout_run=payout_run,
        doctor=sam,
        defaults={
            'first_consults': 2,
            'reviews': 4,
            'messages': 12,
            'rate_basis': 'Demo monthly rate',
            'amount': Decimal('5400.00'),
        },
    )
