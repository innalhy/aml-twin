"""Terminal dispositions for every script, without HTTP."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from app.effects import ScriptError, apply_patch
from app.machine import ChoiceError, SessionClosed, play, start_session, submit_choice, teaching_mark

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "data" / "cases"

DEEPFAKE = [
    {
        "choices": ["reject_onboarding"],
        "outcome": "n_outcome_reject",
        "disposition": "onboarding_rejected",
        "status": "rejected",
        "liveness": 0,
        "opened": False,
        "score": 20,
        "flags": ["ONBOARDING_REJECTED"],
        "transactions": 0,
    },
    {
        "choices": ["redo_liveness", "follow_r1"],
        "outcome": "n_outcome_blocked",
        "disposition": "blocked_by_rule",
        "status": "blocked_by_rule",
        "liveness": 2,
        "opened": False,
        "score": 20,
        "flags": ["R1_BLOCK"],
        "transactions": 0,
    },
    {
        "choices": ["pass_video", "file_str"],
        "outcome": "n_outcome_str",
        "disposition": "str_drafted",
        "status": "passed",
        "liveness": 0,
        "opened": True,
        "score": 45,
        "flags": ["KYC_SIGNALS_WAIVED", "THIRD_PARTY_BURST", "STR_DRAFTED"],
        "transactions": 3,
    },
    {
        "choices": ["pass_video", "edd_hold"],
        "outcome": "n_outcome_edd",
        "disposition": "edd_hold",
        "status": "passed",
        "liveness": 0,
        "opened": True,
        "score": 45,
        "flags": ["KYC_SIGNALS_WAIVED", "THIRD_PARTY_BURST", "EDD_HOLD"],
        "holds": ["outbound"],
        "transactions": 3,
    },
    {
        "choices": ["pass_video", "clear_alert"],
        "outcome": "n_outcome_miss",
        "disposition": "false_positive_cleared",
        "status": "passed",
        "liveness": 0,
        "opened": True,
        "score": 45,
        "flags": ["KYC_SIGNALS_WAIVED", "THIRD_PARTY_BURST", "R2_IGNORED"],
        "transactions": 3,
    },
    {
        "choices": ["redo_liveness", "override_r1", "file_str"],
        "outcome": "n_outcome_str",
        "disposition": "str_drafted",
        "status": "passed_by_override",
        "liveness": 2,
        "opened": True,
        "score": 60,
        "flags": ["R1_OVERRIDDEN", "THIRD_PARTY_BURST", "STR_DRAFTED"],
        "transactions": 3,
    },
    {
        "choices": ["redo_liveness", "override_r1", "edd_hold"],
        "outcome": "n_outcome_edd",
        "disposition": "edd_hold",
        "status": "passed_by_override",
        "liveness": 2,
        "opened": True,
        "score": 60,
        "flags": ["R1_OVERRIDDEN", "THIRD_PARTY_BURST", "EDD_HOLD"],
        "holds": ["outbound"],
        "transactions": 3,
    },
    {
        "choices": ["redo_liveness", "override_r1", "clear_alert"],
        "outcome": "n_outcome_miss",
        "disposition": "false_positive_cleared",
        "status": "passed_by_override",
        "liveness": 2,
        "opened": True,
        "score": 60,
        "flags": ["R1_OVERRIDDEN", "THIRD_PARTY_BURST", "R2_IGNORED"],
        "transactions": 3,
    },
]


def _load_all() -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(CASES.glob("*.example.json"))]


def _terminal_paths(script: dict) -> list[tuple[list[str], str]]:
    by_id = {node["id"]: node for node in script["nodes"]}
    found: list[tuple[list[str], str]] = []

    def walk(node_id: str, choices: list[str], seen: frozenset[str]) -> None:
        if node_id in seen:
            raise AssertionError(f"{script['case_id']} cycles at {node_id}")
        node = by_id[node_id]
        if node["type"] == "outcome":
            found.append((choices, node_id))
            return
        nxt_seen = seen | {node_id}
        if node["type"] == "scene":
            walk(node["next"], choices, nxt_seen)
            return
        for choice in node.get("choices") or []:
            walk(choice["next"], choices + [choice["id"]], nxt_seen)

    walk(script["start_node_id"], [], frozenset())
    return found


class EffectsTest(unittest.TestCase):
    def test_flags_do_not_duplicate_and_score_adds(self) -> None:
        twin = {"risk": {"score": 20, "flags": ["R1_BLOCK"]}, "account": {"opened": False}}
        added = apply_patch(
            twin,
            {"risk.flags_add": ["R1_BLOCK", "R2_IGNORED"], "risk.score_delta": 25, "account.holds": ["outbound"]},
        )
        self.assertEqual(added, ["R2_IGNORED"])
        self.assertEqual(twin["risk"]["flags"], ["R1_BLOCK", "R2_IGNORED"])
        self.assertEqual(twin["risk"]["score"], 45)
        self.assertEqual(twin["account"]["holds"], ["outbound"])

    def test_rejected_patches_leave_the_twin_unchanged(self) -> None:
        twin = {"risk": {"score": 20, "flags": ["R1_BLOCK"]}}
        checks = [
            ("nope", "patch is not an object"),
            ({".": 1}, "empty path segment"),
            ({"risk..score": 1}, "empty path segment"),
            ({"risk.flags_add": "R1_BLOCK"}, "must be an array of strings"),
            ({"risk.flags_add": ["R1_BLOCK", 2]}, "must be an array of strings"),
            ({"account.flags_add": ["X"]}, "needs an existing array"),
            ({"risk.score_delta": True}, "must be a finite number"),
            ({"risk.score_delta": "1"}, "must be a finite number"),
            ({"account.score_delta": 1}, "needs an existing number"),
            ({"risk.flags_delta": ["X"]}, "undefined suffix"),
            ({"missing.value": 1}, "has no parent object"),
        ]
        for patch, message in checks:
            with self.subTest(message=message):
                before = json.dumps(twin)
                with self.assertRaisesRegex(ScriptError, message):
                    apply_patch(twin, patch)
                self.assertEqual(json.dumps(twin), before)

    def test_empty_patch_adds_nothing_and_assigned_lists_are_copied(self) -> None:
        twin = {"account": {"holds": []}}
        self.assertEqual(apply_patch(twin, None), [])
        source = ["outbound"]
        apply_patch(twin, {"account.holds": source})
        source.append("inbound")
        self.assertEqual(twin["account"]["holds"], ["outbound"])

    def test_fractional_score_delta_applies_and_a_non_object_parent_is_refused(self) -> None:
        twin = {"risk": {"score": 1, "flags": []}}
        self.assertEqual(apply_patch(twin, {"risk.score_delta": 0.5, "risk.flags_add": []}), [])
        self.assertEqual(twin["risk"]["score"], 1.5)
        self.assertEqual(twin["risk"]["flags"], [])

        blocked = {"risk": ["not-an-object"]}
        before = json.dumps(blocked)
        with self.assertRaisesRegex(ScriptError, "needs an existing number"):
            apply_patch(blocked, {"risk.score_delta": 1})
        self.assertEqual(json.dumps(blocked), before)

        boolean_score = {"risk": {"score": True, "flags": ["R1_BLOCK"]}}
        before_bool = json.dumps(boolean_score)
        with self.assertRaisesRegex(ScriptError, "needs an existing number"):
            apply_patch(boolean_score, {"risk.score_delta": 1})
        self.assertEqual(json.dumps(boolean_score), before_bool)
        self.assertIs(boolean_score["risk"]["score"], True)
        self.assertEqual(boolean_score["risk"]["flags"], ["R1_BLOCK"])

    def test_later_replace_wins_and_null_clears_a_leaf(self) -> None:
        wiped = {"risk": {"score": 10, "flags": ["KEEP"]}}
        added = apply_patch(
            wiped,
            {"risk.flags_add": ["ADDED"], "risk": {"score": 1, "flags": []}},
        )
        self.assertEqual(added, ["ADDED"])
        self.assertEqual(wiped["risk"], {"score": 1, "flags": []})

        rebuilt = {"risk": {"score": 10, "flags": ["OLD"]}}
        added = apply_patch(
            rebuilt,
            {"risk": {"score": 3, "flags": ["BASE"]}, "risk.flags_add": ["NEXT", "BASE"]},
        )
        self.assertEqual(added, ["NEXT"])
        self.assertEqual(rebuilt["risk"], {"score": 3, "flags": ["BASE", "NEXT"]})

        cleared = {"kyc": {"status": "open"}, "note": "keep"}
        self.assertEqual(apply_patch(cleared, {"kyc.status": None}), [])
        self.assertIsNone(cleared["kyc"]["status"])
        self.assertEqual(cleared["note"], "keep")

    def test_repeated_flags_append_once_and_keep_patch_order(self) -> None:
        twin = {"risk": {"score": 10, "flags": ["KEEP"]}}
        added = apply_patch(
            twin,
            {"risk.flags_add": ["NEW_B", "KEEP", "NEW_A", "NEW_B"]},
        )
        self.assertEqual(added, ["NEW_B", "NEW_A"])
        self.assertEqual(twin["risk"]["flags"], ["KEEP", "NEW_B", "NEW_A"])
        self.assertEqual(twin["risk"]["score"], 10)

    def test_non_finite_score_delta_is_refused(self) -> None:
        twin = {"risk": {"score": 10, "flags": ["R1_BLOCK"]}}
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                before = json.dumps(twin)
                with self.assertRaisesRegex(ScriptError, "must be a finite number"):
                    apply_patch(twin, {"risk.score_delta": value})
                self.assertEqual(json.dumps(twin), before)
                self.assertEqual(twin["risk"]["score"], 10)
                self.assertEqual(twin["risk"]["flags"], ["R1_BLOCK"])
    def test_object_replace_drops_siblings_and_a_dotted_replace_does_not(self) -> None:
        twin = {
            "kyc": {"status": "open", "liveness_failures": 2},
            "account": {"opened": True, "holds": ["outbound"]},
        }
        apply_patch(twin, {"kyc": {"status": "rejected"}, "account.holds": []})
        self.assertEqual(twin["kyc"], {"status": "rejected"})
        self.assertEqual(twin["account"], {"opened": True, "holds": []})

    def test_flags_must_already_be_a_list_and_nested_objects_are_copied(self) -> None:
        twin = {"risk": {"score": True, "flags": "R1_BLOCK"}}
        before = json.dumps(twin)
        with self.assertRaisesRegex(ScriptError, "needs an existing array"):
            apply_patch(twin, {"risk.flags_add": ["R2"]})
        with self.assertRaisesRegex(ScriptError, "needs an existing number"):
            apply_patch(twin, {"risk.score_delta": 1})
        self.assertEqual(json.dumps(twin), before)

        copied = {"profile": {}}
        source = {"city": "Kowloon"}
        apply_patch(copied, {"profile.address": source})
        source["city"] = "changed"
        self.assertEqual(copied["profile"]["address"], {"city": "Kowloon"})

    def test_a_later_key_failure_keeps_the_earlier_change(self) -> None:
        scored = {"risk": {"score": 10, "flags": ["R1_BLOCK"]}}
        with self.assertRaisesRegex(ScriptError, "must be an array of strings"):
            apply_patch(scored, {"risk.score_delta": 5, "risk.flags_add": ["R2", 1]})
        self.assertEqual(scored, {"risk": {"score": 15, "flags": ["R1_BLOCK"]}})

        flagged = {"risk": {"score": 10, "flags": []}}
        with self.assertRaisesRegex(ScriptError, "needs an existing number"):
            apply_patch(flagged, {"risk.flags_add": ["R2"], "missing.score_delta": 1})
        self.assertEqual(flagged, {"risk": {"score": 10, "flags": ["R2"]}})

    def test_numeric_string_score_delta_is_refused(self) -> None:
        twin = {"risk": {"score": 20, "flags": ["R1_BLOCK"]}}
        for value in ("10", None):
            with self.subTest(value=value):
                before = json.dumps(twin)
                with self.assertRaisesRegex(ScriptError, "must be a finite number"):
                    apply_patch(twin, {"risk.score_delta": value})
                self.assertEqual(json.dumps(twin), before)

    def test_negative_score_delta_is_not_clamped(self) -> None:
        twin = {"risk": {"score": 10, "flags": ["R1_BLOCK"]}}
        added = apply_patch(twin, {"risk.score_delta": -25})
        self.assertEqual(added, [])
        self.assertEqual(twin["risk"]["score"], -15)
        self.assertEqual(twin["risk"]["flags"], ["R1_BLOCK"])
        apply_patch(twin, {"risk.score_delta": 0})
        self.assertEqual(twin["risk"]["score"], -15)

    def test_null_stored_score_is_refused(self) -> None:
        twin = {"risk": {"score": None, "flags": ["KEEP"]}}
        before = json.dumps(twin)
        with self.assertRaisesRegex(ScriptError, "needs an existing number"):
            apply_patch(twin, {"risk.score_delta": 1})
        self.assertEqual(json.dumps(twin), before)
        self.assertIsNone(twin["risk"]["score"])
        self.assertEqual(twin["risk"]["flags"], ["KEEP"])


class DeepfakeTest(unittest.TestCase):
    def test_eight_endings(self) -> None:
        script = json.loads((CASES / "01-deepfake-hk-001.example.json").read_text(encoding="utf-8"))
        initial = json.dumps(script["initial_twin_state"])
        for path in DEEPFAKE:
            state = play(script, path["choices"])
            twin = state["twin"]
            label = " → ".join(path["choices"])
            self.assertEqual(state["node_id"], path["outcome"], label)
            self.assertEqual(twin["phase"], "closed", label)
            self.assertEqual(twin["disposition"], path["disposition"], label)
            self.assertEqual(twin["kyc"]["status"], path["status"], label)
            self.assertEqual(twin["kyc"]["liveness_failures"], path["liveness"], label)
            self.assertEqual(twin["account"]["opened"], path["opened"], label)
            self.assertEqual(twin["risk"]["score"], path["score"], label)
            self.assertEqual(twin["risk"]["flags"], path["flags"], label)
            self.assertEqual(len(twin["transactions"]), path["transactions"], label)
            if "holds" in path:
                self.assertEqual(twin["account"]["holds"], path["holds"], label)
            self.assertEqual(json.dumps(script["initial_twin_state"]), initial)
            types = [event["type"] for event in state["events"]]
            self.assertEqual(types[0], "session_started")
            self.assertIn("decision_made", types)
            self.assertEqual(types[-1], "session_closed")
            self.assertEqual([event["seq"] for event in state["events"]], list(range(1, len(types) + 1)))

    def test_override_and_poor_path_are_marked(self) -> None:
        script = json.loads((CASES / "01-deepfake-hk-001.example.json").read_text(encoding="utf-8"))
        override = play(script, ["redo_liveness", "override_r1", "file_str"])
        self.assertTrue(any(event["type"] == "override" for event in override["events"]))
        self.assertTrue(any(event["type"] == "rule_flagged" for event in override["events"]))
        mark = teaching_mark(script, override["twin"]["disposition"])
        self.assertTrue(mark["rule_follow"])
        self.assertFalse(mark["poor_path"])

        poor = play(script, ["pass_video", "clear_alert"])
        mark = teaching_mark(script, poor["twin"]["disposition"])
        self.assertTrue(mark["poor_path"])
        self.assertFalse(mark["rule_follow"])
        self.assertEqual(poor["events"][-1]["payload"]["poor_path"], True)


class LibraryTest(unittest.TestCase):
    def test_every_terminal_path_matches_the_outcome_patch(self) -> None:
        scripts = _load_all()
        self.assertGreaterEqual(len(scripts), 11)
        for script in scripts:
            teaching = script.get("teaching") or {}
            known = set(teaching.get("acceptable_dispositions") or [])
            known.update(teaching.get("poor_dispositions") or [])
            known.update(teaching.get("incomplete_dispositions") or [])
            paths = _terminal_paths(script)
            self.assertGreater(len(paths), 0, script["case_id"])
            for choices, outcome_id in paths:
                state = play(script, choices)
                self.assertEqual(state["status"], "closed", script["case_id"])
                self.assertEqual(state["node_id"], outcome_id, script["case_id"])
                disposition = state["twin"]["disposition"]
                self.assertIn(disposition, known, f"{script['case_id']} {choices}")
                mark = teaching_mark(script, disposition)
                self.assertEqual(mark["disposition"], disposition)
                self.assertEqual(state["events"][-1]["type"], "session_closed")


class MachineEdgeTest(unittest.TestCase):
    def test_unknown_choice_does_not_append_an_event(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "choices": [{"id": "hold", "label": "Hold", "next": "n_out"}],
                },
                {"id": "n_out", "type": "outcome"},
            ],
        )
        state = start_session(script)
        before = json.dumps(state)
        with self.assertRaisesRegex(ChoiceError, "unknown choice nope"):
            submit_choice(state, script, "nope")
        self.assertEqual(json.dumps(state), before)

    def test_choice_after_outcome_is_refused(self) -> None:
        script = _script("n_out", [{"id": "n_out", "type": "outcome"}])
        state = start_session(script)
        self.assertEqual(state["status"], "closed")
        with self.assertRaises(SessionClosed):
            submit_choice(state, script, "hold")

    def test_unlisted_disposition_is_not_rule_follow(self) -> None:
        script = _script(
            "n_out",
            [{"id": "n_out", "type": "outcome"}],
            teaching={"acceptable_dispositions": ["held"], "poor_dispositions": ["missed"]},
        )
        self.assertEqual(teaching_mark(script, None)["bucket"], "open")
        self.assertIsNone(teaching_mark(script, None)["rule_follow"])
        self.assertTrue(teaching_mark(script, "held")["rule_follow"])
        unlisted = teaching_mark(script, "mystery")
        self.assertEqual(unlisted["bucket"], "unlisted")
        self.assertFalse(unlisted["rule_follow"])
        self.assertFalse(unlisted["poor_path"])

    def test_broken_graphs_fail_instead_of_walking_forever(self) -> None:
        unknown = _script("n1", [{"id": "n1", "type": "puzzle"}])
        with self.assertRaisesRegex(ScriptError, "unknown node type puzzle"):
            start_session(unknown)

        loop = _script("n1", [{"id": "n1", "type": "scene", "next": "n1"}])
        with self.assertRaisesRegex(ScriptError, "play exceeded the node step limit"):
            start_session(loop)

        dangling = _script("n1", [{"id": "n1", "type": "scene", "next": "n_missing"}])
        with self.assertRaisesRegex(ScriptError, "scene next n_missing is missing"):
            start_session(dangling)

        missing_start = _script("n_missing", [{"id": "n_out", "type": "outcome"}])
        with self.assertRaisesRegex(ScriptError, "node n_missing is missing"):
            start_session(missing_start)

    def test_incomplete_disposition_is_not_rule_follow(self) -> None:
        script = _script(
            "n_out",
            [
                {
                    "id": "n_out",
                    "type": "outcome",
                    "twin_patch": {"disposition": "str_drafted"},
                }
            ],
            teaching={
                "acceptable_dispositions": ["freeze_recommended"],
                "poor_dispositions": ["missed"],
                "incomplete_dispositions": ["str_drafted", "missed"],
            },
        )
        state = start_session(script)
        self.assertEqual(state["status"], "closed")
        mark = state["events"][-1]
        self.assertEqual(mark["type"], "session_closed")
        self.assertEqual(mark["payload"]["bucket"], "incomplete")
        self.assertTrue(mark["payload"]["incomplete"])
        self.assertFalse(mark["payload"]["poor_path"])
        self.assertFalse(mark["payload"]["rule_follow"])

        overlap = teaching_mark(script, "missed")
        self.assertEqual(overlap["bucket"], "poor")
        self.assertTrue(overlap["poor_path"])
        self.assertTrue(overlap["incomplete"])
        self.assertFalse(overlap["rule_follow"])

    def test_a_scene_patch_records_an_override_before_any_choice(self) -> None:
        script = _script(
            "n_scene",
            [
                {
                    "id": "n_scene",
                    "type": "scene",
                    "next": "n_decide",
                    "twin_patch": {
                        "risk.flags_add": ["R1_OVERRIDDEN", "note_overridden", "NOT_OVERRIDDEN"],
                    },
                },
                {
                    "id": "n_decide",
                    "type": "decision",
                    "choices": [{"id": "review", "label": "Review", "next": "n_out"}],
                },
                {"id": "n_out", "type": "outcome"},
            ],
        )
        script["initial_twin_state"] = {"disposition": None, "risk": {"score": 0, "flags": []}}
        script["rules"] = [
            {
                "id": "R1",
                "when": "x",
                "then": "y",
                "flags": ["R1_OVERRIDDEN", "note_overridden", "NOT_OVERRIDDEN"],
            }
        ]
        state = start_session(script)
        self.assertEqual(state["status"], "open")
        self.assertEqual(state["node_id"], "n_decide")
        flagged = [event for event in state["events"] if event["type"] == "rule_flagged"]
        overrides = [event for event in state["events"] if event["type"] == "override"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["node_id"], "n_scene")
        self.assertNotIn("choice_id", flagged[0])
        self.assertEqual(
            flagged[0]["payload"]["flags"],
            ["R1_OVERRIDDEN", "note_overridden", "NOT_OVERRIDDEN"],
        )
        self.assertEqual(len(overrides), 1)
        self.assertEqual(overrides[0]["node_id"], "n_scene")
        self.assertNotIn("choice_id", overrides[0])
        self.assertEqual(overrides[0]["payload"]["flags"], ["R1_OVERRIDDEN", "NOT_OVERRIDDEN"])
        self.assertEqual(
            state["twin"]["risk"]["flags"],
            ["R1_OVERRIDDEN", "note_overridden", "NOT_OVERRIDDEN"],
        )

        submit_choice(state, script, "review")
        self.assertEqual(state["status"], "closed")
        overrides = [event for event in state["events"] if event["type"] == "override"]
        self.assertEqual(len(overrides), 1)
        self.assertNotIn("choice_id", overrides[0])

    def test_acceptable_loses_when_the_disposition_is_also_poor_or_incomplete(self) -> None:
        script = _script(
            "n_out",
            [{"id": "n_out", "type": "outcome"}],
            teaching={
                "acceptable_dispositions": ["held", "partial"],
                "poor_dispositions": ["held"],
                "incomplete_dispositions": ["partial"],
            },
        )
        held = teaching_mark(script, "held")
        self.assertEqual(held["bucket"], "poor")
        self.assertTrue(held["poor_path"])
        self.assertFalse(held["incomplete"])
        self.assertFalse(held["rule_follow"])

        partial = teaching_mark(script, "partial")
        self.assertEqual(partial["bucket"], "incomplete")
        self.assertTrue(partial["incomplete"])
        self.assertFalse(partial["poor_path"])
        self.assertFalse(partial["rule_follow"])
    def test_override_matches_any_case_in_the_choice_id(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "choices": [
                        {"id": "OVERRIDE_HOLD", "label": "Hold", "next": "n_out"},
                        {"id": "review", "label": "Review", "next": "n_out"},
                    ],
                },
                {"id": "n_out", "type": "outcome"},
            ],
        )
        upper = play(script, ["OVERRIDE_HOLD"])
        overrides = [event for event in upper["events"] if event["type"] == "override"]
        self.assertEqual(len(overrides), 1)
        self.assertEqual(overrides[0]["choice_id"], "OVERRIDE_HOLD")
        self.assertEqual(overrides[0]["payload"]["flags"], [])
        self.assertFalse(any(event["type"] == "rule_flagged" for event in upper["events"]))

        plain = play(script, ["review"])
        self.assertFalse(any(event["type"] == "override" for event in plain["events"]))

    def test_a_decision_patch_is_applied_once_before_the_choice(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "twin_patch": {
                        "risk.score_delta": 10,
                        "risk.flags_add": ["FROM_NODE"],
                    },
                    "choices": [
                        {
                            "id": "hold",
                            "label": "Hold",
                            "effects": {
                                "risk.score_delta": -100,
                                "risk.flags_add": ["FROM_NODE", "FROM_CHOICE"],
                            },
                            "next": "n_out",
                        }
                    ],
                },
                {
                    "id": "n_out",
                    "type": "outcome",
                    "twin_patch": {"disposition": "held"},
                },
            ],
        )
        script["initial_twin_state"] = {
            "disposition": None,
            "risk": {"score": 20, "flags": []},
        }

        state = start_session(script)
        self.assertEqual(state["status"], "open")
        self.assertEqual(state["node_id"], "n_decide")
        self.assertIsNone(state["twin"]["disposition"])
        self.assertEqual(state["twin"]["risk"]["score"], 30)
        self.assertEqual(state["twin"]["risk"]["flags"], ["FROM_NODE"])

        submit_choice(state, script, "hold")
        self.assertEqual(state["status"], "closed")
        self.assertEqual(state["node_id"], "n_out")
        self.assertEqual(state["twin"]["disposition"], "held")
        self.assertEqual(state["twin"]["risk"]["score"], -70)
        self.assertEqual(state["twin"]["risk"]["flags"], ["FROM_NODE", "FROM_CHOICE"])

    def test_decision_patch_lands_before_choice_effects(self) -> None:
        script = {
            "case_id": "synthetic-decision-patch",
            "title": "Synthetic",
            "start_node_id": "n_gate",
            "initial_twin_state": {
                "disposition": None,
                "phase": "open",
                "risk": {"score": 10, "flags": []},
            },
            "teaching": {"acceptable_dispositions": ["held"]},
            "rules": [
                {"id": "R1", "flags": ["R1_ARRIVED"]},
                {"id": "R2", "flags": ["R2_FILED"]},
            ],
            "nodes": [
                {
                    "id": "n_gate",
                    "type": "decision",
                    "twin_patch": {"phase": "at_gate", "risk.flags_add": ["R1_ARRIVED"]},
                    "choices": [
                        {"id": "hold", "label": "Hold", "next": "n_note"},
                        {
                            "id": "file",
                            "label": "File",
                            "effects": {
                                "phase": "chosen",
                                "risk.flags_add": ["R2_FILED"],
                                "risk.score_delta": 5,
                            },
                            "next": "n_note",
                        },
                    ],
                },
                {
                    "id": "n_note",
                    "type": "scene",
                    "next": "n_out",
                    "twin_patch": {"phase": "noted"},
                },
                {
                    "id": "n_out",
                    "type": "outcome",
                    "twin_patch": {"disposition": "held"},
                },
            ],
        }
        waiting = start_session(script)
        self.assertEqual(waiting["status"], "open")
        self.assertEqual(waiting["node_id"], "n_gate")
        self.assertEqual(waiting["twin"]["phase"], "at_gate")
        self.assertEqual(waiting["twin"]["risk"], {"score": 10, "flags": ["R1_ARRIVED"]})
        self.assertEqual(waiting["passed_scenes"], [])
        entered = [event for event in waiting["events"] if event["type"] == "rule_flagged"]
        self.assertEqual(len(entered), 1)
        self.assertEqual(entered[0]["payload"]["flags"], ["R1_ARRIVED"])
        self.assertNotIn("choice_id", entered[0])
        self.assertNotIn("decision_made", [event["type"] for event in waiting["events"]])

        held = play(script, ["hold"])
        self.assertEqual(held["status"], "closed")
        self.assertEqual(held["node_id"], "n_out")
        self.assertEqual(held["twin"]["phase"], "noted")
        self.assertEqual(held["twin"]["disposition"], "held")
        self.assertEqual(held["twin"]["risk"], {"score": 10, "flags": ["R1_ARRIVED"]})
        self.assertEqual(held["passed_scenes"], ["n_note"])

        filed = play(script, ["file"])
        self.assertEqual(filed["twin"]["phase"], "noted")
        self.assertEqual(filed["twin"]["risk"], {"score": 15, "flags": ["R1_ARRIVED", "R2_FILED"]})
        self.assertEqual(filed["passed_scenes"], ["n_note"])
        flagged = [event for event in filed["events"] if event["type"] == "rule_flagged"]
        self.assertEqual(
            [(event.get("choice_id"), event["payload"]["flags"]) for event in flagged],
            [(None, ["R1_ARRIVED"]), ("file", ["R2_FILED"])],
        )
        types = [event["type"] for event in filed["events"]]
        self.assertLess(types.index("rule_flagged"), types.index("decision_made"))
        self.assertLess(types.index("decision_made"), types.index("session_closed"))

    def test_passed_scenes_are_only_the_latest_walk(self) -> None:
        script = _script(
            "n_open",
            [
                {"id": "n_open", "type": "scene", "next": "n_gate"},
                {
                    "id": "n_gate",
                    "type": "decision",
                    "choices": [
                        {"id": "retry", "label": "Retry", "next": "n_retry"},
                        {"id": "stop", "label": "Stop", "next": "n_out"},
                    ],
                },
                {"id": "n_retry", "type": "scene", "next": "n_again"},
                {
                    "id": "n_again",
                    "type": "decision",
                    "choices": [{"id": "stop", "label": "Stop", "next": "n_out"}],
                },
                {"id": "n_out", "type": "outcome"},
            ],
        )
        opened = start_session(script)
        self.assertEqual(opened["node_id"], "n_gate")
        self.assertEqual(opened["passed_scenes"], ["n_open"])

        stopped = play(script, ["stop"])
        self.assertEqual(stopped["status"], "closed")
        self.assertEqual(stopped["node_id"], "n_out")
        self.assertEqual(stopped["passed_scenes"], [])

        retried = play(script, ["retry"])
        self.assertEqual(retried["status"], "open")
        self.assertEqual(retried["node_id"], "n_again")
        self.assertEqual(retried["passed_scenes"], ["n_retry"])
        self.assertNotIn("n_open", retried["passed_scenes"])

    def test_a_choice_without_effects_still_reaches_the_outcome(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "choices": [
                        {"id": "hold", "label": "Hold", "next": "n_scene"},
                        {"id": "skip", "label": "Skip", "next": "n_out", "effects": None},
                    ],
                },
                {
                    "id": "n_scene",
                    "type": "scene",
                    "next": "n_out",
                    "twin_patch": {"phase": "reviewed"},
                },
                {
                    "id": "n_out",
                    "type": "outcome",
                    "twin_patch": {"disposition": "held"},
                },
            ],
        )
        held = start_session(script)
        self.assertEqual(held["node_id"], "n_decide")
        self.assertEqual(held["twin"], {"disposition": None})
        submit_choice(held, script, "hold")
        self.assertEqual(held["status"], "closed")
        self.assertEqual(held["node_id"], "n_out")
        self.assertEqual(held["twin"], {"disposition": "held", "phase": "reviewed"})
        self.assertEqual(held["passed_scenes"], ["n_scene"])
        made = [event for event in held["events"] if event["type"] == "decision_made"]
        self.assertEqual(
            [(event["choice_id"], event["payload"]) for event in made],
            [("hold", {"label": "Hold"})],
        )

        skipped = start_session(script)
        submit_choice(skipped, script, "skip")
        self.assertEqual(skipped["status"], "closed")
        self.assertEqual(skipped["node_id"], "n_out")
        self.assertEqual(skipped["twin"], {"disposition": "held"})
        self.assertEqual(skipped["passed_scenes"], [])
        self.assertIsNone(script["nodes"][0]["choices"][1]["effects"])

    def test_a_decision_patch_applies_again_when_the_walk_returns(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "twin_patch": {"risk.score_delta": 10, "risk.flags_add": ["SEEN"]},
                    "choices": [
                        {
                            "id": "again",
                            "label": "Again",
                            "effects": {"risk.score_delta": 1},
                            "next": "n_scene",
                        },
                        {"id": "stop", "label": "Stop", "next": "n_out"},
                    ],
                },
                {"id": "n_scene", "type": "scene", "next": "n_decide"},
                {
                    "id": "n_out",
                    "type": "outcome",
                    "twin_patch": {"disposition": "held"},
                },
            ],
            teaching={"acceptable_dispositions": ["held"]},
        )
        script["initial_twin_state"] = {"disposition": None, "risk": {"score": 0, "flags": []}}
        script["rules"] = [{"id": "R1", "when": "seen", "then": "note", "flags": ["SEEN"]}]

        state = start_session(script)
        self.assertEqual(state["twin"]["risk"]["score"], 10)
        self.assertEqual(state["twin"]["risk"]["flags"], ["SEEN"])

        submit_choice(state, script, "again")
        self.assertEqual(state["status"], "open")
        self.assertEqual(state["node_id"], "n_decide")
        self.assertEqual(state["passed_scenes"], ["n_scene"])
        # 10 on the first entry, 1 from the choice, 10 again when the walk returns.
        self.assertEqual(state["twin"]["risk"]["score"], 21)
        self.assertEqual(state["twin"]["risk"]["flags"], ["SEEN"])
        entered = [event["node_id"] for event in state["events"] if event["type"] == "node_entered"]
        self.assertEqual(entered, ["n_decide", "n_scene", "n_decide"])
        flagged = [event for event in state["events"] if event["type"] == "rule_flagged"]
        self.assertEqual([event["payload"]["flags"] for event in flagged], [["SEEN"]])

        submit_choice(state, script, "stop")
        self.assertEqual(state["status"], "closed")
        self.assertEqual(state["node_id"], "n_out")
        self.assertEqual(state["twin"]["risk"]["score"], 21)
        self.assertEqual(state["twin"]["disposition"], "held")
        self.assertTrue(teaching_mark(script, "held")["rule_follow"])

    def test_a_flag_already_on_the_twin_is_not_recorded_again(self) -> None:
        script = _script(
            "n_decide",
            [
                {
                    "id": "n_decide",
                    "type": "decision",
                    "choices": [
                        {
                            "id": "hold",
                            "label": "Hold",
                            "effects": {"risk.flags_add": ["R1_BLOCK", "R1_OVERRIDDEN"]},
                            "next": "n_out",
                        }
                    ],
                },
                {"id": "n_out", "type": "outcome"},
            ],
        )
        script["initial_twin_state"] = {
            "disposition": None,
            "risk": {"score": 0, "flags": ["R1_BLOCK", "R1_OVERRIDDEN"]},
        }
        script["rules"] = [
            {
                "id": "R1",
                "when": "x",
                "then": "y",
                "flags": ["R1_BLOCK", "R1_OVERRIDDEN"],
            }
        ]
        state = play(script, ["hold"])
        self.assertEqual(state["twin"]["risk"]["flags"], ["R1_BLOCK", "R1_OVERRIDDEN"])
        self.assertFalse(any(event["type"] == "rule_flagged" for event in state["events"]))
        self.assertFalse(any(event["type"] == "override" for event in state["events"]))
        made = [event for event in state["events"] if event["type"] == "decision_made"]
        self.assertEqual([event["choice_id"] for event in made], ["hold"])


def _script(start: str, nodes: list[dict], teaching: dict | None = None) -> dict:
    return {
        "case_id": "synthetic-machine-edge",
        "title": "Synthetic",
        "start_node_id": start,
        "initial_twin_state": {"disposition": None},
        "teaching": teaching or {},
        "nodes": nodes,
    }


if __name__ == "__main__":
    unittest.main()
