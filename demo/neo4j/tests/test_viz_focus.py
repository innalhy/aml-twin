"""Focused network pictures stay on one story, and remote tags stay out."""

from __future__ import annotations

import unittest

import pandas as pd

from twinaml_sandbox.ledger import ACCOUNT_COLUMNS, RELATIONSHIP_COLUMNS, TRANSACTION_COLUMNS
from twinaml_sandbox.load import assemble, empty_wallets
from twinaml_sandbox.models import GraphCase
from twinaml_sandbox.viz import (
    _CONTEXT_COLOR,
    _DEVICE_COLOR,
    _MERCHANT_COLOR,
    _ORDINARY_COLOR,
    _STORY_COLOR,
    _node_color,
    _story_index,
    _strip_remote_assets,
    _visible_ids,
)
import json
import re
from twinaml_sandbox.load import Bundle, empty_relationships
from twinaml_sandbox.viz import network_html


def _case(
    case_id: str,
    typology: str,
    accounts: tuple[str, ...],
    context: tuple[str, ...] = (),
    txn_ids: tuple[str, ...] = ("T1",),
) -> GraphCase:
    return GraphCase(
        case_id=case_id,
        typology=typology,
        title=case_id,
        why="",
        account_ids=accounts,
        txn_ids=txn_ids,
        amount_hkd=1000,
        narrative_labels=(),
        kyc_notes=(),
        context_ids=context,
    )


