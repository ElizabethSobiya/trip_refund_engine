#!/usr/bin/env python3
"""An independent recomputation of three requests, used to check the engine.

This script deliberately imports nothing from engine/. It reads the raw CSVs,
hard-codes the three supplier policies it needs straight from the wording in
supplier_policies.md, and works the three cases out from first principles. If
it agreed with the engine because it shared code with the engine, it would be
proving nothing.

    python tools/independent_check.py

Exits non-zero on any mismatch.

Cases chosen to cover different machinery:
    CR-9002  a Europe trip: a 30% partial band, a per-passenger fee in USD on
             an INR contract, the vague SUP-109 policy sitting on its free side,
             and the 1% fee slab
    CR-9008  a part-paid Thailand trip: three non-refundable components and the
             3% fee slab
    CR-9017  a single component cancelled out of a live booking: the retained
             value path, and a fee of 2,350.50 that must round to 2,350
"""

from __future__ import annotations

import csv
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(__file__).resolve().parents[1] / "data"
RESULTS = Path(__file__).resolve().parents[1] / "results" / "results.csv"

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")

CITY_TZ = {
    "Delhi": "Asia/Kolkata", "Mumbai": "Asia/Kolkata", "Bengaluru": "Asia/Kolkata",
    "Chennai": "Asia/Kolkata", "Bangkok": "Asia/Bangkok", "Phuket": "Asia/Bangkok",
    "Krabi": "Asia/Bangkok", "Singapore": "Asia/Singapore", "Ubud": "Asia/Makassar",
    "Seminyak": "Asia/Makassar", "Denpasar": "Asia/Makassar", "Paris": "Europe/Paris",
    "Interlaken": "Europe/Zurich", "Zurich": "Europe/Zurich",
    "Amsterdam": "Europe/Amsterdam",
}

# The three cases, worked out by reading supplier_policies.md directly.
# Each entry answers: given this many whole days / hours before the service,
# what does this supplier keep? Written out longhand on purpose.


def read(name):
    with (DATA / name).open(newline="", encoding="utf-8-sig") as handle:
        return [
            {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
            for row in csv.DictReader(handle)
        ]


def money(text):
    return Decimal(str(text).replace(",", ""))


def rupees(value):
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)


def service_utc(row):
    zone = ZoneInfo(CITY_TZ[row["city"]])
    clock = row["service_time_local"] or "00:00"
    local = datetime.combine(
        datetime.strptime(row["service_date"], "%Y-%m-%d").date(),
        datetime.strptime(clock, "%H:%M").time(),
        tzinfo=zone,
    )
    return local.astimezone(UTC)


def hours_between(later, earlier):
    delta = later - earlier
    return (
        Decimal(delta.days) * Decimal("86400") + Decimal(delta.seconds)
    ) / Decimal("3600")


def whole_days_before(row, request_utc):
    zone = ZoneInfo(CITY_TZ[row["city"]])
    service_date = datetime.strptime(row["service_date"], "%Y-%m-%d").date()
    return (service_date - request_utc.astimezone(zone).date()).days


def fx_rate(currency, on):
    """Rate on the date, else the latest earlier date."""
    if currency == "INR":
        return Decimal("1")
    rows = [r for r in read("fx_rates.csv") if r["currency"] == currency]
    exact = [r for r in rows if r["date"] == on.isoformat()]
    if exact:
        return money(exact[0]["inr_per_unit"])
    earlier = sorted(r for r in (x["date"] for x in rows) if r < on.isoformat())
    if not earlier:
        raise SystemExit(f"no FX for {currency} on or before {on}")
    return money(
        next(r["inr_per_unit"] for r in rows if r["date"] == earlier[-1])
    )


# --------------------------------------------------------------------------- #
# the charge rules, transcribed by hand from supplier_policies.md
# --------------------------------------------------------------------------- #

