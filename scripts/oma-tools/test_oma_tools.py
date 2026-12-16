#!/usr/bin/env python3
"""Unit tests for oma-tools (scoring, scanner, prepass)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import orchestrate
import post_run_report
import proof_presubmit
import validation_recap
from prepass import _run_check_with_pgkill, build_proof_skeleton, update_cache
from scanner import is_cached_skip, scan_candidates
from scoring import points_v2, tractability_rank, utility_of


class TestValidationRecap(unittest.TestCase):
    def test_codex_timing_counts_solver_wall_clock(self):
        log = ("[2026-12-12T15:00:00-08:00] Launching codex (gpt-6.2-sol)\n"
               "[2026-12-12T15:45:00-08:00] codex exited with code 0.\n")
        self.assertEqual(validation_recap.model_seconds(log), 2700)

    def test_recap_uses_short_status_and_observed_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_text(
                "[2026-12-12T14:14:16-08:00] Launching agy (test)\n"
                "SUMMARY: total_solved=7 total_pts=7 | prs=2 | kaizen=long narrative\n"
                "[2026-12-12T14:40:09-08:00] agy exited with code 0.\n"
                'OMA_TIMING {"accepted":8,"opened_prs":["https://github.com/org/repo/pull/123"]}\n'
                "[finish] OPENED oma/batch-next -> #124 https://github.com/org/repo/pull/124\n"
                "[finish] lean-dev power after cleanup: PowerState/deallocated\n"
            )
            text = validation_recap.message(log, 0)
            self.assertEqual(text, "OMA test — SUCCESS. 19 Lean proofs/hour, 2 PRs opened.")
            self.assertIn(" — MIXED.", validation_recap.message(log, 3))
            self.assertIn(" — FAILURE.", validation_recap.message(log, 1))
            log.write_text(log.read_text() + "OMA_WARMUP unavailable\n")
            self.assertIn(" — MIXED.", validation_recap.message(log, 0))
            log.write_text('SUMMARY: total_solved=7 total_pts=7 | prs=2\nOMA_TIMING {"accepted":8,"opened_prs":[]}\n')
            self.assertIn("Proof rate unavailable, 0 PRs opened", validation_recap.message(log, 0))


    def test_reconcile_pruning_and_exclude_other_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            text = ("[2026-12-12T15:00:00-08:00] Launching agy-gcp (test)\n"
                    "[2026-12-12T15:30:00-08:00] agy-gcp exited with code 0.\n")
            events = [
                {"at": "2026-12-12T22:00:00Z", "status": "opened", "ids": ["old"], "url": "old"},
                {"at": "2026-12-12T23:10:00Z", "status": "opened", "ids": ["a"], "url": "one"},
                {"at": "2026-12-12T23:15:00Z", "status": "queued", "ids": ["b", "c"], "branch": "two"},
            ]
            (log.parent / "test.log.events.jsonl").write_text("\n".join(map(json.dumps, events)))
            (log.parent / "pr-drain.log").write_text(
                '[2026-12-12T16:00:00-08:00] OMA_PUBLISHED {"branch":"two","files":["proofs/b.lean"]}\n')
            self.assertEqual(validation_recap.model_seconds(text), 1800)
            self.assertEqual(validation_recap.published_files(log, text), {"a", "b"})

    def test_quota_exhaustion_is_not_a_zero_yield_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_text("error: Individual quota reached.\n[time] agy exited with code 3.\n"
                           'OMA_TIMING {"accepted":0}\n')
            self.assertIn("quota", post_run_report.parse_log(log)["reason"])
            self.assertIn("quota", validation_recap.message(log, 3))

    def test_abort_takes_precedence_over_model_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_text("SUMMARY: total_solved=1 total_pts=1 | prs=1\n"
                           "OMA_ABORT no confirmed full-problem check within deadline\n")
            self.assertEqual(post_run_report.parse_log(log)["status"], "hard_failure")
            self.assertIn("aborted", validation_recap.message(log, 124))

    def test_recent_starters_only_demotes_zero_acceptance_runs(self):
        from recent_starters import recent_starters
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for count in (0, 1):
                (root / f"{count}.log").write_text(
                    "[time] Nightly scout: " + json.dumps({"starter": [{"id": str(count)}]}) +
                    "\nOMA_TIMING " + json.dumps({"accepted": count}))
            self.assertEqual(recent_starters(root), ["0"])

    def test_validation_recap_sends_photon_by_default_unless_quiet(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_text('OMA_TIMING {"accepted":1,"opened_prs":[]}\n')
            with mock.patch.object(validation_recap, "send_photon", return_value="photon_ok:http_ok") as send:
                validation_recap.main([str(log), "0"])
                send.assert_called_once()
            with mock.patch.object(validation_recap, "send_photon", return_value="photon_ok:http_ok") as send:
                validation_recap.main([str(log), "0", "--quiet"])
                send.assert_not_called()


class TestProofPresubmit(unittest.TestCase):
    def test_active_scout_gate_requires_the_current_runs_clearance(self):
        with tempfile.TemporaryDirectory() as directory:
            git_dir = Path(directory)
            marker = git_dir / "oma-active-scout.json"
            marker.write_text(json.dumps({"run_id": 2, "boot": proof_presubmit.boot_id(), "at": time.time()}))
            state = git_dir / "oma-nightly-scout.json"
            state.write_text(json.dumps({"run_id": 1, "base": "base", "cleared": ["mo-1"]}))
            with self.assertRaisesRegex(ValueError, "no scout clearance"):
                proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/mo-1.lean")
            state.write_text(json.dumps({"run_id": 2, "base": "base", "cleared": ["mo-1", "KnownThm.R1.H2"]}))
            proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/mo-1.lean")
            proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/KnownThm.R1.H2.lean")
            with self.assertRaisesRegex(ValueError, "no scout clearance"):
                proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/mo-2.lean")
            with self.assertRaisesRegex(ValueError, "no scout clearance"):
                proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/OpenConj.R1.H1.lean")
            marker.unlink()
            proof_presubmit.require_scout_clearance(git_dir, "base", "proofs/mo-2.lean")

    def test_warmup_cache_requires_success_on_current_toolchain(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            fc = repo / ".oma" / "formal-conjectures"
            (fc / "OMAStatements").mkdir(parents=True)
            toolchain = fc / "lean-toolchain"
            toolchain.write_text("toolchain-one")
            (repo / "data").mkdir()
            (repo / "data/catalog.json").write_text('{"meta":{"upstreamCommit":"upstream"}}')
            marker = repo / "warm"

            def checker(repo, proof, verdict, deadline):
                verdict.write_text(json.dumps({"verdict": "accepted", "file": proof}))
                return subprocess.CompletedProcess([], 0, "", "")

            with (
                mock.patch.object(proof_presubmit, "WARMUP_MARKER", marker),
                mock.patch.object(proof_presubmit, "git", return_value="base"),
                mock.patch.object(proof_presubmit, "run_checker", side_effect=checker) as run,
            ):
                proof_presubmit.warmup(repo)
                proof_presubmit.warmup(repo)
                self.assertEqual(run.call_count, 1)
                toolchain.write_text("toolchain-two")
                proof_presubmit.warmup(repo)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(json.loads(marker.read_text())["toolchain"], "toolchain-two")

    def test_timing_counts_unique_targets_retries_and_first_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timing.jsonl"
            path.write_text('{"run_id":"fixture","at":100}\n')
            with mock.patch.object(proof_presubmit.time, "time", side_effect=[102, 104, 110, 113]):
                proof_presubmit.record_timing(path, "proofs/mo-1.lean", "check")
                proof_presubmit.record_timing(path, "proofs/mo-2.lean", "check")
                proof_presubmit.record_timing(path, "proofs/mo-1.lean", "check")
                proof_presubmit.record_timing(path, "proofs/mo-1.lean", "accepted")
            self.assertEqual(proof_presubmit.timing_summary(path, "fixture"), {
                "run_id": "fixture", "first_check_seconds": 2, "first_accept_seconds": 13,
                "checks": 3, "distinct_targets": 2, "retries": 1, "accepted": 1,
            })
            with self.assertRaisesRegex(ValueError, "earlier run"):
                proof_presubmit.timing_summary(path, "other")

    def test_managed_timeout_stops_only_one_checker_service(self):
        timeout = subprocess.CompletedProcess([], 1, "Finished with result: timeout\n", "")
        with (
            mock.patch.object(proof_presubmit.os, "geteuid", return_value=1000),
            mock.patch.object(proof_presubmit.os, "getegid", return_value=1000),
            mock.patch.object(proof_presubmit.subprocess, "run", return_value=timeout) as runner,
            self.assertRaises(proof_presubmit.CheckerTimeout),
        ):
            proof_presubmit.run_checker(Path("/fixture"), "proofs/mo-1.lean", Path("/fixture/verdict.json"), 2)
        command = runner.call_args.args[0]
        self.assertIn("--uid=1000", command)
        self.assertIn("--property=NoNewPrivileges=yes", command)
        self.assertIn("--property=KillMode=control-group", command)
        self.assertIn("--property=RuntimeMaxSec=2s", command)
        self.assertIn("--collect", command)

    def test_managed_git_hook_reuses_exact_receipt_and_blocks_changed_proofs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, remote = root / "work", root / "fork.git"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)

            def git(*args, check=True):
                return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=check)

            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.org")
            git("remote", "add", "origin", str(remote))
            (repo / "tools").mkdir()
            checker = repo / "tools" / "check.sh"
            checker.write_text(
                "#!/bin/sh\necho ran >> .git/checker-runs\n"
                "if grep -qx valid \"$1\"; then "
                "printf '{\"verdict\":\"accepted\",\"file\":\"%s\"}\\n' \"$1\" > \"$2\"; "
                "else echo REJECTED; exit 1; fi\n"
            )
            checker.chmod(0o755)
            git("add", "tools")
            git("commit", "-qm", "Pinned base")
            git("update-ref", "refs/remotes/upstream/main", "HEAD")
            hook = repo / ".git" / "hooks" / "pre-push"
            hook.write_text("#!/bin/sh\ncat >> .git/previous-hook-ran\n")
            hook.chmod(0o755)
            proof_presubmit.install_hook(repo)
            proof_presubmit.install_hook(repo)
            (repo / "proofs").mkdir()
            proof = repo / "proofs" / "mo-2.lean"
            proof.write_text("valid\n")
            base = git("rev-parse", "HEAD").stdout.strip()
            helper = Path(proof_presubmit.__file__).resolve()
            batch = [sys.executable, str(helper), "batch-check", "mo-2"]
            first = subprocess.run(batch, cwd=repo, text=True, capture_output=True, check=True)
            self.assertIn("receipt ready", first.stdout)
            second = subprocess.run(batch, cwd=repo, text=True, capture_output=True, check=True)
            self.assertIn("receipt reused", second.stdout)
            self.assertEqual((repo / ".oma/my_drafts/mo-2.lean").read_bytes(), proof.read_bytes())
            git("checkout", "-qb", "oma/batch-fixture")
            git("add", "proofs")
            git("commit", "-qm", "Accepted proof")
            git("push", "origin", "oma/batch-fixture")
            self.assertEqual((repo / ".git" / "checker-runs").read_text(), "ran\n")
            self.assertIn("refs/heads/oma/batch-fixture", (repo / ".git" / "previous-hook-ran").read_text())
            pushed = git("rev-parse", "HEAD").stdout.strip()

            proof.write_text("changed after acceptance\n")
            git("add", "proofs")
            git("commit", "-qm", "Changed proof")
            rejected = git("push", "origin", "oma/batch-fixture", check=False)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("did not pass the upstream Lean checker", rejected.stderr)
            self.assertIn(pushed, git("ls-remote", "origin", "refs/heads/oma/batch-fixture").stdout)
            self.assertEqual((repo / ".git" / "checker-runs").read_text(), "ran\nran\n")

            git("reset", "--hard", pushed)
            (repo / "README").write_text("Unrelated change")
            git("add", "README")
            git("commit", "-qm", "Unrelated change")
            rejected = git("push", "origin", "oma/batch-fixture", check=False)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("only add proof files", rejected.stderr)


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
                        "id": "mo-999999",
                        "kind": "open",
                        "difficulty": 40,
                        "decl": "OMA.S_mo_999999.main",
                        "module": "OMAStatements.S_mo_999999",
                        "file": "statements/mo-999999.lean",
                        "lean": "theorem useful : True",
                    },
                    {
                        "id": "LatinSquare.ryser",
                        "kind": "open",
                        "difficulty": 50,
                        "decl": "LatinSquare.ryser",
                        "module": "FormalConjectures.LatinSquare",
                        "file": "FormalConjectures/LatinSquare.lean",
                        "lean": "theorem ryser : True",
                    },
                ]
            }
            (root / "data" / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
            (root / "data" / "utility.json").write_text(json.dumps({"mo-999999": 85}), encoding="utf-8")
            (root / "data" / "placeholders.json").write_text(json.dumps({"Placeholder.prob": ["answer"]}), encoding="utf-8")
            (root / "data" / "status_overrides.json").write_text(json.dumps({}), encoding="utf-8")
            (root / "data" / "statements.json").write_text(json.dumps({}), encoding="utf-8")

            cands = scan_candidates(root, tier="hydrogen", limit=10, skip_gh=True)
            ids = [c["id"] for c in cands]
            # Formal-conjectures open conjecture (LatinSquare.ryser) is excluded by default
            self.assertEqual(ids, ["mo-999999", "Low.narrow"])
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

            # Dead-end marked by Hydrogen is skipped by Neon too (no wasted AI Pro quota)
            update_cache(cache_path, "Prob.Dead", "dead_end", tier="hydrogen")
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertTrue(is_cached_skip("Prob.Dead", "hydrogen", cache, now))
            self.assertTrue(is_cached_skip("Prob.Dead", "neon", cache, now))

            # Escalated by Hydrogen is skipped by Hydrogen but eligible for Neon
            update_cache(cache_path, "Prob.Esc", "escalate", tier="hydrogen")
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertTrue(is_cached_skip("Prob.Esc", "hydrogen", cache, now))
            self.assertFalse(is_cached_skip("Prob.Esc", "neon", cache, now))
            self.assertIn("escalate_to_neon", cache["Prob.Esc"])

    def test_prepass_skeleton(self) -> None:
        s1 = build_proof_skeleton("FormalConjectures.Test", "Test.thm", disproof=False)
        self.assertIn("import FormalConjectures.Test", s1)
        self.assertIn("theorem OMA.solution : type_of% @Test.thm := by", s1)
        s2 = build_proof_skeleton("FormalConjectures.Test", "Test.thm", disproof=True)
        self.assertIn("theorem OMA.disproof : ¬ (type_of% @Test.thm) := by", s2)
        s3 = build_proof_skeleton("OMAReductions.R_ABC_abc_R1", "OMA.R_ABC_abc_R1.H1", lean_target="OMA.R_ABC_abc_R1.H1")
        self.assertIn("theorem OMA.solution : OMA.R_ABC_abc_R1.H1 := by", s3)

    def test_prepass_includes_all_compact_open_prefixes(self) -> None:
        import scanner
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            (root / "proofs").mkdir()
            (root / "statements").mkdir()
            (root / ".oma" / "my_drafts").mkdir(parents=True)
            (root / "data" / "catalog.json").write_text(json.dumps({
                "problems": [
                    {"id": "wp-toy", "kind": "open", "difficulty": 40, "decl": "WpToy.thm", "module": "WpToy", "file": "statements/wp-toy.lean", "lean": "theorem thm : True := sorry"},
                    {"id": "Erdos999", "kind": "open", "difficulty": 50, "decl": "Erdos999.thm", "module": "Erdos999", "file": "statements/Erdos999.lean", "lean": "theorem thm : True := sorry"},
                ]
            }), encoding="utf-8")
            (root / "data" / "statements.json").write_text("{}", encoding="utf-8")
            h_cands = scanner.scan_candidates(root, tier="hydrogen", limit=10)
            p_cands = scanner.scan_candidates(root, tier="prepass", limit=10)
            self.assertEqual([c["id"] for c in h_cands], [])
            self.assertEqual({c["id"] for c in p_cands}, {"wp-toy", "Erdos999"})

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


class TestResilienceFixes(unittest.TestCase):
    def test_pgkill_kills_grandchild_holding_stdout(self) -> None:
        # Spawn bash that spawns a long-lived sleep grandchild inheriting stdout
        t0 = time.time()
        res = _run_check_with_pgkill(
            ["bash", "-c", "sleep 30 & wait"],
            cwd="/tmp",
            timeout_sec=0.4,
        )
        elapsed = time.time() - t0
        self.assertIsNone(res)
        self.assertLess(elapsed, 4.0)

    def test_run_prepass_survives_timeout(self) -> None:
        fake_cands = [
            {
                "id": "mo-1",
                "points": 41,
                "kind": "open",
                "module": "OMAStatements.S_mo_1",
                "decl": "OMA.S_mo_1.main",
            }
        ]
        with mock.patch.object(orchestrate, "remote_scan", return_value=fake_cands):
            with mock.patch.object(
                orchestrate,
                "ssh_run",
                side_effect=orchestrate.subprocess.TimeoutExpired(cmd="ssh", timeout=480),
            ):
                solved = orchestrate.run_prepass(max_targets=1, max_seconds=420)
        self.assertEqual(solved, [])

    def test_post_run_todo_title_before_author(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            return orchestrate.subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(post_run_report, "has_open_oma_todo", return_value=False):
            with mock.patch.object(post_run_report.subprocess, "run", side_effect=fake_run):
                res = post_run_report.add_standing_todo("Test title", "Next step", 1)
        self.assertEqual(res, "added_todo:ok")
        self.assertEqual(captured[0][1], "add")
        self.assertEqual(captured[0][2], "Test title")
        self.assertEqual(captured[0][3], "--author")

    def test_parse_batch_verdicts(self) -> None:
        sample = (
            "some log\n"
            "VERDICT mo-123: SOLVED\n"
            "VERDICT mo-456: DEAD_END independent of ZFC\n"
            "VERDICT mo-789: ESCALATE partial proof needs ring_nf\n"
        )
        parsed = orchestrate.parse_batch_verdicts(sample)
        self.assertEqual(parsed["mo-123"][0], "SOLVED")
        self.assertEqual(parsed["mo-456"], ("DEAD_END", "independent of ZFC"))
        self.assertEqual(parsed["mo-789"], ("ESCALATE", "partial proof needs ring_nf"))

    def test_post_run_parses_pure_neon_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "2026-12-09.log"
            p.write_text(
                "Starting oma-nightly run\n"
                "SUMMARY: total_solved=7 total_pts=287 | prs=2 | kaizen=added formalizer filter\n",
                encoding="utf-8",
            )
            res = post_run_report.parse_log(p)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["solved"], 7)
        self.assertEqual(res["pts"], 287)
        self.assertIn("kaizen=added formalizer filter", res["detail"])

    def test_post_run_auto_closes_oma_nightly_todos_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            todos_file = td_path / "standing-todos.json"
            todos_file.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "rework-oma-nightly-targeting-0-solved-on-163c0a",
                                "title": "Rework oma-nightly targeting (0 solved on 2026-12-08)",
                                "status": "open",
                                "author": "oma-nightly",
                            },
                            {
                                "id": "manual-oma-nightly-roadmap-123456",
                                "title": "Upgrade oma-nightly VM tier",
                                "status": "open",
                                "author": "Gemini",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            log_file = td_path / "2026-12-09.log"
            log_file.write_text(
                "SUMMARY: total_solved=170 total_pts=170 | prs=27 | kaizen=ok\n",
                encoding="utf-8",
            )
            captured = []

            def fake_run(cmd, **kwargs):
                captured.append(list(cmd))
                return orchestrate.subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with mock.patch.object(post_run_report, "TODOS_JSON", todos_file), \
                 mock.patch.object(post_run_report, "LOG_DIR", td_path), \
                 mock.patch.object(post_run_report, "fetch_leaderboard_rank", return_value="rank 10/500"), \
                 mock.patch.object(post_run_report, "send_photon", return_value="photon_ok:ok"), \
                 mock.patch.object(post_run_report, "log_outcomes", return_value={"cohorts": {}, "errors": []}), \
                 mock.patch.object(post_run_report, "tidy_open_prs", return_value={"closed": [], "errors": []}), \
                 mock.patch.object(post_run_report.subprocess, "run", side_effect=fake_run):
                out = post_run_report.evaluate_and_report("2026-12-09")

        self.assertIn("closed_todo:rework-oma-nightly-targeting-0-solved-on-163c0a", out["actions"])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][1:3], ["done", "rework-oma-nightly-targeting-0-solved-on-163c0a"])


if __name__ == "__main__":
    unittest.main()
