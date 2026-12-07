#!/usr/bin/env python3
"""Unit tests for oma-tools (scoring, scanner, prepass)."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prepass import build_proof_skeleton, update_cache
from scanner import is_cached_skip, scan_candidates
from scoring import points_v2, tractability_rank, utility_of


class TestScoringV2(unittest.TestCase):
    def test_unformalized_is_zero(self) -> None:
        self.assertEqual(points_v2({"id": "x", "difficulty": 80, "kind": "unformalized"}, {}), 0)

    def test_useful_low_d_vs_narrow_high_d(self) -> None:
        # Matches lib/points.ts docstring examples:
        # useful D=20 U=90 known ~ 40; narrow D=45 U=20 known ~ 19
        useful = points_v2({"id": "a", "difficulty": 20, "kind": "known"}, {"a": 90})
        narrow = points_v2({"id": "b", "difficulty": 45, "kind": "known"}, {"b": 20})
        self.assertGreater(useful, narrow)
        self.assertAlmostEqual(useful, 43, delta=5)
        self.assertAlmostEqual(narrow, 19, delta=3)

    def test_open_multiplier(self) -> None:
        p_known = points_v2({"id": "a", "difficulty": 50, "kind": "known"}, {"a": 60})
        p_open = points_v2({"id": "a", "difficulty": 50, "kind": "open"}, {"a": 60})
        self.assertEqual(p_open, round(p_known * 1.5))

    def test_variant_penalty(self) -> None:
        curated = {"Erdos142.erdos_142": 80}
        u = utility_of({"id": "Erdos142.erdos_142.variants.three"}, curated)
        self.assertEqual(u, 60)

    def test_tractability_tier_preferences(self) -> None:
        r_h_easy = tractability_rank(45, difficulty=30, lean_len=200, kind="known", tier="hydrogen")
        r_h_hard = tractability_rank(45, difficulty=85, lean_len=200, kind="known", tier="hydrogen")
        self.assertGreater(r_h_easy, r_h_hard)


class TestScannerAndCache(unittest.TestCase):
    def test_scan_filters_and_sorts_by_points(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            (root / "proofs").mkdir()
            (root / ".oma" / "my_drafts").mkdir(parents=True)

            # Already solved proof
            (root / "proofs" / "Already.solved.lean").write_text("-- done\n", encoding="utf-8")

            catalog = {
                "problems": [
                    {
                        "id": "Already.solved",
                        "kind": "open",
                        "difficulty": 60,
                        "decl": "Already.solved",
                        "module": "FC.Already",
                        "lean": "theorem solved : True",
                    },
                    {
                        "id": "Placeholder.prob",
                        "kind": "open",
                        "difficulty": 60,
                        "decl": "Placeholder.prob",
                        "module": "FC.Placeholder",
                        "lean": "theorem prob : True",
                    },
                    {
                        "id": "Low.narrow",
                        "kind": "known",
                        "difficulty": 30,
                        "fame": 15,
                        "decl": "Low.narrow",
                        "module": "FC.Low",
                        "lean": "theorem narrow : True",
                    },
                    {
                        "id": "High.useful",
                        "kind": "open",
                        "difficulty": 40,
                        "decl": "High.useful",
                        "module": "FC.High",
                        "lean": "theorem useful : True",
                    },
                ]
            }
            (root / "data" / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
            (root / "data" / "utility.json").write_text(json.dumps({"High.useful": 85}), encoding="utf-8")
            (root / "data" / "placeholders.json").write_text(json.dumps({"Placeholder.prob": ["answer"]}), encoding="utf-8")
            (root / "data" / "status_overrides.json").write_text(json.dumps({}), encoding="utf-8")
            (root / "data" / "statements.json").write_text(json.dumps({}), encoding="utf-8")

            cands = scan_candidates(root, tier="hydrogen", limit=10, skip_gh=True)
            ids = [c["id"] for c in cands]
            self.assertEqual(ids, ["High.useful", "Low.narrow"])
            self.assertGreater(cands[0]["points"], cands[1]["points"])

    def test_attempt_cache_tier_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "attempt_cache.json"
            update_cache(cache_path, "Prob.A", "failed", tier="hydrogen")
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            now = time.time()
            # Hydrogen skips recently failed target, but Neon can still escalate it!
            self.assertTrue(is_cached_skip("Prob.A", "hydrogen", cache, now))
            self.assertFalse(is_cached_skip("Prob.A", "neon", cache, now))

            # Once Neon fails it, both Neon and Hydrogen skip it
            update_cache(cache_path, "Prob.A", "failed", tier="neon")
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertTrue(is_cached_skip("Prob.A", "neon", cache, now))
            self.assertTrue(is_cached_skip("Prob.A", "hydrogen", cache, now))

    def test_prepass_skeleton(self) -> None:
        s1 = build_proof_skeleton("FormalConjectures.Test", "Test.thm", disproof=False)
        self.assertIn("import FormalConjectures.Test", s1)
        self.assertIn("theorem OMA.solution : type_of% @Test.thm := by", s1)
        s2 = build_proof_skeleton("FormalConjectures.Test", "Test.thm", disproof=True)
        self.assertIn("theorem OMA.disproof : ¬ (type_of% @Test.thm) := by", s2)
        s3 = build_proof_skeleton("OMAReductions.R_ABC_abc_R1", "OMA.R_ABC_abc_R1.H1", lean_target="OMA.R_ABC_abc_R1.H1")
        self.assertIn("theorem OMA.solution : OMA.R_ABC_abc_R1.H1 := by", s3)

    def test_reduction_step_scanning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            (root / "proofs").mkdir()
            (root / "reductions").mkdir()
            (root / ".oma" / "my_drafts").mkdir(parents=True)

            # One step already proved, one open
            (root / "proofs" / "ABC.abc.R1.H1.lean").write_text("-- proved\n", encoding="utf-8")
            (root / "reductions" / "ABC.abc.R1.lean").write_text(
                "namespace OMA.R_ABC_abc_R1\n"
                "def H1 : Prop := True\n"
                "def H2 : Prop := ∀ n : Nat, n = n\n"
                "theorem main : H1 → H2 → True := by intros; trivial\n"
                "end OMA.R_ABC_abc_R1\n",
                encoding="utf-8",
            )
            catalog = {
                "problems": [
                    {
                        "id": "ABC.abc",
                        "kind": "open",
                        "difficulty": 90,
                        "decl": "ABC.abc",
                        "module": "FormalConjectures.ABC",
                        "lean": "theorem abc : True",
                    }
                ]
            }
            (root / "data" / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
            (root / "data" / "utility.json").write_text(json.dumps({"ABC.abc": 93}), encoding="utf-8")
            (root / "data" / "placeholders.json").write_text(json.dumps({}), encoding="utf-8")
            (root / "data" / "status_overrides.json").write_text(json.dumps({}), encoding="utf-8")
            (root / "data" / "statements.json").write_text(json.dumps({}), encoding="utf-8")

            cands = scan_candidates(root, tier="hydrogen", limit=10, max_difficulty=75, skip_gh=True)
            ids = [c["id"] for c in cands]
            # Parent ABC.abc is D=90 (>75), H1 is already proved, so only H2 (D=72) appears!
            self.assertEqual(ids, ["ABC.abc.R1.H2"])
            self.assertEqual(cands[0]["kind"], "step")
            self.assertEqual(cands[0]["module"], "OMAReductions.R_ABC_abc_R1")
            self.assertEqual(cands[0]["lean_target"], "OMA.R_ABC_abc_R1.H2")
            # 2-hypothesis reduction of high-point ABC.abc -> ~1/3 share (>40 pts)
            self.assertGreater(cands[0]["points"], 40)


if __name__ == "__main__":
    unittest.main()
