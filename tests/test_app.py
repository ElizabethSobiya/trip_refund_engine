"""Drive the Streamlit app headlessly.

Streamlit's AppTest runs app.py the way the browser would, so these tests
catch the things that only break at render time: a missing key, a None where a
format string expected a number, a dataframe column that disagrees with itself.

The case page is exercised for every one of the 21 requests, because the
interesting ones (a duplicate with no components, an undetermined charge, a
balance due, a mid-trip cancellation) all render down different branches.
"""

from __future__ import annotations

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from tests.conftest import ROOT

TIMEOUT = 90


def _app() -> AppTest:
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=TIMEOUT)
    return app


@pytest.fixture(scope="module")
def request_labels():
    """The case-page selectbox labels, read off a live run of the app."""
    app = _app().run()
    app.sidebar.radio[0].set_value("Case").run()
    return list(app.selectbox[0].options)


class TestAppStarts:
    def test_the_app_runs_without_an_exception(self):
        app = _app().run()
        assert not app.exception, [str(e) for e in app.exception]

    def test_the_sidebar_shows_the_active_assumptions_read_only(self):
        app = _app().run()
        sidebar_text = " ".join(m.value for m in app.sidebar.markdown)
        assert "config/settings.yaml" in " ".join(
            c.value for c in app.sidebar.caption
        )
        assert "Fee slabs" in sidebar_text
        assert "Cap fee at refundable" in sidebar_text
        # read-only: no inputs in the sidebar other than page navigation
        assert len(app.sidebar.selectbox) == 0
        assert len(app.sidebar.toggle) == 0

    def test_the_processing_instant_is_shown(self):
        app = _app().run()
        captions = " ".join(c.value for c in app.sidebar.caption)
        assert "19 Dec 2026" in captions


class TestQueuePage:
    def test_the_queue_lists_every_request(self):
        app = _app().run()
        assert not app.exception
        assert any("Cancellation queue" in h.value for h in app.header)
        table = app.dataframe[0].value
        assert len(table) == 21

    def test_the_status_counts_add_up(self):
        app = _app().run()
        metrics = {m.label: m.value for m in app.metric}
        total = sum(int(v) for v in metrics.values())
        assert total == 21
        assert metrics["🟡 Needs review"] == "4"
        assert metrics["🔵 Duplicate"] == "1"
        assert metrics["🟢 Ready"] == "16"

    def test_filtering_by_status_narrows_the_table(self):
        app = _app().run()
        app.multiselect[0].set_value(["NEEDS_REVIEW"]).run()
        assert not app.exception
        assert len(app.dataframe[0].value) == 4

    def test_filtering_by_flag_narrows_the_table(self):
        app = _app().run()
        app.multiselect[1].set_value(["FX_FALLBACK"]).run()
        assert not app.exception
        assert len(app.dataframe[0].value) == 1

    def test_a_filter_matching_nothing_says_so_rather_than_erroring(self):
        app = _app().run()
        app.multiselect[0].set_value(["INVALID"]).run()
        assert not app.exception
        assert any("Nothing matches" in i.value for i in app.info)

    def test_searching_by_booking_works(self):
        app = _app().run()
        app.text_input[0].set_value("PYT-26122").run()
        assert not app.exception
        assert len(app.dataframe[0].value) == 2  # CR-9004 and its duplicate


class TestCasePage:
    def test_every_request_renders_without_an_exception(self, request_labels):
        """The whole point of this file."""
        assert len(request_labels) == 21
        failures = []
        for label in request_labels:
            app = _app().run()
            app.sidebar.radio[0].set_value("Case").run()
            app.selectbox[0].set_value(label).run()
            if app.exception:
                failures.append((label, [str(e) for e in app.exception]))
        assert not failures, failures

    @pytest.mark.parametrize("needle", ["CR-9001", "CR-9005", "CR-9010", "CR-9014"])
    def test_representative_cases_render_their_key_sections(self, request_labels, needle):
        label = next(l for l in request_labels if l.startswith(needle))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        headings = " ".join(s.value for s in app.subheader)
        assert "Component by component" in headings
        assert "Message to the customer" in headings
        assert "Assumptions used here" in headings

    def test_the_duplicate_case_says_it_is_a_duplicate(self, request_labels):
        label = next(l for l in request_labels if l.startswith("CR-9005"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        assert any("Duplicate of CR-9004" in i.value for i in app.info)

    def test_an_undetermined_charge_warns_against_quoting_it(self, request_labels):
        label = next(l for l in request_labels if l.startswith("CR-9014"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        warnings = " ".join(w.value for w in app.warning)
        assert "could not be determined" in warnings
        assert "Do not quote" in warnings

    def test_a_balance_due_case_shows_the_balance_as_an_error(self, request_labels):
        label = next(l for l in request_labels if l.startswith("CR-9011"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        errors = " ".join(e.value for e in app.error)
        assert "Balance due" in errors
        assert "Nothing is chased automatically" in errors

    def test_the_customer_message_is_rendered_for_copying(self, request_labels):
        label = next(l for l in request_labels if l.startswith("CR-9002"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        assert app.code, "the message should be in a code block with a copy button"
        assert "Pickyourtrail" in app.code[0].value

    def test_accepting_the_fee_waiver_reshows_the_figures_as_goodwill(
        self, request_labels
    ):
        label = next(l for l in request_labels if l.startswith("CR-9018"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        assert not app.exception
        assert app.toggle, "a medical case should offer a fee waiver to accept"
        before = len(app.metric)
        app.toggle[0].set_value(True).run()
        assert not app.exception
        successes = " ".join(s.value for s in app.success)
        assert "Goodwill adjustment applied" in successes
        assert "not ours to waive" in successes
        assert len(app.metric) > before  # the adjusted figures are shown as well

    def test_the_goodwill_toggle_does_not_change_the_policy_figures(
        self, request_labels
    ):
        label = next(l for l in request_labels if l.startswith("CR-9018"))
        app = _app().run()
        app.sidebar.radio[0].set_value("Case").run()
        app.selectbox[0].set_value(label).run()
        policy_metrics = [(m.label, m.value) for m in app.metric]
        app.toggle[0].set_value(True).run()
        after = [(m.label, m.value) for m in app.metric]
        # the original metrics are all still present and unchanged
        for entry in policy_metrics:
            assert entry in after


class TestPoliciesPage:
    def test_the_policies_page_renders(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Policies").run()
        assert not app.exception
        assert any("Supplier policies" in h.value for h in app.header)

    def test_the_weak_policies_are_called_out_at_the_top(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Policies").run()
        warnings = " ".join(w.value for w in app.warning)
        assert "SUP-109" in warnings and "SUP-299" in warnings

    def test_the_missing_policy_shows_an_error_rather_than_blank_text(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Policies").run()
        app.checkbox[0].set_value(True).run()
        assert not app.exception
        errors = " ".join(e.value for e in app.error)
        assert "No policy was ever received" in errors

    def test_each_window_is_shown_beside_its_source_clause(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Policies").run()
        captions = " ".join(c.value for c in app.caption)
        assert "Cancellation charges apply within 7 days of arrival." in captions


class TestDataNotesPage:
    def test_the_data_notes_page_renders(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Data notes").run()
        assert not app.exception
        assert any("Data notes" in h.value for h in app.header)

    def test_it_reports_no_errors_and_the_real_warnings(self):
        app = _app().run()
        app.sidebar.radio[0].set_value("Data notes").run()
        successes = " ".join(s.value for s in app.success)
        assert "No errors" in successes
        headings = " ".join(s.value for s in app.subheader)
        assert "warning(s)" in headings
