"""Regression tests for per-step identifiers and replay/concurrency guards.

These cover the repeated-passage scenario (outage detour walking the same
passage twice), stable step identifiers, outage invalidation, and concurrent
submission of one identifier.
"""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import app
from app.service import SESSIONS


client = TestClient(app)


def repeated_edge_payload() -> dict:
    """Outage detour p->x->s then re-takes the *same directed* s->h edge."""

    return {
        "points": ["s", "h", "p", "f", "x", "r", "t"],
        "start_point": "s",
        "destination_point": "t",
        "available_minutes": 9,
        "segments": [
            {
                "segment_id": "seg-sh",
                "from_point": "s",
                "to_point": "h",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "seg-hp",
                "from_point": "h",
                "to_point": "p",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "elev",
                "from_point": "p",
                "to_point": "f",
                "minutes": 1,
                "direction": "one_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "seg-ft",
                "from_point": "f",
                "to_point": "t",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "back-1",
                "from_point": "p",
                "to_point": "x",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "back-2",
                "from_point": "x",
                "to_point": "s",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "ramp-1",
                "from_point": "h",
                "to_point": "r",
                "minutes": 2,
                "direction": "one_way",
            },
            {
                "segment_id": "ramp-2",
                "from_point": "r",
                "to_point": "t",
                "minutes": 2,
                "direction": "one_way",
            },
        ],
    }


def reverse_segment_payload() -> dict:
    """Outage immediately reverses the two-way h-p segment (same segment_id)."""

    return {
        "points": ["s", "h", "p", "f", "r", "t"],
        "start_point": "s",
        "destination_point": "t",
        "available_minutes": 9,
        "segments": [
            {
                "segment_id": "seg-sh",
                "from_point": "s",
                "to_point": "h",
                "minutes": 1,
                "direction": "two_way",
            },
            {
                "segment_id": "seg-hp",
                "from_point": "h",
                "to_point": "p",
                "minutes": 1,
                "direction": "two_way",
            },
            {
                "segment_id": "elev",
                "from_point": "p",
                "to_point": "f",
                "minutes": 1,
                "direction": "one_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "seg-ft",
                "from_point": "f",
                "to_point": "t",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "h-r",
                "from_point": "h",
                "to_point": "r",
                "minutes": 2,
                "direction": "one_way",
            },
            {
                "segment_id": "r-t",
                "from_point": "r",
                "to_point": "t",
                "minutes": 2,
                "direction": "one_way",
            },
        ],
    }


def walk_to_repeated_first_edge(c: TestClient, sid: str) -> str:
    """Plan already created; confirm to s, outage, walk detour back to s."""

    c.post(f"/api/sessions/{sid}/confirm", json={"edge_uid": "edge-1-forward"})
    c.post(f"/api/sessions/{sid}/confirm", json={})
    token = c.get(f"/api/sessions/{sid}").json()["step"]["step_uid"]
    outage = c.post(f"/api/sessions/{sid}/outage", json={"step_uid": token})
    assert outage.status_code == 200, outage.text
    c.post(f"/api/sessions/{sid}/confirm", json={})  # p -> x (unique detour edge)
    c.post(f"/api/sessions/{sid}/confirm", json={})  # x -> s
    state = c.get(f"/api/sessions/{sid}").json()
    assert state["current_point"] == "s"
    return state["step"]["step_uid"]