class VizFocusTest(unittest.TestCase):
    def test_mule_wins_a_shared_account_and_focus_leaves_the_other_story_out(self) -> None:
        smurf = _case("G-SMURF-HUB", "smurfing", ("HUB", "P1"), ("DEV",))
        mule = _case("G-MULE-MIX", "mule_to_mixer", ("MIX", "P1"), ("CTRL",))
        story = _story_index((smurf, mule))
        self.assertEqual(story["P1"], "mule_to_mixer")
        self.assertEqual(story["HUB"], "smurfing")
        self.assertEqual(story["MIX"], "mule_to_mixer")

        accounts = pd.DataFrame(
            [
                {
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
                for account_id in ("HUB", "P1", "DEV", "MIX", "CTRL", "BYSTANDER")
            ],
            columns=ACCOUNT_COLUMNS,
        )
        transactions = pd.DataFrame(
            [
                {
                    "txn_id": "T1",
                    "booked_at": "2026-03-03T10:00:00",
                    "from_account": "HUB",
                    "to_account": "P1",
                    "amount_hkd": 1000,
                    "channel": "fps",
                    "memo": "",
                    "planted_typology": "",
                }
            ],
            columns=TRANSACTION_COLUMNS,
        )
        relationships = pd.DataFrame(
            [
                {"from_id": "HUB", "to_id": "BYSTANDER", "rel_type": "KNOWS", "note": ""},
                {"from_id": "MIX", "to_id": "HUB", "rel_type": "CONTROLS", "note": ""},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        bundle = assemble(
            accounts=accounts,
            transactions=transactions,
            relationships=relationships,
            wallets=empty_wallets(),
            source_name="focus",
        )
        visible = _visible_ids(bundle, (smurf, mule), story, "smurfing")
        self.assertEqual(visible, {"HUB", "P1", "DEV", "BYSTANDER"})
        self.assertNotIn("MIX", visible)
        self.assertNotIn("CTRL", visible)
        self.assertEqual(
            _visible_ids(bundle, (smurf, mule), story, None),
            {"HUB", "P1", "DEV", "MIX", "CTRL", "BYSTANDER"},
        )
        self.assertEqual(
            _visible_ids(bundle, (smurf, mule), story, "all"),
            {"HUB", "P1", "DEV", "MIX", "CTRL", "BYSTANDER"},
        )
        self.assertEqual(_visible_ids(bundle, (smurf, mule), story, "circular_flow"), set())

    def test_focus_color_follows_the_winning_story(self) -> None:
        smurf = _case("G-SMURF-HUB", "smurfing", ("HUB", "P1"), ("DEV",))
        mule = _case("G-MULE-MIX", "mule_to_mixer", ("MIX", "P1"), ("CTRL",))
        cases = (smurf, mule)
        self.assertEqual(
            _node_color("bank_account", "retail", "mule_to_mixer", "P1", cases, None),
            _STORY_COLOR["mule_to_mixer"],
        )
        self.assertEqual(
            _node_color("bank_account", "retail", "mule_to_mixer", "P1", cases, "all"),
            _STORY_COLOR["mule_to_mixer"],
        )
        self.assertEqual(
            _node_color("bank_account", "retail", "mule_to_mixer", "P1", cases, "smurfing"),
            _ORDINARY_COLOR,
        )
        self.assertEqual(
            _node_color("person", "person", None, "CTRL", cases, "mule_to_mixer"),
            _CONTEXT_COLOR,
        )
        self.assertEqual(
            _node_color("person", "person", None, "CTRL", cases, "smurfing"),
            _ORDINARY_COLOR,
        )
        self.assertEqual(
            _node_color("device", "device", None, "DEV", cases, "smurfing"),
            _CONTEXT_COLOR,
        )
        self.assertEqual(
            _node_color("device", "device", None, "DEV", cases, "mule_to_mixer"),
            _DEVICE_COLOR,
        )
        self.assertEqual(
            _node_color("bank_account", "merchant", None, "SHOP", cases, "all"),
            _MERCHANT_COLOR,
        )
        self.assertEqual(
            _node_color("bank_account", "employer", "circular_flow", "PAY", cases, "all"),
            _STORY_COLOR["circular_flow"],
        )
        self.assertEqual(
            _node_color("bank_account", "employer", "circular_flow", "PAY", cases, "smurfing"),
            _MERCHANT_COLOR,
        )
        self.assertEqual(
            _node_color("wallet", "wallet", "mule_to_mixer", "MIX", cases, "smurfing"),
            _STORY_COLOR["mule_to_mixer"],
        )

    def test_remote_bootstrap_tags_are_removed_and_inline_script_stays(self) -> None:
        html = (
            '<script src="https://cdn.jsdelivr.net/npm/bootstrap"></script>'
            "<script>local()</script>"
            '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap.css">'
        )
        cleaned = _strip_remote_assets(html)
        self.assertNotIn("jsdelivr", cleaned)
        self.assertIn("local()", cleaned)

    def test_color_follows_the_focused_story_before_context_or_kind(self) -> None:
        smurf = _case("G-SMURF-HUB", "smurfing", ("HUB", "BOTH"), ("DEV",))
        mule = _case("G-MULE-MIX", "mule_to_mixer", ("MIX",), ("BOTH", "CTRL"))
        cases = (smurf, mule)

        self.assertEqual(
            _node_color("bank_account", "retail", "smurfing", "HUB", cases, "smurfing"),
            _STORY_COLOR["smurfing"],
        )
        self.assertEqual(
            _node_color("bank_account", "retail", "smurfing", "HUB", cases, None),
            _STORY_COLOR["smurfing"],
        )
        self.assertEqual(
            _node_color("bank_account", "retail", "smurfing", "BOTH", cases, "mule_to_mixer"),
            _CONTEXT_COLOR,
        )
        self.assertEqual(
            _node_color("device", "device", None, "DEV", cases, "smurfing"),
            _CONTEXT_COLOR,
        )
        self.assertEqual(
            _node_color("device", "device", None, "DEV", cases, "mule_to_mixer"),
            _DEVICE_COLOR,
        )
        self.assertEqual(
            _node_color("wallet", "wallet", None, "OTHER", cases, "smurfing"),
            _STORY_COLOR["mule_to_mixer"],
        )
        self.assertEqual(
            _node_color("bank_account", "merchant", None, "SHOP", cases, "all"),
            _MERCHANT_COLOR,
        )
        self.assertEqual(
            _node_color("bank_account", "employer", None, "PAY", cases, "all"),
            _MERCHANT_COLOR,
        )
        self.assertEqual(
            _node_color("bank_account", "retail", None, "PLAIN", cases, "all"),
            _ORDINARY_COLOR,
        )

    def test_an_outbound_link_does_not_pull_in_the_other_story(self) -> None:
        smurf = _case("G-SMURF-HUB", "smurfing", ("HUB", "P1"), ("DEV",))
        mule = _case("G-MULE-MIX", "mule_to_mixer", ("MIX",))
        story = _story_index((smurf, mule))
        accounts = _accounts("HUB", "P1", "DEV", "MIX", "NOTE")
        relationships = pd.DataFrame(
            [
                {"from_id": "HUB", "to_id": "MIX", "rel_type": "KNOWS", "note": "other story"},
                {"from_id": "HUB", "to_id": "NOTE", "rel_type": "KNOWS", "note": "no story"},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        bundle = _ledger(accounts, relationships=relationships)
        visible = _visible_ids(bundle, (smurf, mule), story, "smurfing")
        self.assertIn("NOTE", visible)
        self.assertIn("DEV", visible)
        self.assertNotIn("MIX", visible)
        self.assertEqual(
            _visible_ids(
                _ledger(accounts, relationships=empty_relationships()),
                (smurf, mule),
                story,
                "smurfing",
            ),
            {"HUB", "P1", "DEV"},
        )
    def test_focused_picture_dims_a_context_payment_and_skips_empty_links(self) -> None:
        case = _case("G-SMURF-HUB", "smurfing", ("HUB", "P1"), ("OTHER",), ("T-IN",))
        payments = pd.DataFrame(
            [
                _payment("T-IN", "P1", "HUB", 8000, "slice"),
                _payment("T-OUT", "HUB", "OTHER", 9000, "other"),
            ],
            columns=TRANSACTION_COLUMNS,
        )
        bundle = _ledger(_accounts("HUB", "P1", "OTHER"), payments=payments)
        html = network_html(bundle, (case,), focus="smurfing")
        edges = _drawn_edges(html)
        by_title = {edge["title"].split("<br>", 1)[0]: edge for edge in edges}
        self.assertEqual(set(by_title), {"T-IN", "T-OUT"})
        self.assertEqual(by_title["T-IN"]["color"], "#0F172A")
        self.assertEqual(by_title["T-IN"]["width"], 2.4)
        self.assertEqual(by_title["T-OUT"]["color"], "#CBD5E1")
        self.assertEqual(by_title["T-OUT"]["width"], 1)
        self.assertTrue(all("dashes" not in edge for edge in edges))
        self.assertNotIn("cdn.jsdelivr.net", html)



def _accounts(*account_ids: str) -> pd.DataFrame:
    rows = [
        {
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
        for account_id in account_ids
    ]
    return pd.DataFrame(rows, columns=ACCOUNT_COLUMNS)
def _payment(txn_id: str, source: str, target: str, amount: int, memo: str) -> dict[str, object]:
    return {
        "txn_id": txn_id,
        "booked_at": "2026-03-03T10:00:00",
        "from_account": source,
        "to_account": target,
        "amount_hkd": amount,
        "channel": "fps",
        "memo": memo,
        "planted_typology": "",
    }
def _ledger(
    accounts: pd.DataFrame,
    payments: pd.DataFrame | None = None,
    relationships: pd.DataFrame | None = None,
) -> Bundle:
    if payments is None:
        payments = pd.DataFrame([_payment("T1", "P1", "HUB", 1000, "")], columns=TRANSACTION_COLUMNS)
    return assemble(
        accounts=accounts,
        transactions=payments,
        relationships=empty_relationships() if relationships is None else relationships,
        wallets=empty_wallets(),
        source_name="focus",
    )
def _drawn_edges(html: str) -> list[dict[str, object]]:
    match = re.search(r"edges = new vis\.DataSet\((\[.*?])\);", html, re.DOTALL)
    if match is None:
        raise AssertionError("network html did not include an edge dataset")
    return json.loads(match.group(1))

if __name__ == "__main__":
    unittest.main()
