#!/usr/bin/env python3
"""Re-verify the 5 Dec-26 needs_repro overflow crates 2/2 under Miri on lean-dev
and backfill verified repros into /root/.local/state/rust-miri-scanner/pending-filings.jsonl."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

QUEUE_PATH = Path("/root/.local/state/rust-miri-scanner/pending-filings.jsonl")

CASES = [
    {
        "match_name": "jni",
        "crate": "jni",
        "cargo_toml": textwrap.dedent("""\
            [package]
            name = "repro"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            jni = { git = "https://github.com/jni-rs/jni-rs", rev = "f396f5a9d21583e62df38d78bb66b705167bdde3" }
            log = "0.4"
        """),
        "main_rs": textwrap.dedent("""\
            #![forbid(unsafe_code)]
            use jni::objects::JValue;
            struct NullLog;
            impl log::Log for NullLog {
                fn enabled(&self, _: &log::Metadata) -> bool { true }
                fn log(&self, _: &log::Record) {}
                fn flush(&self) {}
            }
            static LOG: NullLog = NullLog;
            fn main() {
                let _ = log::set_logger(&LOG);
                log::set_max_level(log::LevelFilter::Trace);
                let _ = JValue::Byte(1).as_jni();
            }
        """),
        "rustflags": "",
    },
    {
        "match_name": "safe_arch",
        "crate": "safe_arch",
        "cargo_toml": textwrap.dedent("""\
            [package]
            name = "repro"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            safe_arch = { git = "https://github.com/Lokathor/safe_arch", rev = "d45ee8c53c38fdddee2eade0a5ddef1a3c677b4c" }
        """),
        "main_rs": textwrap.dedent("""\
            #![forbid(unsafe_code)]
            fn main() {
                let src = [0i16; 32];
                let _ = safe_arch::load_masked_i16_m512i(safe_arch::m512i::default(), 0, &src);
            }
        """),
        "rustflags": "-C target-feature=+avx512f",
    },
    {
        "match_name": "nalgebra-macros",
        "crate": "nalgebra",
        "cargo_toml": textwrap.dedent("""\
            [package]
            name = "repro"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            nalgebra = { git = "https://github.com/dimforge/nalgebra", rev = "31427940d243ff739055c763234c1323865d69ed" }
        """),
        "main_rs": textwrap.dedent("""\
            #![forbid(unsafe_code)]
            use nalgebra::DMatrix;
            #[derive(Clone, Debug, PartialEq)]
            struct Boom(Box<u8>, bool);
            impl Drop for Boom {
                fn drop(&mut self) {
                    if self.1 { panic!("boom"); }
                }
            }
            fn main() {
                let _ = std::panic::catch_unwind(|| {
                    let m = DMatrix::from_vec(2, 2, vec![
                        Boom(Box::new(1), false),
                        Boom(Box::new(2), true),
                        Boom(Box::new(3), false),
                        Boom(Box::new(4), false),
                    ]);
                    let _ = m.remove_column(0);
                });
            }
        """),
        "rustflags": "",
    },
    {
        "match_name": "vmm-sys-util",
        "crate": "vmm-sys-util",
        "cargo_toml": textwrap.dedent("""\
            [package]
            name = "repro"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            vmm-sys-util = { git = "https://github.com/rust-vmm/vmm-sys-util", rev = "273e5d4a2e2db0c75684bc91a804b32e37a8874c" }
        """),
        "main_rs": textwrap.dedent("""\
            #![forbid(unsafe_code)]
            use vmm_sys_util::fam::{FamStruct, FamStructWrapper};
            use vmm_sys_util::generate_fam_struct_impl;
            #[derive(Default)]
            struct DummyEntries;
            impl DummyEntries {
                fn as_slice(&self, _: usize) -> &[u8] { &[] }
                fn as_mut_slice(&mut self, _: usize) -> &mut [u8] { &mut [] }
            }
            #[derive(Default)]
            struct NotPod { _r: Box<u8>, len: usize, entries: DummyEntries }
            generate_fam_struct_impl!(NotPod, u8, entries, usize, len, 10);
            fn main() {
                let _ = FamStructWrapper::<NotPod>::new(1);
            }
        """),
        "rustflags": "",
    },
    {
        "match_name": "swc_ecma_utils",
        "crate": "swc_ecma_utils",
        "cargo_toml": textwrap.dedent("""\
            [package]
            name = "repro"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            swc_ecma_ast = "31.0.1"
            swc_ecma_utils = "37.1.2"
        """),
        "main_rs": textwrap.dedent("""\
            #![forbid(unsafe_code)]
            use swc_ecma_ast::{Ident, UnsafeId};
            use swc_ecma_utils::ident::IdentLike;
            fn main() {
                let id: UnsafeId = std::thread::spawn(|| {
                    let s = format!("heap_atom_{}", "x".repeat(64));
                    let ident = Ident::from(s.as_str());
                    UnsafeId::from_ident(&ident)
                }).join().unwrap();
                let _ = format!("{:?}", id.0.as_str());
            }
        """),
        "rustflags": "",
    },
]


def run_miri_case(case: dict) -> tuple[bool, str]:
    remote_script = f"""