def charge_for(row, request_utc, request_date, travellers):
    """Return the supplier's charge in INR, or None if undeterminable."""
    supplier = row["supplier_id"]
    sell = money(row["sell_price_inr"])
    days = whole_days_before(row, request_utc)
    hours = hours_between(service_utc(row), request_utc)

    # --- hotels ---------------------------------------------------------- #
    if supplier == "SUP-101":        # free until 3 days before, else 100%
        return Decimal("0") if days >= 3 else sell
    if supplier == "SUP-102":        # >7 free, 7..3 half, <3 full
        if days > 7:
            return Decimal("0")
        if days >= 3:
            return rupees(sell / 2)
        return sell
    if supplier == "SUP-103":        # >=10 free, 9..5 half, <5 full
        if days >= 10:
            return Decimal("0")
        if days >= 5:
            return rupees(sell / 2)
        return sell
    if supplier == "SUP-107":        # free until 5 days before, else 100%
        return Decimal("0") if days >= 5 else sell
    if supplier == "SUP-108":        # >=14 free, 13..7 thirty per cent, <7 full
        if days >= 14:
            return Decimal("0")
        if days >= 7:
            return rupees(sell * Decimal("30") / Decimal("100"))
        return sell
    if supplier == "SUP-109":        # charges apply within 7 days, amount unstated
        return Decimal("0") if days >= 7 else None
    if supplier == "SUP-110":        # free until 2 days before, else 100%
        return Decimal("0") if days >= 2 else sell

    # --- activities ------------------------------------------------------ #
    if supplier == "SUP-201":        # free at 24h or more before the start
        return Decimal("0") if hours >= 24 else sell
    if supplier == "SUP-202":        # non-refundable once booked
        return sell
    if supplier == "SUP-207":        # free until 24h before
        return Decimal("0") if hours >= 24 else sell

    # --- transfers ------------------------------------------------------- #
    if supplier == "SUP-301":        # free to 24h, else THB 1,500 per transfer
        if hours >= 24:
            return Decimal("0")
        return min(sell, rupees(Decimal("1500") * fx_rate("THB", request_date)))
    if supplier == "SUP-304":        # free to 48h, else 100%
        return Decimal("0") if hours >= 48 else sell

    # --- flights --------------------------------------------------------- #
    if supplier == "SUP-401":        # saver, non-refundable
        return sell
    if supplier == "SUP-403":        # USD 150 per passenger, before departure
        fee = Decimal("150") * Decimal(travellers) * fx_rate("USD", request_date)
        return min(sell, rupees(fee))
    if supplier == "SUP-404":        # free if MORE than 24h out, else EUR 120 pp
        if hours > 24:
            return Decimal("0")
        fee = Decimal("120") * Decimal(travellers) * fx_rate("EUR", request_date)
        return min(sell, rupees(fee))
    if supplier == "SUP-406":        # value fare, non-refundable
        return sell

    # --- paperwork ------------------------------------------------------- #
    if supplier in ("SUP-501", "SUP-601"):   # non-refundable once submitted/issued
        return sell

    raise SystemExit(f"this check does not cover {supplier}; add it by hand")


def fee_on(value):
    """The published slab table, flat rate on the whole value."""
    if value <= Decimal("100000"):
        rate = Decimal("5")
    elif value <= Decimal("200000"):
        rate = Decimal("3")
    else:
        rate = Decimal("1")
    return rupees(value * rate / Decimal("100"))


# --------------------------------------------------------------------------- #

