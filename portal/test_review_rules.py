from django.test import override_settings
from django.urls import reverse
from django.test import TestCase

from . import test_treatment as treatment_fixtures


@override_settings(MULTI_PRACTICE_ENABLED=True)
class ReviewRulePageTests(TestCase):
    setUpTestData = classmethod(treatment_fixtures.TreatmentPageTests.setUpTestData.__func__)
    login = treatment_fixtures.TreatmentPageTests.login

    def test_review_page_is_for_the_super_admin_only(self):
        url = reverse('portal:treatment-review-rules')
        self.assertEqual(self.client.get(url).status_code, 302)
        for actor in (self.admin, self.doctor):
            self.login(actor)
            self.assertEqual(self.client.get(url).status_code, 403)
        self.login(self.super_admin)
        page = self.client.get(url)
        self.assertContains(page, '<title>Review Reminders | Meridian</title>', html=True)
        self.assertContains(page, 'Run the Check Now')
        self.assertContains(page, 'This check runs by itself every day at 05:00.')
        self.assertContains(page, 'Reviews Due or Approaching')

    def test_the_unused_review_default_and_category_rules_are_gone(self):
        # James, 11 Dec 2026: the practice review default (180 days) was never read when prescribing, and the category
        # planning rules were only stored, so both went. The review check and the due list stay.
        self.login(self.super_admin)
        url = reverse('portal:treatment-review-rules')
        page = self.client.get(url)
        for text in ('Practice Review Default', 'Save Planning Default', 'Category Planning Rules', 'Create Planning Rule',
                     'Planning, not prescribing', 'planning default'):
            self.assertNotContains(page, text)
        for gone in ('new/', 'default/', '1/'):
            self.assertEqual(self.client.get(url + gone).status_code, 404)
            self.assertEqual(self.client.post(url + gone, {'review_interval_days': 90}).status_code, 404)
