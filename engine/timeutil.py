"""Time zone arithmetic.

Two different clocks meet in every cancellation:

  * ``requested_at_ist`` - when the customer asked, in Asia/Kolkata
  * ``service_date`` + ``service_time_local`` - when the service happens, in
    the time zone of the component's city

Nothing may be compared until both are in UTC. Comparing the wall clocks
directly is the single most expensive mistake available here: CR-9020's Phi Phi
tour looks 24.5 hours away on the wall clock (10:30 on the 18th to 11:00 on the
19th) and is in fact 23 hours away, which flips a free cancellation into a 100%
charge.

Two measures come out of this module and they are deliberately different:

  hours_before  a real elapsed duration, measured in UTC
  days_before   a count of calendar days, measured in the service city, because
                "3 days before check-in" is a date difference a hotel reads off
                a calendar, not a 72-hour stopwatch
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

SECONDS_PER_HOUR = Decimal("3600")

#: Visa and insurance carry no service time. They are treated as falling due at
#: the start of their service date, local time.
DEFAULT_SERVICE_TIME = time(0, 0)


class TimezoneRegistry:
    """City -> IANA zone, loaded from config/timezones.yaml."""

    def __init__(self, cities: dict[str, str], request_tz: str = "Asia/Kolkata"):
        self._cities = dict(cities)
        self.request_tz_name = request_tz
        self.request_tz = ZoneInfo(request_tz)

    def zone_name(self, city: str) -> str:
        try:
            return self._cities[city]
        except KeyError:
            raise KeyError(
                f"no time zone configured for city {city!r}; add it to config/timezones.yaml"
            ) from None

    def zone(self, city: str) -> ZoneInfo:
        return ZoneInfo(self.zone_name(city))

    def known_cities(self) -> list[str]:
        return sorted(self._cities)

    def __contains__(self, city: object) -> bool:
        return city in self._cities


def parse_ist(stamp: str, tz: ZoneInfo) -> datetime:
    """Parse ``YYYY-MM-DD HH:MM`` into an aware datetime in ``tz``."""
    text = stamp.strip()
    for layout in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, layout).replace(tzinfo=tz)
        except ValueError:
            continue
    raise ValueError(f"cannot parse timestamp {stamp!r}")


def parse_date(text: str) -> date:
    return datetime.strptime(text.strip(), "%Y-%m-%d").date()


def parse_time(text: str | None) -> time | None:
    """Parse ``HH:MM``. Blank means the component has no service time."""
    if text is None or not text.strip():
        return None
    return datetime.strptime(text.strip(), "%H:%M").time()


def local_service_datetime(
    service_date: date, service_time: time | None, zone: ZoneInfo
) -> datetime:
    """Combine a service date and (possibly absent) time into a local datetime."""
    return datetime.combine(service_date, service_time or DEFAULT_SERVICE_TIME, tzinfo=zone)


def to_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("refusing to convert a naive datetime to UTC")
    return moment.astimezone(ZoneInfo("UTC"))


def hours_before(service_utc: datetime, request_utc: datetime) -> Decimal:
    """Elapsed hours from the request to the service, as an exact Decimal.

    Negative when the service is already in the past.
    """
    delta = service_utc - request_utc
    seconds = Decimal(delta.days) * Decimal("86400") + Decimal(delta.seconds)
    seconds += Decimal(delta.microseconds) / Decimal("1000000")
    return seconds / SECONDS_PER_HOUR


def days_before(service_date: date, request_utc: datetime, service_zone: ZoneInfo) -> int:
    """Whole calendar days between the request and the service date.

    The request instant is first re-expressed in the service city's zone, then
    only the dates are subtracted. A request at 21:00 IST on 13 Dec is already
    22:30 in Bangkok on the 13th, and 2026-12-14 in Tokyo would be a different
    answer again - which is exactly why the city's own calendar is the one that
    counts.
    """
    request_local_date = request_utc.astimezone(service_zone).date()
    return (service_date - request_local_date).days


def hours_to_next_local_midnight(request_utc: datetime, service_zone: ZoneInfo) -> Decimal:
    """Hours until ``days_before`` ticks down by one."""
    local = request_utc.astimezone(service_zone)
    next_midnight = datetime.combine(
        local.date() + timedelta(days=1), time(0, 0), tzinfo=service_zone
    )
    return hours_before(to_utc(next_midnight), request_utc)


def hours_since_local_midnight(request_utc: datetime, service_zone: ZoneInfo) -> Decimal:
    """Hours since ``days_before`` last ticked down by one."""
    local = request_utc.astimezone(service_zone)
    midnight = datetime.combine(local.date(), time(0, 0), tzinfo=service_zone)
    return hours_before(request_utc, to_utc(midnight))


def add_months(start: date, months: int) -> date:
    """Calendar-month addition, clamping to the end of a short month.

    Used only for the credit note expiry (12 months from processing).
    """
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = start.day
    while True:
        try:
            return date(year, month, day)
        except ValueError:
            day -= 1
