"""Past Prescription End (James, 12 Dec 2026): a button on Weekly Shipping, as Lead History is on Leads, opening the
record of the parcels that couldn't go out by the end of their prescription: the paid ones held for action first, then
every one dropped, with why and when."""

from datetime import timedelta
from decimal import Decimal

from django.urls import reverse

from care.manual_payments import confirm_manual_payment
from care.models import PracticeSettings, Shipment, TreatmentAuthorization
from care.review_automation import run_daily_review_tasks
from care.test_manual_payments import ManualPaymentFixture
from portal.navigation import OPERATIONS_TABS


class PastEndPageTests(ManualPaymentFixture):
    def lapsed(self):
        """A legacy patient paid for the first parcel; its day then passed and the prescription ended before any went
        out. The 05:00 check holds the paid one and drops the rest."""
        prescription = self.prescribe()
        first, *later = self.parcels()
        confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'))
        TreatmentAuthorization.objects.filter(pk=prescription.pk).update(expires_on=self.today - timedelta(days=1))
        run_daily_review_tasks(self.company)
        return first, later

    def test_weekly_shipping_has_the_button_and_the_page_lists_held_then_dropped(self):
        first, later = self.lapsed()
        self.login(self.admin)
        url = reverse('portal:ops-past-end')
        shipping = self.client.get(reverse('portal:ops-shipping'))
        self.assertContains(shipping, f'href="{url}"')
        self.assertContains(shipping, 'Past Prescription End</a>')
        # A button, not a tab: Shipping keeps its four tabs.
        self.assertNotIn('portal:ops-past-end', [url_name for _, _, url_name in OPERATIONS_TABS])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '<h1>Past Prescription End</h1>', html=False)
        self.assertContains(page, 'Back to Weekly Shipping')
        # No Shipping tabs on it: only the way back (James, 12 Dec 2026).
        self.assertNotContains(page, 'class="patient-workspace-tabs"')
        # The paid one, held for a renewal or a refund.
        self.assertContains(page, 'Paid For, Needs Action')
        self.assertEqual([parcel.pk for parcel in page.context['held']], [first.pk])
        # The dropped ones, with the prescription's end, why and who.
        rows = page.context['rows']
        self.assertEqual({parcel.pk for parcel in rows}, {parcel.pk for parcel in later})
        ended = self.today - timedelta(days=1)
        self.assertTrue(all(parcel.ends_on == ended for parcel in rows))
        self.assertContains(page, 'Not paid or sent before then.')
        self.assertContains(page, 'Automatically')
        self.assertContains(page, f'{len(later)} parcels dropped')
        # Search by patient name.
        self.assertContains(self.client.get(url, {'q': 'Nobody'}), 'No dropped parcels match “Nobody”.')
        self.assertEqual(len(self.client.get(url, {'q': 'Lerato'}).context['rows']), len(later))

    def test_a_move_names_who_moved_it(self):
        prescription = self.prescribe()
        first, second, third = self.parcels()
        confirm_manual_payment(company=self.company, actor=self.admin, shipment=first, amount=Decimal('3295'),
                               ship_on=self.first_pens + 6 * timedelta(weeks=1))
        self.login(self.admin)
        page = self.client.get(reverse('portal:ops-past-end'))
        self.assertEqual([parcel.pk for parcel in page.context['rows']], [third.pk])
        self.assertContains(page, 'Moved 6 weeks later with the parcel of')
        self.assertContains(page, self.admin.titled_name)
        self.assertNotContains(page, 'Paid For, Needs Action')
        self.assertEqual(Shipment.objects.get(pk=third.pk).status, Shipment.Status.CANCELLED)
        # Its page says it was cancelled, and why.
        parcel_page = self.client.get(reverse('portal:ops-shipment-detail', args=[third.pk]))
        self.assertContains(parcel_page, '<strong>Shipment cancelled</strong>', html=False)
        self.assertNotContains(parcel_page, 'Shipment on hold')
        self.assertEqual(prescription.expires_on, TreatmentAuthorization.objects.get(pk=prescription.pk).expires_on)

    def test_nothing_dropped_yet(self):
        self.login(self.admin)
        self.assertContains(self.client.get(reverse('portal:ops-past-end')), 'No parcels have been dropped.')

    def test_doctors_dont_have_it_even_when_they_ship(self):
        PracticeSettings.objects.filter(company=self.company).update(doctors_ship=True)
        self.login(self.doctor)
        shipping = self.client.get(reverse('portal:ops-shipping'))
        self.assertEqual(shipping.status_code, 200)
        self.assertNotContains(shipping, reverse('portal:ops-past-end'))
        self.assertEqual(self.client.get(reverse('portal:ops-past-end')).status_code, 403)