set -e
WORKDIR=$(mktemp -d /tmp/miri-bf-XXXXXX)
trap 'rm -rf "$WORKDIR"' EXIT
mkdir -p "$WORKDIR/src"
cat > "$WORKDIR/Cargo.toml" <<'EOF_TOML'
{case['cargo_toml']}
EOF_TOML
cat > "$WORKDIR/src/main.rs" <<'EOF_RS'
{case['main_rs']}
EOF_RS
cd "$WORKDIR"
export PATH="$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export RUSTFLAGS={json.dumps(case['rustflags'])}
OK=0
DIAG=""
for i in 1 2; do
  OUT=$(timeout 180 cargo +nightly miri run 2>&1 || true)
  if echo "$OUT" | grep -q "error: Undefined Behavior:"; then
    OK=$((OK+1))
    DIAG=$(echo "$OUT" | grep -m1 "error: Undefined Behavior:")
  else
    echo "RUN_$i_NO_UB:"
    echo "$OUT" | tail -n 25
  fi
done
echo "VERIFIED_RUNS=$OK"
echo "DIAG=$DIAG"
"""
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "lean-dev", "bash", "-s"],
        input=remote_script,
        text=True,
        capture_output=True,
        timeout=420,
    )
    out = proc.stdout + "\n" + proc.stderr
    verified = "VERIFIED_RUNS=2" in out
    diag = ""
    for line in out.splitlines():
        if line.startswith("DIAG="):
            diag = line[5:].strip()
    return verified, diag or out[-400:]


def main() -> int:
    rows = [json.loads(l) for l in QUEUE_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    results = []
    for case in CASES:
        try:
            ok, diag = run_miri_case(case)
        except Exception as exc:
            ok, diag = False, str(exc)
        results.append((case["match_name"], ok, diag))
        print(f"{case['match_name']}: ok={ok} diag={diag[:120]}")
        if ok:
            for r in rows:
                if r.get("name") == case["match_name"]:
                    r["main_rs"] = case["main_rs"].strip()
                    r["lines"] = len(r["main_rs"].splitlines())
                    r["ub_diagnostic"] = diag
                    r["status"] = "pending"
                    if case["rustflags"]:
                        r["ub_diagnostic"] = f"(RUSTFLAGS=\"{case['rustflags']}\") {diag}"
    tmp = QUEUE_PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    os.replace(tmp, QUEUE_PATH)
    ok_n = sum(1 for _, ok, _ in results if ok)
    summary = f"miri backfill done: {ok_n}/5 verified (" + ", ".join(f"{n}:{'ok' if o else 'fail'}" for n, o, _ in results) + ")"
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
