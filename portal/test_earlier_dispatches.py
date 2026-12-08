"""Earlier Dispatches: the dispatch list from before the app, kept as its CSV under Dispatch History (8 Dec 2026)."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse

from care.earlier_dispatches import column_letter
from care.models import AuditEvent, EarlierDispatchList, PracticeSettings
from .test_operations import OperationsPortalFixture

# Laid out as the practice's sheet is: four empty columns, a title, then a week written by hand and a line per parcel.
SAMPLE = (
    ',,,,,,,\n'
    ',,,,Previous shipping weeks:,,,\n'
    ',,,,,,,\n'
    ',,,,19/08/2025,,,\n'
    ',,,,Ann Example,15mg,yes,waybill done\n'
    ',,,,Ben Sample,5,yes,waybill done\n'
    ',,,,,,,\n'
    ',,,,Wednesday 29 July,,,\n'
    ',,,,Cara Test,5mg,yes - free replacement,waybill done\n'
)


class ColumnLetterTests(SimpleTestCase):
    def test_letters_follow_the_spreadsheet(self):
        self.assertEqual([column_letter(index) for index in (0, 4, 25, 26, 27, 51, 52)],
                         ['A', 'E', 'Z', 'AA', 'AB', 'AZ', 'BA'])


class EarlierDispatchesTests(OperationsPortalFixture):
    def page(self, **params):
        return self.client.get(reverse('portal:ops-history-earlier'), params)

    def upload(self, content=SAMPLE.encode('utf-8-sig'), name='Dispatch history 19 August 2025 to 8 December 2026.csv',
               **kwargs):
        return self.client.post(reverse('portal:ops-history-earlier-upload'),
                                {'list': SimpleUploadedFile(name, content, content_type='text/csv')}, **kwargs)

    def uploaded(self):
        self.login(self.super_admin)
        self.assertEqual(self.upload().status_code, 302)
        return EarlierDispatchList.objects.get()

    def test_super_admin_uploads_and_practice_admins_see_it_as_the_sheet_was(self):
        self.login(self.super_admin)
        empty = self.page()
        self.assertContains(empty, 'No earlier dispatch list yet.')
        self.assertContains(empty, 'data-modal-open="earlier-dispatch-upload" aria-haspopup="dialog">Upload CSV</a>')
        self.assertContains(empty, 'name="list"')
        response = self.upload(follow=True)
        self.assertContains(response, 'Dispatch history 19 August 2025 to 8 December 2026.csv uploaded: 3 lines.')
        record = EarlierDispatchList.objects.get()
        self.assertEqual((record.company, record.uploaded_by, record.row_count), (self.company, self.super_admin, 3))
        self.assertTrue(AuditEvent.objects.filter(action='dispatch.earlier_uploaded', company=self.company).exists())

        self.login(self.admin)
        page = self.page()
        html = page.content.decode()
        self.assertEqual(page.status_code, 200)
        # Only the columns in use, under their own letters, with the sheet's row numbers.
        self.assertInHTML('<th scope="col">E</th>', html)
        self.assertInHTML('<th scope="col">H</th>', html)
        self.assertNotIn('<th scope="col">A</th>', html)
        self.assertInHTML('<tr><th scope="row" class="earlier-dispatch-grid__row">5</th><td>Ann Example</td><td>15mg</td>'
                          '<td>yes</td><td>waybill done</td></tr>', html)
        self.assertInHTML('<tr class="earlier-dispatch-grid__heading"><th scope="row" class="earlier-dispatch-grid__row">8'
                          '</th><td>Wednesday 29 July</td><td></td><td></td><td></td></tr>', html)
        self.assertContains(page, '3 lines')
        self.assertContains(page, 'title="Download CSV" aria-label="Download CSV"')
        self.assertNotContains(page, 'Replace CSV')
        self.assertNotContains(page, 'name="list"')

    def test_replace_csv_sits_beside_download_and_opens_its_dialog(self):
        self.uploaded()
        page = self.page()
        html = page.content.decode()
        actions = html[html.index('class="earlier-dispatch-actions"'):]
        self.assertLess(actions.index('Download CSV'), actions.index('Replace CSV'))
        self.assertContains(page, 'data-modal-open="earlier-dispatch-upload" aria-haspopup="dialog" title="Replace CSV" aria-label="Replace CSV">')
        self.assertContains(page, '<dialog class="app-dialog" id="earlier-dispatch-upload" aria-labelledby="earlier-dispatch-upload-title">')
        self.assertContains(page, 'instead of Dispatch history 19 August 2025 to 8 December 2026.csv, which stays on record.')
        self.assertNotContains(page, 'class="earlier-dispatch-upload"')  # The old form at the foot of the page is gone.
        # Without scripts, the link reopens the page with the dialog open.
        self.assertContains(self.page(update='replace'), 'aria-labelledby="earlier-dispatch-upload-title" open>')

    def test_search_keeps_each_line_under_its_week_and_a_week_brings_its_lines(self):
        self.uploaded()
        found = self.page(q='cara')
        self.assertContains(found, 'Wednesday 29 July')
        self.assertContains(found, 'Cara Test')
        self.assertNotContains(found, 'Ann Example')
        self.assertContains(found, '1 line<')
        week = self.page(q='19/08/2025')
        self.assertContains(week, 'Ann Example')
        self.assertContains(week, 'Ben Sample')
        self.assertNotContains(week, 'Cara Test')
        self.assertContains(self.page(q='nobody here'), 'No lines match your search.')

    def test_download_is_the_uploaded_file_unchanged(self):
        self.uploaded()
        self.login(self.admin)
        response = self.client.get(reverse('portal:ops-history-earlier-download'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, SAMPLE.encode('utf-8-sig'))
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertIn('Dispatch history 19 August 2025 to 8 December 2026.csv', response['Content-Disposition'])
        # A download is a view: recorded only when the practice keeps its view log.
        self.assertFalse(AuditEvent.objects.filter(action='dispatch.earlier_downloaded').exists())
        PracticeSettings.objects.update_or_create(company=self.company, defaults={'store_view_log': True})
        self.client.get(reverse('portal:ops-history-earlier-download'))
        self.assertTrue(AuditEvent.objects.filter(action='dispatch.earlier_downloaded', actor=self.admin).exists())

    def test_only_a_super_admin_uploads_and_only_a_readable_csv(self):
        self.assertEqual(self.upload().status_code, 403)  # A practice admin.
        self.login(self.super_admin)
        for content, name, message in (
            (b'PK\x03\x04 workbook', 'list.csv', 'This is an Excel workbook.'),
            (SAMPLE.encode(), 'list.xlsx', 'Choose a CSV file (.csv).'),
            (b'\x00\x01binary', 'list.csv', 'This file isn’t a CSV.'),
            (b',,,\n,,,\n', 'list.csv', 'This CSV is empty.'),
        ):
            with self.subTest(name=name, message=message):
                self.assertContains(self.upload(content, name, follow=True), message)
        self.assertFalse(EarlierDispatchList.objects.exists())
        self.upload()
        self.assertContains(self.upload(follow=True), 'This file is already the earlier dispatch list.')
        self.assertEqual(EarlierDispatchList.objects.count(), 1)

    def test_windows_and_semicolon_csvs_are_read(self):
        self.login(self.super_admin)
        self.upload('Zoë Example;5mg;yes\n'.encode('cp1252'))
        self.assertContains(self.page(), 'Zoë Example')
        self.assertInHTML('<th scope="col">C</th>', self.page().content.decode())

    def test_doctors_who_dont_ship_and_other_practices_cant_see_it(self):
        self.uploaded()
        self.login(self.doctor)
        self.assertEqual(self.page().status_code, 403)
        self.assertEqual(self.client.get(reverse('portal:ops-history-earlier-download')).status_code, 403)
        self.login(self.beta_admin, self.beta)
        self.assertContains(self.page(), 'No earlier dispatch list yet. A Super Admin can upload it.')
        self.assertEqual(self.client.get(reverse('portal:ops-history-earlier-download')).status_code, 404)

    def test_dispatch_history_links_to_it(self):
        self.assertNotContains(self.client.get(reverse('portal:ops-history')), 'View Earlier Dispatches')
        self.login(self.super_admin)
        self.assertContains(self.client.get(reverse('portal:ops-history')), 'View Earlier Dispatches')
        self.upload()
        self.login(self.admin)
        self.assertContains(self.client.get(reverse('portal:ops-history')), 'View Earlier Dispatches')
