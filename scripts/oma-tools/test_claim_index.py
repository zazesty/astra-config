import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claim_index
import nightly_scout


def pull(number, title, state="OPEN", body="", updated="2026-12-12T12:00:00Z"):
    return dict(number=number, title=title, state=state, body=body, updatedAt=updated)


def page(nodes, cursor=None):
    return dict(nodes=nodes, pageInfo=dict(endCursor=cursor, hasNextPage=bool(cursor)))


class TestIndex(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        claim_index.initialize(self.db)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "claims.json"

    def snapshot(self):
        claim_index.export(self.db, self.path)
        return json.loads(self.path.read_text())

    def test_incremental_close_duplicate_and_changed_paths(self):
        rows = [pull(7, "mo-9", body="proofs/Mse-42.lean"), pull(8, "mo-9")]
        claim_index.refresh(self.db, lambda *_: page(rows), float("inf"))
        self.assertEqual(set(self.snapshot()["claims"]), {"mo-9", "mse-42"})
        def delta(cursor, full):
            self.assertFalse(full)
            return page([pull(7, "mo-9", state="MERGED")])
        claim_index.refresh(self.db, delta, float("inf"))
        self.assertEqual(self.snapshot()["claims"], {"mo-9": 8})
        claim_index.refresh(self.db, lambda *_: page([pull(8, "mo-10")]), float("inf"))
        self.assertEqual(self.snapshot()["claims"], {"mo-10": 8})

    def test_resume_partial_scan_without_reviving_closed_claim(self):
        def interrupted(cursor, full):
            if cursor:
                raise RuntimeError("interrupted")
            return page([pull(1, "mo-1")], "next")
        with self.assertRaises(RuntimeError):
            claim_index.refresh(self.db, interrupted, float("inf"))
        self.assertEqual(self.snapshot()["last_full"], 0)
        def resume(cursor, full):
            if not full:
                return page([pull(1, "mo-1", "CLOSED", updated="2026-12-12T13:00:00Z")])
            self.assertEqual(cursor, "next")
            return page([pull(1, "mo-1"), pull(2, "mo-2")])
        claim_index.refresh(self.db, resume, float("inf"))
        self.assertEqual(self.snapshot()["claims"], {"mo-2": 2})

    def test_scout_skips_index_hits_but_still_checks_live(self):
        rows = [{"id": "mo-1"}, {"id": "mo-2"}]
        self.path.write_text(json.dumps({"as_of": 100, "claims": {"mo-1": 4}}))
        with (patch.object(nightly_scout, "CLAIMS_PATH", self.path),
              patch.object(nightly_scout, "candidate_pool", return_value=rows),
              patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
              patch.object(nightly_scout.time, "time", return_value=120),
              patch.object(nightly_scout, "github", return_value=(503, {})) as read):
            state = self.path.with_name("state.json")
            result = nightly_scout.refill(self.path.parent, state, 1, "base")
            self.assertEqual(result["indexed_skips"], 1)
            self.assertEqual(result["starter"], [])
            self.assertNotIn("mo-1", read.call_args.args[1])
            self.assertIn("mo-2", read.call_args.args[1])
            self.assertEqual(nightly_scout.indexed_claims(8000), {})
            self.path.write_text("broken")
            self.assertEqual(nightly_scout.indexed_claims(120), {})

    def test_graphql_quota_pause_shared_across_readers(self):
        with (patch.object(claim_index.oma_graphql, "DEADLINE", self.path),
              patch.object(claim_index, "github", return_value=(200, {"errors": [{"type": "RATE_LIMITED"}]})) as fetch):
            with self.assertRaises(RuntimeError):
                claim_index.fetch_page("fixture", None, False)
            claim_index.oma_graphql.pause(1)
            self.assertGreater(claim_index.oma_graphql.remaining(), 50)
            with self.assertRaises(RuntimeError):
                claim_index.fetch_page("fixture", None, True)
            fetch.assert_called_once()
