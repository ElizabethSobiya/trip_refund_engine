#!/usr/bin/env python3
"""Process the whole cancellation queue and write the batch outputs.

    python run_all.py                     # process at the derived instant
    python run_all.py --at "2026-12-19 10:00"
    python run_all.py --no-llm            # keyword reason classifier only

Writes:
    results/results.csv    one row per request, for a spreadsheet
    results/traces.json    the full reasoning for every request

and prints a summary table.

The processing instant defaults to the day after the data ends, 10:00 IST, so
the batch is reproducible: re-running it next March gives byte-identical
output. See engine.quote.default_processed_at for why that matters to CR-9001.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from engine.models import FLAG_MEANINGS, Flag, Quote, Status
from engine.money import fmt_inr
from engine.quote import default_processed_at, quote_all
from engine.repository import CsvRepository
from engine.timeutil import parse_ist

ROOT = Path(__file__).resolve().parent
RESULTS_DIR = ROOT / "results"

CSV_COLUMNS = [
    "request_id",
    "booking_id",
    "customer",
    "requested_at_ist",
    "processed_at",
    "status",
    "flags",
    "cancelled_value",
    "supplier_charges",
    "charge_min",
    "charge_max",
    "pyt_fee",
    "amount_paid",
    "refund_cash",
    "balance_due_cash",
    "credit_note",
    "balance_due_credit",
    "credit_note_expiry",
    "reason_category",
    "reason_method",
    "goodwill_suggestions",
    "summary",
]


# --------------------------------------------------------------------------- #
# row and trace shaping
# --------------------------------------------------------------------------- #

def _money(value: Decimal | None) -> str:
    """Plain digits for a spreadsheet; empty means "could not be determined"."""
    return "" if value is None else str(value)


def one_line_summary(result: Quote, judgement=None) -> str:
    """What an agent would say about this case in one sentence."""
    if result.status is Status.INVALID:
        return "Cannot be processed: " + "; ".join(result.errors)
    if result.status is Status.DUPLICATE:
        pointer = result.duplicate_of or "an earlier request"
        return f"Duplicate of {pointer}; already settled, nothing further to pay."

    parts: list[str] = []
    cancelled = len(result.cancelled_component_ids)
    if cancelled == 0:
        parts.append("Nothing on this request can still be cancelled")
    else:
        parts.append(
            f"{cancelled} of {len(result.components)} services cancelled, worth "
            f"{fmt_inr(result.cancelled_value)}"
        )

    if result.supplier_charges is None and result.charge_range is not None:
        parts.append(
            f"supplier charges undetermined ({fmt_inr(result.charge_range.minimum)} to "
            f"{fmt_inr(result.charge_range.maximum)})"
        )
    else:
        parts.append(f"suppliers keep {fmt_inr(result.supplier_charges)}")

    if result.cash.balance_due > 0:
        parts.append(
            f"customer owes {fmt_inr(result.cash.balance_due)} rather than being refunded"
        )
    else:
        parts.append(
            f"refund {fmt_inr(result.cash.refund)} in cash or "
            f"{fmt_inr(result.credit.refund)} as a credit note"
        )

    if result.status is Status.NEEDS_REVIEW:
        parts.append("needs a human before anything is quoted")

    return "; ".join(parts) + "."


def to_row(result: Quote, judgement=None) -> dict[str, str]:
    return {
        "request_id": result.request_id,
        "booking_id": result.booking_id,
        "customer": result.customer,
        "requested_at_ist": result.requested_at_ist.strftime("%Y-%m-%d %H:%M"),
        "processed_at": result.processed_at.strftime("%Y-%m-%d %H:%M"),
        "status": result.status.value,
        "flags": "|".join(f.value for f in result.flags),
        "cancelled_value": _money(result.cancelled_value),
        "supplier_charges": _money(result.supplier_charges),
        "charge_min": _money(result.charge_range.minimum if result.charge_range else None),
        "charge_max": _money(result.charge_range.maximum if result.charge_range else None),
        "pyt_fee": _money(result.cash.pyt_fee),
        "amount_paid": _money(result.amount_paid),
        "refund_cash": _money(result.cash.refund),
        "balance_due_cash": _money(result.cash.balance_due),
        "credit_note": _money(result.credit.refund),
        "balance_due_credit": _money(result.credit.balance_due),
        "credit_note_expiry": result.credit_note_expiry.isoformat(),
        "reason_category": judgement.category.value if judgement else "",
        "reason_method": judgement.method if judgement else "",
        "goodwill_suggestions": (
            " | ".join(s.headline for s in judgement.goodwill) if judgement else ""
        ),
        "summary": one_line_summary(result, judgement),
    }


def to_trace(result: Quote, judgement=None) -> dict:
    """The full reasoning, in a shape a human can read in a JSON viewer."""
    return {
        "request_id": result.request_id,
        "booking_id": result.booking_id,
        "customer": result.customer,
        "requested_at_ist": result.requested_at_ist.isoformat(),
        "processed_at": result.processed_at.isoformat(),
        "reason": result.reason,
        "status": result.status.value,
        "duplicate_of": result.duplicate_of,
        "errors": list(result.errors),
        "flags": [
            {"flag": f.value, "means": FLAG_MEANINGS.get(f, "")} for f in result.flags
        ],
        "money": {
            "cancelled_value": _money(result.cancelled_value),
            "retained_value": _money(result.retained_value),
            "supplier_charges": _money(result.supplier_charges),
            "charge_range": (
                {
                    "minimum": _money(result.charge_range.minimum),
                    "maximum": _money(result.charge_range.maximum),
                    "undetermined_components": list(
                        result.charge_range.unknown_component_ids
                    ),
                }
                if result.charge_range
                else None
            ),
            "amount_paid": _money(result.amount_paid),
            "refunds_already_issued": _money(result.refunds_already_issued),
            "prior_charges_and_fees": _money(result.prior_charges_and_fees),
            "cash": {
                "refund": _money(result.cash.refund),
                "balance_due": _money(result.cash.balance_due),
                "pyt_fee": _money(result.cash.pyt_fee),
            },
            "credit": {
                "refund": _money(result.credit.refund),
                "balance_due": _money(result.credit.balance_due),
                "pyt_fee": _money(result.credit.pyt_fee),
            },
            "credit_note_expiry": result.credit_note_expiry.isoformat(),
        },
        "components": [
            {
                "component_id": c.component_id,
                "type": c.type,
                "description": c.description,
                "supplier": f"{c.supplier_id} {c.supplier_name}",
                "city": c.city,
                "timezone": c.timezone,
                "service_local": c.service_local.isoformat(),
                "service_utc": c.service_utc.isoformat(),
                "hours_before": str(c.hours_before),
                "days_before": c.days_before,
                "cancelled": c.cancelled,
                "already_used": c.already_used,
                "policy": {
                    "window": c.window_description,
                    "charge_rule": c.window_charge_description,
                    "source_clause": c.source_clause,
                    "confidence": c.policy_confidence.value,
                },
                "charge": {
                    "sell_price_inr": _money(c.sell_price_inr),
                    "raw_supplier_currency": _money(c.raw_charge_supplier_ccy),
                    "raw_currency": c.raw_charge_currency,
                    "raw_inr": _money(c.raw_charge_inr),
                    "customer_inr": _money(c.customer_charge_inr),
                    "fx_rate": _money(c.fx_rate),
                    "fx_date_used": c.fx_date_used.isoformat() if c.fx_date_used else None,
                },
                "explanation": c.explanation,
                "flags": [f.value for f in c.flags],
            }
            for c in result.components
        ],
        "trace": [
            {"step": s.step, "detail": s.detail, "value": s.value} for s in result.trace
        ],
        "assumptions": list(result.assumptions),
        "judgement": (
            {
                "reason_category": judgement.category.value,
                "method": judgement.method,
                "goodwill": [
                    {
                        "headline": s.headline,
                        "detail": s.detail,
                        "waives_pyt_fee": s.waives_pyt_fee,
                    }
                    for s in judgement.goodwill
                ],
                "customer_message": judgement.message,
            }
            if judgement
            else None
        ),
        "summary": one_line_summary(result, judgement),
    }


# --------------------------------------------------------------------------- #
# console output
# --------------------------------------------------------------------------- #

def print_summary(results: list[Quote], judgements: dict) -> None:
    columns = [
        ("request", 9), ("booking", 11), ("status", 13), ("cancelled", 13),
        ("charges", 13), ("fee", 9), ("refund cash", 13), ("credit note", 13),
    ]
    header = "  ".join(name.ljust(width) for name, width in columns)
    rule = "-" * len(header)
    print()
    print(rule)
    print(header)
    print(rule)
    for result in results:
        charges = (
            fmt_inr(result.supplier_charges)
            if result.supplier_charges is not None
            else f"{fmt_inr(result.charge_range.minimum)}+"
        )
        cash = (
            f"-{fmt_inr(result.cash.balance_due)}"
            if result.cash.balance_due
            else fmt_inr(result.cash.refund)
        )
        credit = (
            f"-{fmt_inr(result.credit.balance_due)}"
            if result.credit.balance_due
            else fmt_inr(result.credit.refund)
        )
        print(
            "  ".join([
                result.request_id.ljust(9),
                result.booking_id.ljust(11),
                result.status.value.ljust(13),
                fmt_inr(result.cancelled_value).ljust(13),
                charges.ljust(13),
                fmt_inr(result.cash.pyt_fee).ljust(9),
                cash.ljust(13),
                credit.ljust(13),
            ])
        )
    print(rule)

    by_status: dict[str, int] = {}
    for result in results:
        by_status[result.status.value] = by_status.get(result.status.value, 0) + 1
    print(
        "  ".join(f"{status}: {count}" for status, count in sorted(by_status.items()))
        + f"   (total {len(results)})"
    )

    needs_review = [r for r in results if r.status is Status.NEEDS_REVIEW]
    if needs_review:
        print()
        print("Needs review:")
        for result in needs_review:
            reasons = [
                FLAG_MEANINGS[f] for f in result.flags
                if f in {Flag.MISSING_POLICY, Flag.AMBIGUOUS_POLICY,
                         Flag.VISA_STATUS_UNKNOWN, Flag.PAX_MISMATCH}
            ]
            print(f"  {result.request_id}  {result.booking_id}")
            for reason in reasons:
                print(f"      - {reason}")
            if result.charge_range:
                print(
                    f"      - charge is between "
                    f"{fmt_inr(result.charge_range.minimum)} and "
                    f"{fmt_inr(result.charge_range.maximum)}"
                )

    flag_counts: dict[str, int] = {}
    for result in results:
        for flag in result.flags:
            flag_counts[flag.value] = flag_counts.get(flag.value, 0) + 1
    if flag_counts:
        print()
        print("Flags raised:")
        for flag, count in sorted(flag_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {count:>2}  {flag}")

    total_cash = sum((r.cash.refund for r in results), Decimal("0"))
    total_credit = sum((r.credit.refund for r in results), Decimal("0"))
    total_owed = sum((r.cash.balance_due for r in results), Decimal("0"))
    total_fees = sum((r.cash.pyt_fee for r in results), Decimal("0"))
    print()
    print(f"Cash refunds across the queue   {fmt_inr(total_cash)}")
    print(f"If every customer took credit   {fmt_inr(total_credit)}")
    print(f"Balances owed to Pickyourtrail  {fmt_inr(total_owed)}")
    print(f"Pickyourtrail fees retained     {fmt_inr(total_fees)}")


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def _display_path(path: Path) -> str:
    """How to show an output path in the summary.

    Relative to the repository when it sits inside it, because that is the
    short, readable form for the default `results/` directory. Otherwise as
    given: `--out` accepts a relative path or somewhere outside the repo
    entirely, and `Path.relative_to` raises for both of those.
    """
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--at", metavar="'YYYY-MM-DD HH:MM'",
        help="processing instant in IST (default: the day after the data ends, 10:00)",
    )
    parser.add_argument("--data", default=str(ROOT / "data"))
    parser.add_argument("--config", default=str(ROOT / "config"))
    parser.add_argument("--out", default=str(RESULTS_DIR))
    parser.add_argument(
        "--no-llm", action="store_true",
        help="skip the optional LLM reason classifier and tone rewrite",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="write the files without the summary table"
    )
    args = parser.parse_args(argv)

    repository = CsvRepository(args.data, args.config)
    snapshot = repository.load_snapshot()
    settings = repository.load_settings()

    report = snapshot.validation_report
    if report and report.warnings and not args.quiet:
        print(f"Loaded {len(snapshot.requests)} requests. Validation: {report.summary()}")
        for finding in report.warnings:
            print(f"  warning {finding}")

    processed_at = (
        parse_ist(args.at, snapshot.timezones.request_tz)
        if args.at
        else default_processed_at(snapshot)
    )
    if not args.quiet:
        print(f"Processing as of {processed_at:%d %b %Y %H:%M} IST")

    results = quote_all(snapshot, settings, processed_at=processed_at)

    judgements = _judge(results, snapshot, settings, use_llm=not args.no_llm)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    csv_path = out_dir / "results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for result in results:
            writer.writerow(to_row(result, judgements.get(result.request_id)))

    traces_path = out_dir / "traces.json"
    traces_path.write_text(
        json.dumps(
            {
                "generated_for": "Pickyourtrail cancellation queue",
                "processed_at": processed_at.isoformat(),
                "settings": settings.model_dump(mode="json"),
                "validation": {
                    "errors": [str(f) for f in (report.errors if report else [])],
                    "warnings": [str(f) for f in (report.warnings if report else [])],
                },
                "requests": [
                    to_trace(r, judgements.get(r.request_id)) for r in results
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    if not args.quiet:
        print_summary(results, judgements)
        print()
        print(f"Wrote {_display_path(csv_path)} ({len(results)} rows)")
        print(f"Wrote {_display_path(traces_path)}")

    return 0


def _judge(results, snapshot, settings, use_llm: bool) -> dict:
    """Attach the judgement layer if it is available.

    Kept optional so the batch still runs if the judgement package is being
    worked on, and so --no-llm is a one-word way to get deterministic output.
    """
    try:
        from judgement.goodwill import judge_quote
    except ImportError:
        return {}
    return {
        result.request_id: judge_quote(result, snapshot, settings, use_llm=use_llm)
        for result in results
    }


if __name__ == "__main__":
    sys.exit(main())
