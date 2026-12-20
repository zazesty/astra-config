# Plan: Automated Production Formal Verification Pivot (Phase 1 Safe with Sol)

- **Status:** `shipped` (Phase 3 complete: pilot verified `f941ebc`, `fv-nightly` + `fv-weekly-report` enabled, legacy `oma-*` timers disabled)
- **Priority:** P1
- **Created:** 2026-12-19
- **Author:** Antigravity (for Zavdi; safe to hand off to Sol/Codex for Phase 1 research & later build)

## 1. Goal & Hard Constraints

Replace the multi-unit OMA (`open-math-agents`) stack with **one unified, 100% zero-touch nightly system** that produces mechanically verified formal proofs for real production software (higher societal ROI than pure-math training data, no single-theorem scoop risk).

**Hard constraints:**
1. **Zero-touch operation:** Once live, Zavdi should not have to triage, babysit PRs, or respond to maintainer threads.
2. **One unified system:** Consolidate into a single nightly runner + lightweight hygiene/reporting — do not recreate OMA's multi-daemon sprawl (`oma-nightly` + `oma-eval` + `oma-claims` + `oma-sweeper`).
3. **Budget & hardware:** Stay on CPU-only Azure VM (`lean-dev`, ~$90 Azure credit) + existing AI subscriptions (no meaningful extra spend).
4. **Good OSS citizenship:** Never open unsolicited bot PRs against repos that discourage AI contributions or cannot merge at automated cadence.

---

## 2. Phase 1 — Read-Only Target Research (Immediate Next Step)

**Scope:** Strictly read-only investigation. No code changes, no VM modifications, no PRs, no timer changes.

Scout **2–3 concrete candidate targets** (starting with `model-checking/verify-rust-std`, plus 1–2 comparable CI-verified production verification projects such as `Verus`/`Kani`/`Hax`/`libcrux`/Lean software-verification repos) and answer for each:

1. **AI & automation policy:** Does the repo explicitly allow or welcome AI-generated proofs/harnesses? Any disclosure requirements?
2. **Merge cadence & review bottleneck:** How fast do external proof PRs merge? Are merges CI-gated or bottlenecked on a few human reviewers?
3. **Challenge/work discovery:** Is there a clean, machine-readable list of unsolved challenges/functions (to avoid competing with other contributors or re-proving covered code)?
4. **Toolchain & CPU feasibility:** What verifier (`Kani`, `Verus`, `Creusot`, `VeriFast`, `Flux`, `Lean 4`) is used, and does a clean verify run fit comfortably inside a 60m active budget on CPU-only `lean-dev`?
5. **Anti-cheat / soundness bar:** What checks prevent trivial/cheating proofs (e.g., banned `assume`, weakened contracts, stubbed functions)?

**Phase 1 deliverable:** Short comparison table + a single recommended flagship target for Zavdi to approve before Phase 2.

### Phase 1 findings (2026-12-19 PT)

Azure's control plane reports `lean-dev` is `Standard_E2s_v6` with 2 vCPUs and 16 GiB RAM. The scout used public CI timings and did not boot the VM. Those timings do not establish clean-checkout runtime on this VM. [Azure SKU specifications](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/esv6-series)

