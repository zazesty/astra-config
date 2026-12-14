"""Regression tests for evidence, retries and publication in the evaluator."""
import importlib.util
import base64
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError


spec = importlib.util.spec_from_file_location("oma_eval", Path(__file__).with_name("oma-eval.py"))
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)
ISSUE = {"id": "issue:1", "number": 1, "problem": "mo-1", "proof_merges": []}
PROOF = {"id": "proof:mo-2", "problem": "mo-2", "pr_url": f"https://github.com/{evaluator.REPO}/pull/2"}
MERGED_PROOF = {**PROOF, "proof_merges": [{"pr": PROOF["pr_url"], "merged_at": "2026-12-01", "labels": []}]}
PACKET = {"statement": {"url": "https://example.org/lean", "excerpt": "Lean source"}, "source_links": []}
FINDING = {
    "problem": "mo-2",
    "title": "Missing hypothesis",
    "source_url": "https://example.org/question",
    "source_locator": "Theorem 1",
    "source_quote": "For every nonempty finite group the claimed expansion holds.",
    "lean_url": f"https://raw.githubusercontent.com/{evaluator.REPO}/{'a' * 40}/statements/mo-2.lean",
    "lean_quote": "theorem main : True := trivial",
    "evidence": "The quantified claim omits the source hypothesis described in https://example.org/question.",
}


def raw_curl_result(body, status, **headers):
    return SimpleNamespace(returncode=0, stdout="\n".join([
        body, str(status), *(headers.get(name, "") for name in evaluator.GITHUB_RESPONSE_HEADERS),
    ]))


