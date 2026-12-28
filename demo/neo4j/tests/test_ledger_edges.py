"""Ledger validation and the boundaries of the three network readings."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import networkx as nx
import pandas as pd

from twinaml_sandbox.constants import MAX_ACCOUNTS, MAX_TRANSACTIONS, MULE_MAX_HOPS, SANDBOX_TAG
from twinaml_sandbox.graph_story import _PATH_CAP, graph_cases
from twinaml_sandbox.ledger import (
    ACCOUNT_COLUMNS,
    RELATIONSHIP_COLUMNS,
    TRANSACTION_COLUMNS,
    WALLET_COLUMNS,
)
from twinaml_sandbox.load import (
    LedgerError,
    assemble,
    empty_relationships,
    empty_wallets,
    load_directory,
)
from twinaml_sandbox.neo4j_link import (
    COUNT_CYCLES,
    COUNT_MIXER_PATHS,
    COUNT_SMURF,
    Neo4jConfigError,
    Neo4jSettings,
    assert_write_confirmed,
    build_write_plan,
    ping,
    read_typology_counts,
    settings_from_env,
    write_bundle,
)
from twinaml_sandbox.report import run_report
from twinaml_sandbox.rules import amount_alerts
from twinaml_sandbox.report import alerts_frame, cases_frame, hidden_from_rule, isolated_rule_count
from twinaml_sandbox.rules import stamp
from twinaml_sandbox.viz import _story_index

_ENV_KEYS = (
    "NEO4J_URI",
    "NEO4J_USERNAME",
    "NEO4J_PASSWORD",
    "NEO4J_DATABASE",
    "NEO4J_SANDBOX_CONFIRM",
)


def _account(account_id: str, **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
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
    row.update(overrides)
    return row


def _payment(
    txn_id: str,
    from_account: str,
    to_account: str,
    amount: object = 1000,
    booked_at: str = "2026-03-03T10:00:00",
) -> dict[str, object]:
    return {
        "txn_id": txn_id,
        "booked_at": booked_at,
        "from_account": from_account,
        "to_account": to_account,
        "amount_hkd": amount,
        "channel": "fps",
        "memo": "",
        "planted_typology": "",
    }


def _bundle(
    accounts: list[dict[str, object]],
    transactions: list[dict[str, object]] | pd.DataFrame,
    relationships: pd.DataFrame | None = None,
    wallets: pd.DataFrame | None = None,
    source_name: str = "edge",
):
    tx_frame = (
        transactions
        if isinstance(transactions, pd.DataFrame)
        else pd.DataFrame(transactions, columns=TRANSACTION_COLUMNS)
    )
    return assemble(
        accounts=pd.DataFrame(accounts, columns=ACCOUNT_COLUMNS),
        transactions=tx_frame,
        relationships=empty_relationships() if relationships is None else relationships,
        wallets=empty_wallets() if wallets is None else wallets,
        source_name=source_name,
    )


def _wallet(account_id: str) -> dict[str, str]:
    return {"account_id": account_id, "list_name": "sandbox_mixer_watchlist", "reason": "test"}


class LedgerValidationTest(unittest.TestCase):
    def test_malformed_ledgers_are_refused(self) -> None:
        pair = [_account("A"), _account("B")]
        paid = [_payment("T1", "A", "B")]
        checks: list[tuple[object, str]] = [
            (
                lambda: _bundle([_account("A"), _account(" A ")], paid),
                "Duplicate account_id",
            ),
            (
                lambda: _bundle([_account("A", kind="atm")], paid),
                "kind must be",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", 0)]),
                "positive whole number",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", "12.5")]),
                "positive whole number",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", -5)]),
                "positive whole number",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", "")]),
                "amount_hkd must be a number",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", booked_at="Tuesday")]),
                "ISO timestamp",
            ),
            (
                lambda: _bundle(
                    [_account("P", kind="person"), _account("B")],
                    [_payment("T1", "P", "B")],
                ),
                "kind person",
            ),
            (
                lambda: _bundle(
                    pair,
                    paid,
                    relationships=pd.DataFrame(
                        [{"from_id": "A", "to_id": "GHOST", "rel_type": "KNOWS", "note": ""}],
                        columns=RELATIONSHIP_COLUMNS,
                    ),
                ),
                "Relationship endpoints must exist",
            ),
            (
                lambda: _bundle(
                    pair,
                    paid,
                    wallets=pd.DataFrame([_wallet("A")], columns=WALLET_COLUMNS),
                ),
                "must have kind wallet",
            ),
            (
                lambda: _bundle(
                    [_account("MIX", kind="wallet"), _account("B")],
                    [_payment("T1", "B", "MIX")],
                    wallets=pd.DataFrame([_wallet("MIX"), _wallet("MIX")], columns=WALLET_COLUMNS),
                ),
                "Duplicate watchlist account_id",
            ),
            (
                lambda: _bundle([_account("   ")], paid),
                "no account rows",
            ),
            (
                lambda: _bundle(pair, pd.DataFrame(paid, columns=TRANSACTION_COLUMNS).drop(columns=["amount_hkd"])),
                "missing column",
            ),
            (
                lambda: _bundle(
                    [_account(f"A{index}") for index in range(MAX_ACCOUNTS + 1)],
                    [_payment("T1", "A0", "A1")],
                ),
                f"up to {MAX_ACCOUNTS} accounts",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B"), _payment("T1", "B", "A")]),
                "Duplicate txn_id",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "GHOST")]),
                "Missing: GHOST",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", booked_at="")]),
                "blank or unreadable",
            ),
            (
                lambda: _bundle(
                    [_account("MIX", kind="wallet"), _account("B")],
                    [_payment("T1", "B", "MIX")],
                    wallets=pd.DataFrame([_wallet("NOPE")], columns=WALLET_COLUMNS),
                ),
                "Watchlist account_id values must exist",
            ),
            (
                lambda: _bundle(
                    pair,
                    [_payment(f"T{index}", "A", "B") for index in range(MAX_TRANSACTIONS + 1)],
                ),
                f"up to {MAX_TRANSACTIONS} payments",
            ),
        ]
        for call, message in checks:
            with self.subTest(message=message):
                with self.assertRaisesRegex(LedgerError, message):
                    call()

    def test_whole_number_text_amounts_are_accepted(self) -> None:
        bundle = _bundle(
            [_account("  A  "), _account("B")],
            [_payment("T1", "  A  ", "B", "8000.0")],
        )
        self.assertEqual(bundle.accounts["account_id"].tolist(), ["A", "B"])
        self.assertEqual(int(bundle.transactions["amount_hkd"].iloc[0]), 8000)

    def test_non_finite_amounts_are_refused(self) -> None:
        pair = [_account("A"), _account("B")]
        for raw in ("nan", "NaN", "inf", "+inf", "-inf"):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(LedgerError, "positive whole number"):
                    _bundle(pair, [_payment("T1", "A", "B", raw)])

    def test_duplicate_missing_and_oversize_books_are_refused(self) -> None:
        pair = [_account("A"), _account("B")]
        paid = [_payment("T1", "A", "B")]
        too_many = [
            _payment(f"T{index}", "A", "B", 1000, "2026-03-03T10:00:00")
            for index in range(MAX_TRANSACTIONS + 1)
        ]
        checks: list[tuple[object, str]] = [
            (
                lambda: _bundle(
                    pair,
                    [
                        _payment("T1", "A", "B"),
                        _payment(" T1 ", "B", "A", 2000, "2026-03-03T11:00:00"),
                    ],
                ),
                "Duplicate txn_id",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "MISSING")]),
                "Missing: MISSING",
            ),
            (
                lambda: _bundle(pair, too_many),
                f"up to {MAX_TRANSACTIONS} payments",
            ),
            (
                lambda: _bundle(pair, [_payment("T1", "A", "B", booked_at="")]),
                "booked_at",
            ),
            (
                lambda: _bundle(pair, []),
                "no payment rows",
            ),
            (
                lambda: _bundle(
                    pair,
                    paid,
                    wallets=pd.DataFrame([_wallet("GONE")], columns=WALLET_COLUMNS),
                ),
                "Watchlist account_id values must exist",
            ),
        ]
        for call, message in checks:
            with self.subTest(message=message):
                with self.assertRaisesRegex(LedgerError, message):
                    call()

    def test_blank_ids_are_dropped_and_optional_files_may_be_absent(self) -> None:
        pair = [_account("A"), _account("B")]
        bundle = _bundle(
            pair,
            [_payment("   ", "A", "B", 1000), _payment("T1", "A", "B", 2000, "2026-03-03T11:00:00")],
            relationships=pd.DataFrame(
                [
                    {"from_id": "  ", "to_id": "A", "rel_type": "KNOWS", "note": ""},
                    {"from_id": "A", "to_id": "B", "rel_type": "CONTROLS", "note": "kept"},
                ],
                columns=RELATIONSHIP_COLUMNS,
            ),
        )
        self.assertEqual(bundle.transactions["txn_id"].tolist(), ["T1"])
        self.assertEqual(bundle.relationships["from_id"].tolist(), ["A"])
        self.assertEqual(bundle.relationships["rel_type"].tolist(), ["CONTROLS"])

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pd.DataFrame(pair, columns=ACCOUNT_COLUMNS).to_csv(root / "accounts.csv", index=False)
            with self.assertRaisesRegex(LedgerError, "Missing transactions.csv"):
                load_directory(root, "accounts only")
            pd.DataFrame([_payment("T9", "A", "B")], columns=TRANSACTION_COLUMNS).to_csv(
                root / "transactions.csv", index=False
            )
            loaded = load_directory(root, "no links")
            self.assertTrue(loaded.relationships.empty)
            self.assertTrue(loaded.wallets.empty)
            self.assertEqual(loaded.transactions["txn_id"].tolist(), ["T9"])

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(LedgerError, "Missing accounts.csv"):
                load_directory(Path(folder), "empty")

    def test_blank_watchlist_ids_are_dropped(self) -> None:
        accounts = [_account("A"), _account("MIX", kind="wallet", segment="wallet")]
        paid = [_payment("T1", "A", "MIX", 20000)]
        kept = _bundle(
            accounts,
            paid,
            wallets=pd.DataFrame([_wallet("   "), _wallet("MIX")], columns=WALLET_COLUMNS),
            source_name="blank-and-real-wallet",
        )
        self.assertEqual(kept.wallets["account_id"].tolist(), ["MIX"])
        cases = graph_cases(kept)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].case_id, "G-MULE-MIX")
        self.assertEqual(cases[0].txn_ids, ("T1",))

        blank = _bundle(
            accounts,
            paid,
            wallets=pd.DataFrame([_wallet("   "), _wallet("")], columns=WALLET_COLUMNS),
            source_name="blank-watchlist",
        )
        self.assertTrue(blank.wallets.empty)
        self.assertEqual(graph_cases(blank), ())

    def test_parsed_times_and_relationship_targets_are_checked(self) -> None:
        pair = [_account("A"), _account("B")]
        paid = pd.DataFrame([_payment("T1", "A", "B")], columns=TRANSACTION_COLUMNS)
        paid["booked_at"] = pd.to_datetime(paid["booked_at"])
        bundle = _bundle(pair, paid)
        self.assertEqual(str(bundle.transactions["booked_at"].iloc[0]), "2026-03-03 10:00:00")
        self.assertEqual(int(bundle.transactions["amount_hkd"].iloc[0]), 1000)

        missing_time = paid.copy()
        missing_time.loc[0, "booked_at"] = pd.NaT
        with self.assertRaisesRegex(LedgerError, "blank or unreadable"):
            _bundle(pair, missing_time)

        blank_target = pd.DataFrame(
            [{"from_id": "A", "to_id": "  ", "rel_type": "CONTROLS", "note": ""}],
            columns=RELATIONSHIP_COLUMNS,
        )
        with self.assertRaisesRegex(LedgerError, "Relationship endpoints must exist"):
            _bundle(pair, [_payment("T1", "A", "B")], relationships=blank_target)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pd.DataFrame(pair, columns=ACCOUNT_COLUMNS).to_csv(root / "accounts.csv", index=False)
            pd.DataFrame([_payment("T1", "A", "B")], columns=TRANSACTION_COLUMNS).to_csv(
                root / "transactions.csv", index=False
            )
            pd.DataFrame([{"from_id": "A", "to_id": "B", "note": ""}]).to_csv(
                root / "relationships.csv", index=False
            )
            with self.assertRaisesRegex(LedgerError, "relationships.csv is missing column"):
                load_directory(root, "short relationships")

    def test_unknown_account_id_is_named_as_itself_and_refused_as_a_row(self) -> None:
        bundle = _bundle(
            [_account("A", name="Ada"), _account("B")],
            [_payment("T1", "A", "B")],
        )
        self.assertEqual(bundle.name_of("A"), "Ada")
        self.assertEqual(bundle.name_of("MISSING"), "MISSING")
        with self.assertRaisesRegex(LedgerError, "Unknown account id MISSING"):
            bundle.row_of("MISSING")

    def test_missing_required_upload_columns_are_refused(self) -> None:
        pair = [_account("A"), _account("B")]
        paid = [_payment("T1", "A", "B")]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pd.DataFrame(pair, columns=ACCOUNT_COLUMNS).drop(columns=["kind"]).to_csv(
                root / "accounts.csv", index=False
            )
            pd.DataFrame(paid, columns=TRANSACTION_COLUMNS).to_csv(
                root / "transactions.csv", index=False
            )
            with self.assertRaisesRegex(LedgerError, "accounts.csv is missing column"):
                load_directory(root, "no kind")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pd.DataFrame(pair, columns=ACCOUNT_COLUMNS).to_csv(root / "accounts.csv", index=False)
            pd.DataFrame(paid, columns=TRANSACTION_COLUMNS).drop(columns=["from_account"]).to_csv(
                root / "transactions.csv", index=False
            )
            with self.assertRaisesRegex(LedgerError, "transactions.csv is missing column"):
                load_directory(root, "no from")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pd.DataFrame(pair, columns=ACCOUNT_COLUMNS).to_csv(root / "accounts.csv", index=False)
            pd.DataFrame(paid, columns=TRANSACTION_COLUMNS).to_csv(
                root / "transactions.csv", index=False
            )
            pd.DataFrame([{"account_id": "A"}]).to_csv(root / "reference_wallets.csv", index=False)
            with self.assertRaisesRegex(LedgerError, "reference_wallets.csv is missing column"):
                load_directory(root, "short wallets")

    def test_a_wallet_can_send_a_payment(self) -> None:
        bundle = _bundle(
            [_account("MIX", kind="wallet", segment="wallet"), _account("B")],
            [_payment("T1", "MIX", "B", 8000)],
        )
        self.assertEqual(bundle.transactions["from_account"].tolist(), ["MIX"])
        self.assertEqual(bundle.transactions["to_account"].tolist(), ["B"])
        self.assertEqual(int(bundle.transactions["amount_hkd"].iloc[0]), 8000)


class AmountLineTest(unittest.TestCase):
    def test_line_includes_equals_and_refuses_a_negative_line(self) -> None:
        bundle = _bundle(
            [_account("A"), _account("B")],
            [
                _payment("T-LO", "A", "B", 9999, "2026-03-03T10:00:00"),
                _payment("T-EQ", "A", "B", 10000, "2026-03-03T11:00:00"),
                _payment("T-HI", "A", "B", 10001, "2026-03-03T12:00:00"),
            ],
        )
        on_line = amount_alerts(bundle, 10000)
        self.assertEqual([alert.txn_id for alert in on_line], ["T-EQ", "T-HI"])
        self.assertEqual([alert.alert_id for alert in on_line], ["R-001", "R-002"])
        everyone = [alert.txn_id for alert in amount_alerts(bundle, 0)]
        self.assertEqual(everyone, ["T-LO", "T-EQ", "T-HI"])
        with self.assertRaisesRegex(ValueError, "threshold_hkd must be zero"):
            amount_alerts(bundle, -1)


class DetectorBoundaryTest(unittest.TestCase):
    def test_smurf_cutoffs(self) -> None:
        hit = graph_cases(self._smurf(5, 6000))
        self.assertEqual(len(hit), 1)
        case = hit[0]
        self.assertEqual(case.typology, "smurfing")
        self.assertEqual(case.case_id, "G-SMURF-HUB")
        self.assertEqual(case.amount_hkd, 30000)
        self.assertEqual(case.txn_ids, ("T1", "T2", "T3", "T4", "T5"))

        self.assertEqual(graph_cases(self._smurf(4, 8000)), ())
        self.assertEqual(graph_cases(self._smurf(5, 5000)), ())
        self.assertEqual(graph_cases(self._smurf(5, 10000)), ())
        self.assertEqual(graph_cases(self._smurf(5, 6000, hub_segment="merchant")), ())
        self.assertEqual(graph_cases(self._smurf(5, 6000, hub_segment="employer")), ())

        funded = self._smurf(5, 6000)
        funded.accounts.loc[funded.accounts["account_id"] == "P1", "segment"] = "merchant"
        funded.accounts.loc[funded.accounts["account_id"] == "P2", "segment"] = "employer"
        kept = graph_cases(funded)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertIn("P1", kept[0].account_ids)
        self.assertIn("P2", kept[0].account_ids)

        employer_source = self._mule()
        employer_source.accounts.loc[employer_source.accounts["account_id"] == "SRC", "segment"] = "employer"
        mule = graph_cases(employer_source)
        self.assertEqual(len(mule), 1)
        self.assertIn("SRC", mule[0].account_ids)
        self.assertEqual(set(mule[0].txn_ids), {"T-IN", "T-OUT"})
        spread = (
            "2026-03-03T10:00:00",
            "2026-03-03T11:00:00",
            "2026-03-03T12:00:00",
            "2026-03-03T13:00:00",
            "2026-03-06T11:00:00",
        )
        self.assertEqual(graph_cases(self._smurf(5, 8000, times=spread)), ())

    def test_smurf_counts_payers_once_and_keeps_the_richer_window(self) -> None:
        repeated = self._smurf_payments(
            [("P1", 8000), ("P2", 8000), ("P3", 8000), ("P4", 8000), ("P1", 8000)],
            start="2026-03-03T10:00:00",
        )
        self.assertEqual(graph_cases(repeated), ())

        richer = self._smurf_payments(
            [(f"A{index}", 6000) for index in range(1, 6)]
            + [(f"B{index}", 7000) for index in range(1, 6)],
            start="2026-03-01T10:00:00",
            second_start="2026-03-05T12:00:00",
            split_after=5,
        )
        chosen = graph_cases(richer)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0].amount_hkd, 35000)
        self.assertEqual(chosen[0].txn_ids, ("T6", "T7", "T8", "T9", "T10"))

        tied = self._smurf_payments(
            [(f"A{index}", 6000) for index in range(1, 6)]
            + [(f"B{index}", 6000) for index in range(1, 6)],
            start="2026-03-01T10:00:00",
            second_start="2026-03-06T12:00:00",
            split_after=5,
        )
        earlier = graph_cases(tied)
        self.assertEqual(len(earlier), 1)
        self.assertEqual(earlier[0].amount_hkd, 30000)
        self.assertEqual(earlier[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))

    def test_two_hubs_stay_separate_and_a_repeated_slice_counts(self) -> None:
        accounts = [_account(f"A{index}") for index in range(1, 6)]
        accounts.extend(_account(f"B{index}") for index in range(1, 6))
        accounts.extend((_account("HA"), _account("HB")))
        payments = []
        for index in range(1, 6):
            payments.append(_payment(f"TA{index}", f"A{index}", "HA", 6000, f"2026-03-03T10:{index:02d}:00"))
            payments.append(_payment(f"TB{index}", f"B{index}", "HB", 7000, f"2026-03-03T11:{index:02d}:00"))
        cases = graph_cases(_bundle(accounts, payments, source_name="two-hubs"))
        self.assertEqual([case.case_id for case in cases], ["G-SMURF-HA", "G-SMURF-HB"])
        by_id = {case.case_id: case for case in cases}
        self.assertEqual(by_id["G-SMURF-HA"].account_ids, ("HA", "A1", "A2", "A3", "A4", "A5"))
        self.assertEqual(by_id["G-SMURF-HA"].txn_ids, ("TA1", "TA2", "TA3", "TA4", "TA5"))
        self.assertEqual(by_id["G-SMURF-HA"].amount_hkd, 30000)
        self.assertEqual(by_id["G-SMURF-HB"].account_ids, ("HB", "B1", "B2", "B3", "B4", "B5"))
        self.assertEqual(by_id["G-SMURF-HB"].txn_ids, ("TB1", "TB2", "TB3", "TB4", "TB5"))
        self.assertEqual(by_id["G-SMURF-HB"].amount_hkd, 35000)

        repeated = self._smurf_payments(
            [(f"P{index}", 5000) for index in range(1, 6)] + [("P1", 5000)],
            start="2026-03-03T10:00:00",
        )
        hit = graph_cases(repeated)
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0].case_id, "G-SMURF-HUB")
        self.assertEqual(hit[0].amount_hkd, 30000)
        self.assertEqual(hit[0].txn_ids, ("T1", "T2", "T3", "T4", "T5", "T6"))
        self.assertEqual(hit[0].account_ids, ("HUB", "P1", "P2", "P3", "P4", "P5"))
        self.assertIn("5 accounts paid", hit[0].why)

    def test_shared_device_is_claimed_only_when_every_payer_uses_it(self) -> None:
        shared = graph_cases(
            self._smurf(
                5,
                6000,
                devices={f"P{index}": "DEV1" for index in range(1, 6)},
                device_accounts=("DEV1",),
            )
        )
        self.assertEqual(len(shared), 1)
        self.assertIn("The senders share device DEV1.", shared[0].why)
        self.assertEqual(shared[0].context_ids, ("DEV1",))

        partial = graph_cases(
            self._smurf(
                5,
                6000,
                devices={"P1": "DEV1", "P2": "DEV1", "P3": "DEV1", "P4": "DEV1", "P5": "DEV2"},
                device_accounts=("DEV1", "DEV2"),
            )
        )
        self.assertEqual(len(partial), 1)
        self.assertNotIn("share device", partial[0].why)
        self.assertIn("The payment pattern is enough for this case.", partial[0].why)
        self.assertEqual(partial[0].context_ids, ("DEV1",))

        unnamed = graph_cases(
            self._smurf(5, 6000, devices={f"P{index}": "PHONE-9" for index in range(1, 6)})
        )
        self.assertEqual(len(unnamed), 1)
        self.assertIn("The senders share device PHONE-9.", unnamed[0].why)
        self.assertEqual(unnamed[0].context_ids, ())

    def test_smurf_keeps_an_exact_window_and_refuses_a_wallet_hub(self) -> None:
        exact = (
            "2026-03-03T10:00:00",
            "2026-03-04T10:00:00",
            "2026-03-05T10:00:00",
            "2026-03-06T09:00:00",
            "2026-03-06T10:00:00",
        )
        kept = graph_cases(self._smurf(5, 6000, times=exact))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].amount_hkd, 30000)
        self.assertEqual(kept[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))

        one_second_over = exact[:-1] + ("2026-03-06T10:00:01",)
        self.assertEqual(graph_cases(self._smurf(5, 6000, times=one_second_over)), ())

        floor = graph_cases(self._smurf(6, 5000))
        self.assertEqual(len(floor), 1)
        self.assertEqual(floor[0].amount_hkd, 30000)
        self.assertEqual(floor[0].txn_ids, ("T1", "T2", "T3", "T4", "T5", "T6"))

        self.assertEqual(graph_cases(self._smurf(5, 6000, hub_kind="wallet")), ())

        wallet_payer = [
            _account("P1", kind="wallet", segment="wallet"),
            *[_account(f"P{index}") for index in range(2, 6)],
            _account("HUB"),
        ]
        wallet_payments = [
            _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:{index:02d}:00")
            for index in range(1, 6)
        ]
        counted = graph_cases(_bundle(wallet_payer, wallet_payments, source_name="wallet-payer"))
        self.assertEqual(len(counted), 1)
        self.assertEqual(counted[0].case_id, "G-SMURF-HUB")
        self.assertEqual(counted[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertEqual(counted[0].amount_hkd, 30000)
        self.assertIn("P1", counted[0].account_ids)

    def test_a_slice_under_the_band_does_not_complete_a_smurf(self) -> None:
        def payments(last_amount: int):
            accounts = [_account(f"P{index}") for index in range(1, 6)]
            accounts.append(_account("HUB"))
            rows = [
                _payment(f"T{index}", f"P{index}", "HUB", 8000, f"2026-03-03T10:0{index}:00")
                for index in range(1, 5)
            ]
            rows.append(_payment("T5", "P5", "HUB", last_amount, "2026-03-03T10:05:00"))
            return _bundle(accounts, rows, source_name=f"band-{last_amount}")

        self.assertEqual(graph_cases(payments(4999)), ())
        kept = graph_cases(payments(5000))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].case_id, "G-SMURF-HUB")
        self.assertEqual(kept[0].amount_hkd, 37000)
        self.assertEqual(kept[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertIn("P5", kept[0].account_ids)

        for segment in (" merchant ", "employer "):
            with self.subTest(segment=segment):
                accounts = [_account(f"P{index}") for index in range(1, 6)]
                accounts.append(_account("HUB", segment=segment))
                rows = [
                    _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:0{index}:00")
                    for index in range(1, 6)
                ]
                bundle = _bundle(accounts, rows, source_name=f"padded-{segment.strip()}")
                self.assertEqual(graph_cases(bundle), ())
                self.assertEqual(
                    bundle.accounts.loc[bundle.accounts["account_id"] == "HUB", "segment"].iloc[0],
                    segment.strip(),
                )

    def test_cycle_cutoffs(self) -> None:
        closed = graph_cases(
            self._cycle(
                [
                    ("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
                    ("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
                    ("T3", "C", "A", 5000, "2026-03-06T10:00:00"),
                ]
            )
        )
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].typology, "circular_flow")
        self.assertEqual(set(closed[0].txn_ids), {"T1", "T2", "T3"})
        self.assertEqual(closed[0].amount_hkd, 15000)

        two_hop = self._cycle(
            [
                ("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
                ("T2", "B", "A", 5000, "2026-03-03T11:00:00"),
            ]
        )
        self.assertEqual(graph_cases(two_hop), ())
        short_hop = self._cycle(
            [
                ("T1", "A", "B", 4999, "2026-03-03T10:00:00"),
                ("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
                ("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
            ]
        )
        self.assertEqual(graph_cases(short_hop), ())
        late = self._cycle(
            [
                ("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
                ("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
                ("T3", "C", "A", 5000, "2026-03-06T10:00:01"),
            ]
        )
        self.assertEqual(graph_cases(late), ())

    def test_opposite_cycles_stay_two_cases(self) -> None:
        both_ways = [
            ("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
            ("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
            ("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
            ("T4", "A", "C", 8000, "2026-03-03T13:00:00"),
            ("T5", "C", "B", 8000, "2026-03-03T14:00:00"),
            ("T6", "B", "A", 8000, "2026-03-03T15:00:00"),
        ]
        cases = graph_cases(self._cycle(both_ways))
        self.assertEqual(len(cases), 2)
        self.assertEqual({case.typology for case in cases}, {"circular_flow"})
        by_txns = {frozenset(case.txn_ids): case for case in cases}
        clockwise = by_txns[frozenset({"T1", "T2", "T3"})]
        counter = by_txns[frozenset({"T4", "T5", "T6"})]
        self.assertEqual(clockwise.account_ids, ("A", "B", "C"))
        self.assertEqual(clockwise.txn_ids, ("T1", "T2", "T3"))
        self.assertEqual(clockwise.amount_hkd, 15000)
        self.assertEqual(clockwise.case_id, "G-CYCLE-1")
        self.assertEqual(counter.account_ids, ("A", "C", "B"))
        self.assertEqual(counter.txn_ids, ("T4", "T5", "T6"))
        self.assertEqual(counter.amount_hkd, 24000)
        self.assertEqual(counter.case_id, "G-CYCLE-2")

    def test_cycle_keeps_four_hops_and_the_earlier_payment(self) -> None:
        four = graph_cases(
            self._ring(
                ["A", "B", "C", "D"],
                ["2026-03-03T10:00:00", "2026-03-03T11:00:00", "2026-03-03T12:00:00", "2026-03-03T13:00:00"],
            )
        )
        self.assertEqual(len(four), 1)
        self.assertEqual(four[0].typology, "circular_flow")
        self.assertEqual(set(four[0].account_ids), {"A", "B", "C", "D"})
        self.assertEqual(set(four[0].txn_ids), {"T1", "T2", "T3", "T4"})
        self.assertEqual(four[0].amount_hkd, 20000)

        five = graph_cases(
            self._ring(
                ["A", "B", "C", "D", "E"],
                [f"2026-03-03T1{index}:00:00" for index in range(5)],
            )
        )
        self.assertEqual(five, ())

        repeated_edge = [
            ("T-EARLY", "A", "B", 5000, "2026-03-03T10:00:00"),
            ("T-LATE", "A", "B", 9000, "2026-03-03T11:00:00"),
            ("T2", "B", "C", 5000, "2026-03-03T12:00:00"),
            ("T3", "C", "A", 5000, "2026-03-03T13:00:00"),
        ]
        chosen = graph_cases(self._cycle(repeated_edge))
        self.assertEqual(len(chosen), 1)
        self.assertIn("T-EARLY", chosen[0].txn_ids)
        self.assertNotIn("T-LATE", chosen[0].txn_ids)
        self.assertEqual(chosen[0].amount_hkd, 15000)

        same_time = [
            ("T-B", "A", "B", 8000, "2026-03-03T10:00:00"),
            ("T-A", "A", "B", 5000, "2026-03-03T10:00:00"),
            ("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
            ("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
        ]
        tied = graph_cases(self._cycle(same_time))
        self.assertEqual(len(tied), 1)
        self.assertIn("T-A", tied[0].txn_ids)
        self.assertNotIn("T-B", tied[0].txn_ids)
        self.assertEqual(tied[0].amount_hkd, 15000)

    def test_cycle_keeps_a_merchant_or_employer_hop(self) -> None:
        for segment in ("merchant", "employer"):
            accounts = [
                _account("A"),
                _account("B", segment=segment),
                _account("C"),
            ]
            payments = [
                _payment("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
                _payment("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
                _payment("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
            ]
            cases = graph_cases(_bundle(accounts, payments, source_name=f"cycle-{segment}"))
            self.assertEqual(len(cases), 1, segment)
            self.assertEqual(cases[0].typology, "circular_flow", segment)
            self.assertEqual(set(cases[0].account_ids), {"A", "B", "C"}, segment)
            self.assertEqual(set(cases[0].txn_ids), {"T1", "T2", "T3"}, segment)
            self.assertEqual(cases[0].amount_hkd, 15000, segment)

    def test_mule_pass_through_cutoffs(self) -> None:
        kept = graph_cases(self._mule())
        self.assertEqual(len(kept), 1)
        case = kept[0]
        self.assertEqual(case.typology, "mule_to_mixer")
        self.assertEqual(case.case_id, "G-MULE-MIX")
        self.assertEqual(set(case.txn_ids), {"T-IN", "T-OUT"})
        self.assertIn("SRC", case.account_ids)
        self.assertEqual(case.amount_hkd, 35000)

        direct = graph_cases(self._mule(direct_only=True))
        self.assertEqual(len(direct), 1)
        self.assertEqual(direct[0].txn_ids, ("T-OUT",))

        self.assertEqual(graph_cases(self._mule(watch=False)), ())

        failures = [
            self._mule(outbound_amount=14999),
            self._mule(outbound_at="2026-03-03T09:00:00"),
            self._mule(outbound_at="2026-03-04T22:00:01"),
            self._mule(pt_segment="merchant"),
            self._mule(pt_segment="employer"),
        ]
        for bundle in failures:
            with self.subTest(bundle=bundle.source_name):
                cases = graph_cases(bundle)
                self.assertEqual(len(cases), 1)
                self.assertEqual(cases[0].txn_ids, ("T-OUT",))
                self.assertNotIn("SRC", cases[0].account_ids)

    def test_later_inbound_stays_on_the_mule_until_it_breaks_the_ratio(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        kept = graph_cases(
            _bundle(
                accounts,
                [
                    _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
                    _payment("T-OUT", "PT", "MIX", 20000, "2026-03-03T12:00:00"),
                    _payment("T-LATE", "SRC", "PT", 1000, "2026-03-03T18:00:00"),
                ],
                wallets=wallets,
                source_name="late-inbound-kept",
            )
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].typology, "mule_to_mixer")
        self.assertEqual(set(kept[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(kept[0].txn_ids), {"T-IN", "T-LATE", "T-OUT"})
        self.assertEqual(kept[0].amount_hkd, 41000)

        dropped = graph_cases(
            _bundle(
                accounts,
                [
                    _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
                    _payment("T-OUT", "PT", "MIX", 15000, "2026-03-03T12:00:00"),
                    _payment("T-LATE", "SRC", "PT", 10000, "2026-03-03T18:00:00"),
                ],
                wallets=wallets,
                source_name="late-inbound-breaks-ratio",
            )
        )
        self.assertEqual(len(dropped), 1)
        self.assertEqual(set(dropped[0].account_ids), {"PT", "MIX"})
        self.assertEqual(dropped[0].txn_ids, ("T-OUT",))
        self.assertEqual(dropped[0].amount_hkd, 15000)
        self.assertNotIn("SRC", dropped[0].account_ids)
        self.assertNotIn("T-LATE", dropped[0].txn_ids)
        self.assertNotIn("T-IN", dropped[0].txn_ids)

    def test_self_payment_counts_on_both_sides_of_the_pass_through(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        plain = graph_cases(
            _bundle(
                accounts,
                [
                    _payment("T-IN", "SRC", "PT", 10000, "2026-03-03T10:00:00"),
                    _payment("T-OUT", "PT", "MIX", 10000, "2026-03-03T12:00:00"),
                ],
                wallets=wallets,
                source_name="under-floor",
            )
        )
        self.assertEqual(len(plain), 1)
        self.assertEqual(set(plain[0].account_ids), {"PT", "MIX"})
        self.assertEqual(plain[0].txn_ids, ("T-OUT",))
        self.assertNotIn("SRC", plain[0].account_ids)

        boosted = graph_cases(
            _bundle(
                accounts,
                [
                    _payment("T-SELF", "PT", "PT", 20000, "2026-03-03T09:00:00"),
                    _payment("T-IN", "SRC", "PT", 10000, "2026-03-03T10:00:00"),
                    _payment("T-OUT", "PT", "MIX", 10000, "2026-03-03T12:00:00"),
                ],
                wallets=wallets,
                source_name="self-payment",
            )
        )
        self.assertEqual(len(boosted), 1)
        self.assertEqual(boosted[0].typology, "mule_to_mixer")
        self.assertEqual(set(boosted[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(boosted[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(boosted[0].amount_hkd, 20000)
        self.assertNotIn("T-SELF", boosted[0].txn_ids)
        self.assertNotIn("circular_flow", [case.typology for case in boosted])

    def test_mule_stops_after_four_hops_and_ignores_non_control_links(self) -> None:
        kept = graph_cases(self._mule_chain())
        self.assertEqual(len(kept), 1)
        case = kept[0]
        self.assertEqual(case.case_id, "G-MULE-MIX")
        self.assertEqual(set(case.account_ids), {"S", "P1", "P2", "P3", "MIX"})
        self.assertNotIn("U", case.account_ids)
        self.assertEqual(set(case.txn_ids), {"T-S", "T-1", "T-2", "T-3"})
        self.assertNotIn("T-U", case.txn_ids)
        self.assertEqual(case.amount_hkd, 64000)
        self.assertEqual(case.context_ids, ("BOSS",))
        self.assertNotIn("PAL", case.context_ids)
        self.assertIn("BOSS", case.why)
        self.assertNotIn("PAL", case.why)

        blocked = graph_cases(self._mule_chain(block_middle=True))
        self.assertEqual(len(blocked), 1)
        self.assertEqual(set(blocked[0].account_ids), {"P2", "P3", "MIX"})
        self.assertNotIn("P1", blocked[0].account_ids)
        self.assertEqual(set(blocked[0].txn_ids), {"T-2", "T-3"})
        self.assertEqual(blocked[0].amount_hkd, 32000)

    def test_cycle_stops_at_four_accounts(self) -> None:
        four = graph_cases(self._ring("ABCD"))
        self.assertEqual(len(four), 1)
        self.assertEqual(four[0].typology, "circular_flow")
        self.assertEqual(four[0].txn_ids, ("T1", "T2", "T3", "T4"))
        self.assertEqual(four[0].amount_hkd, 20000)
        self.assertEqual(graph_cases(self._ring("ABCDE")), ())

    def test_mule_search_stops_after_five_hundred_paths(self) -> None:
        # 12 relays by 20 direct senders is the last shape at the path cap.
        # The account cap alone does not stop this search.
        self.assertEqual(self._mule_path_count(12, 20), _PATH_CAP)
        self.assertGreater(self._mule_path_count(12, 21), _PATH_CAP)
        self.assertLess(12 + 21 + 2, MAX_ACCOUNTS)

        under = graph_cases(self._bushy_mixer(12, 20))
        self.assertEqual(len(under), 1)
        self.assertEqual(under[0].case_id, "G-MULE-MIX")
        self.assertEqual(under[0].amount_hkd, 20_000)
        self.assertEqual(
            set(under[0].account_ids),
            {f"B{index}" for index in range(20)} | {"MIX"},
        )
        self.assertNotIn("S", under[0].account_ids)

        with self.assertRaisesRegex(LedgerError, f"stopped after {_PATH_CAP} paths"):
            graph_cases(self._bushy_mixer(12, 21))

    def test_mule_path_stops_at_four_hops(self) -> None:
        names = ("A", "B", "C", "D", "E", "MIX")
        accounts = [_account(name) for name in names[:-1]]
        accounts.append(_account("MIX", kind="wallet", segment="wallet"))
        payments = [
            _payment(f"H{index}", names[index], names[index + 1], 20000, f"2026-03-03T1{index}:00:00")
            for index in range(len(names) - 1)
        ]
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        cases = graph_cases(_bundle(accounts, payments, wallets=wallets, source_name="five-hops"))
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].account_ids, ("B", "C", "D", "E", "MIX"))
        self.assertEqual(cases[0].txn_ids, ("H1", "H2", "H3", "H4"))
        self.assertEqual(cases[0].amount_hkd, 80000)
        self.assertNotIn("A", cases[0].account_ids)
        self.assertNotIn("H0", cases[0].txn_ids)

    def test_out_of_band_payments_between_slices_do_not_split_the_smurf(self) -> None:
        accounts = [_account(f"P{index}") for index in range(1, 6)]
        accounts.extend((_account("P-LINE"), _account("P-LOW"), _account("HUB")))
        payments = [
            _payment("T1", "P1", "HUB", 6000, "2026-03-03T10:00:00"),
            _payment("T2", "P2", "HUB", 6000, "2026-03-03T10:01:00"),
            _payment("T-LINE", "P-LINE", "HUB", 10000, "2026-03-03T10:02:00"),
            _payment("T-LOW", "P-LOW", "HUB", 4999, "2026-03-03T10:03:00"),
            _payment("T3", "P3", "HUB", 6000, "2026-03-03T10:04:00"),
            _payment("T4", "P4", "HUB", 6000, "2026-03-03T10:05:00"),
            _payment("T5", "P5", "HUB", 6000, "2026-03-03T10:06:00"),
        ]
        cases = graph_cases(_bundle(accounts, payments, source_name="smurf-band-gap"))
        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case.case_id, "G-SMURF-HUB")
        self.assertEqual(case.amount_hkd, 30000)
        self.assertEqual(case.txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertEqual(case.account_ids, ("HUB", "P1", "P2", "P3", "P4", "P5"))
        self.assertNotIn("T-LINE", case.txn_ids)
        self.assertNotIn("T-LOW", case.txn_ids)
        self.assertNotIn("P-LINE", case.account_ids)
        self.assertNotIn("P-LOW", case.account_ids)

    def test_a_below_minimum_earlier_hop_does_not_set_the_cycle_clock(self) -> None:
        kept = graph_cases(
            self._cycle(
                [
                    ("T-SMALL", "A", "B", 4999, "2026-03-01T10:00:00"),
                    ("T-BIG", "A", "B", 5000, "2026-03-04T12:00:00"),
                    ("T2", "B", "C", 5000, "2026-03-04T13:00:00"),
                    ("T3", "C", "A", 5000, "2026-03-04T14:00:00"),
                ]
            )
        )
        self.assertEqual(len(kept), 1)
        case = kept[0]
        self.assertEqual(case.typology, "circular_flow")
        self.assertEqual(case.txn_ids, ("T-BIG", "T2", "T3"))
        self.assertNotIn("T-SMALL", case.txn_ids)
        self.assertEqual(case.amount_hkd, 15000)
        self.assertIn("2026-03-04T12:00:00", case.why)
        self.assertNotIn("2026-03-01", case.why)

    def _ring(self, names: str):
        accounts = [_account(name) for name in names]
        payments = [
            _payment(
                f"T{index + 1}",
                names[index],
                names[(index + 1) % len(names)],
                5000,
                f"2026-03-03T1{index}:00:00",
            )
            for index in range(len(names))
        ]
        return _bundle(accounts, payments, source_name=f"ring-{names}")

    def _smurf(
        self,
        payers: int,
        amount: int,
        times: tuple[str, ...] | None = None,
        hub_segment: str = "retail",
        devices: dict[str, str] | None = None,
        device_accounts: tuple[str, ...] = (),
        hub_kind: str = "bank_account",
    ):
        if times is None:
            times = tuple(f"2026-03-03T10:{index:02d}:00" for index in range(payers))
        devices = devices or {}
        accounts = [
            _account(f"P{index}", device_id=devices.get(f"P{index}", ""))
            for index in range(1, payers + 1)
        ]
        accounts.append(_account("HUB", segment=hub_segment, kind=hub_kind))
        accounts.extend(_account(device_id, kind="device", segment="device") for device_id in device_accounts)
        payments = [
            _payment(f"T{index}", f"P{index}", "HUB", amount, times[index - 1])
            for index in range(1, payers + 1)
        ]
        return _bundle(accounts, payments, source_name=f"smurf-{payers}-{amount}-{hub_segment}")

    def _smurf_payments(
        self,
        slices: list[tuple[str, int]],
        start: str,
        second_start: str | None = None,
        split_after: int | None = None,
    ):
        payers = list(dict.fromkeys(payer for payer, _amount in slices))
        accounts = [_account(payer) for payer in payers]
        accounts.append(_account("HUB"))
        payments = []
        for index, (payer, amount) in enumerate(slices, start=1):
            if split_after is not None and index > split_after:
                assert second_start is not None
                day, _clock = second_start.split("T")
                booked_at = f"{day}T12:{index - split_after:02d}:00"
            else:
                day, _clock = start.split("T")
                booked_at = f"{day}T10:{index:02d}:00"
            payments.append(_payment(f"T{index}", payer, "HUB", amount, booked_at))
        return _bundle(accounts, payments, source_name="smurf-windows")

    def _cycle(self, hops: list[tuple[str, str, str, int, str]]):
        names = list(dict.fromkeys(node for _txn, source, target, _amount, _at in hops for node in (source, target)))
        accounts = [_account(name) for name in names]
        payments = [
            _payment(txn_id, source, target, amount, booked_at)
            for txn_id, source, target, amount, booked_at in hops
        ]
        return _bundle(accounts, payments, source_name="cycle")

    def _ring(self, nodes: list[str] | str, times: list[str] | None = None):
        if isinstance(nodes, str):
            nodes = list(nodes)
        if times is None:
            times = [f"2026-03-03T1{index}:00:00" for index in range(len(nodes))]
        hops = []
        for index, (source, target) in enumerate(zip(nodes, nodes[1:] + nodes[:1], strict=True), start=1):
            hops.append((f"T{index}", source, target, 5000, times[index - 1]))
        return self._cycle(hops)

    def _mule_path_count(self, left: int, right: int) -> int:
        graph = nx.DiGraph()
        graph.add_nodes_from(f"A{index}" for index in range(left))
        graph.add_nodes_from(f"B{index}" for index in range(right))
        graph.add_node("S")
        graph.add_node("MIX")
        for index in range(left):
            graph.add_edge("S", f"A{index}")
            for relay in range(right):
                graph.add_edge(f"A{index}", f"B{relay}")
        for relay in range(right):
            graph.add_edge(f"B{relay}", "MIX")
        reverse = graph.reverse(copy=False)
        reachable = nx.single_source_shortest_path_length(reverse, "MIX", cutoff=MULE_MAX_HOPS)
        return sum(
            sum(1 for _ in nx.all_simple_paths(graph, source, "MIX", cutoff=MULE_MAX_HOPS))
            for source in reachable
            if source != "MIX"
        )

    def _bushy_mixer(self, left: int, right: int):
        accounts = [_account("S")]
        accounts.extend(_account(f"A{index}") for index in range(left))
        accounts.extend(_account(f"B{index}") for index in range(right))
        accounts.append(_account("MIX", kind="wallet", segment="wallet"))
        payments: list[dict[str, object]] = []

        def pay(source: str, target: str) -> None:
            payments.append(_payment(f"P{len(payments) + 1}", source, target, 1000))

        for index in range(left):
            pay("S", f"A{index}")
            for relay in range(right):
                pay(f"A{index}", f"B{relay}")
        for relay in range(right):
            pay(f"B{relay}", "MIX")
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        return _bundle(
            accounts,
            payments,
            wallets=wallets,
            source_name=f"bush-{left}x{right}",
        )

    def _mule(
        self,
        outbound_amount: int = 15000,
        outbound_at: str = "2026-03-04T22:00:00",
        pt_segment: str = "retail",
        watch: bool = True,
        direct_only: bool = False,
        inbound_amount: int = 20000,
    ):
        accounts = [
            _account("SRC"),
            _account("PT", segment=pt_segment),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        if direct_only:
            payments = [_payment("T-OUT", "SRC", "MIX", 1000)]
        else:
            payments = [
                _payment("T-IN", "SRC", "PT", inbound_amount, "2026-03-03T10:00:00"),
                _payment("T-OUT", "PT", "MIX", outbound_amount, outbound_at),
            ]
        wallets = (
            pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS) if watch else empty_wallets()
        )
        label = f"mule-{outbound_amount}-{outbound_at}-{pt_segment}-{watch}-{direct_only}"
        return _bundle(accounts, payments, wallets=wallets, source_name=label)

    def _mule_chain(self, block_middle: bool = False):
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        mixer = _account("MIX", kind="wallet", segment="wallet")
        if block_middle:
            accounts = [_account("P1"), _account("P2"), _account("P3"), mixer]
            payments = [
                _payment("T-1", "P1", "P2", 16000, "2026-03-03T10:00:00"),
                _payment("T-2", "P2", "P3", 16000, "2026-03-05T10:00:01"),
                _payment("T-3", "P3", "MIX", 16000, "2026-03-05T11:00:00"),
            ]
            return _bundle(accounts, payments, wallets=wallets, source_name="chain-blocked")
        accounts = [
            _account("U"),
            _account("S"),
            _account("P1"),
            _account("P2"),
            _account("P3"),
            mixer,
            _account("BOSS", kind="person", segment="person"),
            _account("PAL", kind="person", segment="person"),
        ]
        payments = [
            _payment("T-U", "U", "S", 20000, "2026-03-03T08:00:00"),
            _payment("T-S", "S", "P1", 16000, "2026-03-03T09:00:00"),
            _payment("T-1", "P1", "P2", 16000, "2026-03-03T10:00:00"),
            _payment("T-2", "P2", "P3", 16000, "2026-03-03T11:00:00"),
            _payment("T-3", "P3", "MIX", 16000, "2026-03-03T12:00:00"),
        ]
        relationships = pd.DataFrame(
            [
                {"from_id": "BOSS", "to_id": "P3", "rel_type": "CONTROLS", "note": ""},
                {"from_id": "PAL", "to_id": "P3", "rel_type": "KNOWS", "note": ""},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        return _bundle(
            accounts,
            payments,
            relationships=relationships,
            wallets=wallets,
            source_name="chain-open",
        )

    def test_outbound_before_the_first_inbound_still_counts_toward_the_ratio(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("OTHER"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        # 10,000 left before any money arrived. 5,000 left two hours later.
        # Together that is exactly 75 percent of the 20,000 inbound, and the
        # later hop is inside the 36-hour window. The early hop is not on the
        # path to the mixer, so it qualifies the account without being listed.
        early = [
            _payment("T-EARLY", "PT", "OTHER", 10000, "2026-03-03T08:00:00"),
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-MIX", "PT", "MIX", 5000, "2026-03-03T12:00:00"),
        ]
        kept = graph_cases(_bundle(accounts, early, wallets=wallets, source_name="early-outbound"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(set(kept[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(kept[0].txn_ids), {"T-IN", "T-MIX"})
        self.assertNotIn("T-EARLY", kept[0].txn_ids)
        self.assertNotIn("OTHER", kept[0].account_ids)
        self.assertEqual(kept[0].amount_hkd, 25000)

        short = [
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-MIX", "PT", "MIX", 5000, "2026-03-03T12:00:00"),
        ]
        dropped = graph_cases(_bundle(accounts, short, wallets=wallets, source_name="ratio-short"))
        self.assertEqual(len(dropped), 1)
        self.assertEqual(set(dropped[0].account_ids), {"PT", "MIX"})
        self.assertEqual(dropped[0].txn_ids, ("T-MIX",))
        self.assertEqual(dropped[0].amount_hkd, 5000)
        self.assertNotIn("SRC", dropped[0].account_ids)

    def test_padded_narrative_labels_collapse_and_blank_notes_are_dropped(self) -> None:
        accounts = [
            _account("A", case_label="  triad-cashflow-001  ", kyc_narrative="  loan memo  "),
            _account("B", case_label="   ", kyc_narrative="   "),
            _account("C", case_label="triad-cashflow-001", kyc_narrative="loan memo"),
        ]
        payments = [
            _payment("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
            _payment("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
            _payment("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
        ]
        cases = graph_cases(_bundle(accounts, payments, source_name="trimmed-labels"))
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].narrative_labels, ("triad-cashflow-001",))
        self.assertEqual(cases[0].kyc_notes, ("A: loan memo", "C: loan memo"))
        self.assertNotIn("B:", " ".join(cases[0].kyc_notes))

    def test_hub_self_payment_counts_as_a_smurf_payer(self) -> None:
        accounts = [_account(f"P{index}") for index in range(1, 5)]
        accounts.append(_account("HUB"))
        outside = [
            _payment(f"T{index}", f"P{index}", "HUB", 8000, "2026-03-03T10:00:00")
            for index in range(1, 5)
        ]
        self.assertEqual(graph_cases(_bundle(accounts, outside, source_name="four-payers")), ())

        inside = graph_cases(
            _bundle(
                accounts,
                outside + [_payment("T-SELF", "HUB", "HUB", 8000, "2026-03-03T10:05:00")],
                source_name="self-slice",
            )
        )
        self.assertEqual(len(inside), 1)
        case = inside[0]
        self.assertEqual(case.typology, "smurfing")
        self.assertEqual(case.case_id, "G-SMURF-HUB")
        self.assertEqual(case.amount_hkd, 40000)
        self.assertEqual(case.txn_ids, ("T1", "T2", "T3", "T4", "T-SELF"))
        self.assertEqual(case.account_ids, ("HUB", "P1", "P2", "P3", "P4"))
        self.assertEqual(case.account_ids.count("HUB"), 1)
        self.assertIn("5 accounts paid HUB (HUB)", case.why)

        on_the_line = _bundle(
            accounts,
            outside + [_payment("T-SELF", "HUB", "HUB", 10000, "2026-03-03T10:05:00")],
            source_name="self-on-the-line",
        )
        self.assertEqual(graph_cases(on_the_line), ())

        late = _bundle(
            accounts,
            outside + [_payment("T-SELF", "HUB", "HUB", 8000, "2026-03-06T10:00:01")],
            source_name="self-after-the-window",
        )
        self.assertEqual(graph_cases(late), ())

    def test_mule_keeps_both_payments_on_one_hop(self) -> None:
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        payments = [
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-OUT-A", "PT", "MIX", 8000, "2026-03-03T12:00:00"),
            _payment("T-OUT-B", "PT", "MIX", 8000, "2026-03-03T13:00:00"),
        ]
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        cases = graph_cases(_bundle(accounts, payments, wallets=wallets, source_name="repeat-hop"))
        self.assertEqual(len(cases), 1)
        self.assertEqual(set(cases[0].txn_ids), {"T-IN", "T-OUT-A", "T-OUT-B"})
        self.assertEqual(cases[0].amount_hkd, 36000)
        self.assertIn("SRC", cases[0].account_ids)
    def test_pass_through_uses_the_exact_ratio(self) -> None:
        def bundle(outbound: int):
            accounts = [
                _account("SRC"),
                _account("PT"),
                _account("MIX", kind="wallet", segment="wallet"),
            ]
            payments = [
                _payment("T-IN", "SRC", "PT", 20001, "2026-03-03T10:00:00"),
                _payment("T-OUT", "PT", "MIX", outbound, "2026-03-03T12:00:00"),
            ]
            wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
            return _bundle(accounts, payments, wallets=wallets, source_name=f"ratio-{outbound}")

        kept = graph_cases(bundle(15001))
        self.assertEqual(len(kept), 1)
        self.assertIn("SRC", kept[0].account_ids)
        self.assertEqual(set(kept[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(kept[0].amount_hkd, 35002)

        short = graph_cases(bundle(15000))
        self.assertEqual(len(short), 1)
        self.assertEqual(short[0].txn_ids, ("T-OUT",))
        self.assertNotIn("SRC", short[0].account_ids)
        self.assertEqual(short[0].amount_hkd, 15000)
    def test_each_watchlist_wallet_is_its_own_case(self) -> None:
        accounts = [
            _account("SRC"),
            _account("MIX-A", kind="wallet", segment="wallet"),
            _account("MIX-B", kind="wallet", segment="wallet"),
        ]
        payments = [
            _payment("T-A", "SRC", "MIX-A", 1000, "2026-03-03T10:00:00"),
            _payment("T-B", "SRC", "MIX-B", 2000, "2026-03-03T11:00:00"),
        ]
        wallets = pd.DataFrame([_wallet("MIX-A"), _wallet("MIX-B")], columns=WALLET_COLUMNS)
        cases = graph_cases(_bundle(accounts, payments, wallets=wallets, source_name="two-mixers"))
        self.assertEqual([case.case_id for case in cases], ["G-MULE-MIX-A", "G-MULE-MIX-B"])
        self.assertEqual(cases[0].txn_ids, ("T-A",))
        self.assertEqual(cases[1].txn_ids, ("T-B",))
        self.assertEqual(cases[0].amount_hkd, 1000)
        self.assertEqual(cases[1].amount_hkd, 2000)
        self.assertEqual(set(cases[0].account_ids), {"SRC", "MIX-A"})
        self.assertEqual(set(cases[1].account_ids), {"SRC", "MIX-B"})
    def test_mule_search_stops_after_the_path_cap(self) -> None:
        names = [f"A{index:02d}" for index in range(20)]
        accounts = [_account(name) for name in names]
        accounts.append(_account("MIX", kind="wallet", segment="wallet"))
        payments: list[dict[str, object]] = []
        sequence = 0

        def add(source: str, target: str) -> None:
            nonlocal sequence
            sequence += 1
            payments.append(_payment(f"P{sequence}", source, target, 1000))

        for left, source in enumerate(names):
            for target in names[left + 1 :]:
                add(source, target)
            add(source, "MIX")
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        with self.assertRaisesRegex(LedgerError, r"mule-path search stopped after \d+ paths"):
            graph_cases(_bundle(accounts, payments, wallets=wallets, source_name="dense-mule"))

    def test_mule_search_stops_after_the_path_cap_on_a_wide_bipartite(self) -> None:
        width = int(_PATH_CAP**0.5) + 1
        a_ids = [f"A{index:03d}" for index in range(width)]
        b_ids = [f"B{index:03d}" for index in range(width)]
        accounts = [_account(account_id) for account_id in a_ids + b_ids]
        accounts.append(_account("MIX", kind="wallet", segment="wallet"))
        payments: list[dict[str, object]] = []
        sequence = 0
        for origin in a_ids:
            for dest in b_ids:
                sequence += 1
                payments.append(_payment(f"T{sequence:04d}", origin, dest))
        for dest in b_ids:
            sequence += 1
            payments.append(_payment(f"U{sequence:04d}", dest, "MIX", booked_at="2026-03-03T11:00:00"))
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        bundle = _bundle(accounts, payments, wallets=wallets, source_name="path-cap")
        self.assertLessEqual(len(bundle.accounts), 400)
        with self.assertRaisesRegex(LedgerError, f"{_PATH_CAP} paths"):
            graph_cases(bundle)

    def test_a_blank_device_does_not_make_the_other_payers_a_shared_device(self) -> None:
        devices = {f"P{index}": "DEV1" for index in range(1, 5)}
        devices["P5"] = "   "
        cases = graph_cases(self._smurf(5, 6000, devices=devices, device_accounts=("DEV1",)))
        self.assertEqual(len(cases), 1)
        self.assertNotIn("share device", cases[0].why)
        self.assertIn("The payment pattern is enough for this case.", cases[0].why)
        self.assertEqual(cases[0].context_ids, ("DEV1",))
    def test_cycle_memos_drop_blanks_and_list_each_note_once(self) -> None:
        payments = [
            _payment("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
            _payment("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
            _payment("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
        ]
        payments[0]["memo"] = "rent"
        payments[1]["memo"] = "  "
        payments[2]["memo"] = "salary"
        cases = graph_cases(_bundle([_account(name) for name in "ABC"], payments, source_name="cycle-memos"))
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].txn_ids, ("T1", "T2", "T3"))
        self.assertIn("The memos are rent, salary.", cases[0].why)
        self.assertNotIn("blank", cases[0].why)
    def test_controls_off_the_mule_path_are_left_out(self) -> None:
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
            _account("ADA", kind="person", segment="person"),
            _account("BOSS", kind="person", segment="person"),
            _account("OFF", kind="person", segment="person"),
            _account("BYSTANDER", kind="person", segment="person"),
        ]
        payments = [
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-OUT", "PT", "MIX", 15000, "2026-03-04T22:00:00"),
        ]
        relationships = pd.DataFrame(
            [
                {"from_id": "BOSS", "to_id": "PT", "rel_type": "CONTROLS", "note": ""},
                {"from_id": "ADA", "to_id": "MIX", "rel_type": "CONTROLS", "note": ""},
                {"from_id": "ADA", "to_id": "BYSTANDER", "rel_type": "CONTROLS", "note": ""},
                {"from_id": "OFF", "to_id": "BYSTANDER", "rel_type": "CONTROLS", "note": ""},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        cases = graph_cases(
            _bundle(
                accounts,
                payments,
                relationships=relationships,
                wallets=wallets,
                source_name="controls-scope",
            )
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(set(cases[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(cases[0].context_ids, ("ADA", "BOSS"))
        self.assertIn("from ADA (ADA), BOSS (BOSS)", cases[0].why)
        self.assertNotIn("OFF", cases[0].why)
        self.assertNotIn("BYSTANDER", cases[0].why)

    def test_one_known_device_is_not_a_shared_device(self) -> None:
        cases = graph_cases(
            self._smurf(5, 6000, devices={"P1": "DEV1"}, device_accounts=("DEV1",))
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].amount_hkd, 30000)
        self.assertEqual(cases[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertNotIn("share device", cases[0].why)
        self.assertIn("The payment pattern is enough for this case.", cases[0].why)
        self.assertEqual(cases[0].context_ids, ())
    def test_earliest_inbound_starts_the_pass_through_clock(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        accounts = [
            _account("NOISE"),
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        early = _payment("T-NOISE", "NOISE", "PT", 1000, "2026-03-03T10:00:00")
        large = _payment("T-IN", "SRC", "PT", 20000, "2026-03-04T16:00:00")
        on_time = _payment("T-OUT", "PT", "MIX", 16000, "2026-03-04T22:00:00")
        late = _payment("T-OUT", "PT", "MIX", 16000, "2026-03-04T22:00:01")

        kept = graph_cases(
            _bundle(accounts, [early, large, on_time], wallets=wallets, source_name="clock-kept")
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].typology, "mule_to_mixer")
        self.assertEqual(set(kept[0].account_ids), {"NOISE", "SRC", "PT", "MIX"})
        self.assertEqual(set(kept[0].txn_ids), {"T-NOISE", "T-IN", "T-OUT"})
        self.assertEqual(kept[0].amount_hkd, 37000)

        dropped = graph_cases(
            _bundle(accounts, [early, large, late], wallets=wallets, source_name="clock-dropped")
        )
        self.assertEqual(len(dropped), 1)
        self.assertEqual(set(dropped[0].account_ids), {"PT", "MIX"})
        self.assertEqual(dropped[0].txn_ids, ("T-OUT",))
        self.assertEqual(dropped[0].amount_hkd, 16000)
        self.assertNotIn("SRC", dropped[0].account_ids)
        self.assertNotIn("NOISE", dropped[0].account_ids)

        without_early = graph_cases(
            _bundle(
                [
                    _account("SRC"),
                    _account("PT"),
                    _account("MIX", kind="wallet", segment="wallet"),
                ],
                [large, late],
                wallets=wallets,
                source_name="clock-without-early",
            )
        )
        self.assertEqual(len(without_early), 1)
        self.assertEqual(set(without_early[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(without_early[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(without_early[0].amount_hkd, 36000)

    def test_on_line_payment_stays_out_of_the_smurf(self) -> None:
        accounts = [_account(f"P{index}") for index in range(1, 7)]
        accounts.append(_account("HUB"))
        payments = [
            _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:{index:02d}:00")
            for index in range(1, 6)
        ]
        payments.append(_payment("T6", "P6", "HUB", 10000, "2026-03-03T10:06:00"))
        cases = graph_cases(_bundle(accounts, payments, source_name="smurf-on-line"))
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].amount_hkd, 30000)
        self.assertEqual(cases[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertNotIn("P6", cases[0].account_ids)
    def test_pass_through_keeps_the_exact_floor_and_ratio(self) -> None:
        kept = graph_cases(self._mule(inbound_amount=15000, outbound_amount=11250))
        self.assertEqual(len(kept), 1)
        self.assertEqual(set(kept[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(kept[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(kept[0].amount_hkd, 26250)

        just_over = graph_cases(self._mule(inbound_amount=15001, outbound_amount=11251))
        self.assertEqual(set(just_over[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(just_over[0].amount_hkd, 26252)

        refused = [
            ("under-floor", self._mule(inbound_amount=14999, outbound_amount=14999), 14999),
            ("under-ratio", self._mule(inbound_amount=15001, outbound_amount=11250), 11250),
            ("employer", self._mule(outbound_amount=15000, pt_segment="employer"), 15000),
        ]
        for label, bundle, amount in refused:
            with self.subTest(label=label):
                cases = graph_cases(bundle)
                self.assertEqual(len(cases), 1)
                self.assertNotIn("SRC", cases[0].account_ids)
                self.assertEqual(cases[0].txn_ids, ("T-OUT",))
                self.assertEqual(cases[0].amount_hkd, amount)
    def test_wallet_middle_and_idle_watchlist_do_not_widen_the_mule(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        middle = graph_cases(
            _bundle(
                [
                    _account("SRC"),
                    _account("MID", kind="wallet", segment="wallet"),
                    _account("MIX", kind="wallet", segment="wallet"),
                ],
                [
                    _payment("T-IN", "SRC", "MID", 20000, "2026-03-03T10:00:00"),
                    _payment("T-OUT", "MID", "MIX", 20000, "2026-03-03T12:00:00"),
                ],
                wallets=wallets,
                source_name="wallet-middle",
            )
        )
        self.assertEqual(len(middle), 1)
        self.assertEqual(middle[0].account_ids, ("MID", "MIX"))
        self.assertEqual(middle[0].txn_ids, ("T-OUT",))
        self.assertNotIn("SRC", middle[0].account_ids)
        self.assertEqual(middle[0].amount_hkd, 20000)

        idle_accounts = [
            _account("A"),
            _account("B"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        idle = graph_cases(
            _bundle(
                idle_accounts,
                [_payment("T1", "A", "B", 20000)],
                wallets=wallets,
                source_name="idle-watchlist",
            )
        )
        self.assertEqual(idle, ())
        sender = graph_cases(
            _bundle(
                idle_accounts,
                [_payment("T1", "MIX", "A", 20000)],
                wallets=wallets,
                source_name="watchlist-sends",
            )
        )
        self.assertEqual(sender, ())
    def test_overlapping_mule_paths_count_a_shared_payment_once(self) -> None:
        cases = graph_cases(
            _bundle(
                [
                    _account("S1"),
                    _account("S2"),
                    _account("PT"),
                    _account("MIX", kind="wallet", segment="wallet"),
                ],
                [
                    _payment("T-IN1", "S1", "PT", 20000, "2026-03-03T10:00:00"),
                    _payment("T-IN2", "S2", "PT", 20000, "2026-03-03T11:00:00"),
                    _payment("T-OUT-A", "PT", "MIX", 15000, "2026-03-03T12:00:00"),
                    _payment("T-OUT-B", "PT", "MIX", 15000, "2026-03-03T13:00:00"),
                ],
                wallets=pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS),
                source_name="shared-hop",
            )
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(set(cases[0].account_ids), {"S1", "S2", "PT", "MIX"})
        self.assertEqual(cases[0].txn_ids, ("T-OUT-A", "T-OUT-B", "T-IN1", "T-IN2"))
        self.assertEqual(cases[0].amount_hkd, 70000)
    def test_two_cycles_keep_the_rotation_key_and_one_shared_label(self) -> None:
        cases = graph_cases(
            _bundle(
                [
                    _account("A", case_label="shared-label", kyc_narrative="noted"),
                    _account("B", case_label="shared-label", kyc_narrative="noted"),
                    _account("C"),
                    _account("D"),
                    _account("E"),
                    _account("F"),
                ],
                [
                    _payment("T-AB", "A", "B", 5000, "2026-03-03T10:00:00"),
                    _payment("T-BC", "B", "C", 5000, "2026-03-03T11:00:00"),
                    _payment("T-CA", "C", "A", 5000, "2026-03-03T12:00:00"),
                    _payment("T-DE", "D", "E", 5000, "2026-03-03T10:00:00"),
                    _payment("T-EF", "E", "F", 5000, "2026-03-03T11:00:00"),
                    _payment("T-FD", "F", "D", 5000, "2026-03-03T12:00:00"),
                ],
                source_name="two-cycles",
            )
        )
        self.assertEqual([case.case_id for case in cases], ["G-CYCLE-1", "G-CYCLE-2"])
        self.assertEqual(cases[0].account_ids, ("A", "B", "C"))
        self.assertEqual(cases[0].txn_ids, ("T-AB", "T-BC", "T-CA"))
        self.assertEqual(cases[0].amount_hkd, 15000)
        self.assertEqual(cases[0].narrative_labels, ("shared-label",))
        self.assertEqual(cases[0].kyc_notes, ("A: noted", "B: noted"))
        self.assertIn("The memos are blank.", cases[0].why)
        self.assertEqual(cases[1].account_ids, ("D", "E", "F"))
        self.assertEqual(cases[1].txn_ids, ("T-DE", "T-EF", "T-FD"))
        self.assertEqual(cases[1].amount_hkd, 15000)
        self.assertEqual(cases[1].narrative_labels, ())

    def test_pass_through_sums_every_leg_and_uses_the_latest_outbound(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        summed = graph_cases(
            _bundle(
                [
                    _account("SRC"),
                    _account("PT"),
                    _account("MIX", kind="wallet", segment="wallet"),
                ],
                [
                    _payment("T-IN1", "SRC", "PT", 8000, "2026-03-03T10:00:00"),
                    _payment("T-IN2", "SRC", "PT", 7000, "2026-03-03T11:00:00"),
                    _payment("T-OUT", "PT", "MIX", 11250, "2026-03-04T22:00:00"),
                ],
                wallets=wallets,
                source_name="summed-inbounds",
            )
        )
        self.assertEqual(len(summed), 1)
        self.assertEqual(set(summed[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(summed[0].txn_ids), {"T-IN1", "T-IN2", "T-OUT"})
        self.assertEqual(summed[0].amount_hkd, 26250)

        split = graph_cases(
            _bundle(
                [
                    _account("SRC"),
                    _account("PT"),
                    _account("OTHER"),
                    _account("MIX", kind="wallet", segment="wallet"),
                ],
                [
                    _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
                    _payment("T-SIDE", "PT", "OTHER", 15000, "2026-03-03T12:00:00"),
                    _payment("T-MIX", "PT", "MIX", 1000, "2026-03-03T13:00:00"),
                ],
                wallets=wallets,
                source_name="split-outbound",
            )
        )
        self.assertEqual(len(split), 1)
        self.assertEqual(set(split[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(split[0].txn_ids), {"T-IN", "T-MIX"})
        self.assertNotIn("OTHER", split[0].account_ids)
        self.assertNotIn("T-SIDE", split[0].txn_ids)
        self.assertEqual(split[0].amount_hkd, 21000)

        on_time = [
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-MIX", "PT", "MIX", 15000, "2026-03-03T12:00:00"),
        ]
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("OTHER"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        qualified = graph_cases(_bundle(accounts, on_time, wallets=wallets, source_name="on-time"))
        self.assertIn("SRC", qualified[0].account_ids)
        self.assertIn("T-IN", qualified[0].txn_ids)

        late = graph_cases(
            _bundle(
                accounts,
                on_time + [_payment("T-LATE", "PT", "OTHER", 1, "2026-03-04T22:00:01")],
                wallets=wallets,
                source_name="late-outbound",
            )
        )
        self.assertEqual(len(late), 1)
        self.assertEqual(set(late[0].account_ids), {"PT", "MIX"})
        self.assertEqual(late[0].txn_ids, ("T-MIX",))
        self.assertEqual(late[0].amount_hkd, 15000)
        self.assertNotIn("SRC", late[0].account_ids)
        self.assertNotIn("T-IN", late[0].txn_ids)
        self.assertNotIn("T-LATE", late[0].txn_ids)

    def test_mule_search_stops_above_the_path_cap(self) -> None:
        def fan(payers: int):
            accounts = [_account(f"P{index}") for index in range(payers)]
            accounts.append(_account("MIX", kind="wallet", segment="wallet"))
            payments = [
                _payment(f"T{index}", f"P{index}", "MIX", 1000, f"2026-03-03T10:{index:02d}:00")
                for index in range(payers)
            ]
            wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
            return _bundle(accounts, payments, wallets=wallets, source_name=f"fan-{payers}")

        with patch("twinaml_sandbox.graph_story._PATH_CAP", 2):
            kept = graph_cases(fan(2))
            self.assertEqual(len(kept), 1)
            self.assertEqual(set(kept[0].txn_ids), {"T0", "T1"})
            self.assertEqual(set(kept[0].account_ids), {"P0", "P1", "MIX"})
            with self.assertRaisesRegex(LedgerError, "stopped after 2 paths"):
                graph_cases(fan(3))

    def test_the_same_cycle_listed_from_each_start_is_one_case(self) -> None:
        bundle = self._ring("ABC")
        rotations = [["A", "B", "C"], ["B", "C", "A"], ["C", "A", "B"]]
        with patch("twinaml_sandbox.graph_story.nx.simple_cycles", return_value=rotations):
            cases = graph_cases(bundle)
        circular = [case for case in cases if case.typology == "circular_flow"]
        self.assertEqual(len(circular), 1)
        self.assertEqual(circular[0].account_ids, ("A", "B", "C"))
        self.assertEqual(circular[0].txn_ids, ("T1", "T2", "T3"))
    def test_watchlist_wallet_outside_the_payment_graph_is_not_a_mule_case(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        bundle = _bundle(
            [_account("A"), _account("B"), _account("MIX", kind="wallet", segment="wallet")],
            [_payment("T1", "A", "B", 20000)],
            wallets=wallets,
            source_name="wallet-outside-graph",
        )
        self.assertNotIn("MIX", set(bundle.transactions["from_account"]) | set(bundle.transactions["to_account"]))
        self.assertEqual(graph_cases(bundle), ())
    def test_watchlist_wallet_that_only_sends_is_not_a_mule_case(self) -> None:
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        bundle = _bundle(
            [_account("MIX", kind="wallet", segment="wallet"), _account("OTHER")],
            [_payment("T-OUT", "MIX", "OTHER", 20000)],
            wallets=wallets,
            source_name="wallet-sends-only",
        )
        self.assertIn("MIX", set(bundle.transactions["from_account"]))
        self.assertEqual(graph_cases(bundle), ())

    def test_offset_timestamps_keep_the_exact_smurf_window(self) -> None:
        exact = (
            "2026-03-03T10:00:00Z",
            "2026-03-04T10:00:00Z",
            "2026-03-05T10:00:00Z",
            "2026-03-06T09:00:00Z",
            "2026-03-06T10:00:00Z",
        )
        kept = graph_cases(self._smurf(5, 6000, times=exact))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertEqual(kept[0].amount_hkd, 30000)

        one_second_over = exact[:-1] + ("2026-03-06T10:00:01Z",)
        self.assertEqual(graph_cases(self._smurf(5, 6000, times=one_second_over)), ())
    def test_mule_search_stops_after_the_path_cap_on_layered_paths(self) -> None:
        layer_b = [f"B{index}" for index in range(8)]
        layer_c = [f"C{index}" for index in range(8)]
        layer_d = [f"D{index}" for index in range(8)]
        accounts = [_account(name) for name in ("A", *layer_b, *layer_c, *layer_d)]
        accounts.append(_account("MIX", kind="wallet", segment="wallet"))
        payments: list[dict[str, object]] = []

        def add(source: str, target: str) -> None:
            payments.append(_payment(f"T{len(payments) + 1}", source, target, 1000))

        for name in layer_b:
            add("A", name)
        for source in layer_b:
            for target in layer_c:
                add(source, target)
        for source in layer_c:
            for target in layer_d:
                add(source, target)
        for name in layer_d:
            add(name, "MIX")
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        bundle = _bundle(accounts, payments, wallets=wallets, source_name="path-cap")
        with self.assertRaisesRegex(LedgerError, "stopped after 500 paths"):
            graph_cases(bundle)

    def test_smurf_total_beats_payer_count(self) -> None:
        # Same money, more payers later: the earlier window stays.
        tied = self._smurf_payments(
            [(f"A{index}", 6000) for index in range(1, 6)]
            + [(f"B{index}", 5000) for index in range(1, 7)],
            start="2026-03-01T10:00:00",
            second_start="2026-03-06T12:00:00",
            split_after=5,
        )
        earlier = graph_cases(tied)
        self.assertEqual(len(earlier), 1)
        self.assertEqual(earlier[0].amount_hkd, 30000)
        self.assertEqual(earlier[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertEqual(set(earlier[0].account_ids), {"HUB", "A1", "A2", "A3", "A4", "A5"})

        # More payers earlier, less money: the richer later window wins.
        richer = self._smurf_payments(
            [(f"A{index}", 5000) for index in range(1, 7)]
            + [(f"B{index}", 7000) for index in range(1, 6)],
            start="2026-03-01T10:00:00",
            second_start="2026-03-06T12:00:00",
            split_after=6,
        )
        chosen = graph_cases(richer)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0].amount_hkd, 35000)
        self.assertEqual(chosen[0].txn_ids, ("T7", "T8", "T9", "T10", "T11"))
        self.assertEqual(set(chosen[0].account_ids), {"HUB", "B1", "B2", "B3", "B4", "B5"})

    def test_trade_stays_eligible_and_a_merchant_payer_still_counts(self) -> None:
        payers = [_account(f"P{index}") for index in range(1, 5)]
        payers.append(_account("P5", segment="merchant"))
        payers.append(_account("HUB"))
        payments = [
            _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:0{index}:00")
            for index in range(1, 6)
        ]
        merchant_payer = graph_cases(_bundle(payers, payments, source_name="merchant-payer"))
        self.assertEqual(len(merchant_payer), 1)
        self.assertEqual(merchant_payer[0].amount_hkd, 30000)
        self.assertEqual(merchant_payer[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))
        self.assertIn("P5", merchant_payer[0].account_ids)

        trade_hub = graph_cases(self._smurf(5, 6000, hub_segment="trade"))
        self.assertEqual(len(trade_hub), 1)
        self.assertEqual(trade_hub[0].case_id, "G-SMURF-HUB")
        self.assertEqual(trade_hub[0].amount_hkd, 30000)
        self.assertEqual(trade_hub[0].txn_ids, ("T1", "T2", "T3", "T4", "T5"))

        padded = [_account(f"P{index}") for index in range(1, 6)]
        padded.append(_account("HUB", segment=" trade "))
        padded_rows = [
            _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:0{index}:00")
            for index in range(1, 6)
        ]
        padded_trade = graph_cases(_bundle(padded, padded_rows, source_name="padded-trade"))
        self.assertEqual(len(padded_trade), 1)
        self.assertEqual(padded_trade[0].case_id, "G-SMURF-HUB")

        trade_middle = graph_cases(self._mule(pt_segment="trade"))
        self.assertEqual(len(trade_middle), 1)
        self.assertEqual(set(trade_middle[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(trade_middle[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(trade_middle[0].amount_hkd, 35000)
    def test_two_shared_devices_are_listed_in_order(self) -> None:
        found = graph_cases(
            self._smurf(
                5,
                6000,
                devices={"P1": "DEV-B", "P2": "DEV-B", "P3": "DEV-A", "P4": "DEV-A", "P5": "DEV-A"},
                device_accounts=("DEV-B", "DEV-A"),
            )
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].context_ids, ("DEV-A", "DEV-B"))
        self.assertIn("The payment pattern is enough for this case.", found[0].why)
        self.assertNotIn("share device", found[0].why)
    def test_mixed_offsets_use_the_absolute_smurf_window(self) -> None:
        exact = (
            "2026-03-03T10:00:00+00:00",
            "2026-03-05T02:00:00+08:00",
            "2026-03-04T10:00:00+00:00",
            "2026-03-05T10:00:00Z",
            "2026-03-06T18:00:00+08:00",
        )
        kept = graph_cases(self._smurf(5, 6000, times=exact))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].amount_hkd, 30000)
        self.assertEqual(kept[0].txn_ids, ("T1", "T3", "T2", "T4", "T5"))

        # The last stamp is 72 hours and one second after the first in absolute time.
        # Read as wall-clock text, the same pair is only 64 hours apart.
        one_second_over = (
            "2026-03-03T18:00:00+08:00",
            "2026-03-04T18:00:00+08:00",
            "2026-03-05T18:00:00+08:00",
            "2026-03-06T02:00:00+08:00",
            "2026-03-06T10:00:01+00:00",
        )
        self.assertEqual(graph_cases(self._smurf(5, 6000, times=one_second_over)), ())
    def test_same_second_outbound_still_passes_through(self) -> None:
        kept = graph_cases(self._mule(outbound_at="2026-03-03T10:00:00"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(set(kept[0].account_ids), {"SRC", "PT", "MIX"})
        self.assertEqual(set(kept[0].txn_ids), {"T-IN", "T-OUT"})
        self.assertEqual(kept[0].amount_hkd, 35000)

        early = graph_cases(self._mule(outbound_at="2026-03-03T09:59:59"))
        self.assertEqual(len(early), 1)
        self.assertEqual(early[0].txn_ids, ("T-OUT",))
        self.assertNotIn("SRC", early[0].account_ids)
        self.assertEqual(early[0].amount_hkd, 15000)
    def test_control_link_matches_the_exact_word(self) -> None:
        accounts = [
            _account("SRC"),
            _account("PT"),
            _account("MIX", kind="wallet", segment="wallet"),
            _account("ADA", kind="person", segment="person"),
            _account("BOSS", kind="person", segment="person"),
        ]
        payments = [
            _payment("T-IN", "SRC", "PT", 20000, "2026-03-03T10:00:00"),
            _payment("T-OUT", "PT", "MIX", 15000, "2026-03-04T22:00:00"),
        ]
        relationships = pd.DataFrame(
            [
                {"from_id": "ADA", "to_id": "PT", "rel_type": "controls", "note": ""},
                {"from_id": "BOSS", "to_id": "PT", "rel_type": " CONTROLS ", "note": ""},
                {"from_id": "BOSS", "to_id": "PT", "rel_type": "CONTROLS", "note": "again"},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        cases = graph_cases(
            _bundle(
                accounts,
                payments,
                relationships=relationships,
                wallets=wallets,
                source_name="control-word",
            )
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].context_ids, ("BOSS",))
        self.assertIn("from BOSS (BOSS)", cases[0].why)
        self.assertNotIn("ADA", cases[0].why)

    def test_cycle_times_the_earlier_hop_and_drops_the_loop(self) -> None:
        refused = graph_cases(
            self._cycle(
                [
                    ("T-EARLY", "A", "B", 5000, "2026-03-01T10:00:00"),
                    ("T-LATE", "A", "B", 5000, "2026-03-04T10:00:00"),
                    ("T2", "B", "C", 5000, "2026-03-04T11:00:00"),
                    ("T3", "C", "A", 5000, "2026-03-04T12:00:00"),
                ]
            )
        )
        self.assertEqual(refused, ())

        kept = graph_cases(
            self._cycle(
                [
                    ("T-LATE", "A", "B", 5000, "2026-03-04T10:00:00"),
                    ("T2", "B", "C", 5000, "2026-03-04T11:00:00"),
                    ("T3", "C", "A", 5000, "2026-03-04T12:00:00"),
                ]
            )
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(set(kept[0].txn_ids), {"T-LATE", "T2", "T3"})
        self.assertEqual(kept[0].amount_hkd, 15000)


class ReportColumnTest(unittest.TestCase):
    def test_before_and_after_follow_different_lines(self) -> None:
        accounts = [_account(f"P{index}") for index in range(1, 6)]
        accounts.extend((_account("HUB"), _account("BIG"), _account("OTHER")))
        payments = [
            _payment(f"T{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:{index:02d}:00")
            for index in range(1, 6)
        ]
        payments.append(_payment("T-BIG", "BIG", "OTHER", 15000, "2026-03-03T09:00:00"))
        payments.append(_payment("T-SMALL", "BIG", "OTHER", 1000, "2026-03-03T08:00:00"))
        bundle = _bundle(accounts, payments, source_name="columns")

        raised = run_report(bundle, 20_000)
        self.assertNotIn("T-SMALL", set(raised.comparison["txn_id"]))
        self.assertEqual(
            raised.comparison["txn_id"].tolist(),
            ["T1", "T2", "T3", "T4", "T5", "T-BIG"],
        )
        smurf_rows = raised.comparison.loc[raised.comparison["graph_story"] == "smurfing"]
        self.assertTrue((smurf_rows["before_rule"] == "No").all())
        self.assertTrue((smurf_rows["after_rule"] == "No").all())
        big = raised.comparison.loc[raised.comparison["txn_id"] == "T-BIG"].iloc[0]
        self.assertEqual(big["before_rule"], "Yes")
        self.assertEqual(big["after_rule"], "No")
        self.assertEqual(str(big["graph_story"]), "—")

        lowered = run_report(bundle, 5_000)
        self.assertNotIn("T-SMALL", set(lowered.comparison["txn_id"]))
        by_id = lowered.comparison.set_index("txn_id")
        self.assertEqual(by_id.loc["T1", "before_rule"], "No")
        self.assertEqual(by_id.loc["T1", "after_rule"], "Yes")
        self.assertEqual(by_id.loc["T-BIG", "before_rule"], "Yes")
        self.assertEqual(by_id.loc["T-BIG", "after_rule"], "Yes")
        self.assertEqual(by_id.loc["T1", "graph_story"], "smurfing")

    def test_a_cycle_hop_into_the_mixer_is_labeled_mule(self) -> None:
        accounts = [
            _account("A"),
            _account("B"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        payments = [
            _payment("T1", "A", "B", 20000, "2026-03-03T10:00:00"),
            _payment("T2", "B", "MIX", 20000, "2026-03-03T11:00:00"),
            _payment("T3", "MIX", "A", 20000, "2026-03-03T12:00:00"),
        ]
        wallets = pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS)
        report = run_report(
            _bundle(accounts, payments, wallets=wallets, source_name="cycle-into-mixer"),
            20_000,
        )
        by_type = {case.typology: case for case in report.graph_cases}
        self.assertEqual(set(by_type), {"circular_flow", "mule_to_mixer"})
        self.assertEqual(set(by_type["circular_flow"].txn_ids), {"T1", "T2", "T3"})
        self.assertEqual(set(by_type["mule_to_mixer"].txn_ids), {"T1", "T2"})
        self.assertNotIn("T3", by_type["mule_to_mixer"].txn_ids)
        by_id = report.comparison.set_index("txn_id")
        self.assertEqual(by_id.loc["T1", "graph_story"], "mule_to_mixer")
        self.assertEqual(by_id.loc["T2", "graph_story"], "mule_to_mixer")
        self.assertEqual(by_id.loc["T3", "graph_story"], "circular_flow")
        self.assertEqual(by_id.loc["T2", "before_rule"], "Yes")
        self.assertEqual(by_id.loc["T2", "after_rule"], "Yes")

    def test_quiet_ledger_keeps_an_empty_comparison(self) -> None:
        bundle = _bundle(
            [_account("A"), _account("B")],
            [_payment("T1", "A", "B", 1000)],
        )
        report = run_report(bundle, 10_000)
        self.assertEqual(report.rule_alerts, ())
        self.assertEqual(report.graph_cases, ())
        self.assertEqual(len(report.comparison), 0)
        self.assertEqual(report.comparison.attrs["baseline_hkd"], 10_000)
        self.assertEqual(report.comparison.attrs["threshold_hkd"], 10_000)

    def test_empty_tables_keep_headers_and_a_string_stamp_stays_iso(self) -> None:
        quiet = _bundle(
            [_account("A"), _account("B")],
            [_payment("T-SMALL", "A", "B", 500)],
        )
        quiet_report = run_report(quiet, 20_000)
        self.assertEqual(quiet_report.rule_count, 0)
        self.assertEqual(quiet_report.baseline_count, 0)
        self.assertEqual(quiet_report.graph_count, 0)
        self.assertTrue(quiet_report.comparison.empty)
        self.assertEqual(isolated_rule_count(quiet_report), 0)
        self.assertEqual(hidden_from_rule(quiet_report, "smurfing"), 0)
        self.assertEqual(
            list(alerts_frame(quiet_report.rule_alerts).columns),
            [
                "alert_id",
                "rule_code",
                "txn_id",
                "booked_at",
                "from_account",
                "to_account",
                "amount_hkd",
                "channel",
                "memo",
                "why",
            ],
        )
        self.assertEqual(
            list(cases_frame(quiet_report.graph_cases).columns),
            [
                "case_id",
                "typology",
                "title",
                "accounts",
                "payments",
                "amount_hkd",
                "narrative_labels",
                "why",
            ],
        )

        paid = _bundle(
            [_account("A"), _account("B")],
            [_payment("T-BIG", "A", "B", 12_000)],
        )
        paid_report = run_report(paid, 10_000)
        alerts = alerts_frame(paid_report.rule_alerts)
        self.assertEqual(alerts["txn_id"].tolist(), ["T-BIG"])
        self.assertEqual(alerts["rule_code"].tolist(), ["R_AMOUNT"])
        self.assertEqual(alerts["amount_hkd"].tolist(), [12_000])
        self.assertEqual(isolated_rule_count(paid_report), 1)
        self.assertTrue(cases_frame(paid_report.graph_cases).empty)

        ring = _bundle(
            [_account(name) for name in "ABC"],
            [
                _payment("T1", "A", "B", 5000, "2026-03-03T10:00:00"),
                _payment("T2", "B", "C", 5000, "2026-03-03T11:00:00"),
                _payment("T3", "C", "A", 5000, "2026-03-03T12:00:00"),
            ],
        )
        linked = cases_frame(run_report(ring, 20_000).graph_cases)
        self.assertEqual(linked["typology"].tolist(), ["circular_flow"])
        self.assertEqual(linked["payments"].tolist(), [3])
        self.assertEqual(linked["amount_hkd"].tolist(), [15_000])
        self.assertEqual(linked["accounts"].tolist(), ["A, B, C"])

        self.assertEqual(stamp("2026-03-03 10:05:00"), "2026-03-03T10:05:00")
        self.assertEqual(stamp(pd.Timestamp("2026-03-03T10:05:00")), "2026-03-03T10:05:00")

    def test_shared_payment_keeps_the_stronger_story(self) -> None:
        smurf_accounts = [_account(f"P{index}") for index in range(1, 6)]
        smurf_accounts.extend((_account("HUB"), _account("C")))
        smurf_payments = [
            _payment(f"S{index}", f"P{index}", "HUB", 6000, f"2026-03-03T10:0{index}:00")
            for index in range(1, 6)
        ]
        smurf_payments.extend(
            [
                _payment("C1", "HUB", "C", 6000, "2026-03-03T11:00:00"),
                _payment("C2", "C", "P1", 6000, "2026-03-03T12:00:00"),
            ]
        )
        smurf_bundle = _bundle(smurf_accounts, smurf_payments, source_name="smurf-and-cycle")
        smurf_cases = graph_cases(smurf_bundle)
        by_type = {case.typology: case for case in smurf_cases}
        self.assertEqual(set(by_type), {"smurfing", "circular_flow"})
        self.assertIn("S1", by_type["smurfing"].txn_ids)
        self.assertIn("S1", by_type["circular_flow"].txn_ids)
        smurf_story = run_report(smurf_bundle, 10_000).comparison.set_index("txn_id")["graph_story"]
        self.assertEqual(smurf_story["S1"], "circular_flow")
        self.assertEqual(smurf_story["S2"], "smurfing")
        smurf_rank = _story_index(smurf_cases)
        self.assertEqual(smurf_rank["P1"], "circular_flow")
        self.assertEqual(smurf_rank["HUB"], "circular_flow")
        self.assertEqual(smurf_rank["P2"], "smurfing")

        mule_accounts = [
            _account("A"),
            _account("B"),
            _account("C"),
            _account("MIX", kind="wallet", segment="wallet"),
        ]
        mule_payments = [
            _payment("T-AB", "A", "B", 20000, "2026-03-03T10:00:00"),
            _payment("T-BC", "B", "C", 20000, "2026-03-03T11:00:00"),
            _payment("T-CA", "C", "A", 20000, "2026-03-03T12:00:00"),
            _payment("T-CM", "C", "MIX", 16000, "2026-03-03T13:00:00"),
        ]
        mule_bundle = _bundle(
            mule_accounts,
            mule_payments,
            wallets=pd.DataFrame([_wallet("MIX")], columns=WALLET_COLUMNS),
            source_name="cycle-and-mule",
        )
        mule_cases = graph_cases(mule_bundle)
        mule_by_type = {case.typology: case for case in mule_cases}
        self.assertIn("T-BC", mule_by_type["circular_flow"].txn_ids)
        self.assertIn("T-BC", mule_by_type["mule_to_mixer"].txn_ids)
        self.assertNotIn("T-CA", mule_by_type["mule_to_mixer"].txn_ids)
        mule_story = run_report(mule_bundle, 10_000).comparison.set_index("txn_id")["graph_story"]
        self.assertEqual(mule_story["T-BC"], "mule_to_mixer")
        self.assertEqual(mule_story["T-AB"], "mule_to_mixer")
        self.assertEqual(mule_story["T-CA"], "circular_flow")
        self.assertEqual(_story_index(mule_cases)["C"], "mule_to_mixer")
        self.assertEqual(_story_index(mule_cases)["A"], "mule_to_mixer")


class Neo4jGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self._env_patch = patch("twinaml_sandbox.neo4j_link.load_local_env")
        self._driver_patch = patch("twinaml_sandbox.neo4j_link.GraphDatabase.driver")
        self._env_patch.start()
        self.driver = self._driver_patch.start()

    def tearDown(self) -> None:
        self._driver_patch.stop()
        self._env_patch.stop()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_settings_do_not_open_a_driver(self) -> None:
        for key in _ENV_KEYS:
            self.assertNotIn(key, os.environ)
        self.assertIsNone(settings_from_env())
        self.driver.assert_not_called()

        os.environ["NEO4J_URI"] = "bolt://127.0.0.1:7687"
        with self.assertRaisesRegex(Neo4jConfigError, "together"):
            settings_from_env()
        self.driver.assert_not_called()

        os.environ["NEO4J_USERNAME"] = "reader"
        os.environ["NEO4J_PASSWORD"] = "secret"
        settings = settings_from_env()
        self.assertIsNotNone(settings)
        assert settings is not None
        self.assertEqual(settings.database, "neo4j")
        self.assertEqual(settings.username, "reader")
        self.driver.assert_not_called()

        for confirm in ("", "twinaml", "TWINAML-AML-WEEK", SANDBOX_TAG + "-extra"):
            with self.subTest(confirm=confirm):
                os.environ["NEO4J_SANDBOX_CONFIRM"] = confirm
                with self.assertRaisesRegex(Neo4jConfigError, "Refusing to write"):
                    assert_write_confirmed()
        os.environ["NEO4J_SANDBOX_CONFIRM"] = "  " + SANDBOX_TAG + "  "
        assert_write_confirmed()
        self.driver.assert_not_called()

    def test_blank_database_name_stays_on_the_default(self) -> None:
        os.environ["NEO4J_URI"] = "bolt://127.0.0.1:7687"
        os.environ["NEO4J_USERNAME"] = "reader"
        os.environ["NEO4J_PASSWORD"] = "secret"
        os.environ["NEO4J_DATABASE"] = "   "
        settings = settings_from_env()
        self.assertIsNotNone(settings)
        assert settings is not None
        self.assertEqual(settings.database, "neo4j")
        self.driver.assert_not_called()

    def test_counts_and_ping_do_not_require_a_write_confirmation(self) -> None:
        self.assertNotIn("NEO4J_SANDBOX_CONFIRM", os.environ)
        settings = Neo4jSettings("bolt://127.0.0.1:7687", "reader", "secret", "classdb")
        session = self.driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value
        answers = {
            COUNT_SMURF: [2],
            COUNT_CYCLES: None,
            COUNT_MIXER_PATHS: [5],
        }

        def run(query: str, params: dict[str, str]):
            self.assertEqual(params, {"sandbox": SANDBOX_TAG})
            result = session.run.return_value
            result.single.return_value = answers[query]
            return result

        session.run.side_effect = run
        self.assertEqual(
            read_typology_counts(settings),
            {"smurf_hubs": 2, "cycle_paths": 0, "mixer_paths": 5},
        )
        self.assertEqual(
            [call.args[0] for call in session.run.call_args_list],
            [COUNT_SMURF, COUNT_CYCLES, COUNT_MIXER_PATHS],
        )
        for query in (COUNT_SMURF, COUNT_CYCLES, COUNT_MIXER_PATHS):
            folded = query.upper()
            self.assertNotIn("DELETE", folded)
            self.assertNotIn("CREATE", folded)
            self.assertNotIn("SET ", folded)
        self.driver.return_value.__enter__.return_value.session.assert_called_with(database="classdb")

        session.run.side_effect = None
        session.run.return_value.single.return_value = None
        with self.assertRaisesRegex(Neo4jConfigError, "did not return 1"):
            ping(settings)
        session.run.return_value.single.return_value = {"ok": 0}
        with self.assertRaisesRegex(Neo4jConfigError, "did not return 1"):
            ping(settings)
        session.run.return_value.single.return_value = {"ok": 1}
        self.assertEqual(ping(settings), "Connected to classdb.")
        self.assertNotIn("DELETE", session.run.call_args.args[0].upper())
        self.driver.assert_called_with(
            settings.uri,
            auth=(settings.username, settings.password),
            connection_timeout=8,
        )

    def test_write_checks_the_confirm_string_before_it_connects(self) -> None:
        bundle = _bundle([_account("A"), _account("B")], [_payment("T1", "A", "B")])
        settings = Neo4jSettings("bolt://127.0.0.1:7687", "reader", "secret", "neo4j")
        with self.assertRaisesRegex(Neo4jConfigError, "Refusing to write"):
            write_bundle(settings, bundle)
        self.driver.assert_not_called()

        os.environ["NEO4J_SANDBOX_CONFIRM"] = SANDBOX_TAG
        session = self.driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value
        session.run.return_value.single.return_value = {"nodes": 2, "relationships": 1}
        summary = write_bundle(settings, bundle)
        self.assertEqual(summary, {"nodes": 2, "relationships": 1})
        self.driver.assert_called_once_with(
            settings.uri,
            auth=(settings.username, settings.password),
            connection_timeout=8,
        )
        self.driver.return_value.__enter__.return_value.verify_connectivity.assert_called_once_with()
        self.driver.return_value.__enter__.return_value.session.assert_called_once_with(database="neo4j")
        self.assertGreaterEqual(session.run.call_count, 2)
        for call in session.run.call_args_list:
            self.assertEqual(call.args[1]["sandbox"], SANDBOX_TAG)

    def test_named_database_is_kept(self) -> None:
        os.environ["NEO4J_URI"] = "bolt://127.0.0.1:7687"
        os.environ["NEO4J_USERNAME"] = "reader"
        os.environ["NEO4J_PASSWORD"] = "secret"
        os.environ["NEO4J_DATABASE"] = " classroom "
        settings = settings_from_env()
        self.assertIsNotNone(settings)
        assert settings is not None
        self.assertEqual(settings.database, "classroom")
        self.driver.assert_not_called()

    def test_counts_and_ping_read_without_deleting(self) -> None:
        settings = Neo4jSettings("bolt://127.0.0.1:7687", "reader", "secret", "neo4j")
        session = self.driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value

        def record(value: object):
            result = unittest.mock.Mock()
            result.single.return_value = value
            return result

        session.run.side_effect = [record([2]), record(None), record([5])]
        counts = read_typology_counts(settings)
        self.assertEqual(counts, {"smurf_hubs": 2, "cycle_paths": 0, "mixer_paths": 5})
        queries = [call.args[0] for call in session.run.call_args_list]
        self.assertEqual(len(queries), 3)
        joined = "\n".join(queries)
        self.assertNotIn("DETACH DELETE", joined)
        self.assertNotIn("CREATE", joined)
        self.assertIn("count(h)", queries[0])
        self.assertIn("WatchlistWallet", queries[2])
        for call in session.run.call_args_list:
            self.assertEqual(call.args[1], {"sandbox": SANDBOX_TAG})

        self.driver.reset_mock()
        session = self.driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value
        session.run.side_effect = None
        session.run.return_value.single.return_value = {"ok": 1}
        self.assertEqual(ping(settings), "Connected to neo4j.")
        self.assertIn("RETURN 1", session.run.call_args.args[0])
        self.assertNotIn("DETACH DELETE", session.run.call_args.args[0])

        session.run.return_value.single.return_value = {"ok": 0}
        with self.assertRaisesRegex(Neo4jConfigError, "did not return 1"):
            ping(settings)
        session.run.return_value.single.return_value = None
        with self.assertRaisesRegex(Neo4jConfigError, "did not return 1"):
            ping(settings)
        self.driver.return_value.__enter__.return_value.verify_connectivity.assert_called()
    def test_cli_refuses_to_connect_without_a_command_or_settings(self) -> None:
        from twinaml_sandbox.neo4j_link import main

        with patch("sys.argv", ["neo4j_link"]):
            with self.assertRaises(SystemExit) as caught:
                main()
        self.assertEqual(caught.exception.code, 2)
        self.driver.assert_not_called()

        for flag in ("--write", "--counts"):
            with self.subTest(flag=flag):
                with patch("sys.argv", ["neo4j_link", flag]):
                    with self.assertRaisesRegex(SystemExit, "not configured"):
                        main()
                self.driver.assert_not_called()

        os.environ["NEO4J_URI"] = "bolt://127.0.0.1:7687"
        os.environ["NEO4J_USERNAME"] = "reader"
        os.environ["NEO4J_PASSWORD"] = "secret"
        with (
            patch("sys.argv", ["neo4j_link", "--counts"]),
            patch(
                "twinaml_sandbox.neo4j_link.read_typology_counts",
                return_value={"smurf_hubs": 1, "cycle_paths": 2, "mixer_paths": 3},
            ) as counts,
            patch("twinaml_sandbox.neo4j_link.write_bundle") as write,
        ):
            main()
        counts.assert_called_once()
        write.assert_not_called()
        self.driver.assert_not_called()

    def test_ping_refuses_a_missing_row_and_counts_treat_it_as_zero(self) -> None:
        settings = Neo4jSettings("bolt://127.0.0.1:7687", "reader", "secret", "neo4j")
        session = self.driver.return_value.__enter__.return_value.session.return_value.__enter__.return_value
        session.run.return_value.single.return_value = None
        with self.assertRaisesRegex(Neo4jConfigError, "did not return 1"):
            ping(settings)
        self.driver.return_value.__enter__.return_value.verify_connectivity.assert_called()
        self.driver.assert_called_once_with(
            settings.uri,
            auth=(settings.username, settings.password),
            connection_timeout=8,
        )

        class _Row:
            def __init__(self, value: int) -> None:
                self._value = value

            def __getitem__(self, key: object) -> int:
                if key in (0, "ok"):
                    return self._value
                raise KeyError(key)

        session.run.return_value.single.return_value = _Row(1)
        self.assertEqual(ping(settings), "Connected to neo4j.")

        session.run.return_value.single.side_effect = [None, _Row(3), _Row(1)]
        self.assertEqual(
            read_typology_counts(settings),
            {"smurf_hubs": 0, "cycle_paths": 3, "mixer_paths": 1},
        )


class WritePlanScopeTest(unittest.TestCase):
    def test_controls_and_devices_are_written_and_knows_is_not(self) -> None:
        accounts = [
            _account("A"),
            _account("B"),
            _account("DEV", kind="device", segment="device"),
            _account("BOSS", kind="person", segment="person"),
        ]
        mixed = pd.DataFrame(
            [
                {"from_id": "BOSS", "to_id": "A", "rel_type": "CONTROLS", "note": "runs"},
                {"from_id": "A", "to_id": "DEV", "rel_type": "USES_DEVICE", "note": "handset"},
                {"from_id": "A", "to_id": "B", "rel_type": "KNOWS", "note": "social"},
            ],
            columns=RELATIONSHIP_COLUMNS,
        )
        plan = build_write_plan(
            _bundle(accounts, [_payment("T1", "A", "B")], relationships=mixed)
        )
        self.assertIn("DETACH DELETE", plan[0][0])
        self.assertEqual(plan[0][1]["sandbox"], SANDBOX_TAG)
        controls = [
            params["rows"]
            for query, params in plan
            if "[:CONTROLS" in query and "rows" in params
        ]
        devices = [
            params["rows"]
            for query, params in plan
            if "[:USES_DEVICE" in query and "rows" in params
        ]
        self.assertEqual(controls, [[{"from_id": "BOSS", "to_id": "A", "note": "runs"}]])
        self.assertEqual(devices, [[{"from_id": "A", "to_id": "DEV", "note": "handset"}]])
        payments = next(params["rows"] for query, params in plan if "[:SENT" in query)
        self.assertEqual(
            set(payments[0]),
            {
                "from_account",
                "to_account",
                "txn_id",
                "amount_hkd",
                "booked_at",
                "channel",
                "memo",
            },
        )
        for _query, params in plan:
            self.assertEqual(params["sandbox"], SANDBOX_TAG)
            self.assertNotIn("social", str(params.get("rows", "")))
            self.assertNotIn("KNOWS", str(params.get("rows", "")))

        knows_only = pd.DataFrame(
            [{"from_id": "A", "to_id": "B", "rel_type": "KNOWS", "note": "social"}],
            columns=RELATIONSHIP_COLUMNS,
        )
        quiet = build_write_plan(
            _bundle([_account("A"), _account("B")], [_payment("T1", "A", "B")], relationships=knows_only)
        )
        joined = "\n".join(query for query, _params in quiet)
        self.assertNotIn("[:CONTROLS", joined)
        self.assertNotIn("[:USES_DEVICE", joined)
        self.assertNotIn("KNOWS", joined)


if __name__ == "__main__":
    unittest.main()
