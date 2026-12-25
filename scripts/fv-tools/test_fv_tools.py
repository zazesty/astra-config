"""Unit tests for fv-tools (verify_gate.py and fv_notify.py)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import fv_notify  # noqa: E402
import verify_gate  # noqa: E402


GOOD_DIFF = """diff --git a/library/core/src/str/pattern.rs b/library/core/src/str/pattern.rs
index 1111111..2222222 100644
--- a/library/core/src/str/pattern.rs
+++ b/library/core/src/str/pattern.rs
@@ -100,0 +101,10 @@
+#[cfg(kani)]
+#[kani::proof]
+fn check_char_search_safe() {
+    let c: char = kani::any();
+    let x = unsafe { identity_fn(c) };
+    assert_eq!(x, c);
+}
"""


class TestVerifyGate(unittest.TestCase):
    def test_check_patch_integrity_accepts_clean_diff(self):
        res = verify_gate.check_patch_integrity(GOOD_DIFF)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["harnesses"], ["check_char_search_safe"])
        self.assertTrue(res["touches_unsafe"])

    def test_check_patch_integrity_rejects_outside_library(self):
        diff = GOOD_DIFF.replace("library/core/src/str/pattern.rs", "scripts/foo.rs")
        res = verify_gate.check_patch_integrity(diff)
        self.assertFalse(res["ok"])
        self.assertTrue(any("outside library/" in e for e in res["errors"]))

    def test_check_patch_integrity_rejects_banned_patterns(self):
        for pat in ("kani::assume(false);", "#[kani::stub(foo, bar)]"):
            diff = GOOD_DIFF + f"+    {pat}\n"
            res = verify_gate.check_patch_integrity(diff)
            self.assertFalse(res["ok"])
            self.assertTrue(any("banned anti-cheat" in e for e in res["errors"]))

    def test_check_patch_integrity_rejects_removed_production_line(self):
        diff = GOOD_DIFF + "-    let y = 1;\n"
        res = verify_gate.check_patch_integrity(diff)
        self.assertFalse(res["ok"])
        self.assertTrue(any("removed" in e for e in res["errors"]))

    def test_check_patch_integrity_rejects_zero_harnesses(self):
        diff = GOOD_DIFF.replace("#[kani::proof]", "// not a proof")
        res = verify_gate.check_patch_integrity(diff)
        self.assertFalse(res["ok"])
        self.assertTrue(any("no added #[kani::proof]" in e for e in res["errors"]))

    def test_inject_negative_control_handles_nested_braces_comments_and_strings(self):
        src = (
            "#[cfg(kani)]\n"
            "#[kani::proof]\n"
            "fn check_demo() {\n"
            '    let s = "} not end"; // comment with }\n'
            "    if true {\n"
            "        assert_eq!(1, 1);\n"
            "    }\n"
            "}\n"
        )
        out = verify_gate.inject_negative_control(src, "check_demo")
        self.assertIn('kani::assert(false, "fv-negative-control");', out)
        # Ensure injected right before outer closing brace.
        self.assertTrue(out.strip().endswith('kani::assert(false, "fv-negative-control");\n}'))

    def test_record_verified_proof_and_scoreboard_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            comp = Path(td)
            (comp / "README.md").write_text(
                "# Repo\n\n<!-- SCOREBOARD:START -->\nold\n<!-- SCOREBOARD:END -->\n",
                encoding="utf-8",
            )
            receipt = {
                "verified": True,
                "kani_seconds": 12.5,
                "peak_rss_mb": 450.2,
                "neg_control_passed": True,
            }
            meta = {
                "date": "2026-12-20",
                "challenge_issue": "277",
                "crate": "core",
                "target_fn": "str::pattern::demo",
                "is_unsafe": True,
                "harness_name": "check_demo",
            }
            verify_gate.record_verified_proof(comp, receipt, GOOD_DIFF, meta)
            verify_gate.record_verified_proof(comp, receipt, GOOD_DIFF, meta)

            ledger_lines = (comp / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(ledger_lines), 1)
            readme = (comp / "README.md").read_text(encoding="utf-8")
            self.assertIn("**Harnesses proved safe:** 1", readme)
            self.assertIn("**Unsafe functions covered:** 1", readme)
            self.assertIn("`check_demo`", readme)

    def test_derive_kani_fqn_root_submodule_and_nested_mod(self):
        src_root = "#[kani::proof]\nfn check_root() {}\n"
        self.assertEqual(
            verify_gate._derive_kani_fqn("library/core/src/lib.rs", src_root, "check_root"),
            "check_root",
        )
        src_sub = "#[cfg(kani)]\nmod verify {\n    #[kani::proof]\n    fn check_atomic_bool_from_ptr() {}\n}\n"
        self.assertEqual(
            verify_gate._derive_kani_fqn(
                "library/core/src/sync/atomic.rs", src_sub, "check_atomic_bool_from_ptr"
            ),
            "sync::atomic::verify::check_atomic_bool_from_ptr",
        )
        src_nested = (
            "mod a {\n"
            "    mod b {\n"
            "        #[kani::proof]\n"
            "        fn check_deep() {}\n"
            "    }\n"
            "}\n"
        )
        self.assertEqual(
            verify_gate._derive_kani_fqn(
                "library/alloc/src/collections/binary_heap/mod.rs", src_nested, "check_deep"
            ),
            "collections::binary_heap::a::b::check_deep",
        )

    def test_verify_harness_with_kani_passes_fqn_and_injects_bare_name(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            src = repo / "library/core/src/sync/atomic.rs"
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(
                "#[cfg(kani)]\nmod verify {\n    #[kani::proof]\n    fn check_atomic_bool_from_ptr() {\n"
                "        assert!(true);\n    }\n}\n",
                encoding="utf-8",
            )
            fake_diff = (
                "diff --git a/library/core/src/sync/atomic.rs b/library/core/src/sync/atomic.rs\n"
                "--- a/library/core/src/sync/atomic.rs\n"
                "+++ b/library/core/src/sync/atomic.rs\n"
                "@@ -1,0 +1,4 @@\n"
                "+#[cfg(kani)]\n"
                "+mod verify {\n"
                "+    #[kani::proof]\n"
                "+    fn check_atomic_bool_from_ptr() { assert!(true); }\n"
                "+}\n"
            )
            calls = []

            def fake_run_kani(repo_dir, hname, timeout_sec, exact=True):
                calls.append((hname, exact))
                if len(calls) == 1:
                    return {
                        "rc": 0,
                        "seconds": 1.2,
                        "peak_rss_mb": 100.0,
                        "output": "VERIFICATION:- SUCCESSFUL",
                        "timed_out": False,
                    }
                return {
                    "rc": 1,
                    "seconds": 1.1,
                    "peak_rss_mb": 101.0,
                    "output": "VERIFICATION:- FAILED fv-negative-control",
                    "timed_out": False,
                }

            def fake_subproc(cmd, **kwargs):
                m = mock.MagicMock()
                m.stdout = fake_diff if "diff" in cmd else "deadbeef"
                return m

            with mock.patch.object(verify_gate.subprocess, "run", side_effect=fake_subproc), mock.patch.object(
                verify_gate, "_run_kani_once", side_effect=fake_run_kani
            ):
                receipt = verify_gate.verify_harness_with_kani(
                    repo, "library/core/src/sync/atomic.rs", "check_atomic_bool_from_ptr"
                )
            self.assertTrue(receipt["verified"], receipt)
            self.assertEqual(receipt["harness_name"], "check_atomic_bool_from_ptr")
            self.assertEqual(receipt["kani_harness"], "sync::atomic::verify::check_atomic_bool_from_ptr")
            self.assertEqual(
                calls,
                [
                    ("sync::atomic::verify::check_atomic_bool_from_ptr", True),
                    ("sync::atomic::verify::check_atomic_bool_from_ptr", True),
                ],
            )

    def test_run_kani_once_prepends_cargo_bin_to_path(self):
        captured_env = {}

        def fake_subproc(cmd, cwd=None, env=None, capture_output=None, text=None, timeout=None):
            captured_env["PATH"] = env["PATH"]
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = "VERIFICATION:- SUCCESSFUL"
            m.stderr = ""
            return m

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True), mock.patch.object(
            verify_gate.subprocess, "run", side_effect=fake_subproc
        ):
            verify_gate._run_kani_once(Path("/tmp"), "foo::bar", 10, exact=True)
        expected_cargo_bin = str(Path.home() / ".cargo" / "bin")
        self.assertEqual(captured_env["PATH"].split(os.pathsep)[0], expected_cargo_bin)


class TestFvNotify(unittest.TestCase):
    def test_pilot_sends_photon(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ), mock.patch.object(fv_notify, "send_photon", return_value=(True, "ok")) as sp:
            fv_notify.record_run(
                status="ok",
                mode="pilot",
                proofs=1,
                unsafe_fns=1,
                runtime_sec=180,
                peak_rss_mb=1200,
                summary="demo ok",
            )
            sp.assert_called_once()
            self.assertIn("FV pilot: ok | proofs=1 (unsafe=1)", sp.call_args[0][0])

    def test_weekly_report_skips_in_photon_mode(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ), mock.patch.object(fv_notify, "send_email", return_value=0) as se:
            rc = fv_notify.main(["weekly-report", "--companion", td])
            self.assertEqual(rc, 0)
            se.assert_not_called()

    def test_weekly_report_formats_counts_when_forced(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ):
            comp = Path(td)
            (comp / "ledger.jsonl").write_text(
                json.dumps(
                    {
                        "date": "2026-12-20",
                        "challenge_issue": "277",
                        "crate": "core",
                        "target_fn": "demo",
                        "is_unsafe": True,
                        "harness_name": "check_demo",
                        "kani_seconds": 9.1,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            subj, body = fv_notify.build_weekly_report(comp, days=7)
            self.assertIn("1 harnesses proved safe (+1)", subj)
            self.assertIn("Unsafe functions covered: 1 (+1 this week)", body)

    def test_auto_pause_triggers_only_at_five_zero_proof_nightly_runs(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ), mock.patch.object(fv_notify, "send_photon", return_value=(True, "ok")), mock.patch.object(
            fv_notify, "send_email", return_value=0
        ) as se:
            (Path(td) / "config.json").write_text(
                json.dumps({"notify_mode": "weekly_email", "auto_pause_zero_streak": 5}),
                encoding="utf-8",
            )
            for _ in range(4):
                res = fv_notify.record_run(
                    status="ok",
                    mode="nightly",
                    proofs=0,
                    unsafe_fns=0,
                    runtime_sec=60,
                    peak_rss_mb=500,
                    summary="none",
                    dry_run=True,
                )
                self.assertNotIn("auto_paused", res["actions"])
            se.assert_not_called()

            res5 = fv_notify.record_run(
                status="ok",
                mode="nightly",
                proofs=0,
                unsafe_fns=0,
                runtime_sec=60,
                peak_rss_mb=500,
                summary="none",
                dry_run=True,
            )
            self.assertIn("auto_paused", res5["actions"])
            se.assert_called_once()

    def test_auto_escalate_switches_model_silently_without_email(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ), mock.patch.object(fv_notify, "send_email", return_value=0) as se:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "notify_mode": "weekly_email",
                        "auto_pause_zero_streak": 5,
                        "agy_model": "gemini-helium-high",
                        "auto_escalate_from": "gemini-helium-high",
                        "auto_escalate_to": "gemini-4-neon-medium",
                        "auto_escalate_min_proofs": 5,
                        "auto_escalate_streak": 2,
                    }
                ),
                encoding="utf-8",
            )
            # 1 low ok run -> no escalation yet
            r1 = fv_notify.record_run(
                status="ok",
                mode="nightly",
                proofs=3,
                unsafe_fns=3,
                runtime_sec=5400,
                peak_rss_mb=1500,
                summary="low yield 1",
            )
            self.assertNotIn("auto_escalated:gemini-helium-high->gemini-4-neon-medium", r1["actions"])

            # Failed run with 0 proofs -> ignored for escalation
            r_fail = fv_notify.record_run(
                status="failed",
                mode="nightly",
                proofs=0,
                unsafe_fns=0,
                runtime_sec=600,
                peak_rss_mb=0,
                summary="bootstrap failed",
            )
            self.assertNotIn("auto_escalated:gemini-helium-high->gemini-4-neon-medium", r_fail["actions"])

            # 2nd low ok run -> escalates silently, updates config.json, no email
            r2 = fv_notify.record_run(
                status="ok",
                mode="nightly",
                proofs=4,
                unsafe_fns=4,
                runtime_sec=5400,
                peak_rss_mb=1500,
                summary="low yield 2",
            )
            self.assertIn("auto_escalated:gemini-helium-high->gemini-4-neon-medium", r2["actions"])
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["agy_model"], "gemini-4-neon-medium")
            se.assert_not_called()

    def test_auto_pause_low_yield_on_neon_medium_disables_timer_and_emails(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ), mock.patch.object(fv_notify, "send_email", return_value=0) as se:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "notify_mode": "weekly_email",
                        "auto_pause_zero_streak": 5,
                        "agy_model": "gemini-4-neon-medium",
                        "auto_pause_low_model": "gemini-4-neon-medium",
                        "auto_pause_low_min_proofs": 5,
                        "auto_pause_low_streak": 2,
                    }
                ),
                encoding="utf-8",
            )
            r1 = fv_notify.record_run(
                status="ok",
                mode="nightly",
                proofs=2,
                unsafe_fns=2,
                runtime_sec=5400,
                peak_rss_mb=1500,
                summary="hard targets 1",
                dry_run=True,
            )
            self.assertNotIn("auto_paused_low_yield", r1["actions"])
            se.assert_not_called()

            r2 = fv_notify.record_run(
                status="ok",
                mode="nightly",
                proofs=4,
                unsafe_fns=4,
                runtime_sec=5400,
                peak_rss_mb=1500,
                summary="hard targets 2",
                dry_run=True,
            )
            self.assertIn("auto_paused_low_yield", r2["actions"])
            se.assert_called_once()

    def test_check_quota_enforces_weekly_five_hour_and_nightly_burn_caps(self):
        sample = (
            "Gemini Models\tWeekly Limit Remaining\t97%\t2026-12-27T06:28:38Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t92%\t2026-12-25T07:38:29Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\n"
        )
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ):
            (Path(td) / "config.json").write_text(
                json.dumps(
                    {
                        "weekly_min_remaining_pct": 72,
                        "five_hour_min_remaining_pct": 20,
                        "nightly_max_burn_pct": 4,
                    }
                ),
                encoding="utf-8",
            )
            ok = fv_notify.check_quota(start_weekly=97, usage_text=sample)
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(ok["weekly_remaining"], 97)
            self.assertEqual(ok["five_hour_remaining"], 92)

            burn_hit = fv_notify.check_quota(
                start_weekly=97,
                usage_text=sample.replace("97%", "93%"),
            )
            self.assertFalse(burn_hit["ok"])
            self.assertIn("nightly_burn_cap_reached", burn_hit["reason"])

            weekly_hit = fv_notify.check_quota(
                start_weekly=74,
                usage_text=sample.replace("97%", "72%"),
            )
            self.assertFalse(weekly_hit["ok"])
            self.assertIn("weekly_floor_reached", weekly_hit["reason"])

            five_h_hit = fv_notify.check_quota(
                start_weekly=97,
                usage_text=sample.replace("92%", "20%"),
            )
            self.assertFalse(five_h_hit["ok"])
            self.assertIn("five_hour_floor_reached", five_h_hit["reason"])

    def test_check_backlog_watermarks_and_hysteresis(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"FV_STATE_DIR": td}
        ):
            comp = Path(td) / "comp"
            comp.mkdir()
            (Path(td) / "config.json").write_text(
                json.dumps(
                    {
                        "nightly_max_hours": 3,
                        "backlog_cruise_at": 2,
                        "backlog_drip_at": 4,
                        "backlog_pause_at": 6,
                        "backlog_resume_below": 4,
                    }
                ),
                encoding="utf-8",
            )

            def write_n(n: int):
                lines = [
                    json.dumps({"harness_name": f"h{i}", "upstream_pr_status": "companion_only"})
                    for i in range(n)
                ]
                (comp / "ledger.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

            write_n(1)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"], r["effective_hours"]), (True, "full", 3.0))

            write_n(3)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"], r["effective_hours"]), (True, "cruise", 1.5))

            write_n(5)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"], r["effective_hours"]), (True, "drip", 0.5))

            write_n(6)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"], r["effective_hours"]), (False, "paused", 0.0))

            # Hysteresis: dropping to 5 stays paused until < 4
            write_n(5)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"]), (False, "paused"))

            write_n(3)
            r = fv_notify.check_backlog(companion_dir=comp)
            self.assertEqual((r["ok"], r["tier"], r["effective_hours"]), (True, "cruise", 1.5))


if __name__ == "__main__":
    unittest.main()
