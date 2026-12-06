from django.contrib.staticfiles import finders
from django.test import TestCase
from django.urls import reverse


class HomeScreenTests(TestCase):
    """Adding the app to a phone's home screen (James, 28 Nov 2026; config/web_app.py)."""

    def test_the_manifest_names_the_tile_and_opens_sign_in(self):
        response = self.client.get('/manifest.webmanifest')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json')
        manifest = response.json()
        self.assertEqual((manifest['name'], manifest['short_name']), ('Meridian Health', 'Meridian Health'))
        self.assertEqual((manifest['start_url'], manifest['display']), (reverse('accounts:login'), 'standalone'))
        self.assertEqual({icon['purpose'] for icon in manifest['icons']}, {'any', 'maskable'})
        for icon in manifest['icons']:
            with self.subTest(icon=icon['src']):
                self.assertTrue(finders.find(icon['src'].removeprefix('/static/')))
        self.assertEqual(self.client.post('/manifest.webmanifest').status_code, 405)

    def test_pages_link_the_manifest_and_icons(self):
        page = self.client.get(reverse('accounts:login'))
        self.assertContains(page, '<link rel="manifest" href="/manifest.webmanifest">', html=True)
        self.assertContains(page, '<link rel="apple-touch-icon" href="/static/images/apple-touch-icon.png">', html=True)
        self.assertContains(page, '<meta name="apple-mobile-web-app-title" content="Meridian Health">', html=True)
        self.assertTrue(finders.find('images/apple-touch-icon.png'))
        self.assertTrue(finders.find('images/favicon-32.png'))
