"""Date of birth from a South African ID number and the age given in screening (James, 7 Dec 2026).

A South African ID number is 13 digits, YYMMDD SSSS C A Z: the first six are the date of birth, C is 0 for a citizen,
1 for a permanent resident or 2 for a refugee, and Z is a Luhn check digit. The year has no century, so the age the
person gave picks it. The date is only kept when it gives exactly that age on the day they gave it. Anything else
(a passport or foreign number, a mistyped ID, a date that doesn't exist, no age, or an age that doesn't match) gives
None, and the date of birth is left blank for the practice to fill in.
"""

from datetime import date

from django.utils import timezone


def _luhn_ok(digits):
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _age_on(born, day):
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def _stated_age(age):
    try:
        return int(age)
    except (TypeError, ValueError):
        return None


def birth_date_from_id(id_number, *, age, on=None):
    """The date of birth in a South African ID number when it makes the person `age` on the date `on` (the day they
    gave their age; today by default). Otherwise None."""
    digits = ''.join(str(id_number or '').split()).replace('-', '')
    if len(digits) != 13 or not digits.isdigit() or digits[10] not in '012' or not _luhn_ok(digits):
        return None
    stated = _stated_age(age)
    if stated is None:
        return None
    on = on or timezone.localdate()
    year, month, day = int(digits[:2]), int(digits[2:4]), int(digits[4:6])
    for century in (1900, 2000):
        try:
            born = date(century + year, month, day)
        except ValueError:
            continue  # No such date, or 29 February in a year without one.
        if born <= on and _age_on(born, on) == stated:
            return born
    return None