class StepIdentifierTests(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()

    def test_identifier_is_present_and_stable_for_same_step(self) -> None:
        plan = client.post(
            "/api/guidance/plan", json=repeated_edge_payload()
        ).json()
        self.assertTrue(plan["guaranteed"], plan)
        token = plan["step"]["step_uid"]
        self.assertTrue(token)
        self.assertEqual(plan["step"]["step_token"], token)
        self.assertEqual(plan["step"]["step_id"], token)
        self.assertEqual(plan["step_uid"], token)

        first = client.get(f"/api/sessions/{plan['session_id']}").json()
        second = client.get(f"/api/sessions/{plan['session_id']}").json()
        self.assertEqual(first["step"]["step_uid"], token)
        self.assertEqual(second["step"]["step_uid"], token)
        self.assertEqual(first["step_uid"], token)
        self.assertFalse(first["step"]["repeated_passage"])
        self.assertFalse(first["step"]["step_uid_required"])

    def test_outage_keeps_position_time_number_but_rotates_identifier(self) -> None:
        plan = client.post(
            "/api/guidance/plan", json=repeated_edge_payload()
        ).json()
        sid = plan["session_id"]
        client.post(f"/api/sessions/{sid}/confirm", json={})
        client.post(f"/api/sessions/{sid}/confirm", json={})
        before = client.get(f"/api/sessions/{sid}").json()
        old_token = before["step"]["step_uid"]
        self.assertEqual(before["step"]["step_number"], 3)

        outage = client.post(
            f"/api/sessions/{sid}/outage", json={"step_uid": old_token}
        )
        self.assertEqual(outage.status_code, 200, outage.text)
        body = outage.json()
        self.assertEqual(body["current_point"], "p")
        self.assertEqual(body["remaining_minutes"], 7)
        self.assertEqual(body["step"]["step_number"], 3)  # unchanged
        new_token = body["step"]["step_uid"]
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, old_token)

        # The original identifier is immediately invalid.
        reused = client.post(
            f"/api/sessions/{sid}/outage", json={"step_uid": old_token}
        )
        self.assertEqual(reused.status_code, 409)
        self.assertEqual(reused.json()["detail"]["code"], "STALE_STEP_UID")

    def test_repeated_directed_edge_requires_current_identifier(self) -> None:
        plan = client.post(
            "/api/guidance/plan", json=repeated_edge_payload()
        ).json()
        sid = plan["session_id"]
        token = walk_to_repeated_first_edge(client, sid)

        state = client.get(f"/api/sessions/{sid}").json()
        step = state["step"]
        self.assertEqual(step["next_segment"]["edge_uid"], "edge-1-forward")
        self.assertTrue(step["repeated_passage"])
        self.assertTrue(step["step_uid_required"])
        history_len = len(state["history"])

        # Resending the very first confirm (edge_uid only) must not apply.
        resent = client.post(
            f"/api/sessions/{sid}/confirm", json={"edge_uid": "edge-1-forward"}
        )
        self.assertEqual(resent.status_code, 409)
        self.assertEqual(resent.json()["detail"]["code"], "STALE_STEP_UID")

        # An empty confirmation is blocked as well.
        empty = client.post(f"/api/sessions/{sid}/confirm", json={})
        self.assertEqual(empty.status_code, 409)

        unchanged = client.get(f"/api/sessions/{sid}").json()
        self.assertEqual(unchanged["current_point"], "s")
        self.assertEqual(unchanged["remaining_minutes"], 5)
        self.assertEqual(len(unchanged["history"]), history_len)

        # The current identifier works exactly once.
        ok = client.post(
            f"/api/sessions/{sid}/confirm",
            json={"step_uid": token, "edge_uid": "edge-1-forward"},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["current_point"], "h")
        self.assertEqual(ok.json()["remaining_minutes"], 4)

        duplicate = client.post(
            f"/api/sessions/{sid}/confirm", json={"step_uid": token}
        )
        self.assertEqual(duplicate.status_code, 409)
        after = client.get(f"/api/sessions/{sid}").json()
        self.assertEqual(after["current_point"], "h")
        self.assertEqual(after["remaining_minutes"], 4)

    def test_repeated_segment_id_via_reverse_requires_identifier(self) -> None:
        plan = client.post(
            "/api/guidance/plan", json=reverse_segment_payload()
        ).json()
        sid = plan["session_id"]
        client.post(f"/api/sessions/{sid}/confirm", json={})
        client.post(f"/api/sessions/{sid}/confirm", json={})
        token = client.get(f"/api/sessions/{sid}").json()["step"]["step_uid"]
        outage = client.post(
            f"/api/sessions/{sid}/outage", json={"step_token": token}
        )
        self.assertEqual(outage.status_code, 200, outage.text)
        step = outage.json()["step"]
        self.assertEqual(step["next_segment"]["edge_uid"], "edge-2-reverse")
        self.assertEqual(step["next_segment"]["segment_id"], "seg-hp")
        self.assertTrue(step["repeated_passage"])

        # segment_id matches both the earlier forward and current reverse step.
        ambiguous = client.post(
            f"/api/sessions/{sid}/confirm", json={"segment_id": "seg-hp"}
        )
        self.assertEqual(ambiguous.status_code, 409)
        self.assertEqual(ambiguous.json()["detail"]["code"], "STALE_STEP_UID")

        empty = client.post(f"/api/sessions/{sid}/confirm", json={})
        self.assertEqual(empty.status_code, 409)

        fresh = client.get(f"/api/sessions/{sid}").json()["step"]["step_uid"]
        ok = client.post(
            f"/api/sessions/{sid}/confirm", json={"step_id": fresh}
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["current_point"], "h")

    def test_stale_legacy_id_on_unique_step_keeps_old_code(self) -> None:
        payload = {
            "points": ["s", "a", "t"],
            "start_point": "s",
            "destination_point": "t",
            "available_minutes": 10,
            "segments": [
                {
                    "segment_id": "sa",
                    "from_point": "s",
                    "to_point": "a",
                    "minutes": 3,
                    "direction": "one_way",
                },
                {
                    "segment_id": "at",
                    "from_point": "a",
                    "to_point": "t",
                    "minutes": 2,
                    "direction": "one_way",
                },
            ],
        }
        plan = client.post("/api/guidance/plan", json=payload).json()
        sid = plan["session_id"]
        client.post(f"/api/sessions/{sid}/confirm", json={})

        stale = client.post(
            f"/api/sessions/{sid}/confirm", json={"edge_uid": "edge-1-forward"}
        )
        self.assertEqual(stale.status_code, 409)
        detail = stale.json()["detail"]
        self.assertEqual(detail["code"], "STALE_EDGE_UID")
        self.assertTrue(detail["refresh_required"])
        self.assertTrue(detail["current_step_uid"])

        unknown = client.post(
            f"/api/sessions/{sid}/confirm", json={"segment_id": "does-not-exist"}
        )
        self.assertEqual(unknown.status_code, 409)
        self.assertEqual(unknown.json()["detail"]["code"], "STALE_SEGMENT_ID")

    def test_concurrent_duplicate_identifier_applies_at_most_once(self) -> None:
        payload = {
            "points": ["s", "a", "t"],
            "start_point": "s",
            "destination_point": "t",
            "available_minutes": 10,
            "segments": [
                {
                    "segment_id": "sa",
                    "from_point": "s",
                    "to_point": "a",
                    "minutes": 3,
                    "direction": "one_way",
                },
                {
                    "segment_id": "at",
                    "from_point": "a",
                    "to_point": "t",
                    "minutes": 2,
                    "direction": "one_way",
                },
            ],
        }
        for _ in range(5):
            SESSIONS.clear()
            plan = TestClient(app).post("/api/guidance/plan", json=payload).json()
            sid = plan["session_id"]
            token = plan["step"]["step_uid"]
            barrier = threading.Barrier(6)

            def submit(_: int) -> int:
                barrier.wait()
                return (
                    TestClient(app)
                    .post(
                        f"/api/sessions/{sid}/confirm",
                        json={"step_uid": token},
                    )
                    .status_code
                )

            with ThreadPoolExecutor(max_workers=6) as pool:
                codes = list(pool.map(submit, range(6)))

            self.assertEqual(codes.count(200), 1, codes)
            self.assertEqual(codes.count(409), 5, codes)
            state = TestClient(app).get(f"/api/sessions/{sid}").json()
            self.assertEqual(state["current_point"], "a")
            self.assertEqual(state["remaining_minutes"], 7)
            completed = [
                h for h in state["history"] if h["type"] == "segment_completed"
            ]
            self.assertEqual(len(completed), 1)

    def test_concurrent_confirm_and_outage_have_one_winner(self) -> None:
        plan = client.post(
            "/api/guidance/plan", json=_segmented_payload()
        ).json()
        sid = plan["session_id"]
        client.post(f"/api/sessions/{sid}/confirm", json={})
        token = client.get(f"/api/sessions/{sid}").json()["step"]["step_uid"]

        barrier = threading.Barrier(8)

        def race(index: int) -> tuple[str, int]:
            c = TestClient(app)
            barrier.wait()
            if index % 2 == 0:
                response = c.post(
                    f"/api/sessions/{sid}/confirm", json={"step_uid": token}
                )
                return "confirm", response.status_code
            response = c.post(
                f"/api/sessions/{sid}/outage", json={"step_uid": token}
            )
            return "outage", response.status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(race, range(8)))

        winners = [kind for kind, code in results if code == 200]
        self.assertEqual(len(winners), 1, results)

        state = client.get(f"/api/sessions/{sid}").json()
        types = [event["type"] for event in state["history"]]
        if winners[0] == "confirm":
            self.assertEqual(state["current_point"], "l2")
            self.assertEqual(state["remaining_minutes"], 6)
            self.assertNotIn("elevator_outage_reported", types)
        else:
            self.assertEqual(state["current_point"], "e-hall")
            self.assertEqual(state["remaining_minutes"], 8)
            self.assertEqual(types.count("elevator_outage_reported"), 1)
        self.assertEqual(types.count("segment_completed"), 1 + (winners[0] == "confirm"))


def _segmented_payload() -> dict:
    return {
        "points": ["start", "e-hall", "l2", "l3", "shuttle", "ramp"],
        "start_point": "start",
        "destination_point": "shuttle",
        "available_minutes": 9,
        "segments": [
            {
                "segment_id": "walk-to-e1",
                "from_point": "start",
                "to_point": "e-hall",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "e1-first-segment",
                "from_point": "e-hall",
                "to_point": "l2",
                "minutes": 2,
                "direction": "two_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "e1-second-segment",
                "from_point": "l2",
                "to_point": "l3",
                "minutes": 2,
                "direction": "two_way",
                "elevator_id": "1",
            },
            {
                "segment_id": "last-walk",
                "from_point": "l3",
                "to_point": "shuttle",
                "minutes": 1,
                "direction": "one_way",
            },
            {
                "segment_id": "outage-detour-1",
                "from_point": "e-hall",
                "to_point": "ramp",
                "minutes": 4,
                "direction": "one_way",
            },
            {
                "segment_id": "outage-detour-2",
                "from_point": "ramp",
                "to_point": "shuttle",
                "minutes": 4,
                "direction": "one_way",
            },
        ],
    }


if __name__ == "__main__":
    unittest.main()
