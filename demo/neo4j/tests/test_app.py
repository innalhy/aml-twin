"""The Streamlit script runs on the bundled CSV without a Neo4j connection."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[1] / "app.py"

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


def _page_text(app: AppTest) -> str:
    chunks: list[str] = []
    for name in ("markdown", "text", "caption", "error", "info", "warning"):
        for element in getattr(app, name):
            value = getattr(element, "value", None)
            if isinstance(value, str):
                chunks.append(value)
    return "\n".join(chunks)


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