| Target | AI policy and review cadence | Work discovery | CPU feasibility and proof integrity |
|---|---|---|---|
| **Rust std verification** (`model-checking/verify-rust-std`) | The contest requires automated **checks** and ongoing proof maintenance. The published rules and PR template give no explicit permission or disclosure rule for AI-authored submissions. Two committee approvals are required alongside CI. Three sampled Kani challenge solutions took about 81–93 days to merge. [Rules](https://model-checking.github.io/verify-rust-std/general-rules.html) · [PR template](https://github.com/model-checking/verify-rust-std/blob/main/.github/PULL_REQUEST_TEMPLATE.md) · [Review guidance](https://github.com/model-checking/verify-rust-std/blob/main/.github/copilot-instructions.md) · [#638](https://github.com/model-checking/verify-rust-std/pull/638) · [#649](https://github.com/model-checking/verify-rust-std/pull/649) · [#639](https://github.com/model-checking/verify-rust-std/pull/639) | Best queue of the three. GitHub issues tagged `Challenge` and the challenge book give status and acceptance criteria. For each target, cross-check linked PRs and existing proofs or coverage, including partial solutions. [Open challenge issues](https://github.com/model-checking/verify-rust-std/issues?q=is%3Aissue+is%3Aopen+label%3AChallenge) · [Challenge book](https://model-checking.github.io/verify-rust-std/challenges.html) | Kani standard PR workflow took about 51–53 minutes in two successful runs. The published full autoharness benchmark is 69 minutes, and CI reserves the expensive lane for merge queue or opt-in execution. CI notes that compiling the largest crate can consume about 12 GB. There is no comfortable margin for the full suite on `lean-dev`. A small selected harness set is a plausible pilot. Rules reject vacuous proofs and unjustified preconditions, and require real assertions over the documented input domain, no runtime changes, and execution in CI. [Run 1](https://github.com/model-checking/verify-rust-std/actions/runs/50577875282) · [Run 2](https://github.com/model-checking/verify-rust-std/actions/runs/50577528175) · [Kani benchmark](https://arxiv.org/html/2607.01504#S5) · [Workflow](https://github.com/model-checking/verify-rust-std/blob/main/.github/workflows/kani.yml) · [Review guidance](https://github.com/model-checking/verify-rust-std/blob/main/.github/copilot-instructions.md) |
| **Hifitime** (`nyx-space/hifitime`) | The Kani paper documents AI-assisted work on its contracts. The repository gives no explicit AI submission policy, and the observed proof PR had a maintainer merge. That proof PR landed in under 6 hours. Two recent contributor fixes took about 3 and 35 days. This is a sample, and the fixes give no proof-specific service expectation. [Kani case study](https://arxiv.org/html/2607.01504#S5.SS2) · [Proof PR](https://github.com/nyx-space/hifitime/pull/474) · [#556](https://github.com/nyx-space/hifitime/pull/556) · [#538](https://github.com/nyx-space/hifitime/pull/538) | The weekly matrix enumerates existing harnesses, and GitHub issues track general work. There is no published proof challenge queue. [Issues](https://github.com/nyx-space/hifitime/issues) · [Weekly matrix](https://github.com/nyx-space/hifitime/blob/master/.github/workflows/weekly-kani-checker.yaml) | Kani on CPU. The paper reported 42 minutes, but the current PR workflow only checks code generation. The five latest scheduled solver runs failed at roughly two hours, so a clean full run within 60 minutes has no current evidence. A filtered module is plausible with a clean baseline. Kani checks contracts against implementations. Require a contract grounded in documented time semantics, reachable cases, and verified dependencies for any contract stubs. [PR workflow](https://github.com/nyx-space/hifitime/blob/master/.github/workflows/kani-builder.yml) · [Scheduled runs](https://github.com/nyx-space/hifitime/actions/workflows/weekly-kani-checker.yaml) · [Latest run](https://github.com/nyx-space/hifitime/actions/runs/50570465110) · [Kani benchmark and case study](https://arxiv.org/html/2607.01504#S5) |
| **Verus `vstd`** (`verus-lang/verus`) | Agent-produced code is allowed with disclosure. A human owns the PR and must write its description and discussion comments. The contributing guide calls for a core contributor review. A disclosed external `vstd` spec PR took about 28 days and a collaborator spec PR took about 16 hours. [Contribution policy](https://github.com/verus-lang/verus/blob/main/CONTRIBUTING.md) · [#3517](https://github.com/verus-lang/verus/pull/3517) · [#3785](https://github.com/verus-lang/verus/pull/3785) | The `vstd` issue label and docs support discovery. Incomplete coverage requires checking source and open PRs. There is no dedicated challenge registry. [Labeled issues](https://github.com/verus-lang/verus/issues?q=is%3Aissue+is%3Aopen+label%3Avstd) · [vstd API](https://verus-lang.github.io/verus/verusdoc/vstd/) | Verus uses Z3 and CPU-only verification. The observed merge-queue workflow took about 30 minutes across hosted jobs. The guide documents targeted `vstd` verification, a plausible pilot, with no verified cold runtime for a full build on this VM. Count checked proofs separately from trusted external specs. For new proof modules, audit assumptions and external bodies and check the spec against the documented behavior. [CI run](https://github.com/verus-lang/verus/actions/runs/50574598552) · [vstd guidance](https://github.com/verus-lang/verus/blob/main/CONTRIBUTING.md#contributing-to-the-standard-library-vstd) |

**Recommended flagship:** A self-owned companion repo for Rust std verification using Kani. Start with a small, unclaimed challenge in `core` or `alloc` and pin the Rust revision and Kani version. Rust std has a usable work queue, current passing verification CI, and an explicit proof review standard. A companion gives the nightly runner control over its own queue and CI. Upstream submissions can be opt-in after the maintainers confirm the contribution policy. Check the applicable license and preserve attribution before publication.

For the first approved pilot, time a clean build and targeted verification on `lean-dev` with headroom inside the 60-minute active window. Require real verifier execution, assertions over reachable documented inputs, passing unwinding checks where applicable, and a negative control that fails when the asserted property is deliberately broken. Check that the production code and existing obligations stay intact. Record harness results, toolchain versions and peak memory. The flagship recommendation remains pending approval along with the decisions in §3.

---

## 3. Open Decisions & Directions to Fill In

These are intentionally left open to decide after Phase 1 research:

### A. Target & Scope
- [x] **Hybrid companion repo (`zazesty/rust-std-kani-proofs`):** Pinned to `model-checking/verify-rust-std` (`d515b96d0bfd704d74569791b340ea0e5ba96176`), Rust `nightly-2026-11-23`, Kani `a45968896249b9b7b2547fa73a1550a4822883a5`. Zero-touch nightly auto-merges into companion repo; optional periodic curated upstream PRs later.
- [x] **Breadth-first scope:** Many smaller unclaimed `unsafe` functions in `core`/`alloc` from open `verify-rust-std` `Challenge` issues (e.g., `#277` `str::pattern` char fns, `#61` `String`, `#279` `str` iter, `#286` `VecDeque`, `#281`/`#282` `slice`).

### B. Verification Toolchain
- [x] **Single-tool specialization:** Kani only (`KANI_JOBS=1` / `--jobs=1` to fit `lean-dev` RAM safely).
- [x] **VM reuse:** Reuse existing Azure `lean-dev` (`Standard_E2s_v6`, 2 vCPU / 16 GiB RAM).

### C. Zero-Touch Submission & Maintainer Etiquette
- [x] **Companion auto-merge (no unsolicited upstream PRs):** Nightly runner commits verified proof bundles, receipts, and scoreboard updates directly to `zazesty/rust-std-kani-proofs`.
- [x] **Review-comment handling:** Not applicable during zero-touch companion mode; any future upstream PRs are opt-in and curated.
- [x] **Local quality gate:** Static diff-integrity check (`library/` only, no production code deletion, no banned anti-cheat patterns) + real Kani execution (`VERIFICATION:- SUCCESSFUL`) + negative-control check (inject `kani::assert(false, "fv-negative-control");` and require Kani failure).

### D. Timing, Quota & OMA Retirement
- [x] **Cutover timing:** Wholesale switch right after the timed `lean-dev` pilot passes and Zavdi approves (do not enable `fv-nightly.timer` or retire legacy `oma-*` timers until then).
- [x] **Model & nightly budget:** 60m active solving (45m pilot) on Gemini 4 Neon Medium via `agy-wrapper.sh`.

### E. Observability & "Score Ticking Up"
- [x] **Primary metric:** Headline **`Harnesses proved safe`**, secondary **`Unsafe functions covered`**.
- [x] **Notifications:** Photon per test run during pilot/ramp-up (`notify_mode: "photon"`) → switch to quiet weekly email (`notify_mode: "weekly_email"`) once nightly schedule is enabled.
- [x] **Auto-pause guard:** Disable `fv-nightly.timer` + email alert if 5 consecutive scheduled runs yield 0 verified proofs.

---

## 4. Phase 2 — Unified Single-System Build (Gated on Target Approval)

Reuse the proven `oma-nightly` skeleton so build complexity stays roughly on par with **`oma-nightly` alone** (much simpler than the full OMA stack):
- **Reuse:** Detached `systemd` timer/service on `zaz-astra`, Azure `lean-dev` boot + `EXIT` deallocate trap, shallow repo sync, local kaizen/metrics log, weekly summary email.
- **Replace:** Challenge/function scout, verifier + anti-cheat gate, rate-limited PR submission & stale-PR auto-hygiene.
- **Retire on cutover:** `oma-nightly`, `oma-eval`, `oma-claims`, `oma-sweeper`, `oma-pr-drain`, `oma-post-run`, `oma-eval-notify`, `oma-weekly-report`.

---

## 5. Phase 3 — Verification & Cutover

1. Local dry-run on `lean-dev` proving 1+ real target challenge with full verifier + anti-cheat receipt (no PR opened).
2. 1 controlled live PR (verified against upstream CI + maintainer acceptance).
3. Enable new nightly timer + disable legacy OMA timers cleanly.

---

## 6. Handoff Safety Notes (for Sol / Codex or Any Future Agent)

- **Phase 1 is safe to execute autonomously** by Sol/Codex (strictly read-only web/GitHub research; update this doc with findings and stop for Zavdi's target pick).
- **Phase 2–3 are safe for Sol/Codex once Zavdi approves the target**, provided:
  - All new scripts/units are syntax-checked and dry-run verified locally before enabling any timer.
  - Zero upstream PRs are opened during testing until anti-cheat gates pass and Zavdi approves the first live PR.
  - Existing OMA timers are not touched until cutover is explicitly confirmed.
