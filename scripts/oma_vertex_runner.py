#!/usr/bin/env python3
"""Vertex AI Gemini runner (Hydrogen / Neon) for OMA evaluator with hard USD spend cap."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

PROJECT = "gen-lang-client-0789043233"
ENDPOINT_TEMPLATE = (
    "https://aiplatform.googleapis.com/v1/projects/{project}/"
    "locations/global/publishers/google/models/{model}:generateContent"
)
# Conservative uncached on-demand USD per 1M tokens (Vertex global).
MODEL_PRICES = {
    "gemini-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-4-neon": (3.00, 15.00),
}
DEFAULT_PRICES = (3.00, 15.00)
GROUNDING_USD = 0.035
MAX_OUTPUT_TOKENS = 16384


def _gcloud_bin():
    found = shutil.which("gcloud")
    if found:
        return found
    for candidate in ("/root/.local/bin/gcloud", "/usr/local/bin/gcloud", "/usr/bin/gcloud"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "gcloud"


def effective_vertex_cap(requested_usd):
    """Bound requested USD cap by shared vertex_spend_guard remaining balance when available."""
    cap_usd = float(requested_usd)
    tools_dir = Path(__file__).resolve().parent / "oma-tools"
    if (tools_dir / "vertex_spend_guard.py").is_file():
        if str(tools_dir) not in sys.path:
            sys.path.insert(0, str(tools_dir))
        try:
            import vertex_spend_guard
            _, _, remaining = vertex_spend_guard.remaining()
            cap_usd = min(cap_usd, max(0.0, remaining - 0.50))
        except Exception:  # noqa: BLE001
            pass
    return cap_usd


class VertexBudgetExceeded(RuntimeError):
    """Raised when the per-run or shared Vertex USD budget would be exceeded."""


class VertexGeminiRunner:
    """Thread-safe Vertex Gemini caller with Google Search + URL Context + strict JSON schema."""

    def __init__(self, cap_usd=5.0, project=PROJECT, token_getter=None, opener=None):
        self.cap_usd = float(cap_usd)
        self.project = project
        self._token_getter = token_getter
        self._opener = opener or urllib.request.urlopen
        self.spent_usd = 0.0
        self.reserved_usd = 0.0
        self.calls = 0
        self.by_model = {}
        self._token = ""
        self._token_exp = 0.0
        self._lock = threading.Lock()

    def _get_token(self):
        if self._token_getter is not None:
            return self._token_getter()
        with self._lock:
            now = time.time()
            if now >= self._token_exp or not self._token:
                self._token = subprocess.check_output(
                    [_gcloud_bin(), "auth", "application-default", "print-access-token"],
                    text=True, timeout=20,
                ).strip()
                self._token_exp = now + 2100
            return self._token

    def _reserve(self, model, prompt_text):
        rate_in, rate_out = MODEL_PRICES.get(model, DEFAULT_PRICES)
        est_in = len(prompt_text.encode("utf-8")) / 3.0 + 25000.0
        reserve = (
            (est_in / 1e6) * rate_in
            + (MAX_OUTPUT_TOKENS / 1e6) * rate_out
            + GROUNDING_USD
        )
        with self._lock:
            if self.spent_usd + self.reserved_usd + reserve > self.cap_usd:
                return None
            self.reserved_usd += reserve
            return reserve

    def _settle(self, model, reserve, actual_usd):
        with self._lock:
            self.reserved_usd = max(0.0, self.reserved_usd - reserve)
            self.spent_usd += actual_usd
            self.calls += 1
            entry = self.by_model.setdefault(model, {"calls": 0, "usd": 0.0})
            entry["calls"] += 1
            entry["usd"] = round(entry["usd"] + actual_usd, 5)
            return self.spent_usd

    def generate(self, prompt, directory, seconds, model="gemini-helium",
                 effort="medium", schema=None, error_cls=None):
        budget_err = error_cls or VertexBudgetExceeded
        reserve = self._reserve(model, prompt)
        if reserve is None:
            raise budget_err(
                f"Vertex budget cap (${self.cap_usd:.2f}) reached "
                f"(spent=${self.spent_usd:.3f}, reserved=${self.reserved_usd:.3f})"
            )

        level = (effort or "medium").upper()
        if level not in {"LOW", "MEDIUM", "HIGH"}:
            level = "MEDIUM"
        gen_cfg = {
            "thinkingConfig": {"thinkingLevel": level},
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
        }
        if schema is not None:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseJsonSchema"] = schema

        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}, {"url_context": {}}],
            "generationConfig": gen_cfg,
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        endpoint = ENDPOINT_TEMPLATE.format(project=self.project, model=model)
        started = time.monotonic()
        deadline = started + max(30, seconds)

        last_err = None
        result = None
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining < 10:
                break
            token = self._get_token()
            req = urllib.request.Request(
                endpoint,
                data=body_bytes,
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            try:
                with self._opener(req, timeout=min(remaining, 240)) as resp:
                    result = json.load(resp)
                    break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
                last_err = f"HTTP {exc.code}: {err_body}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(min(15, 5 * (attempt + 1)))
                    continue
                self._settle(model, reserve, reserve if exc.code >= 500 else 0.0)
                raise RuntimeError(f"Vertex {model} error: {last_err}") from exc
            except (OSError, ValueError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < 2 and (deadline - time.monotonic()) > 20:
                    time.sleep(5)
                    continue
                self._settle(model, reserve, reserve)
                raise RuntimeError(f"Vertex {model} transport error: {last_err}") from exc

        if result is None:
            self._settle(model, reserve, reserve)
            raise RuntimeError(f"Vertex {model} failed: {last_err or 'timeout'}")

        usage = result.get("usageMetadata", {})
        prompt_toks = int(usage.get("promptTokenCount", 0))
        tool_in_toks = int(usage.get("toolUsePromptTokenCount", 0))
        cand_toks = int(usage.get("candidatesTokenCount", 0))
        thought_toks = int(usage.get("thoughtsTokenCount", 0))
        total_toks = int(usage.get("totalTokenCount", 0))
        in_toks = prompt_toks + tool_in_toks
        out_toks = max(cand_toks + thought_toks, max(0, total_toks - in_toks))

        candidate = (result.get("candidates") or [{}])[0]
        gm = candidate.get("groundingMetadata") or {}
        web_queries = gm.get("webSearchQueries") or []
        url_meta = (candidate.get("urlContextMetadata") or {}).get("urlMetadata") or []
        rate_in, rate_out = MODEL_PRICES.get(model, DEFAULT_PRICES)
        actual_usd = (
            (in_toks / 1e6) * rate_in
            + (out_toks / 1e6) * rate_out
            + (GROUNDING_USD if web_queries else 0.0)
        )
        cum_usd = self._settle(model, reserve, actual_usd)

        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        finish_reason = candidate.get("finishReason", "UNKNOWN")
        elapsed = round(time.monotonic() - started, 1)

        if directory is not None:
            out_dir = Path(directory)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "review.md").write_text(text)

        if not text:
            raise RuntimeError(f"Vertex {model} empty output (finishReason={finish_reason})")

        return text, {
            "seconds": elapsed,
            "model": model,
            "effort": level.lower(),
            "input_tokens": in_toks,
            "output_tokens": out_toks,
            "thought_tokens": thought_toks,
            "web_queries": len(web_queries),
            "urls_fetched": len(url_meta),
            "cost_usd": round(actual_usd, 5),
            "cumulative_usd": round(cum_usd, 5),
        }
