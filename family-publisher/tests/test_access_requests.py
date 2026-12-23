"""Unit tests for Rohsenow one-click email access approval."""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from access_requests import (
    approve_access_email,
    build_approve_url,
    sign_approval_token,
    validate_email,
    verify_approval_token,
)


class _FakeResp:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class AccessRequestTests(unittest.TestCase):
    def test_token_sign_and_verify(self):
        tok = sign_approval_token("topsecret", "rohsenow", "Aunt.Mary@Example.COM", ttl_sec=3600, now=1000)
        claims = verify_approval_token("topsecret", tok, now=2000)
        self.assertEqual(claims["clan"], "rohsenow")
        self.assertEqual(claims["email"], "aunt.mary@example.com")

    def test_token_expired_and_tampered(self):
        tok = sign_approval_token("topsecret", "rohsenow", "a@b.com", ttl_sec=60, now=1000)
        with self.assertRaises(ValueError):
            verify_approval_token("topsecret", tok, now=1061)
        with self.assertRaises(ValueError):
            verify_approval_token("wrong", tok, now=1010)

    def test_approve_access_email_idempotent(self):
        state = {"name": "Rohsenow family email allowlist", "include": [{"email": {"email": "existing@example.com"}}], "exclude": [], "require": []}
        calls = []

        def fake_open(req, timeout=20):
            calls.append(req.get_method())
            if req.get_method() == "GET":
                return _FakeResp({"result": state})
            body = json.loads(req.data.decode("utf-8"))
            state["include"] = body["include"]
            return _FakeResp({"result": state})

        res1 = approve_access_email(account_id="acc", access_token="tok", group_id="grp", email="new@example.com", opener=fake_open)
        self.assertFalse(res1["already_approved"])
        self.assertEqual(res1["count"], 2)
        self.assertEqual(calls, ["GET", "PUT"])

        calls.clear()
        res2 = approve_access_email(account_id="acc", access_token="tok", group_id="grp", email="NEW@example.com", opener=fake_open)
        self.assertTrue(res2["already_approved"])
        self.assertEqual(calls, ["GET"])

    def test_build_approve_url(self):
        u = build_approve_url("https://zaz-astra.tail5d74e1.ts.net/fp-abc/webhook", "tok.sig")
        self.assertEqual(u, "https://zaz-astra.tail5d74e1.ts.net/fp-abc/approve-access?token=tok.sig")

    def test_validate_email(self):
        self.assertEqual(validate_email("  Foo@Bar.org "), "foo@bar.org")
        with self.assertRaises(ValueError):
            validate_email("not-an-email")


if __name__ == "__main__":
    unittest.main()
