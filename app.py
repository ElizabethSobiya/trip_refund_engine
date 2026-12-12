"""Streamlit app for the Pickyourtrail support desk.

    streamlit run app.py

Three pages:

  Queue     every request, with status and flags, filterable
  Case      one request in full: the per-component working, a timeline showing
            where the request falls against the supplier's windows, the two
            options side by side, goodwill toggles, and the customer message
  Policies  the structured windows next to the supplier's original wording

The app owns no calculation. It loads a snapshot, replays the queue through
engine.quote_all, and renders what comes back. Any number on screen can be
traced to a step in the Quote's own trace.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import streamlit as st

from engine.models import FLAG_MEANINGS, Basis, Confidence, Flag, Quote, Status
from engine.money import fmt_amount, fmt_inr
from engine.quote import default_processed_at, quote_all
from engine.repository import CsvRepository
from judgement.goodwill import judge_quote, with_fee_waived

st.set_page_config(
    page_title="PYT cancellation refunds",
    page_icon="🧾",
    layout="wide",
)

# Streamlit's defaults are tuned for a reading-width article, not for a desk
# tool with fifteen-column tables. Out of the box there is a deep band of air
# above the first heading and another gap under every heading, which pushes
# the figures an agent came to read below the fold. These are the smallest
# values that still keep the sections visually apart.
#
# Selectors are doubled up (class and data-testid) because Streamlit has
# renamed these containers before and will again. If an upgrade makes this
# stylesheet a no-op the app still works, it is just roomier.
COMPACT_LAYOUT = """
<style>
  /* The band above the first element on every page. */
  .stMainBlockContainer,
  [data-testid="stMainBlockContainer"] {
      padding-top: 2.75rem !important;
      padding-bottom: 3rem !important;
  }

  /* The gap a heading leaves under itself, before its caption or its table. */
  [data-testid="stHeading"] h1,
  [data-testid="stHeading"] h2,
  [data-testid="stHeading"] h3 {
      padding-top: 0 !important;
      padding-bottom: 0.2rem !important;
      margin-bottom: 0 !important;
  }

  /* A caption sits with the heading it explains, not adrift below it. */
  [data-testid="stHeading"] + [data-testid="stCaptionContainer"] {
      margin-top: -0.35rem !important;
  }

  /* st.divider is a rule between sections, not a chapter break. */
  [data-testid="stMainBlockContainer"] hr {
      margin-top: 1.1rem !important;
      margin-bottom: 1.1rem !important;
  }

  /* The toolbar strip is empty now that the deploy button is gone. */
  [data-testid="stAppHeader"],
  [data-testid="stHeader"] {
      height: 2.5rem !important;
      background: transparent !important;
  }

  /* Metric rows and filter rows read as one band, not three. */
  [data-testid="stMetric"] { padding: 0.35rem 0 !important; }
