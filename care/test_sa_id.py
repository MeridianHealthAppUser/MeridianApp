from datetime import date, datetime

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from practices.models import Company

from .availability import SAST
from .sa_id import birth_date_from_id

SCREENED = date(2026, 12, 7)


class BirthDateFromIdTests(SimpleTestCase):
    def read(self, id_number, age):
        return birth_date_from_id(id_number, age=age, on=SCREENED)

    def test_a_south_african_id_that_matches_the_age_gives_its_date_of_birth(self):
        self.assertEqual(self.read('9001015009086', 36), date(1990, 1, 1))
        self.assertEqual(self.read('8001015009087', '46'), date(1980, 1, 1))

    def test_permanent_residents_and_refugees_too(self):
        self.assertEqual(self.read('9001015009185', 36), date(1990, 1, 1))
        self.assertEqual(self.read('9001015009284', 36), date(1990, 1, 1))

    def test_spaces_and_dashes_are_ignored(self):
        self.assertEqual(self.read(' 900101 5009 086 ', 36), date(1990, 1, 1))
        self.assertEqual(self.read('900101-5009-086', 36), date(1990, 1, 1))

    def test_the_age_chooses_the_century(self):
        self.assertEqual(self.read('0803155009084', 18), date(2008, 3, 15))
        self.assertEqual(self.read('0002295009084', 26), date(2000, 2, 29))

    def test_the_age_is_counted_on_the_day_it_was_given(self):
        # Born 10 Dec 2008: still 17 on 7 Dec 2026, 18 three days later.
        self.assertEqual(self.read('0812105009086', 17), date(2008, 12, 10))
        self.assertIsNone(self.read('0812105009086', 18))
        self.assertEqual(birth_date_from_id('0812105009086', age=18, on=date(2026, 12, 10)), date(2008, 12, 10))

    def test_an_age_that_doesnt_match_leaves_it_blank(self):
        for age in (35, 37, 50, 136):
            with self.subTest(age=age):
                self.assertIsNone(self.read('9001015009086', age))

    def test_no_age_leaves_it_blank(self):
        for age in (None, '', 'not a number'):
            with self.subTest(age=age):
                self.assertIsNone(self.read('9001015009086', age))

    def test_numbers_that_arent_south_african_ids_leave_it_blank(self):
        cases = {
            'passport': 'A12345678', 'blank': '', 'none': None, 'too short': '900101500908',
            'too long': '90010150090866', 'wrong check digit': '9001015009087', 'citizenship not 0, 1 or 2': '9001015009383',
            'no such month': '9013015009084', '29 Feb in 2001': '0102295009082',
        }
        for name, value in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.read(value, 36))


class PatientFromLeadTests(TestCase):
    def make(self, id_number, answers):
        from .checkout import _create_patient
        from .models import Lead, ScreeningQuestionnaire

        slug = ''.join(ch for ch in id_number if ch.isalnum()).lower()
        company = Company.objects.create(name='Birth Practice', slug=f'birth-{slug}')
        email = f'birth-{slug}@example.test'
        user = get_user_model().objects.create_user(email=email)
        lead = Lead.objects.create(company=company, first_name='Thandi', last_name='Nkosi', email=email, id_number=id_number)
        ScreeningQuestionnaire.objects.create(company=company, lead=lead, answers=answers,
                                              submitted_at=datetime(2026, 12, 7, 9, tzinfo=SAST))
        return _create_patient(company, lead, user, None)

    def test_the_patient_record_gets_the_date_of_birth_when_id_and_age_agree(self):
        self.assertEqual(self.make('8001015009087', {'age': 46}).date_of_birth, date(1980, 1, 1))

    def test_otherwise_the_date_of_birth_is_left_blank(self):
        self.assertIsNone(self.make('9001015009086', {'age': 41}).date_of_birth)
        self.assertIsNone(self.make('A12345678', {'age': 40}).date_of_birth)
