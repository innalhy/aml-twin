"""The Streamlit script runs on the bundled CSV without a Neo4j connection."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

import app
from twinaml_sandbox.graph_story import graph_cases
from twinaml_sandbox.ledger import ACCOUNT_COLUMNS, TRANSACTION_COLUMNS
from twinaml_sandbox.load import assemble, empty_relationships, empty_wallets, load_bundled
import os

_NEO4J_ENV = (
    "NEO4J_URI",
    "NEO4J_USERNAME",
    "NEO4J_PASSWORD",
    "NEO4J_DATABASE",
    "NEO4J_SANDBOX_CONFIRM",
)
_ACCOUNTS = """account_id,customer_id,name,segment,role,kind,opened_on,kyc_narrative,case_label,device_id,city
 A ,A, Ada ,retail,retail,bank_account,2026-01-01,,,,
 B ,B, Ben ,retail,retail,bank_account,2026-01-01,,,,
"""
_PAYMENT = """txn_id,booked_at,from_account,to_account,amount_hkd,channel,memo,planted_typology
T1,2026-03-03T10:00:00, A , B , 20000 ,fps,rent,
"""
_DANGLING_PAYMENT = """txn_id,booked_at,from_account,to_account,amount_hkd,channel,memo,planted_typology
T1,2026-03-03T10:00:00,A,MISSING,20000,fps,rent,
"""
_BROKEN_LINKS = """from_id,to_id,rel_type,note
A,GHOST,CONTROLS,test
"""
_EMPTY_LINKS = """from_id,to_id,rel_type,note
"""
_EMPTY_WALLETS = """account_id,list_name,reason
"""


APP = Path(__file__).resolve().parents[1] / "app.py"

_AMBER = "#FEF3C7"
_INDIGO = "#E0E7FF"


class AppSmokeTest(unittest.TestCase):
    def test_bundled_week_renders_before_and_after(self) -> None:
        app = AppTest.from_file(str(APP), default_timeout=60)
        app.run()
        self.assertEqual(list(app.exception), [])
        self.assertEqual(app.title[0].value, "TwinAML behavioral sandbox")
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Before: rule alerts"], "16")
        self.assertEqual(metrics["After: rule alerts"], "16")
        self.assertEqual(metrics["Graph-linked cases"], "3")
        self.assertEqual(metrics["Payments"], "37")

        app.sidebar.slider[0].set_value(5_000).run()
        self.assertEqual(list(app.exception), [])
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Before: rule alerts"], "16")
        self.assertEqual(metrics["After: rule alerts"], "30")
        self.assertEqual(metrics["Graph-linked cases"], "3")

    def test_reset_returns_the_amount_line_to_the_baseline(self) -> None:
        app = AppTest.from_file(str(APP), default_timeout=60)
        app.run()
        app.sidebar.slider[0].set_value(5_000).run()
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["After: rule alerts"], "30")

        next(button for button in app.sidebar.button if button.label == "Reset line to 10,000").click().run()
        self.assertEqual(list(app.exception), [])
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Before: rule alerts"], "16")
        self.assertEqual(metrics["After: rule alerts"], "16")
        self.assertEqual(metrics["Graph-linked cases"], "3")
        self.assertEqual(app.sidebar.slider[0].value, 10_000)


def _account(account_id: str) -> dict[str, object]:
    return {
        "account_id": account_id,
        "customer_id": account_id,
        "name": account_id,
        "segment": "retail",
        "role": "retail",
        "kind": "bank_account",
        "opened_on": "2026-01-01",
        "kyc_narrative": "",
        "case_label": "",
        "device_id": "",
        "city": "",
    }


def _payment(
    txn_id: str,
    source: str,
    target: str,
    amount: int,
    booked_at: str,
    planted: str,
) -> dict[str, object]:
    return {
        "txn_id": txn_id,
        "booked_at": booked_at,
        "from_account": source,
        "to_account": target,
        "amount_hkd": amount,
        "channel": "fps",
        "memo": "",
        "planted_typology": planted,
    }


def _bundle(accounts: list[str], payments: list[dict[str, object]]):
    return assemble(
        accounts=pd.DataFrame([_account(account_id) for account_id in accounts], columns=ACCOUNT_COLUMNS),
        transactions=pd.DataFrame(payments, columns=TRANSACTION_COLUMNS),
        relationships=empty_relationships(),
        wallets=empty_wallets(),
        source_name="answer-key",
    )


def _answer_key(bundle, cases) -> tuple[pd.DataFrame, str]:
    captured: dict[str, object] = {}

    def take_frame(frame: pd.DataFrame, **_kwargs: object) -> None:
        captured["frame"] = frame

    def take_write(*args: object, **_kwargs: object) -> None:
        if args:
            captured["summary"] = args[0]

    report = SimpleNamespace(graph_cases=cases)
    with (
        patch.object(app.st, "subheader"),
        patch.object(app.st, "write", side_effect=take_write),
        patch.object(app.st, "dataframe", side_effect=take_frame),
    ):
        app._facilitator(bundle, report)
    frame = captured["frame"]
    summary = captured["summary"]
    assert isinstance(frame, pd.DataFrame)
    assert isinstance(summary, str)
    return frame, summary


def _row_color(frame: pd.DataFrame, row: int) -> str | None:
    styled = app._paint(frame)
    styled._compute()
    found: set[str] = set()
    for (index, _column), props in styled.ctx.items():
        if index != row:
            continue
        for prop, value in props:
            if prop == "background-color":
                found.add(value)
    if not found:
        return None
    if len(found) != 1:
        raise AssertionError(found)
    return next(iter(found))


class AnswerKeyTest(unittest.TestCase):
    def test_bundled_week_answer_key_matches_every_planted_story(self) -> None:
        bundle = load_bundled()
        frame, summary = _answer_key(bundle, graph_cases(bundle))
        self.assertEqual(len(frame), 37)
        self.assertTrue((frame["match"] == "yes").all())
        self.assertIn("disagree: 0.", summary)
        expected = {
            "smurfing": "smurfing",
            "circular": "circular_flow",
            "mule_in": "mule_to_mixer",
            "mule_hop": "mule_to_mixer",
            "deepfake_in": "mule_to_mixer",
            "deepfake_out": "mule_to_mixer",
        }
        for planted, story in expected.items():
            rows = frame.loc[frame["planted_typology"] == planted]
            self.assertFalse(rows.empty, planted)
            self.assertTrue((rows["expected_story"] == story).all(), planted)
            self.assertTrue((rows["detected_story"] == story).all(), planted)

        payroll = frame.loc[frame["txn_id"] == "T-PAY-01"].iloc[0]
        self.assertEqual(payroll["planted_typology"], "payroll")
        self.assertEqual(payroll["expected_story"], "—")
        self.assertEqual(payroll["detected_story"], "—")

    def test_a_missed_loop_and_a_wrong_token_are_disagreements(self) -> None:
        payments = [
            _payment("T-AB", "A", "B", 5000, "2026-03-03T10:00:00", "circular"),
            _payment("T-BC", "B", "C", 5000, "2026-03-03T11:00:00", "circular"),
            _payment("T-CA", "C", "A", 5000, "2026-03-03T12:00:00", "payroll"),
            _payment("T-MISS", "D", "E", 8000, "2026-03-03T13:00:00", "circular"),
            _payment("T-PAY", "D", "E", 1000, "2026-03-03T14:00:00", "payroll"),
        ]
        bundle = _bundle(["A", "B", "C", "D", "E"], payments)
        frame, summary = _answer_key(bundle, graph_cases(bundle))
        key = frame.set_index("txn_id")

        self.assertEqual(key.loc["T-AB", "expected_story"], "circular_flow")
        self.assertEqual(key.loc["T-AB", "detected_story"], "circular_flow")
        self.assertEqual(key.loc["T-AB", "match"], "yes")
        self.assertEqual(key.loc["T-BC", "match"], "yes")

        self.assertEqual(key.loc["T-CA", "expected_story"], "—")
        self.assertEqual(key.loc["T-CA", "detected_story"], "circular_flow")
        self.assertEqual(key.loc["T-CA", "match"], "no")

        self.assertEqual(key.loc["T-MISS", "expected_story"], "circular_flow")
        self.assertEqual(key.loc["T-MISS", "detected_story"], "—")
        self.assertEqual(key.loc["T-MISS", "match"], "no")

        self.assertEqual(key.loc["T-PAY", "expected_story"], "—")
        self.assertEqual(key.loc["T-PAY", "detected_story"], "—")
        self.assertEqual(key.loc["T-PAY", "match"], "yes")
        self.assertIn("disagree: 2.", summary)


class ExperimentThreadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = app.st.session_state
        app.st.session_state = {}

    def tearDown(self) -> None:
        app.st.session_state = self._saved

    def test_same_line_updates_the_last_step_and_the_thread_keeps_twelve(self) -> None:
        app._remember(10_000, 16, 3)
        app._remember(10_000, 30, 3)
        thread = app.st.session_state["thread"]
        self.assertEqual(len(thread), 1)
        self.assertEqual(thread[0]["step"], 1)
        self.assertEqual(thread[0]["amount_line_hkd"], 10_000)
        self.assertEqual(thread[0]["rule_alerts"], 30)
        self.assertEqual(thread[0]["graph_cases"], 3)

        lines = list(range(9_500, 3_500, -500))
        self.assertEqual(len(lines), 12)
        for index, line in enumerate(lines):
            app._remember(line, index, 3)
        thread = app.st.session_state["thread"]
        self.assertEqual(len(thread), 12)
        self.assertEqual([row["amount_line_hkd"] for row in thread], lines)
        self.assertEqual([row["step"] for row in thread], list(range(2, 14)))
        self.assertNotIn(10_000, [row["amount_line_hkd"] for row in thread])

        app._remember(lines[-1], 99, 1)
        thread = app.st.session_state["thread"]
        self.assertEqual(len(thread), 12)
        self.assertEqual(thread[-1]["step"], 13)
        self.assertEqual(thread[-1]["rule_alerts"], 99)
        self.assertEqual(thread[-1]["graph_cases"], 1)
        self.assertEqual(thread[0]["amount_line_hkd"], lines[0])


class ComparisonPaintTest(unittest.TestCase):
    def test_a_line_disagreement_stays_amber_even_inside_a_story(self) -> None:
        frame = pd.DataFrame(
            [
                {"before_rule": "Yes", "after_rule": "No", "graph_story": "—"},
                {"before_rule": "Yes", "after_rule": "Yes", "graph_story": "smurfing"},
                {"before_rule": "No", "after_rule": "No", "graph_story": "—"},
                {"before_rule": "No", "after_rule": "Yes", "graph_story": "circular_flow"},
            ]
        )
        self.assertEqual(_row_color(frame, 0), _AMBER)
        self.assertEqual(_row_color(frame, 1), _INDIGO)
        self.assertIsNone(_row_color(frame, 2))
        self.assertEqual(_row_color(frame, 3), _AMBER)



def _page_text(app: AppTest) -> str:
    chunks: list[str] = []
    for name in ("markdown", "text", "caption", "error", "info", "warning"):
        for element in getattr(app, name):
            value = getattr(element, "value", None)
            if isinstance(value, str):
                chunks.append(value)
    return "\n".join(chunks)


class UploadGuardTest(unittest.TestCase):
    def test_an_upload_needs_both_required_files(self) -> None:
        app = AppTest.from_file(str(APP), default_timeout=60)
        app.run()
        app.sidebar.radio[0].set_value("Upload CSV").run()
        self.assertEqual(list(app.exception), [])
        self.assertIn("Upload accounts.csv and transactions.csv", _page_text(app))
        self.assertEqual(list(app.metric), [])

        app.sidebar.file_uploader[0].upload("accounts.csv", _ACCOUNTS.encode()).run()
        self.assertEqual(list(app.exception), [])
        self.assertEqual(list(app.metric), [])
        self.assertIn("Upload accounts.csv and transactions.csv", _page_text(app))

    def test_a_bad_upload_is_refused_without_the_bundled_week(self) -> None:
        app = AppTest.from_file(str(APP), default_timeout=60)
        app.run()
        app.sidebar.radio[0].set_value("Upload CSV").run()
        app.sidebar.file_uploader[0].upload("accounts.csv", _ACCOUNTS.encode())
        app.sidebar.file_uploader[1].upload("transactions.csv", _DANGLING_PAYMENT.encode()).run()
        self.assertEqual(list(app.exception), [])
        self.assertIn("Missing: MISSING", _page_text(app))
        self.assertEqual(list(app.metric), [])

        app.sidebar.file_uploader[1].upload("transactions.csv", _PAYMENT.encode())
        app.sidebar.file_uploader[2].upload("relationships.csv", _BROKEN_LINKS.encode()).run()
        self.assertEqual(list(app.exception), [])
        self.assertIn("Relationship endpoints must exist", _page_text(app))
        self.assertNotIn("uploaded CSV", _page_text(app))
        self.assertEqual(list(app.metric), [])

    def test_a_padded_upload_replaces_the_bundled_week(self) -> None:
        app = AppTest.from_file(str(APP), default_timeout=60)
        app.run()
        app.sidebar.radio[0].set_value("Upload CSV").run()
        app.sidebar.file_uploader[0].upload("accounts.csv", _ACCOUNTS.encode())
        app.sidebar.file_uploader[1].upload("transactions.csv", _PAYMENT.encode())
        app.sidebar.file_uploader[2].upload("relationships.csv", _EMPTY_LINKS.encode())
        app.sidebar.file_uploader[3].upload("reference_wallets.csv", _EMPTY_WALLETS.encode()).run()
        self.assertEqual(list(app.exception), [])
        self.assertIn("Source: **uploaded CSV**.", _page_text(app))
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Before: rule alerts"], "1")
        self.assertEqual(metrics["After: rule alerts"], "1")
        self.assertEqual(metrics["Graph-linked cases"], "0")
        self.assertEqual(metrics["Payments"], "1")
        self.assertEqual(metrics["Accounts and other nodes"], "2")
        self.assertIn("No watchlist file is loaded", _page_text(app))


class Neo4jButtonTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {key: os.environ.get(key) for key in _NEO4J_ENV}
        for key in _NEO4J_ENV:
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_neo4j_buttons_stay_offline_and_hide_the_password(self) -> None:
        password = "classroom-secret"
        with (
            patch("twinaml_sandbox.neo4j_link.load_local_env"),
            patch("twinaml_sandbox.neo4j_link.GraphDatabase.driver") as driver,
        ):
            app = AppTest.from_file(str(APP), default_timeout=60)
            app.run()
            self.assertEqual(list(app.exception), [])

            next(button for button in app.button if button.label == "Ping Neo4j").click().run()
            self.assertEqual(list(app.exception), [])
            driver.assert_not_called()
            self.assertIn(
                "Offline. Leave the URI blank and keep using the Network tab.",
                _page_text(app),
            )

            next(button for button in app.button if button.label == "Count paths in Neo4j").click().run()
            self.assertEqual(list(app.exception), [])
            driver.assert_not_called()
            self.assertIn("Offline. There is no URI to count against.", _page_text(app))

            os.environ["NEO4J_URI"] = "bolt://127.0.0.1:7687"
            os.environ["NEO4J_USERNAME"] = "reader"
            os.environ["NEO4J_PASSWORD"] = password
            driver.side_effect = RuntimeError("connection refused")
            next(button for button in app.button if button.label == "Ping Neo4j").click().run()
            self.assertEqual(list(app.exception), [])
            driver.assert_called_once_with(
                "bolt://127.0.0.1:7687",
                auth=("reader", password),
                connection_timeout=8,
            )
            shown = _page_text(app)
            self.assertIn("Neo4j did not answer: RuntimeError: connection refused", shown)
            self.assertNotIn(password, shown)


if __name__ == "__main__":
    unittest.main()
