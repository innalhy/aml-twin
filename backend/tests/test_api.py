"""Session routes on the demo API."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.cases import ROOT
from app.effects import ScriptError
from app.main import app
from app.sessions import (
    _media,
    _path_from_env,
    decide,
    fetch_state,
    open_session,
    reset_sessions,
    store_path,
    use_store,
)
from app.sessions import _apply_env_limits
from app.sessions import fetch


class ApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        use_store(Path(self._tmp.name) / "sessions.sqlite")
        reset_sessions()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stamp(self, session_id: str, updated_at: str) -> None:
        conn = sqlite3.connect(store_path())
        try:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (updated_at, session_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _days_ago(self, days: int) -> str:
        moment = datetime.now(timezone.utc) - timedelta(days=days)
        return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _stored(self, session_id: str):
        conn = sqlite3.connect(store_path())
        try:
            return conn.execute(
                """
                SELECT case_id, status, created_at, updated_at, body
                FROM sessions WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        finally:
            conn.close()

    def test_health_stays(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "service": "twinaml-api"})

    def test_case_list_includes_the_library(self) -> None:
        body = self.client.get("/cases").json()
        ids = [row["case_id"] for row in body["cases"]]
        self.assertIn("deepfake-hk-001", ids)
        self.assertIn("hk-hkma-cdd-001", ids)
        self.assertGreaterEqual(len(ids), 11)

    def test_case_and_session_publish_rule_flags(self) -> None:
        detail = self.client.get("/cases/deepfake-hk-001")
        self.assertEqual(detail.status_code, 200, detail.text)
        rule = next(item for item in detail.json()["rules"] if item["id"] == "R1_LIVENESS_TWICE")
        self.assertEqual(rule["flags"], ["R1_BLOCK", "R1_OVERRIDDEN"])
        rule["flags"].append("INJECTED")

        again = self.client.get("/cases/deepfake-hk-001").json()
        rule_again = next(item for item in again["rules"] if item["id"] == "R1_LIVENESS_TWICE")
        self.assertEqual(rule_again["flags"], ["R1_BLOCK", "R1_OVERRIDDEN"])

        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"})
        self.assertEqual(opened.status_code, 201, opened.text)
        session_rule = next(item for item in opened.json()["rules"] if item["id"] == "R1_LIVENESS_TWICE")
        self.assertEqual(session_rule["flags"], ["R1_BLOCK", "R1_OVERRIDDEN"])

    def test_case_detail_publishes_teaching_and_hides_the_script(self) -> None:
        detail = self.client.get("/cases/deepfake-hk-001")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual(
            body["acceptable_dispositions"],
            ["onboarding_rejected", "blocked_by_rule", "str_drafted", "edd_hold"],
        )
        self.assertEqual(body["poor_dispositions"], ["false_positive_cleared"])
        self.assertEqual(
            [rule["id"] for rule in body["rules"]],
            ["R1_LIVENESS_TWICE", "R2_SIGNALS_PLUS_BURST"],
        )
        published = json.dumps(body)
        for hidden in (
            "nodes",
            "initial_twin_state",
            "start_node_id",
            "incomplete_dispositions",
            "twin_patch",
            "flags_add",
            "score_delta",
            "n_intake",
            "reject_onboarding",
            "pass_video",
            "clear_alert",
        ):
            self.assertNotIn(hidden, published, hidden)

        missing = self.client.get("/cases/no-such-case")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["detail"], "unknown case_id")

    def test_deepfake_reject_path_and_dashboard_read_the_same_session(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"})
        self.assertEqual(opened.status_code, 201, opened.text)
        session = opened.json()
        self.assertEqual(session["node"]["type"], "decision")
        self.assertTrue(any(scene.get("media_missing") for scene in session["passed_scenes"]))

        closed = self.client.post(
            f"/sessions/{session['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        body = closed.json()
        self.assertEqual(body["status"], "closed")
        self.assertEqual(body["twin"]["disposition"], "onboarding_rejected")
        self.assertTrue(body["teaching"]["rule_follow"])
        self.assertFalse(body["teaching"]["poor_path"])
        types = [event["type"] for event in body["events"]]
        self.assertEqual(types[0], "session_started")
        self.assertEqual(types[-1], "session_closed")

        listed = self.client.get("/sessions").json()["sessions"]
        self.assertEqual(listed[0]["session_id"], session["session_id"])
        self.assertEqual(listed[0]["disposition"], "onboarding_rejected")
        self.assertEqual(listed[0]["rule_follow"], True)

        again = self.client.get(f"/sessions/{session['session_id']}")
        self.assertEqual(again.json()["events"], body["events"])

        evidence = self.client.get(f"/sessions/{session['session_id']}/evidence")
        self.assertEqual(evidence.status_code, 200)
        self.assertEqual(evidence.json()["customer_id"], "SYN-HK-001")
        self.assertIn("session_closed", evidence.json()["event_types"])

        blocked = self.client.post(
            f"/sessions/{session['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(blocked.status_code, 409)

    def test_unknown_choice_and_unknown_case(self) -> None:
        missing = self.client.post("/sessions", json={"case_id": "no-such-case"})
        self.assertEqual(missing.status_code, 404)
        detail = self.client.get("/cases/no-such-case")
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(detail.json()["detail"], "unknown case_id")
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        bad = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "not-a-choice"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_rejected_choice_does_not_rewrite_the_row(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        before = self._stored(opened["session_id"])
        bad = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "not-a-choice"},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self._stored(opened["session_id"]), before)

    def test_colliding_session_id_does_not_overwrite_the_existing_row(self) -> None:
        taken = "a" * 12
        conn = sqlite3.connect(store_path())
        try:
            conn.execute(
                """
                INSERT INTO sessions (session_id, case_id, status, created_at, updated_at, body)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    taken,
                    "deepfake-hk-001",
                    "open",
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                    "{}",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        class _Hex:
            def __init__(self, value: str) -> None:
                self.hex = value

        with patch("app.sessions.uuid.uuid4", side_effect=[_Hex("a" * 32), _Hex("b" * 32)]):
            view = open_session("deepfake-hk-001")
        self.assertEqual(view["session_id"], "b" * 12)
        self.assertEqual(self._stored(taken)[4], "{}")

        with patch("app.sessions.uuid.uuid4", side_effect=[_Hex("a" * 32)] * 5):
            with self.assertRaisesRegex(RuntimeError, "could not allocate a session id"):
                open_session("deepfake-hk-001")
        conn = sqlite3.connect(store_path())
        try:
            count = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(count, 2)
        self.assertIsNotNone(self._stored("b" * 12))

    def test_second_branch_stays_on_the_server(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        step = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "pass_video"},
        )
        self.assertEqual(step.status_code, 200, step.text)
        body = step.json()
        self.assertEqual(body["status"], "open")
        self.assertEqual(body["node"]["id"], "n_alert_triage")
        self.assertEqual(body["twin"]["account"]["opened"], True)
        self.assertIn("THIRD_PARTY_BURST", body["twin"]["risk"]["flags"])
        choice_ids = [choice["id"] for choice in body["node"]["choices"]]
        self.assertIn("clear_alert", choice_ids)
        self.assertNotIn("effects", body["node"]["choices"][0])

    def test_player_view_hides_the_next_node_and_the_patch(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"})
        self.assertEqual(opened.status_code, 201, opened.text)
        body = opened.json()
        node = body["node"]
        self.assertEqual(node["id"], "n_kyc_review")
        self.assertNotIn("twin_patch", node)
        self.assertNotIn("next", node)
        self.assertEqual(
            [choice["id"] for choice in node["choices"]],
            ["pass_video", "redo_liveness", "reject_onboarding"],
        )
        for choice in node["choices"]:
            self.assertEqual(set(choice), {"id", "label", "rationale"})
            self.assertTrue(choice["rationale"])
        self.assertEqual([scene["id"] for scene in body["passed_scenes"]], ["n_intake"])
        for scene in body["passed_scenes"]:
            self.assertNotIn("twin_patch", scene)
            self.assertNotIn("next", scene)
            self.assertNotIn("choices", scene)

        closed = self.client.post(
            f"/sessions/{body['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        outcome = closed.json()["node"]
        self.assertEqual(outcome["id"], "n_outcome_reject")
        self.assertIs(outcome["terminal"], True)
        self.assertNotIn("twin_patch", outcome)
        self.assertNotIn("disposition", outcome)

    def test_player_view_is_a_copy_of_the_stored_row(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        from app.sessions import fetch

        view = fetch(opened["session_id"])
        self.assertIsNotNone(view)
        assert view is not None
        view["twin"]["disposition"] = "tampered"
        view["events"].append({"seq": 99, "type": "tamper", "at": "2000-01-01T00:00:00Z"})

        again = self.client.get(f"/sessions/{opened['session_id']}")
        self.assertNotEqual(again.json()["twin"].get("disposition"), "tampered")
        self.assertNotIn("tamper", [event["type"] for event in again.json()["events"]])

    def test_dashboard_and_evidence_do_not_stat_media(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        with patch("app.sessions._media", wraps=_media) as media:
            listed = self.client.get("/sessions")
            card = self.client.get(f"/sessions/{opened['session_id']}/evidence")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(card.status_code, 200)
            media.assert_not_called()
        with patch("app.sessions._media", wraps=_media) as media:
            detail = self.client.get(f"/sessions/{opened['session_id']}")
            self.assertEqual(detail.status_code, 200)
            self.assertGreater(media.call_count, 0)

    def test_session_is_reread_from_the_file(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        conn = sqlite3.connect(store_path())
        try:
            row = conn.execute("SELECT body FROM sessions WHERE session_id = ?", (opened["session_id"],)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(json.loads(row[0])["session_id"], opened["session_id"])
        again = self.client.get(f"/sessions/{opened['session_id']}")
        self.assertEqual(again.json()["node"]["id"], opened["node"]["id"])

    def test_cap_below_one_still_keeps_the_newest_session(self) -> None:
        use_store(store_path(), cap=0)
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [second])
        self.assertEqual(self.client.get(f"/sessions/{first}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{second}").status_code, 200)

    def test_cap_drops_the_oldest_session(self) -> None:
        use_store(store_path(), cap=2)
        ids = [
            self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
            for _ in range(3)
        ]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [ids[2], ids[1]])
        self.assertEqual(self.client.get(f"/sessions/{ids[0]}").status_code, 404)

    def test_a_session_that_closes_on_open_is_dropped_while_an_older_open_row_stays(self) -> None:
        use_store(store_path(), cap=1)
        older = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        script = {
            "case_id": "closes-on-open",
            "title": "Already closed",
            "start_node_id": "n_out",
            "initial_twin_state": {"disposition": "held"},
            "teaching": {"acceptable_dispositions": ["held"]},
            "nodes": [{"id": "n_out", "type": "outcome", "title": "Done", "prompt": ""}],
        }
        with patch("app.sessions.get_script", return_value=script):
            created = open_session("closes-on-open")
        self.assertEqual(created["status"], "closed")
        self.assertEqual(created["teaching"]["bucket"], "acceptable")
        self.assertTrue(created["teaching"]["rule_follow"])
        self.assertIsNone(fetch_state(created["session_id"]))
        self.assertEqual(self.client.get(f"/sessions/{created['session_id']}").status_code, 404)
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [older["session_id"]])
        self.assertEqual(self.client.get(f"/sessions/{older['session_id']}").status_code, 200)

    def test_cap_drops_a_closed_session_before_an_open_one(self) -> None:
        use_store(store_path(), cap=2)
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{first['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        third = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [third["session_id"], second["session_id"]])
        self.assertEqual(self.client.get(f"/sessions/{first['session_id']}").status_code, 404)

    def test_closed_sessions_expire_and_open_sessions_stay(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        closed = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        done = self.client.post(
            f"/sessions/{closed['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        self._stamp(closed["session_id"], "2000-01-01T00:00:00Z")
        self._stamp(opened["session_id"], "2000-01-01T00:00:00Z")

        self.assertEqual(self.client.get(f"/sessions/{closed['session_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{opened['session_id']}").status_code, 200)
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [opened["session_id"]])

    def test_media_refs_cannot_leave_the_repo(self) -> None:
        self.assertIsNone(_media(None))
        self.assertIsNone(_media(""))
        escapes = ("/etc/passwd", "../README.md", "data/../../README.md")
        for ref in escapes:
            with self.subTest(ref=ref):
                self.assertEqual(_media(ref), {"media_ref": ref, "media_missing": True})
        self.assertEqual(_media("README.md"), {"media_ref": "README.md", "media_missing": False})
        missing = "data/media/no-such-clip.bin"
        self.assertEqual(_media(missing), {"media_ref": missing, "media_missing": True})
        for ref in ("data/cases", "data/media", "data/cases/"):
            with self.subTest(ref=ref):
                self.assertEqual(_media(ref), {"media_ref": ref, "media_missing": True})

    def test_a_symlink_cannot_point_media_outside_the_repo(self) -> None:
        media = ROOT / "data" / "media"
        media.mkdir(parents=True, exist_ok=True)
        outside = media / "coverage-outside-link"
        inside = media / "coverage-readme-link"
        outside.unlink(missing_ok=True)
        inside.unlink(missing_ok=True)
        outside.symlink_to("/etc/hostname")
        inside.symlink_to(ROOT / "README.md")
        try:
            outside_ref = "data/media/coverage-outside-link"
            inside_ref = "data/media/coverage-readme-link"
            self.assertTrue(Path("/etc/hostname").is_file())
            self.assertEqual(_media(outside_ref), {"media_ref": outside_ref, "media_missing": True})
            self.assertEqual(_media(inside_ref), {"media_ref": inside_ref, "media_missing": False})
        finally:
            outside.unlink(missing_ok=True)
            inside.unlink(missing_ok=True)

    def test_a_missing_case_does_not_invent_a_teaching_mark(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        session_id = opened["session_id"]
        before = self._stored(session_id)
        quiet = TestClient(app, raise_server_exceptions=False)
        with patch("app.sessions.get_script", return_value=None):
            detail = quiet.get(f"/sessions/{session_id}")
            listed = quiet.get("/sessions")
            card = quiet.get(f"/sessions/{session_id}/evidence")
        for response in (detail, listed, card):
            self.assertGreaterEqual(response.status_code, 500, response.text)
            self.assertNotIn("rule_follow", response.text)
        self.assertEqual(self._stored(session_id), before)

    def test_missing_session_and_blank_ids_are_refused(self) -> None:
        self.assertEqual(self.client.get("/sessions/does-not-exist").status_code, 404)
        self.assertEqual(self.client.get("/sessions/does-not-exist/evidence").status_code, 404)
        missing = self.client.post(
            "/sessions/does-not-exist/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(missing.status_code, 404)

        blank_case = self.client.post("/sessions", json={"case_id": ""})
        self.assertEqual(blank_case.status_code, 422)
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        blank_choice = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": ""},
        )
        self.assertEqual(blank_choice.status_code, 422)
        again = self.client.get(f"/sessions/{opened['session_id']}")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["status"], "open")
        self.assertEqual(again.json()["node"]["id"], opened["node"]["id"])

    def test_an_open_session_does_not_grade_an_early_disposition(self) -> None:
        script = {
            "case_id": "early-mark",
            "title": "Early mark",
            "start_node_id": "n1",
            "initial_twin_state": {"disposition": None, "risk": {"score": 0, "flags": []}},
            "teaching": {
                "acceptable_dispositions": ["held"],
                "poor_dispositions": ["missed"],
            },
            "nodes": [
                {
                    "id": "n1",
                    "type": "decision",
                    "title": "First",
                    "prompt": "",
                    "choices": [
                        {
                            "id": "miss",
                            "label": "Miss",
                            "effects": {"disposition": "missed"},
                            "next": "n2",
                        }
                    ],
                },
                {
                    "id": "n2",
                    "type": "decision",
                    "title": "Second",
                    "prompt": "",
                    "choices": [
                        {
                            "id": "hold",
                            "label": "Hold",
                            "next": "n_out",
                        }
                    ],
                },
                {
                    "id": "n_out",
                    "type": "outcome",
                    "title": "Done",
                    "prompt": "",
                    "twin_patch": {"disposition": "held"},
                },
            ],
        }
        with patch("app.sessions.get_script", return_value=script):
            opened = self.client.post("/sessions", json={"case_id": "early-mark"})
            self.assertEqual(opened.status_code, 201, opened.text)
            session_id = opened.json()["session_id"]
            self.assertEqual(opened.json()["teaching"]["bucket"], "open")
            self.assertIsNone(opened.json()["teaching"]["rule_follow"])

            stepped = self.client.post(
                f"/sessions/{session_id}/decisions",
                json={"choice_id": "miss"},
            )
            self.assertEqual(stepped.status_code, 200, stepped.text)
            body = stepped.json()
            self.assertEqual(body["status"], "open")
            self.assertEqual(body["node"]["id"], "n2")
            self.assertEqual(body["twin"]["disposition"], "missed")
            self.assertIsNone(body["teaching"]["disposition"])
            self.assertEqual(body["teaching"]["bucket"], "open")
            self.assertFalse(body["teaching"]["poor_path"])
            self.assertIsNone(body["teaching"]["rule_follow"])
            self.assertNotIn("session_closed", [event["type"] for event in body["events"]])

            listed = self.client.get("/sessions").json()["sessions"]
            self.assertEqual(listed[0]["session_id"], session_id)
            self.assertIsNone(listed[0]["disposition"])
            self.assertEqual(listed[0]["bucket"], "open")
            self.assertFalse(listed[0]["poor_path"])
            self.assertIsNone(listed[0]["rule_follow"])

            evidence = self.client.get(f"/sessions/{session_id}/evidence")
            self.assertEqual(evidence.status_code, 200, evidence.text)
            card = evidence.json()
            self.assertIsNone(card["disposition"])
            self.assertEqual(card["bucket"], "open")
            self.assertFalse(card["poor_path"])
            self.assertIsNone(card["rule_follow"])

            closed = self.client.post(
                f"/sessions/{session_id}/decisions",
                json={"choice_id": "hold"},
            )
            self.assertEqual(closed.status_code, 200, closed.text)
            done = closed.json()
            self.assertEqual(done["status"], "closed")
            self.assertEqual(done["twin"]["disposition"], "held")
            self.assertEqual(done["teaching"]["disposition"], "held")
            self.assertEqual(done["teaching"]["bucket"], "acceptable")
            self.assertTrue(done["teaching"]["rule_follow"])
            self.assertFalse(done["teaching"]["poor_path"])

    def test_incomplete_exit_is_marked_on_the_dashboard(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "hk-triad-cashflow-001"})
        self.assertEqual(opened.status_code, 201, opened.text)
        session_id = opened.json()["session_id"]
        for choice_id in ("cash_ok", "str_only"):
            step = self.client.post(
                f"/sessions/{session_id}/decisions",
                json={"choice_id": choice_id},
            )
            self.assertEqual(step.status_code, 200, step.text)
        closed = step.json()
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["teaching"]["bucket"], "incomplete")
        self.assertTrue(closed["teaching"]["incomplete"])
        self.assertFalse(closed["teaching"]["poor_path"])
        self.assertFalse(closed["teaching"]["rule_follow"])

        listed = self.client.get("/sessions").json()["sessions"]
        self.assertEqual(listed[0]["session_id"], session_id)
        self.assertEqual(listed[0]["bucket"], "incomplete")
        self.assertTrue(listed[0]["incomplete"])
        self.assertFalse(listed[0]["rule_follow"])

        evidence = self.client.get(f"/sessions/{session_id}/evidence").json()
        self.assertEqual(evidence["bucket"], "incomplete")
        self.assertEqual(evidence["override_count"], 0)
        self.assertEqual(evidence["event_count"], len(evidence["event_types"]))

    def test_closed_session_without_a_disposition_stays_ungraded(self) -> None:
        script = {
            "case_id": "missing-disposition",
            "title": "Missing disposition",
            "start_node_id": "n_out",
            "initial_twin_state": {"disposition": None, "risk": {"score": 0, "flags": []}},
            "teaching": {
                "acceptable_dispositions": ["held"],
                "poor_dispositions": ["missed"],
                "incomplete_dispositions": ["str_drafted"],
            },
            "nodes": [
                {
                    "id": "n_out",
                    "type": "outcome",
                    "title": "Done",
                    "prompt": "",
                }
            ],
        }
        with patch("app.sessions.get_script", return_value=script):
            opened = self.client.post("/sessions", json={"case_id": "missing-disposition"})
            self.assertEqual(opened.status_code, 201, opened.text)
            body = opened.json()
            session_id = body["session_id"]
            self.assertEqual(body["status"], "closed")
            self.assertIsNone(body["twin"]["disposition"])
            self.assertIsNone(body["teaching"]["disposition"])
            self.assertEqual(body["teaching"]["bucket"], "open")
            self.assertFalse(body["teaching"]["poor_path"])
            self.assertFalse(body["teaching"]["incomplete"])
            self.assertIsNone(body["teaching"]["rule_follow"])
            closed = body["events"][-1]
            self.assertEqual(closed["type"], "session_closed")
            self.assertEqual(closed["payload"]["bucket"], "open")
            self.assertIsNone(closed["payload"]["rule_follow"])

            listed = self.client.get("/sessions").json()["sessions"]
            self.assertEqual(listed[0]["session_id"], session_id)
            self.assertEqual(listed[0]["status"], "closed")
            self.assertIsNone(listed[0]["disposition"])
            self.assertEqual(listed[0]["bucket"], "open")
            self.assertFalse(listed[0]["poor_path"])
            self.assertFalse(listed[0]["incomplete"])
            self.assertIsNone(listed[0]["rule_follow"])

            evidence = self.client.get(f"/sessions/{session_id}/evidence")
            self.assertEqual(evidence.status_code, 200, evidence.text)
            card = evidence.json()
            self.assertEqual(card["status"], "closed")
            self.assertIsNone(card["disposition"])
            self.assertEqual(card["bucket"], "open")
            self.assertFalse(card["poor_path"])
            self.assertIsNone(card["rule_follow"])

    def test_evidence_counts_one_override_on_the_deepfake_path(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        session_id = opened["session_id"]
        for choice_id in ("redo_liveness", "override_r1", "file_str"):
            step = self.client.post(
                f"/sessions/{session_id}/decisions",
                json={"choice_id": choice_id},
            )
            self.assertEqual(step.status_code, 200, step.text)
        evidence = self.client.get(f"/sessions/{session_id}/evidence").json()
        self.assertEqual(evidence["override_count"], 1)
        self.assertEqual(evidence["event_types"].count("override"), 1)

    def test_a_choice_that_cannot_walk_is_not_saved(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        before = fetch_state(opened["session_id"])
        self.assertIsNotNone(before)
        assert before is not None
        node_id = before["node_id"]
        broken = {
            "case_id": "deepfake-hk-001",
            "title": "Synthetic",
            "start_node_id": node_id,
            "initial_twin_state": {"disposition": None},
            "nodes": [
                {
                    "id": node_id,
                    "type": "decision",
                    "choices": [{"id": "bad", "label": "Bad", "next": "n_missing"}],
                }
            ],
        }
        with patch("app.sessions.get_script", return_value=broken):
            with self.assertRaisesRegex(ScriptError, "node n_missing is missing"):
                decide(opened["session_id"], "bad")
        after = fetch_state(opened["session_id"])
        self.assertEqual(after, before)

    def test_session_id_collision_retries_then_stops(self) -> None:
        seeded = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        conn = sqlite3.connect(store_path())
        try:
            conn.execute(
                "UPDATE sessions SET session_id = ? WHERE session_id = ?",
                ("deadbeefdead", seeded["session_id"]),
            )
            conn.commit()
            count = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(count, 1)

        class _FakeUuid:
            def __init__(self, hex_value: str) -> None:
                self.hex = hex_value

        with patch(
            "app.sessions.uuid.uuid4",
            side_effect=[
                _FakeUuid("deadbeefdead"),
                _FakeUuid("deadbeefdead"),
                _FakeUuid("cafebabe0000"),
            ],
        ):
            opened = open_session("deepfake-hk-001")
        self.assertEqual(opened["session_id"], "cafebabe0000")

        with patch("app.sessions.uuid.uuid4", return_value=_FakeUuid("deadbeefdead")):
            with self.assertRaisesRegex(RuntimeError, "could not allocate a session id"):
                open_session("deepfake-hk-001")
        conn = sqlite3.connect(store_path())
        try:
            rows = conn.execute("SELECT session_id FROM sessions ORDER BY rowid").fetchall()
        finally:
            conn.close()
        self.assertEqual([row[0] for row in rows], ["deadbeefdead", "cafebabe0000"])

    def test_equal_timestamps_drop_the_earlier_row(self) -> None:
        use_store(store_path(), cap=2)
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        self._stamp(first, "2026-03-03T10:00:00Z")
        self._stamp(second, "2026-03-03T10:00:00Z")
        third = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed[0], third)
        self.assertIn(second, listed)
        self.assertNotIn(first, listed)
        self.assertEqual(self.client.get(f"/sessions/{first}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{second}").status_code, 200)

    def test_relative_session_path_is_joined_to_the_repo(self) -> None:
        with patch.dict("os.environ", {"TWINAML_SESSIONS_DB": "data/local/other.sqlite"}):
            self.assertEqual(_path_from_env(), ROOT / "data" / "local" / "other.sqlite")
        with patch.dict("os.environ", {"TWINAML_SESSIONS_DB": "/tmp/abs-sessions.sqlite"}):
            self.assertEqual(_path_from_env(), Path("/tmp/abs-sessions.sqlite"))
        with patch.dict("os.environ", {"TWINAML_SESSIONS_DB": ""}):
            self.assertEqual(_path_from_env(), ROOT / "data" / "local" / "sessions.sqlite")

    def test_cap_drops_a_newer_closed_session_before_an_older_open_one(self) -> None:
        use_store(store_path(), cap=2)
        older = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        newer = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        closed = self.client.post(
            f"/sessions/{newer}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        self._stamp(older, self._days_ago(4))
        self._stamp(newer, self._days_ago(2))
        third = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [third, older])
        self.assertEqual(self.client.get(f"/sessions/{newer}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{older}").status_code, 200)

    def test_cap_drops_a_newer_closed_session_before_an_older_open_one_inside_the_ttl(self) -> None:
        use_store(store_path(), cap=2)
        older = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        newer = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{newer['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        # Dates sit inside the seven-day TTL, so the cap chooses the row.
        self._stamp(older["session_id"], self._days_ago(4))
        self._stamp(newer["session_id"], self._days_ago(1))

        incoming = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [incoming["session_id"], older["session_id"]])
        self.assertEqual(self.client.get(f"/sessions/{newer['session_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{older['session_id']}").status_code, 200)

    def test_closed_session_on_the_cutoff_stays(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        closed = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        done = self.client.post(
            f"/sessions/{closed['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        cutoff = "2026-03-03T10:00:00Z"
        with patch("app.sessions._cutoff", return_value=cutoff):
            self._stamp(closed["session_id"], cutoff)
            self._stamp(opened["session_id"], "2026-03-03T09:00:00Z")
            self.assertEqual(self.client.get(f"/sessions/{closed['session_id']}").status_code, 200)
            self.assertEqual(self.client.get(f"/sessions/{opened['session_id']}").status_code, 200)

            self._stamp(closed["session_id"], "2026-03-03T09:59:59Z")
            self.assertEqual(self.client.get(f"/sessions/{closed['session_id']}").status_code, 404)
            listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
            self.assertEqual(listed, [opened["session_id"]])

    def test_unknown_choice_does_not_expire_a_closed_session(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        expired = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{expired['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        self._stamp(expired["session_id"], "2000-01-01T00:00:00Z")

        bad = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "not-a-choice"},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIsNotNone(self._stored(expired["session_id"]))
        self.assertEqual(self._stored(opened["session_id"])[1], "open")

        done = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIsNone(self._stored(expired["session_id"]))
        self.assertEqual(self._stored(opened["session_id"])[1], "closed")
    def test_decision_after_close_does_not_expire_another_session(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        expired = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        first = self.client.post(
            f"/sessions/{expired['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        fresh = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        second = self.client.post(
            f"/sessions/{fresh['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(second.status_code, 200, second.text)
        self._stamp(expired["session_id"], "2000-01-01T00:00:00Z")

        late = self.client.post(
            f"/sessions/{fresh['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(late.status_code, 409)
        self.assertIsNotNone(self._stored(expired["session_id"]))
        self.assertEqual(self._stored(fresh["session_id"])[1], "closed")

        kept = self.client.get(f"/sessions/{fresh['session_id']}")
        self.assertEqual(kept.status_code, 200)
        self.assertIsNone(self._stored(expired["session_id"]))
    def test_equal_timestamps_list_the_later_row_first(self) -> None:
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        self._stamp(first, "2026-03-03T10:00:00Z")
        self._stamp(second, "2026-03-03T10:00:00Z")
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [second, first])

    def test_closed_session_on_the_ttl_cutoff_is_kept(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        on_cutoff = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{on_cutoff['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        before = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        earlier = self.client.post(
            f"/sessions/{before['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(earlier.status_code, 200, earlier.text)
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        self._stamp(on_cutoff["session_id"], "2026-03-03T12:00:00Z")
        self._stamp(before["session_id"], "2026-03-03T11:59:59Z")
        self._stamp(opened["session_id"], "2026-03-03T11:59:59Z")

        with patch("app.sessions._cutoff", return_value="2026-03-03T12:00:00Z"):
            self.assertEqual(self.client.get(f"/sessions/{on_cutoff['session_id']}").status_code, 200)
            self.assertEqual(self.client.get(f"/sessions/{before['session_id']}").status_code, 404)
            self.assertEqual(self.client.get(f"/sessions/{opened['session_id']}").status_code, 200)
            listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [on_cutoff["session_id"], opened["session_id"]])
    def test_cap_drops_only_the_oldest_closed_row(self) -> None:
        use_store(store_path(), cap=10)
        closed_ids = []
        for _ in range(2):
            opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
            closed = self.client.post(
                f"/sessions/{opened['session_id']}/decisions",
                json={"choice_id": "reject_onboarding"},
            )
            self.assertEqual(closed.status_code, 200, closed.text)
            closed_ids.append(opened["session_id"])
        still_open = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        self._stamp(closed_ids[0], "2026-03-03T10:00:00Z")
        self._stamp(closed_ids[1], "2026-03-03T11:00:00Z")
        self._stamp(still_open, "2026-03-03T12:00:00Z")
        use_store(store_path(), cap=2)

        with patch("app.sessions._cutoff", return_value="2000-01-01T00:00:00Z"):
            listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
            self.assertEqual(listed, [still_open, closed_ids[1]])
            self.assertEqual(self.client.get(f"/sessions/{closed_ids[0]}").status_code, 404)
            self.assertEqual(self.client.get(f"/sessions/{closed_ids[1]}").status_code, 200)
    def test_missing_case_on_decide_does_not_commit_eviction(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        expired = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{expired['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        current = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        self._stamp(expired["session_id"], "2000-01-01T00:00:00Z")
        before_expired = self._stored(expired["session_id"])
        before_current = self._stored(current["session_id"])

        with patch("app.sessions.get_script", return_value=None):
            refused = self.client.post(
                f"/sessions/{current['session_id']}/decisions",
                json={"choice_id": "reject_onboarding"},
            )
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(self._stored(expired["session_id"]), before_expired)
        self.assertEqual(self._stored(current["session_id"]), before_current)

    def test_closed_session_decision_leaves_the_row(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        before = self._stored(opened["session_id"])
        blocked = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("already closed", blocked.json()["detail"])
        self.assertEqual(self._stored(opened["session_id"]), before)

    def test_cap_removes_only_the_oldest_closed_row(self) -> None:
        use_store(store_path(), cap=3)
        oldest = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        newer = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        for session in (oldest, newer):
            done = self.client.post(
                f"/sessions/{session['session_id']}/decisions",
                json={"choice_id": "reject_onboarding"},
            )
            self.assertEqual(done.status_code, 200, done.text)
        kept_open = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        # Dates sit inside the seven-day TTL, so the cap chooses the row.
        self._stamp(oldest["session_id"], self._days_ago(4))
        self._stamp(newer["session_id"], self._days_ago(3))
        self._stamp(kept_open["session_id"], self._days_ago(1))

        incoming = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(
            listed,
            [incoming["session_id"], kept_open["session_id"], newer["session_id"]],
        )
        self.assertEqual(self.client.get(f"/sessions/{oldest['session_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{newer['session_id']}").status_code, 200)
    def test_one_eviction_drops_closed_rows_then_the_oldest_open_row(self) -> None:
        use_store(store_path(), cap=3)
        open_oldest = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        closed_row = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        done = self.client.post(
            f"/sessions/{closed_row['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        open_keep = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        # Dates sit inside the seven-day TTL, so the cap chooses the row.
        self._stamp(open_oldest["session_id"], self._days_ago(4))
        self._stamp(open_keep["session_id"], self._days_ago(3))
        self._stamp(closed_row["session_id"], self._days_ago(1))

        use_store(store_path(), cap=2)
        incoming = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [incoming["session_id"], open_keep["session_id"]])
        self.assertEqual(self.client.get(f"/sessions/{closed_row['session_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{open_oldest['session_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{open_keep['session_id']}").status_code, 200)
    def test_a_decision_on_an_expired_session_is_missing(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        closed = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        done = self.client.post(
            f"/sessions/{closed['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        self._stamp(closed["session_id"], "2000-01-01T00:00:00Z")

        again = self.client.post(
            f"/sessions/{closed['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(again.status_code, 404)
        follow_up = self.client.get(f"/sessions/{closed['session_id']}")
        self.assertEqual(follow_up.status_code, 404)
        self.assertIsNone(self._stored(closed["session_id"]))

    def test_environment_cap_and_ttl_are_clamped_before_eviction(self) -> None:
        from app import sessions as sessions_mod

        with patch.dict(
            "os.environ",
            {"TWINAML_SESSION_CAP": "4", "TWINAML_SESSION_TTL_HOURS": "2"},
        ):
            _apply_env_limits()
        self.assertEqual(sessions_mod._CAP, 4)
        self.assertEqual(sessions_mod._TTL_SECONDS, 2 * 60 * 60)

        with patch.dict(
            "os.environ",
            {"TWINAML_SESSION_CAP": "0", "TWINAML_SESSION_TTL_HOURS": "0"},
        ):
            _apply_env_limits()
        self.assertEqual(sessions_mod._CAP, 1)
        self.assertEqual(sessions_mod._TTL_SECONDS, 0)
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [second])
        self.assertEqual(self.client.get(f"/sessions/{first}").status_code, 404)
    def test_open_session_that_is_not_waiting_is_not_rewritten(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        session_id = opened["session_id"]
        scene_id = opened["passed_scenes"][0]["id"]
        for node_id in ("not-a-node", scene_id):
            with self.subTest(node_id=node_id):
                state = fetch_state(session_id)
                self.assertIsNotNone(state)
                assert state is not None
                state["status"] = "open"
                state["node_id"] = node_id
                conn = sqlite3.connect(store_path())
                try:
                    conn.execute(
                        "UPDATE sessions SET status = 'open', body = ? WHERE session_id = ?",
                        (json.dumps(state), session_id),
                    )
                    conn.commit()
                finally:
                    conn.close()
                before = self._stored(session_id)
                refused = self.client.post(
                    f"/sessions/{session_id}/decisions",
                    json={"choice_id": "reject_onboarding"},
                )
                self.assertEqual(refused.status_code, 409)
                self.assertIn("not waiting", refused.json()["detail"])
                self.assertEqual(self._stored(session_id), before)
    def test_decision_refuses_a_session_whose_case_is_gone(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        before = self._stored(opened["session_id"])
        with patch("app.sessions.get_script", return_value=None):
            refused = self.client.post(
                f"/sessions/{opened['session_id']}/decisions",
                json={"choice_id": "reject_onboarding"},
            )
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json()["detail"], "unknown session")
        self.assertEqual(self._stored(opened["session_id"]), before)

    def test_corrupt_body_rolls_back_eviction(self) -> None:
        use_store(store_path(), ttl_seconds=60)
        closed = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        done = self.client.post(
            f"/sessions/{closed['session_id']}/decisions",
            json={"choice_id": "reject_onboarding"},
        )
        self.assertEqual(done.status_code, 200, done.text)
        valid = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        corrupt = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        self._stamp(closed["session_id"], "2000-01-01T00:00:00Z")
        conn = sqlite3.connect(store_path())
        try:
            conn.execute(
                "UPDATE sessions SET body = ? WHERE session_id = ?",
                ("{", corrupt["session_id"]),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(json.JSONDecodeError):
            fetch(corrupt["session_id"])
        self.assertIsNotNone(self._stored(closed["session_id"]))
        self.assertEqual(self._stored(corrupt["session_id"])[4], "{")

        again = self.client.get(f"/sessions/{valid['session_id']}")
        self.assertEqual(again.status_code, 200)
        self.assertIsNone(self._stored(closed["session_id"]))
        self.assertEqual(self._stored(corrupt["session_id"])[4], "{")
        self.assertIsNotNone(self._stored(valid["session_id"]))

    def test_case_detail_hides_incomplete_and_preferred_marks(self) -> None:
        public = {
            "case_id",
            "title",
            "summary",
            "locale",
            "file",
            "case_kind",
            "themes",
            "acceptable_dispositions",
            "poor_dispositions",
            "rules",
        }
        hidden = (
            "incomplete_dispositions",
            "preferred_disposition",
            "disclaimer",
            "sources",
            "nodes",
            "initial_twin_state",
            "teaching",
            "twin_patch",
        )
        triad = self.client.get("/cases/hk-triad-cashflow-001")
        self.assertEqual(triad.status_code, 200, triad.text)
        triad_body = triad.json()
        self.assertEqual(set(triad_body), public)
        self.assertEqual(triad_body["acceptable_dispositions"], ["freeze_recommended", "account_exit"])
        self.assertEqual(triad_body["poor_dispositions"], ["false_positive_cleared"])
        triad_published = json.dumps(triad_body)
        for name in hidden:
            self.assertNotIn(name, triad_published, name)
        self.assertNotIn("str_drafted", triad_published)

        starlight = self.client.get("/cases/hk-starlight-onboard-001")
        self.assertEqual(starlight.status_code, 200, starlight.text)
        starlight_body = starlight.json()
        self.assertEqual(set(starlight_body), public)
        self.assertEqual(
            starlight_body["poor_dispositions"],
            ["false_positive_cleared", "cdd_incomplete"],
        )
        starlight_published = json.dumps(starlight_body)
        for name in hidden:
            self.assertNotIn(name, starlight_published, name)
        self.assertNotIn("preferred_disposition", starlight_body)

        shift = self.client.get("/cases/alert-triage-shift-001")
        self.assertEqual(shift.status_code, 200, shift.text)
        shift_body = shift.json()
        self.assertEqual(set(shift_body), public)
        self.assertEqual(shift_body["acceptable_dispositions"], ["shift_reviewed"])
        self.assertEqual(shift_body["poor_dispositions"], [])
        shift_published = json.dumps(shift_body)
        for name in hidden:
            self.assertNotIn(name, shift_published, name)

    def test_alert_triage_shift_is_acceptable_after_six_closes(self) -> None:
        opened = self.client.post("/sessions", json={"case_id": "alert-triage-shift-001"})
        self.assertEqual(opened.status_code, 201, opened.text)
        body = opened.json()
        session_id = body["session_id"]
        self.assertEqual(body["status"], "open")
        self.assertEqual(body["node"]["id"], "n_a1")
        self.assertEqual(body["node"]["type"], "decision")
        self.assertEqual([scene["id"] for scene in body["passed_scenes"]], ["n_shift_open"])
        self.assertEqual(body["teaching"]["bucket"], "open")
        self.assertIsNone(body["teaching"]["rule_follow"])
        for choice in body["node"]["choices"]:
            self.assertEqual(set(choice), {"id", "label", "rationale"})

        closed = body
        for choice_id in ("a1_close", "a2_close", "a3_close", "a4_close", "a5_close", "a6_close"):
            step = self.client.post(
                f"/sessions/{session_id}/decisions",
                json={"choice_id": choice_id},
            )
            self.assertEqual(step.status_code, 200, step.text)
            closed = step.json()
            if choice_id != "a6_close":
                self.assertEqual(closed["status"], "open", choice_id)
                self.assertEqual(closed["teaching"]["bucket"], "open", choice_id)
                self.assertIsNone(closed["teaching"]["rule_follow"], choice_id)

        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["twin"]["disposition"], "shift_reviewed")
        self.assertEqual(closed["teaching"]["disposition"], "shift_reviewed")
        self.assertEqual(closed["teaching"]["bucket"], "acceptable")
        self.assertTrue(closed["teaching"]["rule_follow"])
        self.assertFalse(closed["teaching"]["poor_path"])
        self.assertEqual(
            closed["twin"]["risk"]["flags"],
            ["A1_CLOSE", "A2_CLOSE", "A3_CLOSE", "A4_CLOSE", "A5_CLOSE", "A6_CLOSE"],
        )

        listed = self.client.get("/sessions").json()["sessions"]
        self.assertEqual(listed[0]["session_id"], session_id)
        self.assertEqual(listed[0]["disposition"], "shift_reviewed")
        self.assertEqual(listed[0]["bucket"], "acceptable")
        self.assertTrue(listed[0]["rule_follow"])

        evidence = self.client.get(f"/sessions/{session_id}/evidence")
        self.assertEqual(evidence.status_code, 200, evidence.text)
        card = evidence.json()
        self.assertEqual(card["disposition"], "shift_reviewed")
        self.assertEqual(card["bucket"], "acceptable")
        self.assertTrue(card["rule_follow"])
        self.assertEqual(card["customer_id"], "SYN-SHIFT-12")

        blocked = self.client.post(
            f"/sessions/{session_id}/decisions",
            json={"choice_id": "a6_close"},
        )
        self.assertEqual(blocked.status_code, 409)

    def test_missing_body_fields_are_refused_without_opening_or_rewriting(self) -> None:
        missing_case = self.client.post("/sessions", json={})
        self.assertEqual(missing_case.status_code, 422)
        self.assertEqual(self.client.get("/sessions").json()["sessions"], [])

        opened = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()
        before = self._stored(opened["session_id"])
        missing_choice = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={},
        )
        self.assertEqual(missing_choice.status_code, 422)
        numeric_choice = self.client.post(
            f"/sessions/{opened['session_id']}/decisions",
            json={"choice_id": 1},
        )
        self.assertEqual(numeric_choice.status_code, 422)
        self.assertEqual(self._stored(opened["session_id"]), before)
        again = self.client.get(f"/sessions/{opened['session_id']}")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["status"], "open")
        self.assertEqual(again.json()["node"]["id"], opened["node"]["id"])

    def test_use_store_clamps_a_negative_cap_and_ttl(self) -> None:
        from app import sessions as sessions_mod

        use_store(store_path(), cap=-2, ttl_seconds=-9)
        self.assertEqual(sessions_mod._CAP, 1)
        self.assertEqual(sessions_mod._TTL_SECONDS, 0)
        first = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        second = self.client.post("/sessions", json={"case_id": "deepfake-hk-001"}).json()["session_id"]
        listed = [row["session_id"] for row in self.client.get("/sessions").json()["sessions"]]
        self.assertEqual(listed, [second])
        self.assertEqual(self.client.get(f"/sessions/{first}").status_code, 404)
        self.assertEqual(self.client.get(f"/sessions/{second}").status_code, 200)


if __name__ == "__main__":
    unittest.main()