</style>
"""
st.markdown(COMPACT_LAYOUT, unsafe_allow_html=True)

STATUS_BADGE = {
    Status.READY: ("🟢", "Ready"),
    Status.NEEDS_REVIEW: ("🟡", "Needs review"),
    Status.DUPLICATE: ("🔵", "Duplicate"),
    Status.INVALID: ("🔴", "Invalid"),
}

CONFIDENCE_BADGE = {
    Confidence.CLEAR: "🟢 Clear",
    Confidence.VAGUE: "🟡 Vague",
    Confidence.MISSING: "🔴 Missing",
}

# What to show where there is no value. Three cases, kept apart on purpose:
# a field that does not apply to this row, an amount nobody could work out,
# and an empty list.
NOT_APPLICABLE = "N/A"
UNKNOWN = "Not determined"
NONE_AT_ALL = "None"


def cap(text: str | None, blank: str = NOT_APPLICABLE) -> str:
    """First letter upper case, for engine strings that read mid-sentence there.

    The engine writes window descriptions to sit inside a sentence ("Lufthansa
    charge nothing more than 24 hours before"), so they start lower case. On
    screen the same string is a table cell of its own and starts with a capital.
    """
    if not text:
        return blank
    return text[0].upper() + text[1:]


def pretty(value: str) -> str:
    """A stored value as a reader sees it: change_of_plans -> Change of plans."""
    return cap(value.replace("_", " "))


def inr(amount) -> str:
    """Rupees for the screen. An amount we could not work out says so."""
    return fmt_inr(amount, blank=UNKNOWN)


def yes_no(value: bool) -> str:
    return "Yes" if value else "No"


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #

@st.cache_resource(show_spinner="Loading the data pack...")
def load():
    repository = CsvRepository("data", "config")
    snapshot = repository.load_snapshot()
    settings = repository.load_settings()
    processed_at = default_processed_at(snapshot)
    quotes = quote_all(snapshot, settings, processed_at=processed_at)
    judgements = {
        q.request_id: judge_quote(q, snapshot, settings, use_llm=False) for q in quotes
    }
    return snapshot, settings, processed_at, quotes, judgements


# --------------------------------------------------------------------------- #
# small renderers
# --------------------------------------------------------------------------- #

def status_badge(status: Status) -> str:
    icon, label = STATUS_BADGE[status]
    return f"{icon} {label}"


def flag_chips(flags, inline: bool = True) -> str:
    if not flags:
        return NONE_AT_ALL
    return "  ".join(f"`{f.value}`" for f in flags) if inline else ""


def timeline(component, policy) -> None:
    """A one-line map of the supplier's windows and where this request falls.

    Only drawn for timed policies: an ANYTIME policy has no axis to place
    anything on, and saying so is more honest than drawing a meaningless bar.
    """
    timed = [w for w in policy.windows if w.basis in (Basis.HOURS, Basis.CALENDAR_DAYS)]
    if not timed:
        st.caption(
            f"{policy.name} applies one rule at any notice "
            f"({policy.windows[0].describe_charge()}), so there is no deadline to plot."
        )
        return

    unit = "days" if timed[0].basis is Basis.CALENDAR_DAYS else "hours"
    measured = (
        Decimal(component.days_before)
        if timed[0].basis is Basis.CALENDAR_DAYS
        else component.hours_before
    )

    edges = sorted(
        {w.min_before for w in timed if w.min_before is not None}
        | {w.max_before for w in timed if w.max_before is not None},
        reverse=True,
    )

    rows = []
    for window in sorted(
        timed,
        key=lambda w: (w.min_before if w.min_before is not None else Decimal("-1e18")),
        reverse=True,
    ):
        applies = window.source_clause == component.source_clause
        rows.append(
            {
                "Applies": "➤" if applies else "",
                "When": cap(window.describe_window()),
                "What the supplier charges": cap(window.describe_charge()),
            }
        )
    st.dataframe(rows, hide_index=True, use_container_width=True)

    marker = f"**{measured} {unit} before**"
    deadline_text = ", ".join(f"{e} {unit}" for e in edges)
    st.caption(
        f"This request sits at {marker}. "
        f"{policy.supplier_id}'s deadlines are at {deadline_text} before the service. "
        + (
            "It sits within two hours of a deadline, so check the clock before "
            "quoting anything."
            if Flag.NEAR_BOUNDARY in component.flags
            else ""
        )
    )


def component_table(result: Quote) -> None:
    rows = []
    for component in result.components:
        if component.cancelled:
            state = "Cancelled"
        elif component.already_used:
            state = "Already used"
        elif Flag.OVERLAPPING_REQUEST in component.flags:
            state = "Cancelled by an earlier request"
        else:
            state = "Kept"
        rows.append(
            {
                "Line": component.component_id.rsplit("-", 1)[-1],
                "Description": component.description,
                "Supplier": f"{component.supplier_id} {component.supplier_name}",
                "Service starts (local)": component.service_local.strftime(
                    "%d %b %Y %H:%M"
                ),
                "Time zone": component.timezone.split("/")[-1],
                "Hours before": (
                    f"{component.hours_before:.1f}"
                    if component.cancelled
                    else NOT_APPLICABLE
                ),
                "Days before": (
                    component.days_before if component.cancelled else NOT_APPLICABLE
                ),
                "Window applied": cap(component.window_description),
                "What the supplier charges": cap(
                    component.window_charge_description
                ),
                "Charge in supplier currency": (
                    fmt_amount(
                        component.raw_charge_supplier_ccy,
                        component.raw_charge_currency or "",
                    )
                    if component.raw_charge_supplier_ccy is not None
                    else NOT_APPLICABLE
                ),
                "Exchange rate used": (
                    f"{component.fx_rate} on {component.fx_date_used:%d %b}"
                    if component.fx_rate is not None and component.fx_date_used
                    else NOT_APPLICABLE
                ),
                "Price paid": inr(component.sell_price_inr),
                "Charge to the customer": (
                    inr(component.customer_charge_inr)
                    if component.cancelled
                    else NOT_APPLICABLE
                ),
                "State": state,
            }
        )
    st.dataframe(rows, hide_index=True, use_container_width=True)


def options_side_by_side(result: Quote, label: str = "") -> None:
    left, middle, right = st.columns([1, 1, 1])
    suffix = f" ({label})" if label else ""

    with left:
        st.markdown(f"##### Cash refund{suffix}")
        if result.cash.balance_due > 0:
            st.metric("Customer owes us", inr(result.cash.balance_due))
        else:
            st.metric("Refund to the customer", inr(result.cash.refund))
        st.caption(f"Pickyourtrail fee charged: {inr(result.cash.pyt_fee)}")

    with middle:
        st.markdown(f"##### Credit note{suffix}")
        if result.credit.balance_due > 0:
            st.metric("Customer owes us", inr(result.credit.balance_due))
        else:
            st.metric("Credit note value", inr(result.credit.refund))
        st.caption(
            f"Fee waived. Valid until {result.credit_note_expiry:%d %B %Y}."
        )

    with right:
        st.markdown("##### Difference")
        difference = result.credit.refund - result.cash.refund
        if result.cash.balance_due > 0 or result.credit.balance_due > 0:
            difference = result.cash.balance_due - result.credit.balance_due
            st.metric("Less owed on a credit note", inr(difference))
        else:
            st.metric("Credit note is worth more by", inr(difference))
        st.caption("The difference is exactly the Pickyourtrail fee.")


# --------------------------------------------------------------------------- #
# pages
# --------------------------------------------------------------------------- #

def page_queue(quotes, judgements) -> None:
    st.header("Cancellation queue")
    st.caption(
        f"{len(quotes)} requests, oldest first. "
        "Status is the single verdict; flags are everything worth knowing."
    )

    all_statuses = [s.value for s in Status]
    all_flags = sorted({f.value for q in quotes for f in q.flags})

    filters = st.columns([2, 3, 2])
    with filters[0]:
        chosen_statuses = st.multiselect("Status", all_statuses, default=[])
    with filters[1]:
        chosen_flags = st.multiselect("Flags", all_flags, default=[])
    with filters[2]:
        search = st.text_input(
            "Search", placeholder="Request, booking or customer"
        )

    shown = []
    for result in quotes:
        if chosen_statuses and result.status.value not in chosen_statuses:
            continue
        if chosen_flags and not set(chosen_flags) & {f.value for f in result.flags}:
            continue
        if search:
            haystack = " ".join(
                [result.request_id, result.booking_id, result.customer, result.reason]
            ).lower()
            if search.lower() not in haystack:
                continue
        shown.append(result)

    counts = {s: 0 for s in Status}
    for result in quotes:
        counts[result.status] += 1
    summary = st.columns(4)
    for column, status in zip(summary, Status):
        icon, label = STATUS_BADGE[status]
        column.metric(f"{icon} {label}", counts[status])

    st.divider()
    if not shown:
        st.info("Nothing matches those filters.")
        return

    st.caption(f"Showing {len(shown)} of {len(quotes)}")
    st.dataframe(
        [
            {
                "Status": status_badge(r.status),
                "Request": r.request_id,
                "Booking": r.booking_id,
                "Customer": r.customer,
                "Requested (IST)": r.requested_at_ist.strftime("%d %b %H:%M"),
                "Reason": r.reason,
                "Reason category": pretty(judgements[r.request_id].category.value),
                "Value cancelled": inr(r.cancelled_value),
                "Supplier charges": (
                    inr(r.supplier_charges)
                    if r.supplier_charges is not None
                    else f"{inr(r.charge_range.minimum)}+"
                ),
                "Our fee": inr(r.cash.pyt_fee),
                "Cash refund": (
                    f"Owes {inr(r.cash.balance_due)}"
                    if r.cash.balance_due
                    else inr(r.cash.refund)
                ),
                "Credit note": (
                    f"Owes {inr(r.credit.balance_due)}"
                    if r.credit.balance_due
                    else inr(r.credit.refund)
                ),
                "Flags": " ".join(f.value for f in r.flags) or NONE_AT_ALL,
            }
            for r in shown
        ],
        hide_index=True,
        use_container_width=True,
        height=min(640, 60 + 36 * len(shown)),
    )

    with st.expander("What the flags mean"):
        for flag in sorted({f for q in quotes for f in q.flags}, key=lambda f: f.value):
            st.markdown(f"- **`{flag.value}`**: {FLAG_MEANINGS[flag]}")


def page_case(snapshot, settings, quotes, judgements) -> None:
    st.header("Case view")

    options = {
        f"{r.request_id} · {r.booking_id} · {status_badge(r.status)}": r.request_id
        for r in quotes
    }
    picked = st.selectbox("Request", list(options), index=0)
    request_id = options[picked]
    result = next(r for r in quotes if r.request_id == request_id)
    judgement = judgements[request_id]
    booking = snapshot.bookings.get(result.booking_id)

    # -- header ----------------------------------------------------------- #
    head = st.columns([2, 2, 2, 3])
    head[0].metric("Status", status_badge(result.status))
    head[1].metric("Cancelled value", inr(result.cancelled_value))
    head[2].metric(
        "Supplier charges",
        inr(result.supplier_charges),
    )
    head[3].metric("Paid so far", inr(result.amount_paid))

    if booking:
        st.caption(
            f"**{booking.customer}** · {booking.destination} · "
            f"{booking.travellers} traveller(s) · departs "
            f"{booking.departure_date:%d %b %Y}, returns {booking.return_date:%d %b %Y} · "
            f"booking value {inr(booking.total_value_inr)}"
        )
    st.markdown(
        f"> _{result.reason}_  \n"
        f"> Requested {result.requested_at_ist:%d %b %Y %H:%M} IST. "
        f"Processed {result.processed_at:%d %b %Y %H:%M} IST."
    )

    if result.errors:
        st.error("This request could not be processed:\n\n" + "\n".join(
            f"- {e}" for e in result.errors
        ))
        return

    if result.status is Status.DUPLICATE:
        st.info(
            f"**Duplicate of {result.duplicate_of}.** Everything in this request was "
            f"already cancelled by the earlier one, so nothing further is charged and "
            f"nothing further is refunded."
        )

    if result.flags:
        st.markdown("**Flags:** " + flag_chips(result.flags))

    if result.charge_range is not None:
        st.warning(
            f"**One or more charges could not be determined.** The supplier total is "
            f"somewhere between {inr(result.charge_range.minimum)} and "
            f"{inr(result.charge_range.maximum)}, depending on "
            f"{', '.join(result.charge_range.unknown_component_ids)}. The figures below "
            f"use the {settings.unknown_charge_settlement} end of that range as a "
            f"working number. Do not quote them to the customer."
        )

    st.divider()

    # -- components ------------------------------------------------------- #
    st.subheader("Component by component")
    component_table(result)

    st.subheader("Why each charge is what it is")
    for component in result.components:
        if not (component.cancelled or component.already_used):
            continue
        icon = "🧾" if component.cancelled else "⏳"
        charge = (
            inr(component.customer_charge_inr)
            if component.cancelled and component.customer_charge_inr is not None
            else (UNKNOWN if component.cancelled else "Cannot be cancelled")
        )
        with st.expander(
            f"{icon} {component.component_id}: {component.description} "
            f"({charge})"
        ):
            st.write(component.explanation)
            if component.source_clause:
                st.markdown(
                    f"**{component.supplier_id} says:** _“{component.source_clause}”_  \n"
                    f"Policy confidence: {CONFIDENCE_BADGE[component.policy_confidence]}"
                )
            cols = st.columns(3)
            cols[0].caption(
                f"Service {component.service_local:%d %b %Y %H:%M} "
                f"{component.city} ({component.timezone})"
            )
            cols[1].caption(f"= {component.service_utc:%d %b %H:%M} UTC")
            cols[2].caption(
                f"{component.hours_before:.1f} hours / {component.days_before} days before"
            )
            if component.raw_charge_inr is not None and (
                component.raw_charge_inr != component.customer_charge_inr
            ):
                st.caption(
                    f"Supplier asked for {inr(component.raw_charge_inr)}, capped at "
                    f"the price paid, {inr(component.sell_price_inr)}."
                )
            policy = snapshot.policies.get(component.supplier_id)
            if policy and component.cancelled:
                timeline(component, policy)

    st.divider()

    # -- the two options -------------------------------------------------- #
    st.subheader("What the customer is owed")
    options_side_by_side(result)

    if result.cash.balance_due > 0 or result.credit.balance_due > 0:
        st.error(
            f"**Balance due.** Charges come to more than the money held on this "
            f"booking, so the customer owes {inr(result.cash.balance_due)} rather "
            f"than being refunded. Nothing is chased automatically, so raise it "
            f"with the customer."
        )

    with st.expander("The ledger, step by step", expanded=False):
        for step in result.trace:
            st.markdown(f"**{step.step}:** {step.detail}")

    st.divider()

    # -- goodwill --------------------------------------------------------- #
    st.subheader("Goodwill")
    st.caption(
        f"Reason read as **{pretty(judgement.category.value)}** "
        f"(by {judgement.method}"
        + (f", on “{judgement.matched_phrase}”" if judgement.matched_phrase else "")
        + "). These are suggestions only. Nothing is applied until you accept it, "
        "and supplier charges are never waived."
    )

    if not judgement.goodwill:
        st.caption("No goodwill suggestions for this case.")
    else:
        accepted_waiver = False
        for index, suggestion in enumerate(judgement.goodwill):
            columns = st.columns([1, 9])
            with columns[0]:
                accepted = st.toggle(
                    "Accept",
                    key=f"{request_id}-goodwill-{index}",
                    label_visibility="collapsed",
                )
            with columns[1]:
                st.markdown(
                    f"**{suggestion.headline}**"
                    + ("  ·  _Needs documentation_" if suggestion.needs_proof else "")
                )
                st.caption(suggestion.detail)
            if accepted and suggestion.waives_pyt_fee:
                accepted_waiver = True

        if accepted_waiver:
            st.success(
                "**Goodwill adjustment applied below.** The Pickyourtrail fee is "
                "waived. Supplier charges are unchanged, because they are not ours "
                "to waive. These are not the policy figures."
            )
            options_side_by_side(with_fee_waived(result), label="after goodwill applied")

    st.divider()

    # -- the message ------------------------------------------------------ #
    st.subheader("Message to the customer")
    st.caption(
        "Built from the figures above by a fixed template, so the wording cannot "
        "drift from the calculation. Edit freely before sending."
    )
    st.code(judgement.message, language=None)

    st.divider()

    # -- assumptions and flags -------------------------------------------- #
    left, right = st.columns(2)
    with left:
        st.subheader("Assumptions used here")
        for note in result.assumptions:
            st.markdown(f"- {note}")
    with right:
        st.subheader("Flags, in plain words")
        if not result.flags:
            st.caption("No flags on this case.")
        for flag in result.flags:
            st.markdown(f"- **`{flag.value}`**: {FLAG_MEANINGS[flag]}")


def page_policies(snapshot) -> None:
    st.header("Supplier policies")
    st.caption(
        f"{len(snapshot.policies)} suppliers. Each window is shown next to the clause "
        "it was read from. Nothing here is paraphrased."
    )

    weak = [
        p for p in snapshot.policies.values()
        if p.confidence is not Confidence.CLEAR
    ]
    if weak:
        st.warning(
            "**"
            + ", ".join(f"{p.supplier_id} ({p.name})" for p in weak)
            + "** cannot be priced from their own terms. Charges for them come back "
            "undetermined rather than guessed, and the request goes to review."
        )

    types = sorted({p.type for p in snapshot.policies.values()})
    chosen = st.multiselect("Type", types, default=types)
    only_weak = st.checkbox("Only show vague or missing policies", value=False)

    usage = {}
    for component in snapshot.components.values():
        usage[component.supplier_id] = usage.get(component.supplier_id, 0) + 1

    for supplier_id, policy in sorted(snapshot.policies.items()):
        if policy.type not in chosen:
            continue
        if only_weak and policy.confidence is Confidence.CLEAR:
            continue

        header = (
            f"{CONFIDENCE_BADGE[policy.confidence]}  ·  {supplier_id}  ·  "
            f"{policy.name}  ·  {cap(policy.type)}  ·  "
            f"{usage.get(supplier_id, 0)} component(s)"
        )
        with st.expander(header, expanded=policy.confidence is not Confidence.CLEAR):
            left, right = st.columns(2)
            with left:
                st.markdown("**As we have encoded it**")
                st.dataframe(
                    [
                        {
                            "When": cap(w.describe_window()),
                            "Measured in": pretty(w.basis.value),
                            "What the supplier charges": cap(w.describe_charge()),
                            "Charged per": pretty(w.unit.value),
                        }
                        for w in policy.windows
                    ],
                    hide_index=True,
                    use_container_width=True,
                )
                st.caption(
                    f"Contract currency: "
                    f"{policy.contract_currency or NOT_APPLICABLE}"
                )
            with right:
                st.markdown("**As the supplier wrote it**")
                if policy.source_text:
                    st.info(policy.source_text)
                else:
                    st.error("No policy was ever received from this supplier.")
                st.markdown("**Clause behind each window**")
                for w in policy.windows:
                    st.caption(
                        f"· {cap(w.describe_window())} → _“{w.source_clause}”_"
                    )


def page_data_notes(snapshot) -> None:
    st.header("Data notes")
    report = snapshot.validation_report
    st.caption(
        "Checks run every time the data loads. Errors stop the load; warnings are "
        "things an agent should know."
    )
    if report is None:
        st.info("No validation report available.")
        return

    if report.errors:
        st.error(f"{len(report.errors)} error(s)")
        for finding in report.errors:
            st.markdown(f"- `{finding.code}` {finding.message} {list(finding.rows)}")
    else:
        st.success(
            "No errors. Every policy, currency, city and request row checks out."
        )

    st.subheader(f"{len(report.warnings)} warning(s)")
    grouped: dict[str, list] = {}
    for finding in report.warnings:
        grouped.setdefault(finding.code, []).append(finding)
    labels = {
        "W0": "Policies configured but unused",
        "W1": "Traveller count disagrees with a component description",
        "W2": "Gaps in the FX feed",
        "W3": "Vague or missing supplier policies",
        "W4": "Payments dated after a cancellation request",
        "W5": "Part-paid bookings",
    }
    for code, findings in sorted(grouped.items()):
        with st.expander(
            f"`{code}` {labels.get(code, '')} ({len(findings)})"
        ):
            for finding in findings:
                st.markdown(
                    f"- {finding.message}"
                    + (f"  \n  `{', '.join(finding.rows)}`" if finding.rows else "")
                )


# --------------------------------------------------------------------------- #
# sidebar and routing
# --------------------------------------------------------------------------- #

def sidebar(settings, processed_at, snapshot) -> str:
    st.sidebar.title("PYT refunds")
    page = st.sidebar.radio(
        "Page", ["Queue", "Case", "Policies", "Data notes"], label_visibility="collapsed"
    )

    st.sidebar.divider()
    st.sidebar.caption(
        f"Processing as of **{processed_at:%d %b %Y %H:%M} IST**. "
        "Derived from the data, not the wall clock, so the figures are reproducible."
    )

    st.sidebar.divider()
    st.sidebar.subheader("Active assumptions")
    st.sidebar.caption("Read-only here. These live in `config/settings.yaml`.")
    rows = [
        ("Percentage charges taken on", pretty(settings.charge_basis)),
        ("Cap charge at price paid", yes_no(settings.cap_charge_at_sell_price)),
        ("Fee slabs", pretty(settings.fee_slab_mode)),
        ("Cap fee at the refundable amount", yes_no(settings.cap_fee_at_refundable)),
        ("Credit note validity", f"{settings.credit_note_validity_months} months"),
        ("Near-boundary window", f"{settings.near_boundary_hours} hours"),
        ("Undetermined charges settled", pretty(settings.unknown_charge_settlement)),
        ("Earlier refunds assumed as", pretty(settings.prior_refund_option)),
        ("Visa assumed submitted", yes_no(settings.assume_visa_submitted)),
        ("Insurance assumed issued", yes_no(settings.assume_insurance_issued)),
    ]
    for label, value in rows:
        st.sidebar.markdown(f"**{label}**  \n{value}")

    st.sidebar.divider()
    st.sidebar.caption(
        f"{len(snapshot.bookings)} bookings · {len(snapshot.components)} components · "
        f"{len(snapshot.policies)} policies · {len(snapshot.requests)} requests"
    )
    return page


def main() -> None:
    try:
        snapshot, settings, processed_at, quotes, judgements = load()
    except FileNotFoundError as exc:
        st.error(
            f"**Missing data file.** {exc}\n\n"
            "The data pack is not in version control. Copy the eight files from "
            "`PYT_FDE_data_pack.zip` into `data/` and reload. See `data/README.md`."
        )
        return
    except Exception as exc:  # noqa: BLE001 - show the problem rather than a traceback
        st.error(f"**Could not load the data.**\n\n`{type(exc).__name__}: {exc}`")
        return

    page = sidebar(settings, processed_at, snapshot)
    if page == "Queue":
        page_queue(quotes, judgements)
    elif page == "Case":
        page_case(snapshot, settings, quotes, judgements)
    elif page == "Policies":
        page_policies(snapshot)
    else:
        page_data_notes(snapshot)


main()