def recompute(request_id, processed_at):
    requests = {r["request_id"]: r for r in read("cancellation_requests.csv")}
    bookings = {b["booking_id"]: b for b in read("bookings.csv")}
    components = read("components.csv")
    payments = read("payments.csv")

    request = requests[request_id]
    booking = bookings[request["booking_id"]]
    travellers = int(booking["travellers"])

    request_local = datetime.strptime(request["requested_at_ist"], "%Y-%m-%d %H:%M").replace(
        tzinfo=IST
    )
    request_utc = request_local.astimezone(UTC)
    request_date = request_local.date()
    departure = datetime.strptime(booking["departure_date"], "%Y-%m-%d").date()

    mine = [c for c in components if c["booking_id"] == booking["booking_id"]]
    wanted = (
        [c["component_id"] for c in mine]
        if request["cancel"].strip().upper() == "ALL"
        else [p.strip() for p in request["cancel"].split(",") if p.strip()]
    )

    cancelled, charges, undetermined = [], [], []
    for row in mine:
        if row["component_id"] not in wanted:
            continue
        # already used?
        if row["type"] in ("visa", "insurance"):
            if request_date > departure:
                continue
        elif service_utc(row) <= request_utc:
            continue
        cancelled.append(row)
        charge = charge_for(row, request_utc, request_date, travellers)
        if charge is None:
            undetermined.append(row["component_id"])
        charges.append(charge)

    cancelled_value = sum((money(c["sell_price_inr"]) for c in cancelled), Decimal("0"))
    known = sum((c for c in charges if c is not None), Decimal("0"))
    worst_case = known + sum(
        (money(c["sell_price_inr"]) for c in cancelled if c["component_id"] in undetermined),
        Decimal("0"),
    )

    paid = sum(
        (
            money(p["amount_inr"])
            for p in payments
            if p["booking_id"] == booking["booking_id"]
            and datetime.strptime(p["payment_date"], "%Y-%m-%d").date() <= processed_at
        ),
        Decimal("0"),
    )

    fee = fee_on(cancelled_value)
    headroom = max(Decimal("0"), cancelled_value - worst_case)
    fee = min(fee, headroom)

    retained = money(booking["total_value_inr"]) - cancelled_value
    net_credit = paid - retained - worst_case
    net_cash = net_credit - fee

    return {
        "request_id": request_id,
        "cancelled_value": cancelled_value,
        "supplier_charges": None if undetermined else known,
        "pyt_fee": fee,
        "amount_paid": paid,
        "refund_cash": max(Decimal("0"), net_cash),
        "balance_due_cash": max(Decimal("0"), -net_cash),
        "credit_note": max(Decimal("0"), net_credit),
    }


def main():
    if not RESULTS.exists():
        print(f"{RESULTS} not found - run `python run_all.py` first", file=sys.stderr)
        return 2

    with RESULTS.open(newline="", encoding="utf-8") as handle:
        engine_rows = {r["request_id"]: r for r in csv.DictReader(handle)}

    processed_at = datetime.strptime(
        engine_rows["CR-9001"]["processed_at"], "%Y-%m-%d %H:%M"
    ).date()

    fields = [
        "cancelled_value", "supplier_charges", "pyt_fee", "amount_paid",
        "refund_cash", "balance_due_cash", "credit_note",
    ]
    failures = []
    print(f"Independent recomputation, processing as of {processed_at}")
    print("(no imports from engine/; policies transcribed by hand)\n")

    for request_id in ("CR-9002", "CR-9008", "CR-9017"):
        mine = recompute(request_id, processed_at)
        theirs = engine_rows[request_id]
        print(f"{request_id}")
        for field in fields:
            expected = mine[field]
            actual = theirs[field]
            actual_value = None if actual == "" else money(actual)
            agree = (
                expected is None and actual_value is None
            ) or (
                expected is not None
                and actual_value is not None
                and expected == actual_value
            )
            mark = "ok  " if agree else "FAIL"
            shown_mine = "undetermined" if expected is None else f"{expected:,}"
            shown_theirs = "undetermined" if actual_value is None else f"{actual_value:,}"
            print(f"   {mark} {field:<18} independent={shown_mine:>14}  engine={shown_theirs:>14}")
            if not agree:
                failures.append((request_id, field, shown_mine, shown_theirs))
        print()

    if failures:
        print(f"{len(failures)} MISMATCH(ES) - stopping:")
        for request_id, field, mine_v, theirs_v in failures:
            print(f"   {request_id} {field}: independent {mine_v} vs engine {theirs_v}")
        return 1

    print("All three requests agree on every figure.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
