"""Time zone and calendar arithmetic.

The CR-9020 case is the reason this module exists, so it is tested first.
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from engine.timeutil import (
    add_months,
    days_before,
    hours_before,
    hours_since_local_midnight,
    hours_to_next_local_midnight,
    local_service_datetime,
    parse_date,
    parse_ist,
    parse_time,
    to_utc,
)

IST = ZoneInfo("Asia/Kolkata")
BKK = ZoneInfo("Asia/Bangkok")
SIN = ZoneInfo("Asia/Singapore")
MAK = ZoneInfo("Asia/Makassar")
ZRH = ZoneInfo("Europe/Zurich")


def test_cr9020_phi_phi_tour_is_23_hours_away_not_24_and_a_half():
    """The wall clock says 24.5 hours. UTC says 23. 23 costs the customer 100%."""
    request = to_utc(parse_ist("2026-12-18 10:30", IST))
    service = to_utc(local_service_datetime(date(2026, 12, 19), time(11, 0), BKK))

    naive_wall_clock = Decimal("24.5")
    assert hours_before(service, request) == Decimal("23")
    assert hours_before(service, request) < naive_wall_clock
    # and that is what flips SUP-201's 24-hour deadline
    assert hours_before(service, request) < Decimal("24")


def test_ist_to_bangkok_is_a_ninety_minute_shift():
    request = to_utc(parse_ist("2026-12-13 21:00", IST))
    assert request.isoformat() == "2026-12-13T15:30:00+00:00"
    assert request.astimezone(BKK).strftime("%Y-%m-%d %H:%M") == "2026-12-13 22:30"


def test_half_hour_offsets_do_not_round_away():
    """IST is +05:30; a half hour lost here would move a 24-hour boundary."""
    request = to_utc(parse_ist("2026-12-01 00:00", IST))
    assert request.hour == 18 and request.minute == 30


@pytest.mark.parametrize(
    "service_date, request_text, zone, expected",
    [
        # Example 3: request 5 Dec 10:10 IST, Patong check-in 9 Dec -> 4 days
        (date(2026, 12, 9), "2026-12-05 10:10", BKK, 4),
        # Example 1: request 3 Dec 11:00 IST, Seminyak check-in 14 Dec -> 11 days
        (date(2026, 12, 14), "2026-12-03 11:00", MAK, 11),
        # same instant, service tomorrow in the service city
        (date(2026, 12, 19), "2026-12-18 10:30", BKK, 1),
        # a request late at night in IST is already the next day further east
        (date(2026, 12, 20), "2026-12-18 23:45", MAK, 1),
        # service already in the past
        (date(2026, 12, 5), "2026-12-08 10:00", BKK, -3),
    ],
)
def test_days_before_counts_calendar_days_in_the_service_city(
    service_date, request_text, zone, expected
):
    request = to_utc(parse_ist(request_text, IST))
    assert days_before(service_date, request, zone) == expected


def test_days_before_is_a_date_difference_not_a_72_hour_stopwatch():
    """A 9-hour gap across midnight still counts as one calendar day before.

    This is the Bali Island Drivers case. A transfer at 09:00 on the 5th,
    cancelled at 23:30 local on the 4th, is one calendar day before and so
    free under SUP-303 - even though under 24 hours of real time remain.
    """
    zone = MAK
    service_date = date(2027, 1, 5)
    # 21:00 IST on 4 Jan == 23:30 on 4 Jan in Makassar (UTC+8)
    request = to_utc(parse_ist("2027-01-04 21:00", IST))
    assert request.astimezone(zone).date() == date(2027, 1, 4)
    assert days_before(service_date, request, zone) == 1

    service = to_utc(local_service_datetime(service_date, time(9, 0), zone))
    assert hours_before(service, request) == Decimal("9.5")  # under 24h of real time


def test_hours_before_is_exact_decimal_not_float():
    request = to_utc(parse_ist("2026-12-05 10:10", IST))
    service = to_utc(local_service_datetime(date(2026, 12, 9), time(14, 0), BKK))
    result = hours_before(service, request)
    assert isinstance(result, Decimal)
    # 4 days minus 1h10m, computed in UTC: 98 h 20 min
    assert result == Decimal("98") + Decimal("20") / Decimal("60")


def test_hours_before_is_negative_once_the_service_has_happened():
    request = to_utc(parse_ist("2026-12-08 10:00", IST))
    service = to_utc(local_service_datetime(date(2026, 12, 5), time(14, 0), BKK))
    assert hours_before(service, request) < 0


def test_midnight_distances_drive_the_day_boundary_flag():
    # 23:00 local in Bangkok -> one hour until days_before ticks down
    request = to_utc(parse_ist("2026-12-13 21:30", IST))  # 23:00 BKK
    assert hours_to_next_local_midnight(request, BKK) == Decimal("1")
    assert hours_since_local_midnight(request, BKK) == Decimal("23")


def test_visa_with_no_service_time_falls_due_at_local_midnight():
    assert parse_time("") is None
    assert parse_time(None) is None
    moment = local_service_datetime(date(2026, 12, 8), parse_time(""), IST)
    assert moment.hour == 0 and moment.minute == 0


def test_service_time_parses_and_combines():
    assert parse_time("15:00") == time(15, 0)
    moment = local_service_datetime(parse_date("2026-12-19"), parse_time("15:00"), SIN)
    assert to_utc(moment).isoformat() == "2026-12-19T07:00:00+00:00"


def test_europe_zone_used_for_interlaken_is_zurich_not_paris():
    """Interlaken is in Switzerland; both happen to be UTC+1 in December."""
    moment = local_service_datetime(date(2026, 12, 11), time(14, 0), ZRH)
    assert to_utc(moment).isoformat() == "2026-12-11T13:00:00+00:00"


def test_to_utc_refuses_a_naive_datetime():
    with pytest.raises(ValueError):
        to_utc(datetime(2026, 12, 1, 10, 0))


def test_credit_note_expiry_is_twelve_calendar_months():
    assert add_months(date(2026, 12, 19), 12) == date(2027, 12, 19)
    assert add_months(date(2026, 12, 31), 12) == date(2027, 12, 31)
    # 29 Feb + 12 months clamps to 28 Feb rather than overflowing
    assert add_months(date(2028, 2, 29), 12) == date(2029, 2, 28)
