import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import batch_submit
import hydrogen_run
import nightly_scout
import scanner
import submission_checks
import submission_outcomes
import tidy_superseded_prs

SPEC = importlib.util.spec_from_file_location("oma_pr_drain", Path(__file__).resolve().parents[1] / "oma-pr-drain.py")
drain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(drain)


class TestSubmissionFlow(unittest.TestCase):
    def test_shallow_history_does_not_make_old_files_recent(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "upstream"
            checkout = Path(directory) / "checkout"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "statements").mkdir()
            for name in ("old", "boundary", "recent"):
                (repo / "statements" / f"{name}.lean").write_text("example : True := trivial")
                subprocess.run(["git", "add", "statements"], cwd=repo, check=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                                "-c", "commit.gpgSign=false", "commit", "-qm", name], cwd=repo, check=True)
            subprocess.run(["git", "clone", "-q", "--depth=2", repo.as_uri(), str(checkout)], check=True)
            self.assertEqual(set(scanner.fetch_recent_statement_ages(checkout)), {"recent"})

    def test_nomination_outside_sample_still_requires_clearance(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "data").mkdir()
            (repo / "proofs").mkdir()
            (repo / "reductions").mkdir()
            (repo / "statements").mkdir()
            solved = "arxiv-2103.10004.R2.H2"
            (repo / "proofs" / f"{solved}.lean").touch()
            source = "KnownRoot.R1"
            (repo / "reductions" / f"{source}.lean").write_text(
                "def H1 : Prop := True\ndef H2 : Prop := True\n")
            good_step = source + ".H1"
            open_source = "OpenConj.R1"
            (repo / "reductions" / f"{open_source}.lean").write_text(
                "def H1 : Prop := True\ndef H2 : Prop := True\n")
            open_step = open_source + ".H1"
            free, claimed, mo_stmt, arxiv_stmt = "Topic.free_thm", "Topic.claimed_thm", "mo-open", "arxiv-2601.00001"
            (repo / "statements" / f"{mo_stmt}.lean").write_text("theorem main : True := by sorry")
            (repo / "statements" / f"{arxiv_stmt}.lean").write_text("theorem main : True := by sorry")
            (repo / "data" / "catalog.json").write_text(json.dumps({"problems": [
                {"id": free, "kind": "known", "difficulty": 40, "decl": "D.free", "module": "M.F", "file": "FC/A.lean", "lean": "theorem a : True"},
                {"id": claimed, "kind": "known", "difficulty": 40, "decl": "D.cl", "module": "M.C", "file": "FC/B.lean", "lean": "theorem b : True"},
                {"id": "KnownRoot", "kind": "known", "difficulty": 50, "decl": "D.kr", "module": "M.KR", "file": "FC/KR.lean", "lean": "t"},
                {"id": "OpenConj", "kind": "open", "difficulty": 60, "decl": "D.oc", "module": "M.OC", "file": "statements/OpenConj.lean", "lean": "t"},
            ]}))
            state = repo / "state.json"
            state.write_text(json.dumps(dict(run_id=1, base="base", next_search=0,
                                             remaining=[], cleared=[])))
            response = {"items": [{"title": claimed, "state": "open", "number": 31}],
                        "total_count": 1, "incomplete_results": False}
            with (patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
                  patch.object(nightly_scout, "indexed_claims", return_value={"topic.idx": 20}),
                  patch.object(nightly_scout, "site_pending_claims", return_value={}),
                  patch.object(nightly_scout, "github", return_value=(200, response))):
                result = nightly_scout.refill(repo, state, 1, "base",
                                              [free, claimed, good_step, open_step, mo_stmt, arxiv_stmt, solved, "Topic.idx"])
            self.assertEqual(result["priority_skips"], {
                open_step: "ineligible_or_missing",
                mo_stmt: "ineligible_or_missing",
                solved: "already_on_main",
                "Topic.idx": "indexed_claim",
                claimed: "competing_pr",
            })
            self.assertEqual(json.loads(state.read_text())["cleared"], [free, good_step, arxiv_stmt])

    def test_disk_sample_rotates_without_displacing_recent_files(self):
        files = [Path(f"p{i:03}.lean") for i in range(900)]
        ages = {"p899": 0}
        first = scanner.disk_sample(files.copy(), ages, 384, 101)
        second = scanner.disk_sample(files.copy(), ages, 384, 102)
        self.assertEqual(first[0], files[-1])
        self.assertEqual(first[:256], second[:256])
        self.assertEqual(len(set(first)), 384)
        self.assertNotEqual(first[256:], second[256:])
        self.assertEqual(first, scanner.disk_sample(files[::-1], ages, 384, 101))

    def test_scout_mixes_non_mo_statements_known_steps_and_known_rejects_mo_and_open_steps(self):
        rows = [dict(id=f"arxiv-2601.{i:05d}", file=f"statements/arxiv-2601.{i:05d}.lean", kind="open",
                     points=41, difficulty=45, lean_len=150 + i) for i in range(10)]
        rows.extend([dict(id=f"oeis-a{100000 + i}", file=f"statements/oeis-a{100000 + i}.lean", kind="open",
                          points=22, difficulty=45, lean_len=120 + i) for i in range(15)])
        rows.extend([dict(id=f"Topic{i}.thm", file=f"FC/T{i}.lean", kind="known",
                          points=35, difficulty=30, lean_len=200 + i) for i in range(10)])
        rows.extend([
            dict(id="mo-99999", file="statements/mo-99999.lean", kind="open", points=41, difficulty=45, lean_len=100),
            dict(id="OpenProb.conjecture", file="FC/OpenProb.lean", kind="open", points=50, difficulty=45, lean_len=100),
            dict(id="OpenStep.R1.H2", file="reductions/OpenStep.R1.lean", kind="step", root_id="OpenStep", root_kind="open",
                 points=22, difficulty=30, lean_len=150, solved_hyps=1, remaining_hyps=1),
            dict(id="OpenStepUnbounded.R1.H1", file="reductions/OpenStepUnbounded.R1.lean", kind="step", root_id="OpenStepUnbounded", root_kind="open",
                 points=22, difficulty=30, lean_len=150, solved_hyps=0, remaining_hyps=4),
            dict(id="KnownA.R1.H2", file="reductions/KnownA.R1.lean", kind="step", root_id="KnownA", root_kind="known",
                 points=18, difficulty=20, lean_len=150, solved_hyps=1, remaining_hyps=1),
            dict(id="KnownB.R1.H1.R1.H2", file="reductions/KnownB.R1.H1.R1.lean", kind="step", root_id="KnownB", root_kind="known",
                 points=9, difficulty=20, lean_len=150, solved_hyps=0, remaining_hyps=2),
            dict(id="KnownC.R1.H2", file="reductions/KnownC.R1.lean", kind="step", root_id="KnownC", root_kind="known",
                 points=5, difficulty=22, lean_len=140, solved_hyps=1, remaining_hyps=1),
            dict(id="KnownD.R1.H2", file="reductions/KnownD.R1.lean", kind="step", root_id="KnownD", root_kind="known",
                 points=4, difficulty=22, lean_len=160, solved_hyps=1, remaining_hyps=1),
            dict(id="KnownE.R1.H2", file="reductions/KnownE.R1.lean", kind="step", root_id="KnownE", root_kind="known",
                 points=3, difficulty=25, lean_len=170, solved_hyps=1, remaining_hyps=1),
        ])
        with patch.object(nightly_scout, "scan_candidates", return_value=rows):
            pool = nightly_scout.candidate_pool(Path("."), 101)
            first = nightly_scout.order_available(pool, 101, set())
            second = nightly_scout.order_available(pool, 102, set())
        ids = {x["id"] for x in first}
        self.assertNotIn("mo-99999", ids)
        self.assertNotIn("OpenProb.conjecture", ids)
        self.assertNotIn("OpenStepUnbounded.R1.H1", ids)
        self.assertIn("OpenStep.R1.H2", ids)
        self.assertIn("KnownA.R1.H2", ids)
        self.assertIn("KnownB.R1.H1.R1.H2", ids)
        self.assertEqual(first[:8], second[:8])
        self.assertEqual(sum(1 for x in first[:8] if x["kind"] == "step" and x.get("root_kind") == "known"), 4)
        self.assertEqual(sum(1 for x in first[:8] if x["kind"] == "step" and x.get("root_kind") != "known"), 1)
        self.assertEqual(sum(1 for x in first[:8] if x["kind"] == "open"), 2)
        self.assertEqual(sum(1 for x in first[:8] if x["kind"] == "known"), 1)
        self.assertNotEqual(first[:24], second[:24])

    def test_scanner_filters_closed_subtrees_and_open_root_steps(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "data").mkdir()
            (repo / "proofs").mkdir()
            (repo / "reductions").mkdir()
            (repo / "data" / "catalog.json").write_text(json.dumps({"problems": [
                {"id": "KnownOpen", "kind": "known", "difficulty": 40, "decl": "K1", "module": "MK1", "file": "FC/K1.lean", "lean": "t"},
                {"id": "KnownClosed", "kind": "known", "difficulty": 40, "decl": "K2", "module": "MK2", "file": "FC/K2.lean", "lean": "t"},
                {"id": "OpenRoot", "kind": "open", "difficulty": 60, "decl": "O1", "module": "MO1", "file": "FC/O1.lean", "lean": "t"},
            ]}))
            (repo / "reductions" / "KnownOpen.R1.lean").write_text("def H1 : Prop := True\ndef H2 : Prop := True\n")
            (repo / "reductions" / "KnownClosed.R1.lean").write_text("def H1 : Prop := True\ndef H2 : Prop := True\n")
            (repo / "reductions" / "OpenRoot.R1.lean").write_text("def H1 : Prop := True\ndef H2 : Prop := True\n")
            (repo / "proofs" / "KnownOpen.R1.H1.lean").write_text("proof")
            (repo / "proofs" / "KnownClosed.R1.H1.lean").write_text("proof")
            (repo / "proofs" / "KnownClosed.R1.H2.lean").write_text("proof")
            (repo / "proofs" / "OpenRoot.R1.H1.lean").write_text("proof")
            rows = scanner.scan_candidates(repo, tier="neon", skip_gh=True, disk_scan_limit=10,
                                           include_reductions=True, kinds={"known", "step"},
                                           known_root_steps_only=True)
            by_id = {r["id"]: r for r in rows}
            self.assertIn("KnownOpen", by_id)
            self.assertIn("KnownOpen.R1.H2", by_id)
            self.assertEqual(by_id["KnownOpen.R1.H2"]["root_kind"], "known")
            self.assertEqual(by_id["KnownOpen.R1.H2"]["solved_hyps"], 1)
            self.assertEqual(by_id["KnownOpen.R1.H2"]["remaining_hyps"], 1)
            self.assertNotIn("KnownClosed", by_id)
            self.assertNotIn("OpenRoot.R1.H2", by_id)

    def test_after_claim_filtering_keep_starters_diverse_and_defer_previous(self):
        rows = ([{"id": f"TopicA.t{i}", "kind": "known"} for i in range(10)]
                + [{"id": "TopicB.t1", "kind": "known"}, {"id": "TopicC.t1", "kind": "known"}])
        result = nightly_scout.order_available(rows, 1, {"TopicA.t0"})
        self.assertEqual(result[-1]["id"], "TopicA.t0")
        self.assertEqual([r["id"] for r in result[:4]], ["TopicA.t1", "TopicA.t2", "TopicB.t1", "TopicC.t1"])
        self.assertCountEqual(result, rows)

    def test_compact_known_outranks_bloated_high_difficulty_target(self):
        rows = [
            dict(id="Big.hard", file="FC/Big.lean", kind="known", points=50, difficulty=65, lean_len=2500),
            dict(id="Small.clean", file="FC/Small.lean", kind="known", points=38, difficulty=35, lean_len=180),
        ]
        with patch.object(nightly_scout, "scan_candidates", return_value=rows):
            pool = nightly_scout.candidate_pool(Path("."))
        self.assertEqual([row["id"] for row in pool], ["Small.clean", "Big.hard"])

    def test_watchdog(self):
        from first_check import supervise
        self.assertEqual(supervise(["timeout", "10", "sleep", "8"], ["sleep", "8"], .2), 124)
        self.assertEqual(supervise(["sleep", ".2"], ["true"], 1), 0)
        self.assertEqual(supervise(["sleep", "8"], ["false"], 1), 124)

    def test_hydrogen_stops_before_over_budget_request(self):
        model = hydrogen_run.Vertex()
        model.refresh = float("inf")
        model.spent = hydrogen_run.BUDGET - 1
        with self.assertRaisesRegex(SystemExit, "budget reached"):
            model.solve("test", 1)

    def test_hydrogen_submits_only_one_accepted_proof(self):
        with patch.object(hydrogen_run, "remote") as remote:
            remote.return_value = CompletedProcess([], 0, '{"results":[{"status":"queued"}]}')
            hydrogen_run.submit("mo-123")
            self.assertIn("--ids mo-123 --batch-size 1 ", remote.call_args.args[0])

    def test_push_retry_uses_stable_alternate_if_old_batch_owns_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            head = "a" * 40
            old_branch = "oma/batch-test-1"
            alternative = f"{old_branch}-retry-{head[:12]}"
            path = batch_submit.push_record(repo, head)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"id": old_branch, "branch": old_branch, "source_sha": head}))
            with patch.object(batch_submit, "read_push_head", side_effect=["b" * 40, None]) as read:
                result = batch_submit.retry_push(repo, head)
            self.assertEqual(result["status"], "push_retry_saved")
            self.assertEqual(read.call_args_list[-1].args, (repo, alternative))
            self.assertEqual(json.loads(path.read_text())["branch"], alternative)
            with patch.object(batch_submit, "read_push_head", return_value=head) as read:
                self.assertEqual(batch_submit.retry_push(repo, head)["status"], "queued_after_push_reconciliation")
            read.assert_called_once_with(repo, alternative)
            self.assertFalse(path.exists())

    def test_push_timeout_reconciles_exact_head_and_queues_without_recreating(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            entry = {"branch": "oma/batch-test-1", "source_sha": "a" * 40, "files": ["proofs/mo-1.lean"]}
            path = batch_submit.push_record(repo, entry["source_sha"])
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(entry))
            with (
                patch.object(batch_submit, "run", side_effect=TimeoutExpired("git push", 90)) as push,
                patch.object(batch_submit, "read_push_head", return_value=entry["source_sha"]),
            ):
                result = batch_submit.push_checked_commit(repo, entry)
            self.assertEqual(result["status"], "queued_after_push_reconciliation")
            self.assertEqual(push.call_count, 1)
            self.assertFalse(path.exists())
            queue = repo / ".oma/my_drafts/pending_prs.jsonl"
            self.assertEqual(json.loads(queue.read_text()), entry)

    def test_push_timeout_keeps_unconfirmed_head_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            entry = {"branch": "oma/batch-test-1", "source_sha": "a" * 40}
            path = batch_submit.push_record(repo, entry["source_sha"])
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(entry))
            with (
                patch.object(batch_submit, "run", side_effect=TimeoutExpired("git push", 90)),
                patch.object(batch_submit, "read_push_head", return_value=""),
            ):
                result = batch_submit.push_checked_commit(repo, entry)
            self.assertEqual(result["status"], "push_retry_saved")
            self.assertEqual(result["remote_ref"], "absent")
            self.assertEqual(json.loads(path.read_text()), entry)
            self.assertFalse((repo / ".oma/my_drafts/pending_prs.jsonl").exists())

    def test_nightly_scout_keeps_resolved_groups_and_backs_off_on_rate_limit(self):
        rows = [{"id": f"mo-{index}"} for index in range(12)]
        responses = [
            (200, {"items": [{"number": 21, "state": "open", "title": "Graph lemma",
                             "body": "Verified in proofs/mo-2.lean"}],
                   "total_count": 1, "incomplete_results": False}),
            (429, {}),
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(nightly_scout, "candidate_pool", return_value=rows),
            patch.object(nightly_scout, "site_pending_claims", return_value={}),
            patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
            patch.object(nightly_scout, "github", side_effect=responses) as read,
            patch.object(nightly_scout.time, "time", return_value=100),
        ):
            repo = Path(directory)
            state = repo / "scout.json"
            result = nightly_scout.refill(repo, state, 1, "base")
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["starter"], [rows[i] for i in (0, 1, 3, 4, 5)])
            self.assertEqual(result["remaining"], 6)
            self.assertEqual(json.loads(state.read_text())["remaining"], rows[6:])
            self.assertEqual(json.loads(state.read_text())["cleared"],
                             ["mo-0", "mo-1", "mo-3", "mo-4", "mo-5"])
            self.assertEqual(nightly_scout.refill(repo, state, 1, "base")["status"], "cooldown")
            self.assertEqual(read.call_count, 2)

    def test_nightly_scout_search_budget_includes_incomplete_result_splitting(self):
        rows = [{"id": f"mo-{index}"} for index in range(12)]
        with patch.object(nightly_scout, "MAX_SEARCHES", 1):
            result = nightly_scout.screen_next(
                rows, lambda _: (200, {"items": [], "total_count": 10, "incomplete_results": True})
            )
        self.assertEqual(result, ([], 0, 1, "scout search budget reached"))

    def test_exact_pr_titles_and_body_paths(self):
        responses = iter([
            (200, {}),
            (404, {}),
            (404, {}),
            (404, {}),
            (200, {"items": [
                {"number": 21, "state": "open", "title": "mo-1234", "body": ""},
                {"number": 22, "state": "open", "title": "[batch] proofs", "body": "See `proofs/mo-42.lean`"},
                {"number": 23, "state": "closed", "title": "mo-123"},
            ], "total_count": 3, "incomplete_results": False}),
        ])
        blocked = submission_checks.screen(
            ["proofs/mo-1.lean", "proofs/mo-123.lean", "proofs/mo-42.lean", "proofs/mo-1234.lean"],
            lambda _: next(responses),
        )
        self.assertEqual(blocked, {
            "proofs/mo-1.lean": {"reason": "already_on_main"},
            "proofs/mo-1234.lean": {"reason": "competing_pr", "pr": 21},
            "proofs/mo-42.lean": {"reason": "competing_pr", "pr": 22},
        })

    def test_incomplete_check_does_not_authorize_submission(self):
        with self.assertRaises(submission_checks.LookupFailed):
            submission_checks.search_claims(
                ["mo-1"], lambda _: (200, {"items": [], "total_count": 10, "incomplete_results": True}),
            )

    def test_drain_persists_salvage_before_opening_pr(self):
        old = drain.normalize_entry({
            "id": "oma/batch-x", "branch": "oma/batch-x",
            "files": ["proofs/mo-1.lean", "proofs/mo-2.lean"],
        })
        replacement = {**old, "head": "zazesty:oma/salvage-x", "files": ["proofs/mo-2.lean"]}
        with (
            patch.object(drain, "screen", side_effect=[{"proofs/mo-1.lean": {"reason": "already_on_main"}}, {}]),
            patch.object(drain, "repair_batch", return_value=replacement) as repair,
            patch.object(drain, "gh_request", side_effect=[(200, []), (200, []), (201, {"number": 1})]) as api,
            patch.object(drain, "log"),
            patch.object(drain.time, "sleep"),
        ):
            remaining = drain.drain([old], "fake", False, 10)
            self.assertEqual(remaining, [replacement])
            self.assertEqual(api.call_count, 1)
            repair.assert_called_once_with(old, ["proofs/mo-2.lean"], "fake")
            self.assertEqual(drain.drain(remaining, "fake", False, 10), [])
            self.assertEqual(api.call_args.args[0], "POST")
            self.assertEqual(api.call_args.kwargs["payload"]["head"], replacement["head"])

    def test_repair_reuses_checked_blobs_on_same_parent(self):
        item = drain.normalize_entry({
            "id": "oma/batch-x", "branch": "oma/batch-x",
            "files": ["proofs/mo-1.lean", "proofs/mo-2.lean"],
        })
        with patch.object(drain, "gh_request", side_effect=[
            (200, {"object": {"sha": "head"}}),
            (200, {"parents": [{"sha": "parent"}]}),
            (200, {"files": [
                {"filename": "proofs/mo-1.lean", "status": "added", "sha": "drop"},
                {"filename": "proofs/mo-2.lean", "status": "added", "sha": "keep"},
            ]}),
            (404, {}),
            (200, {"tree": {"sha": "base-tree"}}),
            (201, {"sha": "subset-tree"}),
            (201, {"sha": "new-commit"}),
            (201, {}),
        ]) as api:
            result = drain.repair_batch(item, ["proofs/mo-2.lean"], "fake")
            self.assertIn("oma/salvage-", result["head"])
            self.assertEqual(result["files"], ["proofs/mo-2.lean"])
            self.assertIn("Agent: antigravity", result["body"])
            self.assertEqual(api.call_args_list[5].args[3], {
                "base_tree": "base-tree", "tree": [
                    {"path": "proofs/mo-2.lean", "mode": "100644", "type": "blob", "sha": "keep"},
                ],
            })
            self.assertEqual(api.call_args_list[6].args[3]["parents"], ["parent"])

    def test_direct_queues_when_claim_appears_after_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            draft = repo / ".oma/my_drafts/mo-1.lean"
            draft.parent.mkdir(parents=True)
            draft.write_text("proof")

            def run(args, repo, timeout=60):
                value = ""
                if args[:3] == ["gh", "auth", "token"]:
                    value = "fake-token"
                elif args[:2] == ["git", "symbolic-ref"]:
                    value = "main"
                elif args[:2] == ["git", "rev-parse"]:
                    value = "proof-head"
                return CompletedProcess(args, 0, value, "")

            with (
                patch.object(batch_submit, "run", side_effect=run),
                patch.object(batch_submit, "gate_commit"),
                patch.object(batch_submit, "screen", side_effect=[{}, {"proofs/mo-1.lean": {"reason": "competing_pr"}}]),
                patch.object(batch_submit, "github") as github,
            ):
                result = batch_submit.submit_batch(repo, ["mo-1"], "Neon")
                self.assertEqual(result["status"], "queued_for_screening")
                github.assert_not_called()
                self.assertIn('proofs/mo-1.lean', (draft.parent / "pending_prs.jsonl").read_text())

    def test_credit_uses_the_exact_merged_pr(self):
        with patch.object(submission_outcomes, "read_json", return_value={"solution": {
            "pr_url": "https://github.com/lefttosolve2/open-math-agents/pull/70#proofs/mo-1.lean",
            "handle": "zazesty", "points": 48,
        }}):
            self.assertEqual(submission_outcomes.credited_points(70, "proofs/mo-1.lean"), 48)
            self.assertIsNone(submission_outcomes.credited_points(71, "proofs/mo-1.lean"))

    def test_tidy_closes_only_fully_superseded_old_proof_prs(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 12, 20, 0, tzinfo=dt.timezone.utc)
        calls = []

        def fake_api(method, path, payload=None):
            calls.append((method, path, payload))
            if path.startswith("/search/issues"):
                return 200, {
                    "total_count": 5,
                    "incomplete_results": False,
                    "items": [
                        {"number": 101, "title": "[batch] 2 files: mo-1, mo-2", "body": "", "created_at": "2026-12-06T08:00:00Z"},
                        {"number": 102, "title": "[batch] 2 files: mo-3, mo-4", "body": "", "created_at": "2026-12-09T08:00:00Z"},
                        {"number": 103, "title": "mo-5", "body": "", "created_at": "2026-12-12T18:00:00Z"},  # too new
                        {"number": 104, "title": "shorter proof for mo-6", "body": "", "created_at": "2026-12-06T08:00:00Z"},
                        {"number": 105, "title": "mo-7", "body": "", "created_at": "2026-12-06T08:00:00Z"},  # non-proof file
                    ],
                }
            if path.startswith("/repos/lefttosolve2/open-math-agents/pulls/101/files"):
                return 200, [{"filename": "proofs/mo-1.lean"}, {"filename": "proofs/mo-2.lean"}]
            if path.startswith("/repos/lefttosolve2/open-math-agents/pulls/102/files"):
                return 200, [{"filename": "proofs/mo-3.lean"}, {"filename": "proofs/mo-4.lean"}]
            if path.startswith("/repos/lefttosolve2/open-math-agents/pulls/105/files"):
                return 200, [{"filename": "statements/mo-7.lean"}]
            if "/contents/proofs/mo-1.lean" in path or "/contents/proofs/mo-2.lean" in path or "/contents/proofs/mo-3.lean" in path:
                return 200, {}
            if "/contents/proofs/mo-4.lean" in path:
                return 404, {}
            if method == "PATCH" and path.endswith("/pulls/101"):
                return 200, {"head": {"ref": "oma/batch-101", "repo": {"full_name": "zazesty/open-math-agents"}}}
            if method == "DELETE" and path.endswith("/git/refs/heads/oma%2Fbatch-101"):
                return 204, {}
            raise AssertionError(f"Unexpected call: {method} {path}")

        res = tidy_superseded_prs.tidy_open_prs(now=now, api_call=fake_api, sleep_seconds=0)
        self.assertEqual(res["checked_open_prs"], 5)
        self.assertEqual([c["pr"] for c in res["closed"]], [101])
        self.assertEqual(res["branches_deleted"], 1)
        self.assertEqual(res["kept_live"], 1)
        self.assertEqual(res["skipped"], 3)
        self.assertEqual(res["errors"], [])

    def test_tidy_fails_closed_on_upstream_lookup_error(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 12, 20, 0, tzinfo=dt.timezone.utc)

        def fake_api(method, path, payload=None):
            if path.startswith("/search/issues"):
                return 200, {
                    "total_count": 1, "incomplete_results": False,
                    "items": [{"number": 201, "title": "mo-9", "body": "", "created_at": "2026-12-06T08:00:00Z"}],
                }
            if path.endswith("/pulls/201/files?per_page=100"):
                return 200, [{"filename": "proofs/mo-9.lean"}]
            if "/contents/proofs/mo-9.lean" in path:
                return 503, {}
            raise AssertionError(f"Should not mutate on lookup error: {method} {path}")

        res = tidy_superseded_prs.tidy_open_prs(now=now, api_call=fake_api, sleep_seconds=0)
        self.assertEqual(res["closed"], [])
        self.assertEqual(len(res["errors"]), 1)

    def test_batch_size_clamping_supports_25_to_50(self):
        self.assertEqual(batch_submit.DEFAULT_BATCH_SIZE, 1)
        self.assertEqual(batch_submit.clamp_batch_size(0), 1)
        self.assertEqual(batch_submit.clamp_batch_size(30), 30)
        self.assertEqual(batch_submit.clamp_batch_size(99), 50)

    def test_pending_earliest_parses_exact_paths_ignores_own_and_stale(self):
        now = 1797144000
        fresh_iso = "2026-12-13T06:30:00Z"  # 10m before now (1797143400)
        stale_iso = "2026-12-13T05:00:00Z"  # 100m before now

        calls = []
        def fake_site(query):
            calls.append(query)
            return 200, {
                "asOf": fresh_iso,
                "earliest": {
                    "proofs/mo-1.lean": {"pr": 281081, "by": "pankajarm", "since": "2026-12-13T06:27:34Z"},
                    "proofs/mo-2.lean": {"pr": 281099, "by": "Zazesty", "since": "2026-12-13T06:28:00Z"},
                },
            }

        hits = submission_checks.pending_earliest(["mo-1", "mo-2", "mo-3"], fake_site, owner="zazesty", now=now)
        self.assertEqual(list(hits), ["mo-1"])
        self.assertEqual(hits["mo-1"]["pr"], 281081)
        self.assertEqual(len(calls), 1)

        # Stale asOf fails open (empty hits)
        stale_hits = submission_checks.pending_earliest(
            ["mo-1"], lambda _: (200, {"asOf": stale_iso, "earliest": {"proofs/mo-1.lean": {"pr": 99, "by": "other"}}}),
            owner="zazesty", now=now,
        )
        self.assertEqual(stale_hits, {})

        # HTTP 503 fails open
        err_hits = submission_checks.pending_earliest(["mo-1"], lambda _: (503, {}), owner="zazesty", now=now)
        self.assertEqual(err_hits, {})

        # Chunking splits >200 paths cleanly
        chunks = list(submission_checks.pending_chunks([f"proofs/mo-{i}.lean" for i in range(250)]))
        self.assertEqual([len(c) for c in chunks], [200, 50])

    def test_screen_uses_site_pending_before_github_search_and_fails_open(self):
        gh_calls = []
        def fake_gh(path):
            gh_calls.append(path)
            if "/contents/" in path:
                return 404, {}
            return 200, {"items": [], "total_count": 0, "incomplete_results": False}

        blocked = submission_checks.screen(
            ["proofs/mo-1.lean", "proofs/mo-2.lean"],
            fake_gh,
            check_pending=lambda ids: {"mo-1": {"pr": 281081, "by": "pankajarm"}},
        )
        self.assertEqual(blocked, {
            "proofs/mo-1.lean": {"reason": "competing_pr", "pr": 281081, "source": "site_pending"},
        })
        search_calls = [c for c in gh_calls if c.startswith("/search/issues")]
        self.assertEqual(len(search_calls), 1)
        self.assertNotIn("mo-1", search_calls[0])
        self.assertIn("mo-2", search_calls[0])

        # Exception in check_pending fails open to GitHub search
        blocked_fallback = submission_checks.screen(
            ["proofs/mo-2.lean"],
            fake_gh,
            check_pending=lambda ids: (_ for _ in ()).throw(RuntimeError("site down")),
        )
        self.assertEqual(blocked_fallback, {})

    def test_nightly_scout_prefilters_site_pending_before_github_search(self):
        rows = [{"id": f"mo-{i}"} for i in range(6)]
        gh_queries = []
        def fake_gh(_method, path, _token, timeout=5):
            gh_queries.append(path)
            return 200, {"items": [], "total_count": 0, "incomplete_results": False}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(nightly_scout, "candidate_pool", return_value=rows),
            patch.object(nightly_scout, "indexed_claims", return_value={}),
            patch.object(nightly_scout, "site_pending_claims", return_value={"mo-1": {"pr": 281001, "by": "xor2k"}}),
            patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
            patch.object(nightly_scout, "github", side_effect=fake_gh),
        ):
            repo = Path(directory)
            state = repo / "scout.json"
            result = nightly_scout.refill(repo, state, 1, "base", prioritize=["mo-1", "mo-2"])
        self.assertEqual(result["site_skips"], 1)
        self.assertEqual(result["priority_skips"].get("mo-1"), "competing_pr")
        self.assertEqual([r["id"] for r in result["starter"]], ["mo-2", "mo-0", "mo-3", "mo-4", "mo-5"])
        self.assertTrue(gh_queries)
        self.assertNotIn("mo-1", gh_queries[0])

    def test_three_tier_fallback_starts_primary_and_escalates_strictly_after(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "data").mkdir()
            (repo / "proofs").mkdir()
            (repo / "statements").mkdir()
            (repo / "reductions").mkdir()
            (repo / "statements" / "arxiv-2601.00001.lean").write_text("theorem main : True := by sorry\n")
            (repo / "statements" / "mo-12345.lean").write_text("theorem main : True := by sorry\n")
            (repo / "reductions" / "OpenRoot.R1.lean").write_text("def H1 : Prop := True\ndef H2 : Prop := True\n")
            (repo / "data" / "catalog.json").write_text(json.dumps({"problems": [
                {"id": "OpenRoot", "kind": "open", "difficulty": 50, "decl": "O.main", "module": "MO", "file": "FC/O.lean", "lean": "t"},
            ]}))
            state = repo / "scout.json"
            ok_gh = (200, {"items": [], "total_count": 0, "incomplete_results": False})
            with (
                patch.object(nightly_scout, "indexed_claims", return_value={}),
                patch.object(nightly_scout, "site_pending_claims", return_value={}),
                patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
                patch.object(nightly_scout, "github", return_value=ok_gh),
            ):
                # Initial run: strictly Tier 1 (only arxiv, never mo-* or open-root step)
                with patch.object(nightly_scout.time, "time", return_value=100):
                    r1 = nightly_scout.refill(repo, state, 1, "base")
                self.assertEqual(r1["tier"], 1)
                self.assertEqual([x["id"] for x in r1["starter"]], ["arxiv-2601.00001"])

                # Next refill after Tier 1 empties: auto-spills to Tier 2 (mo-*)
                with patch.object(nightly_scout.time, "time", return_value=200):
                    r2 = nightly_scout.refill(repo, state, 1, "base")
                self.assertEqual(r2["tier"], 2)
                self.assertEqual([x["id"] for x in r2["starter"]], ["mo-12345"])

                # Next refill after Tier 2 empties: auto-spills to Tier 3 (open-root steps)
                with patch.object(nightly_scout.time, "time", return_value=300):
                    r3 = nightly_scout.refill(repo, state, 1, "base")
                self.assertEqual(r3["tier"], 3)
                self.assertEqual(sorted(x["id"] for x in r3["starter"]), ["OpenRoot.R1.H1", "OpenRoot.R1.H2"])

    def test_explicit_tier_escalation_allows_mo_and_open_steps_when_primary_stalls(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "data").mkdir()
            (repo / "proofs").mkdir()
            (repo / "statements").mkdir()
            (repo / "reductions").mkdir()
            for i in range(10):
                (repo / "statements" / f"oeis-a{100000 + i}.lean").write_text("theorem main : True := by sorry\n")
            (repo / "statements" / "mo-99999.lean").write_text("theorem main : True := by sorry\n")
            (repo / "reductions" / "OpenRoot.R1.lean").write_text("def H1 : Prop := True\ndef H2 : Prop := True\n")
            (repo / "data" / "catalog.json").write_text(json.dumps({"problems": [
                {"id": "OpenRoot", "kind": "open", "difficulty": 50, "decl": "O.main", "module": "MO", "file": "FC/O.lean", "lean": "t"},
            ]}))
            state = repo / "scout.json"
            ok_gh = (200, {"items": [], "total_count": 0, "incomplete_results": False})
            with (
                patch.object(nightly_scout, "indexed_claims", return_value={}),
                patch.object(nightly_scout, "site_pending_claims", return_value={}),
                patch.object(nightly_scout.subprocess, "check_output", return_value="fixture"),
                patch.object(nightly_scout, "github", return_value=ok_gh),
            ):
                with patch.object(nightly_scout.time, "time", return_value=100):
                    r1 = nightly_scout.refill(repo, state, 2, "base")
                self.assertEqual(r1["tier"], 1)
                self.assertTrue(all(x["id"].startswith("oeis-") for x in r1["starter"]))

                # Explicit escalation to Tier 2 even while Tier 1 still has remaining oeis rows
                with patch.object(nightly_scout.time, "time", return_value=200):
                    r2 = nightly_scout.refill(repo, state, 2, "base", tier=2)
                self.assertEqual(r2["tier"], 2)
                self.assertEqual([x["id"] for x in r2["starter"]], ["mo-99999"])

                # Explicit escalation to Tier 3
                with patch.object(nightly_scout.time, "time", return_value=300):
                    r3 = nightly_scout.refill(repo, state, 2, "base", tier=3)
                self.assertEqual(r3["tier"], 3)
                self.assertEqual(sorted(x["id"] for x in r3["starter"]), ["OpenRoot.R1.H1", "OpenRoot.R1.H2"])

    def test_github_retries_get_on_429_and_never_retries_post(self):
        import io
        import urllib.error

        def make_err(code):
            return urllib.error.HTTPError("https://api.github.com/x", code, "err", {"Retry-After": "1"}, io.BytesIO(b"{}"))

        class OkResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true}'

        sleeps = []
        calls = []
        def fake_urlopen(req, timeout=20):
            calls.append(req.get_method())
            if len(calls) == 1:
                raise make_err(429)
            return OkResp()

        with patch.object(submission_checks.urllib.request, "urlopen", side_effect=fake_urlopen):
            st, data = submission_checks.github("GET", "/repos/x/y", "tok", sleep=sleeps.append)
        self.assertEqual(st, 200)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(calls, ["GET", "GET"])
        self.assertEqual(sleeps, [1.0])

        post_calls = []
        def fake_post(req, timeout=20):
            post_calls.append(req.get_method())
            raise make_err(502)

        with patch.object(submission_checks.urllib.request, "urlopen", side_effect=fake_post):
            st2, _ = submission_checks.github("POST", "/repos/x/y/pulls", "tok", {"title": "t"}, sleep=sleeps.append)
        self.assertEqual(st2, 502)
        self.assertEqual(post_calls, ["POST"])

    def test_submit_batch_reconciles_502_already_opened_pr(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "update-ref", "refs/remotes/upstream/main", "HEAD"], cwd=repo, check=True)
            drafts = repo / ".oma" / "my_drafts"
            drafts.mkdir(parents=True)
            (drafts / "mo-1.lean").write_text("theorem OMA.solution : True := trivial\n")

            gh_calls = []
            saved_sha = {}
            def fake_run(cmd, cwd, timeout=60):
                if cmd[:2] == ["gh", "auth"]:
                    return subprocess.CompletedProcess(cmd, 0, "tok\n", "")
                if cmd[:2] == ["git", "push"]:
                    saved_sha["sha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)

            def fake_github(method, path, token, payload=None):
                gh_calls.append((method, path))
                if method == "POST" and path.endswith("/pulls"):
                    return 502, {"message": "Server Error"}
                if method == "GET" and "/pulls?head=" in path:
                    return 200, [{"html_url": "https://github.com/lefttosolve2/open-math-agents/pull/999", "head": {"sha": saved_sha["sha"]}}]
                return 200, {}

            with (
                patch.object(batch_submit, "run", side_effect=fake_run),
                patch.object(batch_submit, "screen", return_value={}),
                patch.object(batch_submit, "gate_commit", return_value=None),
                patch.object(batch_submit, "github", side_effect=fake_github),
                patch.object(batch_submit.time, "sleep", return_value=None),
            ):
                res = batch_submit.submit_batch(repo, ["mo-1"], "Gemini 4 Neon")
            self.assertEqual(res["status"], "opened")
            self.assertEqual(res["url"], "https://github.com/lefttosolve2/open-math-agents/pull/999")
            self.assertEqual(sum(1 for m, p in gh_calls if m == "POST"), 1)
            self.assertFalse((drafts / "pending_prs.jsonl").exists())

    def test_launchers_sync_fork_in_preflight(self):
        tools = Path(__file__).resolve().parent
        for launcher in ("oma-nightly.sh", "oma-test-pass.sh"):
            text = (tools.parent / launcher).read_text()
            self.assertIn("gh repo sync zazesty/open-math-agents -b main", text)


if __name__ == "__main__":
    unittest.main()
