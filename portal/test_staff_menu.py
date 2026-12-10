"""Clinicians and practice administrators get one flat menu; Super Admins see sections, and on mobile each section
has a page of its options."""

import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from care.messaging import start_conversation
from care.models import PracticeSettings
from care.team_messaging import start_team_conversation
from practices.models import Company, CompanyMembership, Patient
from practices.services import ACTIVE_COMPANY_SESSION_KEY
from .navigation import page_tabs
from .test_markup import actionable_paths


@override_settings(MULTI_PRACTICE_ENABLED=False, SINGLE_PRACTICE_SLUG='menu-practice')
class StaffMenuTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.company = Company.objects.create(name='Menu Practice', slug='menu-practice')
        # Doctors don't ship here (test_doctors_who_ship_get_weekly_shipping switches it on).
        PracticeSettings.objects.create(company=cls.company, doctors_ship=False)
        cls.people = {}
        for role in ('doctor', 'practice_admin', 'super_admin'):
            user = User.objects.create_user(email=f'{role}@menu.test')
            CompanyMembership.objects.create(company=cls.company, user=user, role=role)
            cls.people[role] = user

    def login(self, role):
        self.client.force_login(self.people[role])
        session = self.client.session
        session[ACTIVE_COMPANY_SESSION_KEY] = self.company.pk
        session.save()

    def bar_sections(self):
        html = self.client.get(reverse('portal:mobile-dashboard')).content.decode()
        bar = html[html.index('class="mobile-bottom-nav staff-mobile-nav"'):]
        bar = bar[:bar.index('</nav>')]
        paths = actionable_paths('<nav ' + bar + '</nav>')
        return [key for key in ('care', 'purchasing', 'inventory', 'operations', 'administration', 'insights', 'settings')
                if reverse('portal:staff-menu-section', args=[key]) in paths]

    def test_each_role_sees_only_its_sections_on_the_mobile_bar(self):
        expected = {
            # Clinicians and practice administrators have a flat menu instead of sections.
            'doctor': [],
            'practice_admin': [],
            'super_admin': ['care', 'purchasing'],
        }
        for role, sections in expected.items():
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(self.bar_sections(), sections)
        # Inventory, Operations, Administration, Insights and Settings are one page each, so the bar opens the page itself.
        html = self.client.get(reverse('portal:mobile-dashboard')).content.decode()
        bar = html[html.index('class="mobile-bottom-nav staff-mobile-nav"'):]
        paths = actionable_paths('<nav ' + bar[:bar.index('</nav>')] + '</nav>')
        # Shipping opens on Weekly shipping: Patient orders moved to Patient Records & Messages (James, 26 Nov 2026).
        for name in ('inventory', 'ops-shipping', 'staff-leads', 'metrics', 'treatment-review-rules'):
            self.assertIn(reverse(f'portal:{name}'), paths)

    def test_a_section_page_lists_its_options_and_hidden_sections_are_not_found(self):
        self.login('super_admin')
        page = self.client.get(reverse('portal:staff-menu-section', args=['settings']))
        self.assertContains(page, '<h1>Settings</h1>', html=True)
        paths = actionable_paths(page)
        for name in ('treatment-review-rules', 'management-users', 'policy-list', 'practice-settings'):
            self.assertIn(reverse(f'portal:{name}'), paths)
        self.assertNotIn(reverse('portal:management-practices'), paths)
        self.assertContains(page, 'aria-current="page"')
        for role in ('doctor', 'practice_admin'):
            self.login(role)
            for section in ('care', 'purchasing', 'inventory', 'operations', 'administration', 'insights', 'settings'):
                self.assertEqual(self.client.get(reverse('portal:staff-menu-section', args=[section])).status_code, 404)
        self.assertEqual(self.client.get(reverse('portal:staff-menu-section', args=['invented'])).status_code, 404)

    def test_screening_setup_is_the_last_settings_tab(self):
        from .navigation import SETTINGS_TABS
        self.assertEqual(SETTINGS_TABS[-1][0], 'screening')
        self.assertEqual(SETTINGS_TABS[-2][0], 'practice_settings')

    def test_insights_and_settings_are_pages_of_tabs_for_super_admins(self):
        # James, 6 Nov 2026: like Operations and Administration, each is one page with its pages as tabs.
        self.login('super_admin')
        groups = (('Insights', ('metrics', 'activity-statements')),
                  ('Settings', ('treatment-review-rules', 'management-users', 'email-journeys', 'practice-settings', 'screening-setup', 'archived-records')))
        for heading, pages in groups:
            for name in pages:
                with self.subTest(page=name):
                    page = self.client.get(reverse(f'portal:{name}'))
                    self.assertContains(page, f'<h1>{heading}</h1>', html=True)
                    tabs = page.content.decode()
                    tabs = tabs[tabs.index(f'aria-label="{heading} sections"'):]
                    tabs = actionable_paths('<nav ' + tabs[:tabs.index('</nav>')] + '</nav>')
                    for other in pages:
                        self.assertIn(reverse(f'portal:{other}'), tabs)
        # Anyone else allowed one of these pages (a clinician's Activity statements) gets just that page, no tabs.
        for role in ('doctor', 'practice_admin'):
            membership = CompanyMembership.objects.get(user=self.people[role])
            self.assertIsNone(page_tabs('statements', membership=membership))
            self.assertIsNone(page_tabs('users', membership=membership))

    def test_calendars_three_tabs_are_pages_in_care(self):
        # James, 20 Nov 2026: Calendar & Bookings is Calendar, and its tabs Appointments, Calendar and Working hours &
        # availability are pages in Care, where it was (not a section of their own).
        self.login('super_admin')
        appointments, calendar = reverse('portal:schedule-appointments'), reverse('portal:staff-schedule')
        for url, current in ((appointments, 'Appointments'), (calendar, 'Calendar'),
                             (f'{calendar}?section=availability', 'Working Hours &amp; Availability')):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                sidebar = html[html.index('class="console-nav'):]
                sidebar = sidebar[:sidebar.index('</nav>')]
                sections = re.findall(r'data-navigation-(?:group|link)="([a-z]+)"', sidebar)
                self.assertNotIn('schedule', sections)
                care = sidebar[sidebar.index('data-navigation-group="care"'):]
                care = care[:care.index('</details>')]
                self.assertIn('data-navigation-group="care" open', sidebar)
                links = re.findall(r'<a(?: class="is-active" aria-current="(\w+)")? href="([^"]+)"><span class="console-nav__text">([^<]+)</span>',
                                   care[care.index('console-nav__links'):])
                self.assertEqual([(href, label) for _, href, label in links][-3:], [
                    (appointments, 'Appointments'), (calendar, 'Calendar'),
                    (f'{calendar}?section=availability', 'Working Hours &amp; Availability')])
                self.assertEqual([label for state, _, label in links if state == 'page'], [current])
        # On a phone they are in Care's page of options; the bar has no Calendar of its own.
        html = self.client.get(reverse('portal:mobile-dashboard')).content.decode()
        bar = html[html.index('class="mobile-bottom-nav staff-mobile-nav"'):]
        self.assertNotIn('title="Calendar"', bar[:bar.index('</nav>')])
        care = self.client.get(reverse('portal:staff-menu-section', args=['care']))
        self.assertEqual([item['url'] for item in care.context['section']['items']][-3:],
                         [appointments, calendar, f'{calendar}?section=availability'])

    def test_breadcrumbs_name_the_menu_section_a_page_is_in(self):
        # James, 20 Nov 2026: Overview > Care > Blood Tests, Care linking to its page of options (as on phones).
        care, purchasing = reverse('portal:staff-menu-section', args=['care']), reverse('portal:staff-menu-section', args=['purchasing'])

        def trail(url):
            html = self.client.get(url).content.decode()
            crumbs = html[html.index('class="page-breadcrumbs"'):]
            crumbs = crumbs[:crumbs.index('</nav>')]
            return re.findall(r'<li>(?:<a href="([^"]+)">([^<]+)</a>|<span aria-current="page">([^<]+)</span>)</li>', crumbs), crumbs

        self.login('super_admin')
        for url, page in ((reverse('portal:clinical-labs'), 'Blood tests'), (reverse('portal:staff-tasks'), 'Tasks'),
                          (reverse('portal:schedule-appointments'), 'Calendar')):
            with self.subTest(url=url):
                items, crumbs = trail(url)
                self.assertEqual([(href or None, label or current) for href, label, current in items],
                                 [(reverse('portal:desktop-dashboard'), 'Overview'), (care, 'Care'), (None, page)])
                # Back goes one level up: to Care.
                self.assertIn(f'class="page-breadcrumbs__back" href="{care}"', crumbs)
        # Procurement (James, 20 Nov 2026) holds Purchasing and Suppliers.
        for url in (reverse('portal:supplier-list'), reverse('portal:purchasing')):
            self.assertIn((purchasing, 'Procurement', ''), trail(url)[0])
        # A page of tabs (Insights) names its section already.
        self.assertNotIn(f'href="{care}"', trail(reverse('portal:metrics'))[1])
        self.assertNotIn(f'href="{purchasing}"', trail(reverse('portal:metrics'))[1])
        # Clinicians and practice administrators have no sections, so no section in the trail.
        self.login('doctor')
        self.assertNotIn(care, trail(reverse('portal:staff-tasks'))[1])

    def test_purchasing_section_opens_its_dedicated_page(self):
        self.login('super_admin')
        response = self.client.get(reverse('portal:staff-menu-section', args=['purchasing']))
        self.assertContains(response, '<h1>Procurement</h1>', html=True)
        self.assertEqual([item['url'] for item in response.context['section']['items']],
                         [reverse('portal:purchasing'), reverse('portal:supplier-list')])

    def test_active_practice_box_is_hidden_for_a_single_practice(self):
        self.login('super_admin')
        self.assertNotContains(self.client.get(reverse('portal:staff-tasks')), 'Active practice')

    def test_doctors_see_no_operations_insights_or_settings_links_and_cannot_open_them(self):
        self.login('doctor')
        pages = ('purchasing', 'inventory', 'treatment-subscriptions', 'ops-orders', 'ops-shipping', 'ops-history', 'ops-catalogue',
                 'metrics', 'activity-statements', 'treatment-review-rules')
        overview = self.client.get(reverse('portal:desktop-dashboard'))
        self.assertNotIn('shipments_due', overview.context['metrics'])
        paths = actionable_paths(overview)
        for name in pages:
            with self.subTest(page=name):
                self.assertNotIn(reverse(f'portal:{name}'), paths)
                self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 403)
        # A Super Admin who is also a doctor keeps every section.
        CompanyMembership.objects.filter(user=self.people['super_admin']).update(clinician_type='doctor')
        self.login('super_admin')
        overview = self.client.get(reverse('portal:desktop-dashboard'))
        self.assertIn('shipments_due', overview.context['metrics'])
        paths = actionable_paths(overview)
        for name in pages:
            with self.subTest(page=name, role='super_admin'):
                if name in ('treatment-subscriptions', 'ops-orders'):
                    # Patient orders is a tab of Patient Records & Messages (James, 26 Nov 2026).
                    self.assertIn(reverse('portal:patient-list'), paths)
                elif name == 'ops-catalogue':
                    self.assertIn(reverse('portal:inventory'), paths)
                else:
                    self.assertIn(reverse(f'portal:{name}'), paths)
                self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 200)

    def test_doctors_do_not_ship_unless_the_practice_turns_it_on(self):
        # Shipping is administrative work, so a practice without the setting saved keeps doctors out of it.
        PracticeSettings.objects.filter(company=self.company).delete()
        self.login('doctor')
        overview = self.client.get(reverse('portal:desktop-dashboard')).content.decode()
        self.assertNotIn(f'href="{reverse("portal:ops-shipping")}"', overview)
        for name in ('ops-shipping', 'ops-history'):
            self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 403)

    def test_doctors_who_ship_get_weekly_shipping_and_dispatch_history_only(self):
        PracticeSettings.objects.filter(company=self.company).update(doctors_ship=True)
        self.login('doctor')
        overview = self.client.get(reverse('portal:desktop-dashboard')).content.decode()
        sidebar = overview[overview.index('class="console-nav'):]
        sidebar = sidebar[:sidebar.index('</nav>')]
        self.assertIn(f'href="{reverse("portal:ops-shipping")}"', sidebar)
        self.assertIn('<span class="console-nav__text">Weekly Shipping</span>', sidebar)
        page = self.client.get(reverse('portal:ops-shipping'))
        self.assertEqual(page.status_code, 200)
        tabs = page.content.decode()
        tabs = tabs[tabs.index('class="patient-workspace-tabs"'):]
        tabs = tabs[:tabs.index('</nav>')]
        self.assertEqual(re.findall(r'<a href="[^"]+"[^>]*>([^<]+)', tabs), ['Weekly Shipping', 'Dispatch History'])
        self.assertEqual(self.client.get(reverse('portal:ops-history')).status_code, 200)
        for name in ('treatment-subscriptions', 'ops-orders', 'ops-catalogue', 'ops-billing', 'staff-leads'):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 403)

    def test_clinicians_get_a_flat_menu_with_patient_records_and_messages_and_its_red_unread_count(self):
        doctor, admin = self.people['doctor'], self.people['practice_admin']
        patient_user = get_user_model().objects.create_user(email='patient@menu.test')
        patient = Patient.objects.create(company=self.company, user=patient_user, first_name='Pat', last_name='Patient',
                                         assigned_doctor=doctor)
        # One unread patient message and one unread team message.
        start_conversation(patient=patient, opened_by=patient_user, subject='Dose', body='Can we talk?', recipient=doctor)
        start_team_conversation(company=self.company, actor=admin, members=[doctor], subject='Rota', body='Friday?')
        self.login('doctor')
        page = self.client.get(reverse('portal:desktop-dashboard')).content.decode()
        sidebar = page[page.index('class="console-nav'):]
        sidebar = sidebar[:sidebar.index('</nav>')]
        self.assertNotIn('<details', sidebar)
        labels = ['Overview', 'My Tasks', 'Patient Records &amp; Messages', 'Calendar']
        self.assertEqual([label for label in labels if label in sidebar], labels)
        self.assertNotIn('My Messages', sidebar)
        # Both red navigation badges combine patient/team unread counts.
        self.assertIn('<span class="message-unread-dot" data-live-unread="total" aria-hidden="true">2</span>', sidebar)
        self.assertIn('data-live-unread-label="total">, 2 unread messages</span>', sidebar)
        mobile = page[page.index('class="mobile-bottom-nav staff-mobile-nav"'):]
        self.assertIn('<span class="message-unread-dot" data-live-unread="total" aria-hidden="true">2</span>', mobile[:mobile.index('</nav>')])
        inbox = self.client.get(reverse('portal:staff-inbox'))
        self.assertContains(inbox, '<h1>Patient Records &amp; Messages</h1>', html=True)
        # Practice admins get a flat menu too, with Messages (no patient list), then Purchasing, Inventory, Shipping and Leads and Dropouts.
        # They sent the team message, so nothing is unread for them.
        self.login('practice_admin')
        page = self.client.get(reverse('portal:desktop-dashboard')).content.decode()
        sidebar = page[page.index('class="console-nav'):]
        sidebar = sidebar[:sidebar.index('</nav>')]
        self.assertNotIn('<details', sidebar)
        labels = ['Overview', 'My Tasks', 'Messages', 'Calendar', 'Purchasing', 'Inventory', 'Shipping', 'Leads and Dropouts']
        self.assertEqual(re.findall(r'<span class="console-nav__text">([^<]+)</span>', sidebar), labels)
        self.assertNotIn('Insights', sidebar)
        self.assertIn('data-live-unread="total" hidden', sidebar)
        self.assertContains(self.client.get(reverse('portal:staff-inbox')), '<h1>Messages</h1>', html=True)

    def test_patient_orders_are_a_records_tab(self):
        # James, 26 Nov 2026: Patient Orders (Subscriptions and Non-prescription Requests) is the second tab of Patient
        # Records & Messages, for those who can open it; the Records menu entry stays current on it.
        for role, first in (('super_admin', 'All Patients'), ('practice_admin', 'Patient Orders')):
            self.login(role)
            for name, label in (('treatment-subscriptions', 'Subscriptions'), ('ops-orders', 'Non-prescriptions')):
                with self.subTest(role=role, page=name):
                    response = self.client.get(reverse(f'portal:{name}'))
                    html = response.content.decode()
                    tabs = html[html.index('class="records-tabs"'):]
                    tabs = [tab.strip() for tab in re.findall(r'<a href="[^"]+"[^>]*>([^<]+)', tabs[:tabs.index('</nav>')])]
                    expected = ['All Patients', 'Patient Orders', 'Patient Messages', 'Team Messages']
                    self.assertEqual(tabs, expected if first == 'All Patients' else expected[1:])
                    self.assertContains(response, f'<a href="{reverse("portal:treatment-subscriptions")}" class="is-active" aria-current="page">Patient Orders</a>', html=False)
                    self.assertContains(response, f'<a href="{reverse(f"portal:{name}")}" class="is-active" aria-current="page">{label}</a>', html=False)
                    self.assertNotContains(response, 'class="patient-workspace-tabs"')
                    sidebar = html[html.index('class="console-nav'):]
                    self.assertIn('aria-current="true"', sidebar[:sidebar.index('</nav>')])
        # The All Patients tab shows it too; doctors don't have it.
        self.login('super_admin')
        self.assertContains(self.client.get(reverse('portal:patient-list')), f'href="{reverse("portal:treatment-subscriptions")}">Patient Orders</a>', html=False)
        self.login('doctor')
        self.assertNotContains(self.client.get(reverse('portal:patient-list')), '>Patient Orders</a>')

    def test_practice_admins_open_operations_and_administration_as_pages_of_tabs_without_insights(self):
        self.login('practice_admin')
        tabs = {
            # Patient Orders is on their Messages page now (James, 26 Nov 2026: test_patient_orders_are_a_records_tab).
            # Manual Payments: legacy patients' parcels wait there until Jackie confirms their payment (Dr Czech, 10 Dec 2026).
            # Manual Payments comes first, before Weekly Shipping (James, 10 Dec 2026).
            'Shipping': [('ops-manual-payments', 'Manual Payments'), ('ops-shipping', 'Weekly Shipping'),
                         ('ops-history', 'Dispatch History'), ('ops-billing', 'Billing')],
            # Data requests is a Super Admin's tab only (Dr Czech, 4 Nov 2026).
            # Legacy Patients: everyone from Zoho and their invites to the app, which Jackie sends (9 Dec 2026).
            'Leads and Dropouts': [('staff-leads', 'Leads'), ('dropouts', 'Dropouts'), ('cancelled-subscriptions', 'Cancelled and Paused'),
                                   ('legacy-patients', 'Legacy Patients'),
                                   ('email-log', 'Emails')],
        }
        for group, pages in tabs.items():
            for name, label in pages:
                with self.subTest(page=name):
                    response = self.client.get(reverse(f'portal:{name}'))
                    self.assertContains(response, f'<h1>{group}</h1>', html=True)
                    html = response.content.decode()
                    nav = html[html.index('class="patient-workspace-tabs"'):]
                    nav = nav[:nav.index('</nav>')]
                    self.assertEqual(re.findall(r'<a href="[^"]+"[^>]*>([^<]+)', nav), [tab for _, tab in pages])
                    self.assertIn(f'<a href="{reverse(f"portal:{name}")}" class="is-active" aria-current="page">{label}', nav)
                    # Each tab's table has its search at the top right with the Filters menu before it, except
                    # Dispatch History, which opens on a week: its search only, the week being the dates (Manual Payments
                    # too, one short list of patients waiting); Leads,
                    # which is the Please Call list (its search is on Full Lead History); and Dropouts, whose search
                    # and filters went with the cancelled and paused subscriptions to their own tab (10 Dec 2026).
                    if name in ('staff-leads', 'dropouts'):
                        continue
                    self.assertContains(response, 'class="staff-list-tools"')
                    self.assertContains(response, 'data-conversation-search')
                    if name not in ('ops-history', 'ops-manual-payments'):
                        self.assertTrue(response.context['filter_menu']['sections'])
                    self.assertNotContains(response, 'Apply Filters')
                    # The menu entry stays current on every tab. It opens the first tab, except Shipping, which still
                    # opens Weekly Shipping.
                    landing = {'Shipping': 'ops-shipping'}.get(group, pages[0][0])
                    sidebar = html[html.index('class="console-nav'):]
                    self.assertIn(f'aria-current="true" href="{reverse(f"portal:{landing}")}"', sidebar[:sidebar.index('</nav>')])
        for name in ('metrics', 'metrics-export'):
            self.assertEqual(self.client.get(reverse(f'portal:{name}')).status_code, 403)
        self.login('super_admin')
        self.assertEqual(self.client.get(reverse('portal:metrics')).status_code, 200)
