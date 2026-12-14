"""Focused network pictures stay on one story, and remote tags stay out."""

from __future__ import annotations

import json
import re
import unittest

import pandas as pd

from twinaml_sandbox.ledger import ACCOUNT_COLUMNS, RELATIONSHIP_COLUMNS, TRANSACTION_COLUMNS
from twinaml_sandbox.load import assemble, empty_wallets
from twinaml_sandbox.models import GraphCase
from twinaml_sandbox.viz import _story_index, _strip_remote_assets, _visible_ids, network_html


def _account(account_id: str) -> dict[str, str]:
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


def _drawn_nodes(html: str) -> list[dict[str, object]]:
    return _dataset(html, "nodes")


def _drawn_edges(html: str) -> list[dict[str, object]]:
    return _dataset(html, "edges")


def _dataset(html: str, name: str) -> list[dict[str, object]]:
    match = re.search(rf"{name} = new vis\.DataSet\((\[.*?])\);", html, re.DOTALL)
    if match is None:
        raise AssertionError(f"network html did not include a {name} dataset")
    return json.loads(match.group(1))


def _case(case_id: str, typology: str, accounts: tuple[str, ...], context: tuple[str, ...] = ()) -> GraphCase:
    return GraphCase(
        case_id=case_id,
        typology=typology,
        title=case_id,
        why="",
        account_ids=accounts,
        txn_ids=("T1",),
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

    def test_focus_keeps_one_relationship_hop_and_drops_the_next(self) -> None:
        smurf = _case("G-SMURF-HUB", "smurfing", ("HUB", "P1"))
        mule = _case("G-MULE-MIX", "mule_to_mixer", ("MIX",))
        story = _story_index((smurf, mule))
        accounts = pd.DataFrame(
            [
                _account(account_id)
                for account_id in ("HUB", "P1", "NOTE", "FAR", "MIX")
            ],
            columns=ACCOUNT_COLUMNS,
        )
        accounts.loc[accounts["account_id"].isin(["NOTE", "FAR"]), "kind"] = "person"
        transactions = pd.DataFrame(
            [
                {
                    "txn_id": "T1",
                    "booked_at": "2026-03-03T10:00:00",
                    "from_account": "P1",
                    "to_account": "HUB",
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
                {"from_id": "HUB", "to_id": "NOTE", "rel_type": "KNOWS", "note": "near"},
                {"from_id": "NOTE", "to_id": "FAR", "rel_type": "KNOWS", "note": "far"},
                {"from_id": "NOTE", "to_id": "MIX", "rel_type": "KNOWS", "note": "other story"},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        bundle = assemble(
            accounts=accounts,
            transactions=transactions,
            relationships=relationships,
            wallets=empty_wallets(),
            source_name="one-hop",
        )
        cases = (smurf, mule)
        self.assertEqual(
            _visible_ids(bundle, cases, story, None),
            {"HUB", "P1", "NOTE", "FAR", "MIX"},
        )
        focused = _visible_ids(bundle, cases, story, "smurfing")
        self.assertEqual(focused, {"HUB", "P1", "NOTE"})

        html = network_html(bundle, cases, focus="smurfing")
        nodes = _drawn_nodes(html)
        edges = _drawn_edges(html)
        self.assertEqual({node["id"] for node in nodes}, {"HUB", "P1", "NOTE"})
        dashed = [edge for edge in edges if edge.get("dashes") is True]
        self.assertEqual(
            [(edge["from"], edge["to"], edge["label"]) for edge in dashed],
            [("HUB", "NOTE", "KNOWS")],
        )
        self.assertTrue(all(edge["from"] != "FAR" and edge["to"] != "FAR" for edge in edges))
        self.assertTrue(all(edge["from"] != "MIX" and edge["to"] != "MIX" for edge in edges))
        self.assertNotIn("cdn.jsdelivr.net", html)

    def test_remote_bootstrap_tags_are_removed_and_inline_script_stays(self) -> None:
        html = (
            '<script src="https://cdn.jsdelivr.net/npm/bootstrap"></script>'
            "<script>local()</script>"
            '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap.css">'
        )
        cleaned = _strip_remote_assets(html)
        self.assertNotIn("jsdelivr", cleaned)
        self.assertIn("local()", cleaned)


if __name__ == "__main__":
    unittest.main()