class EvaluatorTests(unittest.TestCase):
    def setUp(self):
        missing_mirror = tempfile.TemporaryDirectory()
        self.addCleanup(missing_mirror.cleanup)
        env = patch.dict(os.environ, {"OMA_EVAL_GIT_MIRROR": str(Path(missing_mirror.name) / "missing.git")})
        env.start()
        self.addCleanup(env.stop)

    def test_limit_preserves_order_skips_duplicates_and_excludes_pending(self):
        reports = [dict(ISSUE, id=f"issue:{i}", number=i) for i in range(105)]
        lanes = {"issue": [reports[0], reports[1], *reports], "proof": [PROOF]}
        selected = evaluator.limit_reports(lanes, 100, {evaluator.candidate_key(reports[0])}, set())
        self.assertEqual(list(selected["issue"]), reports[1:101])
        self.assertFalse(selected["proof"])

    def test_queue_snapshot_expires_and_survives_failed_fetch(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(evaluator, "STATE", Path(tmp)),
              patch.object(evaluator, "fetch_queue", return_value=([ISSUE], [PROOF])) as fetch,
              patch.object(evaluator.time, "time", return_value=1000) as clock):
            self.assertEqual(evaluator.gather(), ([ISSUE], [PROOF]))
            self.assertEqual(evaluator.gather(), ([ISSUE], [PROOF]))
            fetch.assert_called_once()
            old = (Path(tmp) / "review-queue.json").read_bytes()
            clock.return_value = 2201
            fetch.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                evaluator.gather()
            self.assertEqual(old, (Path(tmp) / "review-queue.json").read_bytes())

    def test_only_prewarm_before_active_schedule(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.object(evaluator, "STATE", Path(tmp)),
              patch.object(evaluator.subprocess, "check_output", side_effect=[
                  "", "Thu 1970-01-01 01:00:00 UTC", "Thu 1970-01-01 00:10:00 UTC"]),
              patch.object(evaluator.time, "time", return_value=0),
              patch.object(evaluator, "gather", return_value=([], [])) as gather):
            evaluator.warm_queue()
            evaluator.warm_queue()
            gather.assert_not_called()
            evaluator.warm_queue()
            gather.assert_called_once()

    def test_intake_requires_matching_recent_mirror(self):
        local = SimpleNamespace(tip="a" * 40)
        with (tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)),
              patch.object(evaluator, "ProofHistory", return_value=local),
              patch.object(evaluator, "github_reads", evaluator.GitHubReads()),
              patch.object(evaluator, "fresh_proof_history") as refresh,
              patch.object(evaluator.time, "time", return_value=5000) as clock):
            path = Path(tmp) / ".local/state/oma-nightly/merged-statements.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(tip=local.tip, source="mirror", as_of=4900)))
            self.assertIs(evaluator.intake_history("fixture"), local)
            refresh.assert_not_called()
            clock.return_value = 6200
            evaluator.intake_history("fixture")
            clock.return_value = 5000
            local.tip = "b" * 40
            evaluator.intake_history("fixture")
            self.assertEqual(refresh.call_count, 2)

    def test_contents_fallback_checks_integrity_and_reuses_pin(self):
        body = b"proof"
        file = dict(content=base64.b64encode(body).decode(), sha=evaluator.git_blob_id(body))
        with (tempfile.TemporaryDirectory() as tmp, patch.object(evaluator, "STATE", Path(tmp)),
              patch.object(evaluator, "fetch_pinned_file", side_effect=evaluator.FetchPaused(20, "raw", True)),
              patch.object(evaluator, "get_json", return_value=file) as read):
            for _ in range(2):
                self.assertEqual(evaluator.pinned_content("proofs/x.lean", "a" * 40), "proof")
            read.assert_called_once()
            file["sha"] = "0" * 40
            with self.assertRaises(URLError):
                evaluator.pinned_content("proofs/x.lean", "b" * 40)

    def test_duplicate_proof_is_skipped_before_hydration_and_existing_issue_is_reviewed(self):
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True,
                               benchmark=False, model="test", effort="medium")
        review = {"id": ISSUE["id"], "disposition": "evidence_supported", "brief": "Evidence.",
                  "next_action": "evidence_added", "draft": None}
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "gather", return_value=([ISSUE], [PROOF])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "search_review_issues",
                         return_value={"incomplete_results": False, "total_count": 1}) as search,
            patch.object(evaluator, "hydrate", return_value=ISSUE.copy()) as hydrate,
            patch.object(evaluator, "evidence_packet", return_value=PACKET),
            patch.object(evaluator, "run_codex", side_effect=[
                (json.dumps({"reviews": [review]}), {}), ("Kaizen.", {}),
            ]) as codex,
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
        search.assert_called_once_with(PROOF["problem"])
        hydrate.assert_called_once_with(ISSUE)
        self.assertNotIn(PROOF["id"], codex.call_args_list[0].args[0])
        self.assertEqual(result["candidate_results"][PROOF["id"]], "existing_review")
        self.assertEqual(result["pending_proofs_with_existing_reviews"], 1)

    def test_incomplete_issue_search_does_not_clear_pending_proof(self):
        with patch.object(evaluator, "search_review_issues",
                          return_value={"incomplete_results": True, "total_count": 0}) as lookup:
            self.assertEqual(evaluator.pending_review_status("mo-2", set()), "duplicate_check_incomplete")
            self.assertEqual(evaluator.pending_review_status("mo-2", {"mo-2"}), "existing_review")
        lookup.assert_called_once_with("mo-2")

    def test_full_local_history_checks_original_and_replacement_authors(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "upstream"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
            git("remote", "add", "origin", "https://github.com/lefttosolve2/open-math-agents.git")
            (repo / "proofs").mkdir()
            path = repo / "proofs" / "mo-2.lean"
            commits = []
            for line in ("original", "replacement"):
                path.write_text(line)
                git("add", ".")
                git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", line)
                commits.insert(0, git("rev-parse", "HEAD"))
            local = evaluator.ProofHistory(repo / ".git", refresh=False)
            self.assertEqual(local.status, "ready")
            self.assertEqual(local.commits("proofs/mo-2.lean"), commits)
            self.assertEqual(local.blob(commits[1], "proofs/mo-2.lean"), "original")
            row = dict(PROOF, proof_prs=[PROOF["pr_url"]], proof_merges=[],
                       independence="verified", reporter="original-author")
            actors = [{"author": {"login": "new-author"}}, {"author": {"login": "original-author"}}]
            with (patch.object(evaluator, "proof_history", local),
                  patch.object(evaluator, "get_json", side_effect=actors) as get):
                self.assertFalse(evaluator.apply_proof_authorship(row))
            self.assertEqual([call.args[0].rsplit("/", 1)[-1] for call in get.call_args_list], commits)
            self.assertEqual(row["proof_authors"], ["new-author", "original-author"])
            cache_directory = Path(directory) / "cache"
            cached = evaluator.ProofHistory(repo / ".git", refresh=False, cache_directory=cache_directory)
            self.assertEqual(cached.commits("proofs/mo-2.lean"), commits)
            reopened = evaluator.ProofHistory(repo / ".git", refresh=False, cache_directory=cache_directory)
            with patch.object(reopened, "git", side_effect=AssertionError("cached history launched Git")):
                self.assertEqual(reopened.commits("proofs/mo-2.lean"), commits)
            (repo / "unrelated").write_text("metadata")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "unrelated")
            advanced = evaluator.ProofHistory(repo / ".git", refresh=False, cache_directory=cache_directory)
            with patch.object(advanced, "git", wraps=advanced.git) as incremental:
                self.assertEqual(advanced.commits("proofs/mo-2.lean"), commits)
            self.assertTrue(any("--full-history" in call.args for call in incremental.call_args_list))
            self.assertFalse(any("--max-count=101" in call.args for call in incremental.call_args_list))
            path.write_text("third version")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "third")
            updated = evaluator.ProofHistory(repo / ".git", refresh=False, cache_directory=cache_directory)
            self.assertEqual(updated.commits("proofs/mo-2.lean"), [git("rev-parse", "HEAD"), *commits])
            shallow = Path(directory) / "shallow.git"
            subprocess.run(["git", "clone", "-q", "--bare", "--depth=1", repo.as_uri(), str(shallow)], check=True)
            self.assertEqual(evaluator.ProofHistory(shallow, refresh=False).status, "shallow")

    def test_mirror_refresh_publishes_main_after_indexing(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

            git("init", "-q", "-b", "main")
            git("remote", "add", "origin", "https://github.com/lefttosolve2/open-math-agents.git")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.org")
            (repo / "tools").mkdir()
            checker = repo / "tools/check.sh"
            for content in ("before", "after"):
                checker.write_text(content)
                git("add", "tools/check.sh")
                git("commit", "-qm", content)
            before, after = git("rev-parse", "HEAD^", "HEAD").splitlines()
            git("checkout", "-q", "--detach", before)
            git("update-ref", "refs/heads/main", before, after)
            real_git = evaluator.ProofHistory.git

            def stage_fetch(history, *args, **kwargs):
                if args[0] == "fetch":
                    return real_git(history, "update-ref", "refs/oma/refresh", after)
                return real_git(history, *args, **kwargs)

            with patch.object(evaluator.ProofHistory, "git", stage_fetch):
                with patch.object(evaluator.ProofHistory, "index", side_effect=OSError("index interrupted")):
                    failed = evaluator.ProofHistory(repo / ".git")
                self.assertEqual(failed.status, "refresh_failed")
                self.assertEqual(git("rev-parse", "main"), before)
                ready = evaluator.ProofHistory(repo / ".git")
            self.assertEqual(ready.tip, after)
            self.assertEqual(ready.commits("tools/check.sh"), [after, before])

    def test_cold_mirror_bootstrap_installs_a_verified_staged_clone(self):
        from oma_proof_history import UPSTREAM, maintain

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "fixture"
            destination = root / "mirror" / "main.git"
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            (repo / "tools").mkdir()
            (repo / "tools/check.sh").write_text("checker\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                            "user.email=fixture@example.org", "commit", "-qm", "checker"], check=True)
            command = evaluator.ProofHistory.command

            def clone_fixture(args, network=False, timeout=10):
                if args[0] != "clone":
                    return command(args, network, timeout)
                stage = Path(args[-1])
                self.assertFalse(destination.exists())
                self.assertNotEqual(stage, destination)
                subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(stage)], check=True)
                subprocess.run(["git", "--git-dir", str(stage), "config", "remote.origin.url", UPSTREAM], check=True)
                return ""

            with patch.object(evaluator.ProofHistory, "command", side_effect=clone_fixture):
                mirror = maintain(destination)
            self.assertEqual(mirror.status, "ready")
            self.assertTrue(mirror.path_exists("tools/check.sh"))
            self.assertTrue((destination / "objects/info/commit-graphs/commit-graph-chain").is_file())

    def test_commit_author_lookup_batches_and_caches_exact_commits(self):
        first, second = "a" * 40, "b" * 40
        response = {"data": {"repository": {
            "c0": {"oid": first, "author": {"user": {"login": "Reviewer"}}},
            "c1": {"oid": second, "author": {"user": None}},
        }}}
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(evaluator, "STATE", Path(directory)),
              patch.object(evaluator, "github_reads", evaluator.GitHubReads()),
              patch.object(evaluator, "github_token", return_value="fixture"),
              patch.object(evaluator, "get_json", return_value={"author": None}),
              patch.object(evaluator, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as call):
            self.assertEqual(evaluator.commit_author_logins([first, second, first]), ["reviewer", "", "reviewer"])
            self.assertEqual(evaluator.commit_author_logins([first]), ["reviewer"])
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0].full_url, "https://api.github.com/graphql")
            self.assertIn(first, json.loads(call.call_args.args[0].data)["query"])

    def test_false_step_uses_reduction_and_checks_a_proof_present_at_merge(self):
        merge_sha = "b" * 40
        problem = "mo-2.R1.H2"
        statement = "reductions/mo-2.R1.lean"
        proof = f"proofs/{problem}.lean"
        row = dict(ISSUE, problem=problem, body="### Finding\n\nA reduction step is false.",
                   proof_prs=[], proof_merges=[{"merged_at": "2026-12-01", "merge_commit": merge_sha}],
                   independence="verified", reporter="reporter")
        local = Mock(tip="a" * 40)
        local.path_exists.side_effect = lambda path, commit=None: path == statement or commit == merge_sha
        local.commits.side_effect = lambda path: ["c" * 40] if path == statement else ["d" * 40]
        with (patch.object(evaluator, "proof_history", local),
              patch.object(evaluator, "get_json", side_effect=[
                  {"author": {"login": "step-author"}}, {"author": {"login": "reporter"}},
              ])):
            self.assertFalse(evaluator.apply_proof_authorship(row))
        self.assertEqual(row["proof_history_paths"], [statement, proof])
        self.assertEqual(row["proof_authors"], ["reporter", "step-author"])

        local.path_exists.side_effect = lambda path, commit=None: path == statement
        local.contains.return_value = False
        uncovered = dict(row, independence="verified")
        with (patch.object(evaluator, "proof_history", local),
              patch.object(evaluator, "get_json", return_value={"author": {"login": "step-author"}})):
            self.assertTrue(evaluator.apply_proof_authorship(uncovered))
        self.assertEqual(uncovered["proof_history_paths"], [statement])
        self.assertEqual(uncovered["independence"], "history_incomplete")

    def test_tally_uses_latest_exact_vote_and_marks_newer_commands(self):
        comments = [
            {"user": {"login": "a", "type": "User"}, "body": "/confirm something", "updated_at": "1"},
            {"user": {"login": "github-actions[bot]", "type": "Bot"}, "updated_at": "2",
             "body": "<!-- review-report-tally -->\n- Confirmations: 1/2"},
            {"user": {"login": "a", "type": "User"}, "body": "> /confirm\n/object.", "updated_at": "3"},
            {"user": {"login": "b", "type": "User"}, "body": "/confirm-later", "updated_at": "3"},
        ]
        result = evaluator.collect_vote_evidence(comments)
        self.assertEqual(result["commands"], [{"user": "a", "command": "object", "at": "3"}])
        self.assertEqual(result["bot_tally"]["newer_commands"], 1)
        self.assertEqual(result["bot_tally"]["counted"], 1)
        self.assertEqual(result["bot_tally"]["newer_activity"], 2)

    def test_latest_no_proof_notice_blocks_both_votes_even_with_a_local_proof(self):
        checker = evaluator.ReviewReadiness(
            evaluator.REPO, evaluator.REVIEWER, lambda _url: {"type": "User"},
            lambda path: "{}" if path.endswith(".json") else "",
            {"qualifies_via_merge_history": True},
        )
        bot = {"login": "github-actions[bot]", "type": "Bot"}
        tally = {"user": bot, "updated_at": "2026-12-12T15:00:00Z",
                 "body": "<!-- review-report-tally -->\n- Confirmations: 0/2"}
        notice = {
            "user": bot, "updated_at": "2026-12-12T20:16:46Z",
            "body": "<!-- review-report-tally -->\n**Community check of this review report**\n"
                    "`oeis-a050327` has no accepted proof on main, so there is no result to confirm yet.",
        }
        row = dict(ISSUE, body="### Finding\n\nFaithful and genuinely new", independence="verified",
                   reporter="reporter", created_at="2026-12-10T00:00:00Z", catalogued=True,
                   proof_exists_on_main=True, vote_evidence=evaluator.collect_vote_evidence([notice, tally]))
        self.assertIsNone(row["vote_evidence"]["bot_tally"])
        for vote in ("confirm", "object"):
            self.assertEqual(checker.assess(row, vote=vote)["status"], "bot_notice_pending")
        row["vote_evidence"] = evaluator.collect_vote_evidence(
            [notice, dict(tally, updated_at="2026-12-12T22:00:00Z")],
        )
        self.assertEqual(checker.assess(row, vote="confirm")["status"], "confirmable")
        self.assertEqual(checker.assess(row, vote="object")["status"], "objectionable")

    def test_vote_recheck_uses_live_issue_and_comments(self):
        issue = {
            "number": 1, "html_url": "https://github.com/example/issues/1", "title": "Report",
            "user": {"login": "reporter"}, "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-12T20:00:00Z",
            "body": f"### Problem or step id\n\nmo-1\n\n### Finding\n\n{evaluator.MISMATCH}",
            "labels": [],
        }
        candidate = evaluator.review_issue_row(issue, ["proof"])
        candidate["independence"] = "verified"
        checker = evaluator.ReviewReadiness(
            evaluator.REPO, evaluator.REVIEWER, lambda _url: {"type": "User"},
            lambda path: "{}" if path.endswith(".json") else "",
            {"qualifies_via_merge_history": True},
        )
        with patch.object(evaluator, "get_json", side_effect=[issue, []]):
            self.assertEqual(evaluator.recheck_vote(candidate, "object", checker), "objectionable")
        with patch.object(evaluator, "get_json", return_value={**issue, "labels": [{"name": "review-hold"}]}):
            self.assertEqual(evaluator.recheck_vote(candidate, "confirm", checker), "held")
        with patch.object(evaluator, "get_json", side_effect=[{**issue, "updated_at": "changed"}, []]):
            self.assertEqual(evaluator.recheck_vote(candidate, "confirm", checker), "issue_changed")
        with patch.object(evaluator, "get_json", side_effect=HTTPError("", 429, "", {}, None)):
            self.assertEqual(evaluator.recheck_vote(candidate, "object", checker), "vote_recheck_unavailable")

    def test_readiness_uses_lighter_objection_rule_and_ignores_reporter_vote(self):
        now = dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc)
        account = {"type": "User", "created_at": "2024-01-01T00:00:00Z"}
        def load(url):
            if "/users/" in url:
                return account
            if "/collaborators/" in url:
                return {"permission": "read"}
            if "author%3Aobjector" in url:
                return {"items": [{"pull_request": {"merged_at": "2026-12-01T00:00:00Z"}}],
                        "total_count": 1, "incomplete_results": False}
            raise AssertionError(url)
        checker = evaluator.ReviewReadiness(
            evaluator.REPO, evaluator.REVIEWER, load,
            lambda path: "{}" if path.endswith(".json") else "trusted\n",
            {"qualifies_via_merge_history": True}, now=now,
        )
        row = dict(ISSUE, body=f"### Finding\n\n{evaluator.MISMATCH}", independence="verified",
                   reporter="reporter", created_at="2026-12-10T00:00:00Z", catalogued=True)
        row["vote_evidence"] = evaluator.collect_vote_evidence([
            {"body": "/confirm", "user": {"login": "reporter", "type": "User"}},
            {"body": "/confirm", "user": {"login": "trusted", "type": "User"}},
            {"body": "/object", "user": {"login": "objector", "type": "User"}},
        ])
        blocked = checker.assess(row)
        self.assertEqual(blocked["status"], "objected")
        self.assertEqual(blocked["confirmations"], ["trusted"])
        self.assertFalse(checker.eligible("objector", strict=True))
        row["vote_evidence"]["commands"][-1]["command"] = "confirm"
        self.assertEqual(checker.assess(row)["status"], "confirmable")

    def test_readiness_routes_novelty_and_maintainer_cases(self):
        now = dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc)
        checker = evaluator.ReviewReadiness(
            evaluator.REPO, evaluator.REVIEWER, lambda url: {"type": "User"},
            lambda path: '{"known":{"mo-3":{}}}' if path.endswith(".json") else "first\nsecond\n",
            {"qualifies_via_merge_history": True}, now=now,
        )
        row = dict(ISSUE, body="### Finding\n\nFaithful and genuinely new", independence="verified",
                   reporter="reporter", created_at="2026-12-10T00:00:00Z", catalogued=True,
                   proof_exists_on_main=True, proof_authors=["first"])
        row["vote_evidence"] = evaluator.collect_vote_evidence([
            {"body": "/confirm", "user": {"login": "first", "type": "User"}},
            {"body": "/confirm", "user": {"login": "second", "type": "User"}},
            {"body": "/confirm", "user": {"login": evaluator.REVIEWER, "type": "User"}},
        ])
        novelty = checker.assess(row)
        self.assertEqual(novelty["status"], "awaiting_maintainer_signoff")
        self.assertNotIn("first", novelty["confirmations"])
        self.assertEqual(checker.assess({**row, "created_at": "2026-12-10T23:00:00Z"}
                                         )["status"], "waiting_minimum_age")
        self.assertEqual(checker.assess({**row, "problem": "mo-3"})["reason"], "existing_maintainer_finding")
        self.assertEqual(checker.assess({**row, "body": "### Finding\n\nFalse reduction step"})["reason"],
                         "false_step")
        self.assertEqual(checker.assess({**row, "labels": ["review-hold"]})["status"], "held")

    def test_readiness_blocks_an_unresolved_objection(self):
        checker = evaluator.ReviewReadiness(
            evaluator.REPO, evaluator.REVIEWER, lambda url: {"type": "User", "created_at": "2024-01-01T00:00:00Z"},
            lambda path: "{}" if path.endswith(".json") else "",
            {"qualifies_via_merge_history": True},
        )
        row = dict(ISSUE, body=f"### Finding\n\n{evaluator.MISMATCH}", independence="verified",
                   reporter="reporter", created_at="2026-12-10T00:00:00Z", catalogued=True)
        row["vote_evidence"] = {"commands": [{"user": "unknown", "command": "object"}], "bot_tally": None}
        self.assertEqual(checker.assess(row)["status"], "objection_eligibility_unknown")

    def test_parallel_batches_checkpoint_distinct_review_results(self):
        other_issue = dict(ISSUE, id="issue:3", number=3)
        barrier = threading.Barrier(2)
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=2, batch_size=1,
                               benchmark=False, model="test", effort="medium")

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            barrier.wait(timeout=5)
            identifier = ISSUE["id"] if '"id": "issue:1"' in prompt else other_issue["id"]
            return json.dumps({"reviews": [dict(id=identifier, disposition="evidence_supported",
                                                draft=None, next_action="human_action_needed",
                                                recommended_vote="confirm",
                                                brief="Evidence.")]}), {}

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(evaluator, "STATE", Path(directory)),
              patch.object(evaluator, "gather", return_value=([ISSUE, other_issue], [])),
              patch.object(evaluator, "reviewer_evidence", return_value={}),
              patch.object(evaluator, "hydrate", side_effect=lambda row: dict(row, independence="verified")),
              patch.object(evaluator.ReviewReadiness, "assess", side_effect=lambda row: {
                  "status": "confirmable" if row["id"] == ISSUE["id"] else "objected",
              }),
              patch.object(evaluator, "recheck_vote", return_value="confirmable"),
              patch.object(evaluator, "evidence_packet", return_value=PACKET),
              patch.object(evaluator, "run_codex", side_effect=codex)):
            evaluator.run_review(args)
            results = json.loads((Path(directory) / "metrics.jsonl").read_text())
        self.assertEqual(results["authorship_verified"], 2)
        self.assertEqual(results["actionable"], {"human_review": 1})
        self.assertEqual(results["review_readiness"][other_issue["id"]]["status"], "objected")
        self.assertEqual(results["failures"], [])

    def test_github_reads_revalidate_and_serve_cache_during_cooldown(self):
        headers = Message()
        headers["ETag"] = '"original"'
        response = MagicMock()
        response.__enter__.return_value = SimpleNamespace(
            status=200, headers=headers, read=lambda: b'{"example": true}'
        )
        unchanged = HTTPError("", 304, "", Message(), None)
        throttle = HTTPError("", 429, "", Message(), io.BytesIO(b""))
        url = f"{evaluator.API}/pulls/2"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "github_token", return_value="fake"),
            patch.object(evaluator, "urlopen", side_effect=[response, unchanged, throttle]) as request,
        ):
            evaluator.GitHubReads().fetch(url, None)
            client = evaluator.GitHubReads()
            self.assertEqual(json.loads(client.fetch(url, None)), {"example": True})
            self.assertEqual(request.call_args.args[0].get_header("If-none-match"), '"original"')
            with self.assertRaises(HTTPError):
                client.fetch(f"{evaluator.API}/pulls/3", None)
            self.assertEqual(client.fetch(url, None), '{"example": true}')
            with self.assertRaises(evaluator.FetchPaused):
                client.fetch(f"{evaluator.API}/pulls/4", None)
            self.assertEqual(request.call_count, 3)

    def test_history_outage_preserves_pinned_evidence_for_local_review(self):
        canonical = PROOF["pr_url"]
        proof = dict(PROOF, pr_url=f"{canonical}#proofs/file.lean", proof_prs=[canonical, f"{canonical}#files"])
        pr = {"user": {"login": "someone-else"}, "merged_at": "2026-12-01", "merge_commit_sha": "a" * 40}
        with patch.object(evaluator, "get_json", side_effect=[pr, HTTPError("", 500, "", {}, None)]) as read:
            hydrated = evaluator.hydrate(proof)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(hydrated["proof_merges"][0]["pr"], canonical)
        self.assertEqual(hydrated["independence"], "history_unavailable")

    def test_partial_review_keeps_valid_candidate(self):
        good = dict(id=ISSUE["id"], disposition="evidence_supported", next_action="evidence_added",
                    brief="Evidence.", draft=None)
        bad = dict(id=PROOF["id"], disposition="new_mismatch", draft=None)
        output = json.dumps({"reviews": [good, bad]})
        self.assertEqual(evaluator.parse_reviews(output, [ISSUE, PROOF], allow_partial=True),
                         {ISSUE["id"]: good})

    def test_pinned_file_uses_bounded_ipv4_request_and_preserves_http_status(self):
        url = FINDING["lean_url"]
        with patch.object(evaluator.subprocess, "run",
                          return_value=raw_curl_result("theorem main : True := trivial\n", 200)) as run:
            self.assertEqual(evaluator.fetch_pinned_file(url), "theorem main : True := trivial\n")
            self.assertIn("--ipv4", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["timeout"], 12)
        with patch.object(evaluator.subprocess, "run", return_value=raw_curl_result("404: Not Found", 404)):
            with self.assertRaises(HTTPError) as error:
                evaluator.fetch_pinned_file(url)
            self.assertEqual(error.exception.code, 404)

    def test_raw_throttle_keeps_retry_header_and_does_not_pause_rest(self):
        client = evaluator.GitHubReads()
        ok = MagicMock()
        ok.__enter__.return_value = SimpleNamespace(status=200, headers=Message(), read=lambda: b"{}")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "github_reads", client),
            patch.object(evaluator, "github_token", return_value="fake"),
            patch.object(evaluator.time, "monotonic", return_value=10),
            patch.object(evaluator, "urlopen", return_value=ok),
            patch.object(evaluator.subprocess, "run",
                         return_value=raw_curl_result("throttled", 429, **{"Retry-After": "23"})) as curl,
        ):
            with self.assertRaises(HTTPError) as error:
                evaluator.fetch_pinned_file(FINDING["lean_url"])
            self.assertEqual(error.exception.headers["Retry-After"], "23")
            self.assertEqual(evaluator.rate_limit_delay(error.exception), 23)
            with self.assertRaises(evaluator.FetchPaused) as paused:
                evaluator.fetch_pinned_file(FINDING["lean_url"])
            self.assertEqual(paused.exception.until, 33)
            self.assertEqual(client.fetch(f"{evaluator.API}/issues/1", None), "{}")
            self.assertEqual(client.fetch("https://api.github.com/search/issues?q=test", None), "{}")
            self.assertEqual(client.counts["rate_limit raw"], 1)
            curl.assert_called_once()

    def test_attempted_report_is_reconciled_by_exact_marker(self):
        entry = {"status": "attempted"}
        issue = {"body": "<!-- oma-eval:mo-2 -->", "html_url": "https://example.org/issue",
                 "labels": [{"name": evaluator.REVIEW_LABEL}]}
        with patch.object(evaluator, "get_json", return_value={"incomplete_results": False, "items": [issue]}):
            self.assertEqual(evaluator.reconcile_publication("mo-2", entry)["status"], "filed")
            self.assertEqual(evaluator.reconcile_publication("mo-20", entry), entry)

    def test_headerless_rate_limit_requires_cooldown(self):
        headers = Message()
        self.assertEqual(evaluator.rate_limit_delay(HTTPError("", 429, "", headers, None)), 60)
        headers["Retry-After"] = "23"
        self.assertEqual(evaluator.rate_limit_delay(HTTPError("", 403, "", headers, None)), 23)
        self.assertIsNone(evaluator.rate_limit_delay(HTTPError("", 403, "", Message(), None)))

    def test_missing_merge_uses_targeted_statement_history(self):
        with (
            patch.object(evaluator, "get_json", return_value=[{"sha": "a" * 40}]) as lookup,
            patch.object(evaluator, "pinned_excerpt", return_value=PACKET["statement"]) as excerpt,
        ):
            packet = evaluator.evidence_packet(ISSUE)
        lookup.assert_called_once_with(f"{evaluator.API}/commits?path=statements%2Fmo-1.lean&sha=main&per_page=1")
        excerpt.assert_called_once_with("statements/mo-1.lean", "a" * 40, 4200)
        self.assertEqual(packet["statement"], {**PACKET["statement"], "provenance": "main_statement_history"})

    def test_missing_lean_is_deferred_and_transient_fetch_is_retried(self):
        missing = dict(ISSUE, id="issue:2", number=2)
        outage = HTTPError("", 500, "", Message(), None)
        review = dict(id=ISSUE["id"], disposition="evidence_supported", brief="Evidence.", draft=None)
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True,
                               benchmark=False, model="test", effort="medium")
        clock = [0]

        def sleep(seconds):
            clock[0] += seconds

        def hydrate(row):
            if row["id"] == ISSUE["id"] and clock[0] == 0:
                raise outage
            return row.copy()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(evaluator.time, "sleep", side_effect=sleep),
            patch.object(evaluator, "gather", return_value=([ISSUE, missing], [])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=hydrate),
            patch.object(evaluator, "evidence_packet",
                         side_effect=lambda row: PACKET if row["id"] == ISSUE["id"] else {}),
            patch.object(evaluator, "run_codex", side_effect=[(json.dumps([review]), {}), ("Kaizen.", {})]) as codex,
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
        self.assertEqual(codex.call_count, 2)
        self.assertNotIn("issue:2", codex.call_args_list[0].args[0])
        self.assertEqual(result["retries"], {"issue:1": "reviewed"})
        self.assertEqual(result["missing_lean_deferred"], 1)
        self.assertEqual(result["substantive"], 1)
        self.assertEqual(result["failures"], [])

    def test_unverified_authorship_cannot_queue_model_draft_for_publication(self):
        review = dict(id=PROOF["id"], disposition="new_mismatch", brief="Mismatch.",
                      draft=FINDING, next_action="human_action_needed")
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True,
                               benchmark=False, model="test", effort="medium")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "gather", return_value=([], [PROOF])),
            patch.object(evaluator, "pending_review_status", return_value=None),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", return_value=dict(PROOF, independence="history_unavailable")),
            patch.object(evaluator, "evidence_packet", return_value=PACKET),
            patch.object(evaluator, "run_codex", side_effect=[
                (json.dumps({"reviews": [review]}), {}), ("Kaizen.", {}),
            ]),
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
            self.assertFalse((Path(directory) / "pending-publication.json").exists())
        self.assertEqual(result["next_actions"], {"waiting_on_upstream": 1})
        self.assertEqual(result["candidate_results"][PROOF["id"]], "needs_evidence")
        self.assertEqual(result["reviews_pending_independence"], 1)

    def test_ready_packet_is_reviewed_before_rate_limit_sleep(self):
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True,
                               benchmark=False, model="test", effort="medium")
        clock, review_times = [0], []

        def hydrate(row):
            if row == PROOF and clock[0] == 0:
                raise HTTPError("", 429, "", Message(), None)
            return row.copy()

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            review_times.append(clock[0])
            identifier = ISSUE["id"] if clock[0] == 0 else PROOF["id"]
            return json.dumps({"reviews": [{
                "id": identifier, "disposition": "already_covered", "draft": None,
                "next_action": "none", "brief": "Reviewed.",
            }]}), {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(evaluator.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)),
            patch.object(evaluator, "gather", return_value=([ISSUE], [PROOF])),
            patch.object(evaluator, "pending_review_status", return_value=None),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=hydrate),
            patch.object(evaluator, "evidence_packet", return_value=PACKET),
            patch.object(evaluator, "run_codex", side_effect=codex),
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
        self.assertEqual(review_times, [0, 60])
        self.assertEqual(result["cooldown_idle_seconds"], 60)
        self.assertEqual(result["reviewed"], 2)

    def test_retries_authorship_without_repeating_math_only_for_unchanged_evidence(self):
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=1, batch_size=1,
                               benchmark=False, model="test", effort="medium")
        review = dict(id=ISSUE["id"], disposition="evidence_supported", draft=None,
                      next_action="waiting_on_upstream", brief="Saved mathematical evidence.")
        for change in (None, "new proof", "edited issue"):
            with self.subTest(change=change):
                independence = "history_incomplete"
                issue = dict(ISSUE, updated_at="first")
                mirror = Mock(status="ready", tip="a" * 40)
                mirror.path_object.return_value = "b" * 40

                def hydrate(row):
                    return dict(row, independence=independence)

                def codex(*_args, schema=None):
                    if schema is None:
                        return "Kaizen.", {}
                    return json.dumps({"reviews": [review]}), {}

                with (
                    tempfile.TemporaryDirectory() as directory,
                    patch.object(evaluator, "STATE", Path(directory)),
                    patch.object(evaluator, "fresh_proof_history", return_value=mirror),
                    patch.object(evaluator, "gather", return_value=([issue], [])),
                    patch.object(evaluator, "reviewer_evidence", return_value={}),
                    patch.object(evaluator, "hydrate", side_effect=hydrate),
                    patch.object(evaluator, "evidence_packet", return_value=PACKET),
                    patch.object(evaluator.ReviewReadiness, "assess", return_value={"status": "confirmable"}),
                    patch.object(evaluator, "run_codex", side_effect=codex) as model,
                ):
                    evaluator.run_review(args)
                    self.assertEqual(model.call_count, 2)
                    path = Path(directory)
                    self.assertIn(issue["id"], json.loads((path / "pending-authorship.json").read_text()))

                    model.reset_mock()
                    evaluator.run_review(args)
                    pending = json.loads((path / "metrics.jsonl").read_text().splitlines()[-1])
                    self.assertEqual(pending["authorship_waiting_without_model"], 1)
                    model.assert_not_called()

                    independence = "verified"
                    if change == "new proof":
                        mirror.path_object.return_value = "c" * 40
                    if change == "edited issue":
                        issue["updated_at"] = "second"
                    evaluator.run_review(args)
                    result = json.loads((path / "metrics.jsonl").read_text().splitlines()[-1])
                    self.assertEqual(json.loads((path / "pending-authorship.json").read_text()), {})
                    if change is None:
                        model.assert_not_called()
                        self.assertEqual(result["authorship_reused"], 1)
                        self.assertEqual(result["model_reviewed"], 0)
                        self.assertEqual(result["actionable"], {"authorship_review": 1})
                        queue = (path / "action-queue.md").read_text()
                        self.assertIn("Saved mathematical evidence.", queue)
                        self.assertNotIn("\n/confirm ", queue)
                    else:
                        self.assertEqual(model.call_count, 2)
                        self.assertEqual(result["authorship_reused"], 0)
                        self.assertEqual(result["model_reviewed"], 1)

    def test_raw_throttle_leaves_other_issue_packets_runnable(self):
        other = dict(ISSUE, id="issue:2", number=2)
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=1, batch_size=1,
                               benchmark=False, model="test", effort="medium")
        clock, reviewed = [0], []

        def evidence(row):
            if row["id"] == ISSUE["id"] and clock[0] == 0:
                evaluator.fetch_pinned_file(FINDING["lean_url"])
            return PACKET

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            identifier = json.loads(prompt.split("Candidate data:\n", 1)[1])["candidates"][0]["id"]
            reviewed.append((identifier, clock[0]))
            return json.dumps({"reviews": [dict(id=identifier, disposition="already_covered",
                                                draft=None, next_action="none", brief="Reviewed.")]}), {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(evaluator.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)),
            patch.object(evaluator, "gather", return_value=([ISSUE, other], [])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=dict),
            patch.object(evaluator, "evidence_packet", side_effect=evidence),
            patch.object(evaluator, "run_codex", side_effect=codex),
            patch.object(evaluator.subprocess, "run",
                         return_value=raw_curl_result("throttled", 429, **{"Retry-After": "23"})),
        ):
            evaluator.run_review(args)
            result = json.loads((Path(directory) / "metrics.jsonl").read_text())
        self.assertEqual(reviewed, [(other["id"], 0), (ISSUE["id"], 23)])
        self.assertEqual(result["retries"], {ISSUE["id"]: "reviewed"})
        self.assertEqual(result["rate_limits"], [
            {"id": ISSUE["id"], "stage": "evidence", "seconds": 23, "bucket": "raw", "endpoint": "raw"},
        ])

    def test_prefetches_while_all_model_workers_are_busy(self):
        other = dict(ISSUE, id="issue:2", number=2)
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=1, batch_size=1,
                               benchmark=False, model="test", effort="medium")
        prefetched = threading.Event()
        reviewed = []

        def evidence(row):
            if row["id"] == other["id"]:
                prefetched.set()
            return PACKET

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            identifier = json.loads(prompt.split("Candidate data:\n", 1)[1])["candidates"][0]["id"]
            if identifier == ISSUE["id"]:
                self.assertTrue(prefetched.wait(timeout=2))
            reviewed.append(identifier)
            return json.dumps({"reviews": [dict(id=identifier, disposition="already_covered",
                                                draft=None, next_action="none", brief="Reviewed.")]}), {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "gather", return_value=([ISSUE, other], [])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=dict),
            patch.object(evaluator, "evidence_packet", side_effect=evidence),
            patch.object(evaluator, "run_codex", side_effect=codex),
        ):
            evaluator.run_review(args)
        self.assertEqual(reviewed, [ISSUE["id"], other["id"]])

    def test_verifier_sees_leads_from_all_batches(self):
        leads = [(dict(PROOF, problem=f"mo-{i}"), dict(FINDING, title=f"Lead {i}")) for i in range(7)]
        def verify_chunk(prompt, *_args, **_kwargs):
            chunk = json.loads(prompt.splitlines()[-1])
            outcomes = [{"problem": item["problem"], "reason": "Already covered."} for item in chunk]
            return json.dumps({"findings": outcomes}), {}
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "github_token", return_value="test-token"),
            patch.object(evaluator, "run_codex", side_effect=verify_chunk) as codex,
        ):
            results = evaluator.publish_findings(leads, Path(directory), "test", "medium",
                                                  evaluator.time.monotonic() + 360)
        prompts = "\n".join(call.args[0] for call in codex.call_args_list)
        self.assertEqual(codex.call_count, 4)
        self.assertIn("Lead 0", prompts)
        self.assertIn("Lead 6", prompts)
        self.assertEqual(len(results), 7)

    def test_receipt_only_report_stays_in_manual_review_without_model_verification(self):
        receipt = {**PROOF, "pr_url": "https://lefttosolve.com/r/123#proofs/mo-2.lean"}
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(evaluator, "STATE", Path(directory)),
              patch.object(evaluator, "run_codex") as codex):
            results = evaluator.publish_findings([(receipt, FINDING)], Path(directory), "test", "medium",
                                                  evaluator.time.monotonic() + 360)
        self.assertEqual(results, [{"problem": "mo-2", "status": "manual_review_no_pull_request"}])
        codex.assert_not_called()

    def test_failed_issue_creation_is_not_retried_blindly(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "hydrate", return_value=MERGED_PROOF),
            patch.object(evaluator, "get_json", side_effect=[
                {"content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs"},
                {"incomplete_results": False, "total_count": 0},
                {"login": evaluator.REVIEWER},
                {"permissions": {"push": True}},
            ]),
            patch.object(evaluator, "fetch_pinned_file", return_value=FINDING["lean_quote"]) as pinned,
            patch.object(evaluator, "fetch", side_effect=[
                TimeoutError("create result unknown"),
            ]) as fetch,
        ):
            ledger = Path(directory) / "publication.json"
            with self.assertRaises(TimeoutError):
                evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, {})
            posted = json.loads(ledger.read_text())
            self.assertEqual(posted["mo-2"]["status"], "attempted")
            self.assertIsNone(evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, posted))
            pinned.assert_called_once_with(FINDING["lean_url"])
            self.assertEqual(fetch.call_count, 1)

    def test_filing_requires_permission_and_label_confirmation(self):
        for push, labels, status in (
            (False, [], "review_label_permission_missing"),
            (True, [], "created_without_review_label"),
            (True, [{"name": evaluator.REVIEW_LABEL}], "filed"),
        ):
            with (
                self.subTest(push=push, labels=labels),
                tempfile.TemporaryDirectory() as directory,
                patch.object(evaluator, "hydrate", return_value=MERGED_PROOF),
                patch.object(evaluator, "get_json", side_effect=[
                    {"content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs"},
                    {"incomplete_results": False, "total_count": 0},
                    {"login": evaluator.REVIEWER},
                    {"permissions": {"push": push}},
                ]),
                patch.object(evaluator, "fetch_pinned_file", return_value=FINDING["lean_quote"]) as pinned,
                patch.object(evaluator, "fetch", return_value=json.dumps(
                    {"html_url": "https://example.org/issue", "labels": labels}
                )) as fetch,
            ):
                ledger = Path(directory) / "publication.json"
                result = evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, {})
                self.assertEqual(result["status"], status)
                pinned.assert_called_once_with(FINDING["lean_url"])
                self.assertEqual(fetch.call_count, 1 if push else 0)
                self.assertEqual(ledger.exists(), push)
                if push:
                    self.assertEqual(json.loads(ledger.read_text())["mo-2"]["label_confirmed"], bool(labels))
                else:
                    self.assertEqual(result["verified_draft"], FINDING)

    def test_filing_blocks_without_located_source_quote_or_with_live_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "publication.json"
            held = {**MERGED_PROOF, "proof_merges": [
                {**MERGED_PROOF["proof_merges"][0], "labels": ["review-hold"]},
            ]}
            with (
                patch.object(evaluator, "hydrate", return_value=held),
                patch.object(evaluator, "get_json", return_value={
                    "content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs",
                }) as get,
                patch.object(evaluator, "fetch_pinned_file", return_value=FINDING["lean_quote"]) as pinned,
            ):
                invalid = evaluator.publish_finding({**FINDING, "source_quote": ""}, {"mo-2": PROOF}, ledger, {})
                blocked = evaluator.publish_finding(FINDING, {"mo-2": PROOF}, ledger, {})
                self.assertEqual(invalid["status"], "verifier_evidence_rejected")
                self.assertEqual(blocked["status"], "upstream_review_hold")
                pinned.assert_called_once_with(FINDING["lean_url"])
                self.assertEqual(get.call_count, 1)
            self.assertFalse(ledger.exists())

    def test_filing_accepts_reduction_statement_path_via_ipv4_fetch(self):
        step_problem = "mo-2.R1.H1"
        step_proof = {**PROOF, "id": f"proof:{step_problem}", "problem": step_problem}
        step_merged = {**step_proof, "proof_merges": [{"pr": PROOF["pr_url"], "merged_at": "2026-12-01", "labels": []}]}
        step_finding = {
            **FINDING,
            "problem": step_problem,
            "lean_url": f"https://raw.githubusercontent.com/{evaluator.REPO}/{'a' * 40}/reductions/mo-2.R1.lean",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "hydrate", return_value=step_merged),
            patch.object(evaluator, "get_json", side_effect=[
                {"content": "dGhlb3JlbSBtYWluIDogVHJ1ZSA6PSB0cml2aWFs"},
                {"incomplete_results": False, "total_count": 0},
                {"login": evaluator.REVIEWER},
                {"permissions": {"push": False}},
            ]),
            patch.object(evaluator, "fetch_pinned_file", return_value=FINDING["lean_quote"]) as pinned,
        ):
            result = evaluator.publish_finding(step_finding, {step_problem: step_proof}, Path(directory) / "pub.json", {})
        self.assertEqual(result["status"], "review_label_permission_missing")
        pinned.assert_called_once_with(step_finding["lean_url"])

    def test_search_cooldown_does_not_pause_core_and_commits_are_immutable(self):
        commit_url = f"{evaluator.API}/commits/{'b' * 40}"
        search_url = "https://api.github.com/search/issues?q=test"
        core_url = f"{evaluator.API}/pulls/9"
        ok_commit = MagicMock()
        ok_commit.__enter__.return_value = SimpleNamespace(
            status=200, headers=Message(), read=lambda: b'{"author": {"login": "alice"}}'
        )
        ok_core = MagicMock()
        ok_core.__enter__.return_value = SimpleNamespace(
            status=200, headers=Message(), read=lambda: b'{"number": 9}'
        )
        throttle = HTTPError("", 429, "", Message(), io.BytesIO(b""))
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "github_token", return_value="fake"),
            patch.object(evaluator, "urlopen", side_effect=[ok_commit, throttle, ok_core]) as req,
        ):
            evaluator.GitHubReads().fetch(commit_url, None)
            client = evaluator.GitHubReads()
            # Second client hits immutable disk cache for /commits/:sha without network call
            self.assertEqual(json.loads(client.fetch(commit_url, None))["author"]["login"], "alice")
            # Search 429 pauses search bucket only, not core REST
            with self.assertRaises(HTTPError):
                client.fetch(search_url, None)
            with self.assertRaises(evaluator.FetchPaused):
                client.fetch(search_url + "2", None)
            self.assertEqual(json.loads(client.fetch(core_url, None))["number"], 9)
            self.assertEqual(req.call_count, 3)

    def test_pinned_evidence_reuses_verified_blob_across_revisions(self):
        proof = b"import Mathlib\ntheorem solution : True := trivial\n"
        oid = evaluator.git_blob_id(proof)
        response = MagicMock()
        response.__enter__.return_value = SimpleNamespace(status=200, headers=Message(), read=lambda: json.dumps({
            "content": base64.b64encode(proof).decode(),
        }).encode())
        mirror = SimpleNamespace(tip="a" * 40, blob=lambda *_: None,
                                 path_object=lambda path, _: oid if path.startswith("proofs/") else "")
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(evaluator, "STATE", Path(directory)),
              patch.object(evaluator, "proof_history", mirror),
              patch.object(evaluator, "github_reads", evaluator.GitHubReads()),
              patch.object(evaluator, "github_token", return_value="fake"),
              patch.object(evaluator, "urlopen", return_value=response) as fetch,
              patch.object(evaluator, "fetch_pinned_file") as raw):
            self.assertEqual(evaluator.pinned_content("proofs/mo-2.lean", mirror.tip), proof.decode())
            with patch.object(evaluator, "github_reads", evaluator.GitHubReads()):
                self.assertEqual(evaluator.pinned_content("proofs/mo-2.lean", "b" * 40), proof.decode())
            self.assertIsNone(evaluator.pinned_content("statements/mo-2.lean", mirror.tip))
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.args[0].full_url, f"{evaluator.API}/git/blobs/{oid}")
            raw.assert_not_called()
            with patch.object(evaluator, "get_json", return_value={"content": "d3Jvbmc="}):
                with self.assertRaises(URLError):
                    evaluator.pinned_content("proofs/mo-2.lean", mirror.tip)

    def test_completion_uses_current_invocation_and_compares_previous_run(self):
        previous = {"reviewed": 18, "elapsed_seconds": 3169}
        current = {
            "invocation": "test-rerun", "reviewed": 20, "elapsed_seconds": 3114,
            "substantive": 8, "failures": [], "batch_usage": [], "rate_limits": [],
            "candidate_results": {}, "publication": [{"status": "review_label_permission_missing"}],
        }
        sender = Mock(return_value=(True, "test"))
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "metrics.jsonl").write_text(json.dumps(previous) + "\n" + json.dumps(current) + "\n")
            service_start = str(int((evaluator.time.monotonic() - 60) * 1_000_000))
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "check_output", return_value=service_start),
                patch.dict(sys.modules, {"budget_bot.photon_asks": SimpleNamespace(send_photon_text=sender)}),
                patch.dict(os.environ, {"INVOCATION_ID": "test-rerun", "SERVICE_RESULT": "success"}),
            ):
                evaluator.notify_completion()
                evaluator.notify_completion()
            self.assertEqual((state / "last-photon-invocation").read_text(), "test-rerun")
        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertIn("20 reviewed", message)
        self.assertIn("Previous run: 18 reviews", message)
        self.assertIn("0 label-confirmed filings", message)
        self.assertIn("review label permission missing", message)

    def test_issue_lane_drains_first_and_writes_action_queue(self):
        issue1 = dict(ISSUE, id="issue:1", number=1, url="https://github.com/example/1", title="First")
        issue2 = dict(ISSUE, id="issue:2", number=2, url="https://github.com/example/2", title="Second")
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=1, batch_size=2,
                               benchmark=False, model="test", effort="medium")
        seen_order = []

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            payload = json.loads(prompt.split("Candidate data:\n", 1)[1])
            ids = [c["id"] for c in payload["candidates"]]
            seen_order.append(ids)
            return json.dumps({"reviews": [
                {"id": cid, "disposition": "evidence_supported", "next_action": "human_action_needed",
                 "recommended_vote": "object" if cid == "issue:2" else ("confirm" if cid.startswith("issue:") else "none"),
                 "brief": f"Verified {cid}.", "draft": None}
                for cid in ids
            ]}), {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "gather", return_value=([issue1, issue2], [PROOF])),
            patch.object(evaluator, "pending_review_status", return_value=None),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=lambda row: dict(row, independence="verified")),
            patch.object(evaluator.ReviewReadiness, "assess", return_value={"status": "confirmable"}),
            patch.object(evaluator, "recheck_vote", side_effect=["confirmable", "objectionable"]),
            patch.object(evaluator, "evidence_packet", return_value=PACKET),
            patch.object(evaluator, "run_codex", side_effect=codex),
        ):
            evaluator.run_review(args)
            action_queue = (Path(directory) / "action-queue.md").read_text()
        self.assertEqual(seen_order, [["issue:1", "issue:2"], [PROOF["id"]]])
        self.assertIn("Confirmable: **1** · Objectionable: **1**", action_queue)
        self.assertIn("/confirm Verified against pinned Lean source", action_queue)
        self.assertIn("/object Independent check contradicts the report's claim", action_queue)
        form_url = evaluator.review_report_form_url(FINDING, 42)
        self.assertIn("template=review-report.yml", form_url)
        self.assertIn("pr=%2342", form_url)

    def test_hold_or_missing_vote_never_produces_a_command(self):
        reports = [dict(ISSUE, id=f"issue:{number}", number=number) for number in range(1, 5)]
        recommendations = {
            "issue:1": ("waiting_on_upstream", "confirm"),
            "issue:2": ("human_action_needed", None),
            "issue:3": ("human_action_needed", "object"),
            "issue:4": ("human_action_needed", "confirm"),
        }
        args = SimpleNamespace(seconds=600, queue_only=False, no_publish=True, workers=1, batch_size=4,
                               benchmark=False, model="test", effort="medium")

        def codex(prompt, *_args, schema=None):
            if schema is None:
                return "Kaizen.", {}
            return json.dumps({"reviews": [
                {"id": cid, "disposition": "evidence_supported", "next_action": action,
                 "recommended_vote": vote, "brief": "Review /object evidence.", "draft": None}
                for cid, (action, vote) in recommendations.items()
            ]}), {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator, "gather", return_value=(reports, [])),
            patch.object(evaluator, "reviewer_evidence", return_value={}),
            patch.object(evaluator, "hydrate", side_effect=lambda row: dict(row, independence="verified")),
            patch.object(evaluator.ReviewReadiness, "assess", return_value={"status": "confirmable"}),
            patch.object(evaluator, "recheck_vote", side_effect=["bot_notice_pending", "confirmable"]) as check,
            patch.object(evaluator, "evidence_packet", return_value=PACKET),
            patch.object(evaluator, "run_codex", side_effect=codex),
        ):
            evaluator.run_review(args)
            state = Path(directory)
            summary = json.loads((state / "metrics.jsonl").read_text())
            queue = (state / "action-queue.md").read_text()
        self.assertEqual([call.args[0]["id"] for call in check.call_args_list], ["issue:3", "issue:4"])
        self.assertEqual(summary["actionable"], {"human_review": 1})
        self.assertFalse(summary["vote_rechecks"]["issue:3"]["ready"])
        self.assertEqual(queue.count("\n/confirm Verified"), 1)
        self.assertNotIn("\n/object Independent", queue)

    def test_notify_completion_supports_standalone_timer_without_service_result_env(self):
        current = {
            "invocation": "inv-0300", "reviewed": 50, "elapsed_seconds": 5400,
            "substantive": 25, "failures": [], "batch_usage": [], "rate_limits": [],
            "candidate_results": {"proof:1": "deferred_transient", "proof:2": "deferred_transient"},
            "actionable": {"human_review": 3},
            "review_readiness": {"issue:1": {"status": "confirmable"}},
            "action_links": {
                "confirm": [{"number": 1, "problem": "mo-1", "url": "https://github.com/lefttosolve2/open-math-agents/issues/1"}],
                "drafts": [{"problem": "mo-2", "form_url": "https://github.com/lefttosolve2/open-math-agents/issues/new?template=review-report.yml"}],
            },
        }
        sender = Mock(return_value=(True, "test"))
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "metrics.jsonl").write_text(json.dumps(current) + "\n")
            start_us = int((evaluator.time.monotonic() - 60) * 1_000_000)
            systemd_props = f"InvocationID=inv-0300\nResult=success\nExecMainStartTimestampMonotonic={start_us}\n"
            clean_env = {k: v for k, v in os.environ.items() if k not in {"INVOCATION_ID", "SERVICE_RESULT"}}
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "check_output", return_value=systemd_props),
                patch.dict(sys.modules, {"budget_bot.photon_asks": SimpleNamespace(send_photon_text=sender)}),
                patch.dict(os.environ, clean_env, clear=True),
            ):
                evaluator.notify_completion()
                evaluator.notify_completion()
            self.assertEqual((state / "last-photon-invocation").read_text(), "inv-0300")
        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertIn("50 reviewed", message)
        self.assertIn("completed.", message)
        self.assertNotIn("errors or warnings", message)
        self.assertNotIn("https://github.com/", message)
        self.assertNotIn("template=review-report.yml", message)
        self.assertNotIn("/var/lib/oma-eval/action-queue.md", message)

    def test_notify_completion_skips_when_evaluator_did_not_run(self):
        sender = Mock(return_value=(True, "test"))
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            systemd_props = "InvocationID=\nResult=success\nExecMainStartTimestampMonotonic=0\n"
            clean_env = {k: v for k, v in os.environ.items() if k not in {"INVOCATION_ID", "SERVICE_RESULT"}}
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "check_output", return_value=systemd_props),
                patch.dict(sys.modules, {"budget_bot.photon_asks": SimpleNamespace(send_photon_text=sender)}),
                patch.dict(os.environ, clean_env, clear=True),
            ):
                evaluator.notify_completion()
            self.assertFalse((state / "last-photon-invocation").exists())
        sender.assert_not_called()

    def test_anomaly_detection_and_daily_dedup_escalation(self):
        self.assertEqual(evaluator.detect_anomalies({"reviewed": 50, "total_seconds": 3600, "failures": [], "rate_limits": []}), [])
        anomalies = evaluator.detect_anomalies({
            "reviewed": 12, "total_seconds": 3600, "failures": ["a"] * 5,
            "rate_limits": [{"id": "x"}] * 5, "cooldown_idle_seconds": 320,
        })
        self.assertEqual(len(anomalies), 4)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(evaluator, "STATE", Path(directory)),
            patch.object(evaluator.subprocess, "run") as run,
        ):
            first = evaluator.escalate_anomalies("2026-12-12T043600Z", {"reviewed": 12}, anomalies, "Fix search burst.")
            second = evaluator.escalate_anomalies("2026-12-12T090000Z", {"reviewed": 12}, anomalies, "Fix search burst.")
        self.assertEqual(first, "filed")
        self.assertEqual(second, "already_escalated_today")
        run.assert_called_once()
        cmd = run.call_args.args[0]
        self.assertIn("standing-todos.sh", cmd[0])
        self.assertIn("--author", cmd)
        self.assertIn("oma-eval", cmd)
        self.assertIn("2", cmd)

    def test_codex_cutoff_email_sends_once_after_jan_11_run(self):
        sent_ok = SimpleNamespace(returncode=0, stdout="notify-email: sent (200) to test\n", stderr="")
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "run", return_value=sent_ok) as run,
            ):
                # Before Jan 11: silent
                self.assertFalse(evaluator.maybe_send_codex_cutoff_email(
                    today=evaluator.datetime.date(2027, 1, 10), ran_today=True
                ))
                # Jan 11 before final run notified: silent
                self.assertFalse(evaluator.maybe_send_codex_cutoff_email(
                    today=evaluator.datetime.date(2027, 1, 11), ran_today=False
                ))
                run.assert_not_called()
                # Jan 11 after final run completes: emails once
                self.assertTrue(evaluator.maybe_send_codex_cutoff_email(
                    today=evaluator.datetime.date(2027, 1, 11), ran_today=True, recap="OMA eval completed."
                ))
                self.assertEqual(run.call_count, 1)
                cmd = run.call_args.args[0]
                self.assertIn("notify-email.sh", cmd[0])
                self.assertIn("last run with Codex", cmd[1])
                body = run.call_args.kwargs["input"]
                self.assertIn("last scheduled OMA eval run with Codex", body)
                self.assertIn("Alter the model to continue", body)
                self.assertIn("OMA eval completed.", body)
                self.assertEqual((state / "codex-cutoff-emailed").read_text(), "2027-01-11")
                # Subsequent days: deduplicated
                self.assertFalse(evaluator.maybe_send_codex_cutoff_email(
                    today=evaluator.datetime.date(2027, 1, 12), ran_today=False
                ))
                self.assertEqual(run.call_count, 1)

    def test_codex_cutoff_email_fallback_on_jan_12_if_jan_11_missed(self):
        sent_ok = SimpleNamespace(returncode=0, stdout="notify-email: sent (200) to test\n", stderr="")
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with (
                patch.object(evaluator, "STATE", state),
                patch.object(evaluator.subprocess, "run", return_value=sent_ok) as run,
            ):
                self.assertTrue(evaluator.maybe_send_codex_cutoff_email(
                    today=evaluator.datetime.date(2027, 1, 12), ran_today=False
                ))
                self.assertEqual(run.call_count, 1)

    def test_select_batch_fixed_and_adaptive_rules(self):
        from collections import deque

        def mk(iid, chars, *, issue=True):
            cand = {
                "id": iid,
                "evidence_packet": {"statement": "x" * max(1, chars - 40), "source_links": []},
            }
            if issue:
                cand["number"] = 100
            return (cand, f"fp-{iid}")

        # Fixed mode supports wider batches (e.g. 15)
        q_fixed = deque(mk(f"issue:{i}", 1000) for i in range(15))
        picked = evaluator.select_batch(q_fixed, 15, adaptive=False)
        self.assertEqual(len(picked), 15)
        self.assertEqual(len(q_fixed), 0)

        # Adaptive compact issues pack up to max_batch=4 within 18k char budget
        q_compact = deque(mk(f"issue:{i}", 4000) for i in range(6))
        self.assertTrue(evaluator.adaptive_batch_ready(q_compact, max_batch=4, char_budget=18000))
        picked = evaluator.select_batch(q_compact, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:0", "issue:1", "issue:2", "issue:3"])
        self.assertEqual(len(q_compact), 2)

        # Adaptive char budget stops before overflow (always keeps at least 1 oversized item)
        q_budget = deque([mk("issue:a", 7000), mk("issue:b", 7000), mk("issue:c", 7000)])
        picked = evaluator.select_batch(q_budget, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:a", "issue:b"])

        q_huge = deque([mk("issue:huge", 22000), mk("issue:next", 2000)])
        picked = evaluator.select_batch(q_huge, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:huge"])

        # Heavy first packet (>8k) caps at 2 even if budget fits more
        q_heavy = deque([mk("issue:h1", 9000), mk("issue:s2", 2000), mk("issue:s3", 2000)])
        picked = evaluator.select_batch(q_heavy, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:h1", "issue:s2"])

        # Pending proof lane caps at 2 and never mixes with issues
        q_mixed = deque([mk("issue:1", 2000, issue=True), mk("proof:p1", 2000, issue=False)])
        self.assertTrue(evaluator.adaptive_batch_ready(q_mixed, max_batch=4, char_budget=18000))
        picked = evaluator.select_batch(q_mixed, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:1"])

        q_proofs = deque(mk(f"proof:p{i}", 2000, issue=False) for i in range(4))
        picked = evaluator.select_batch(q_proofs, 2, adaptive=True, max_batch=4, char_budget=18000)
        self.assertEqual([c["id"] for c, _ in picked], ["proof:p0", "proof:p1"])

        # GitHub core cooldown flushes immediately even with 1 compact item
        q_one = deque([mk("issue:only", 3000)])
        self.assertFalse(evaluator.adaptive_batch_ready(q_one, max_batch=4, char_budget=18000, core_cooldown=False))
        self.assertTrue(evaluator.adaptive_batch_ready(q_one, max_batch=4, char_budget=18000, core_cooldown=True))
        picked = evaluator.select_batch(q_one, 2, adaptive=True, max_batch=4, char_budget=18000, core_cooldown=True)
        self.assertEqual([c["id"] for c, _ in picked], ["issue:only"])


if __name__ == "__main__":
    unittest.main()
