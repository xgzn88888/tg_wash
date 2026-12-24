"""api_id/api_hash 可选：留空回退内置凭据，非法/只填一个时拒绝。"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine as engine_mod  # noqa: E402
import legacy_controller as lc  # noqa: E402
import diagnostics  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class ApiFallbackTests(unittest.TestCase):
    def test_fallback_when_both_missing(self):
        api_id, api_hash = engine_mod.resolve_api_credentials({"id": "acc1"})
        self.assertEqual(api_id, engine_mod._FALLBACK_API_ID)
        self.assertEqual(api_hash, engine_mod._FALLBACK_API_HASH)

    def test_fallback_when_placeholders(self):
        api_id, api_hash = engine_mod.resolve_api_credentials(
            {"api_id": "YOUR_API_ID", "api_hash": "YOUR_API_HASH"}
        )
        self.assertEqual((api_id, api_hash),
                         (engine_mod._FALLBACK_API_ID, engine_mod._FALLBACK_API_HASH))

    def test_uses_real_values(self):
        self.assertEqual(
            engine_mod.resolve_api_credentials({"api_id": 12345, "api_hash": "a" * 32}),
            (12345, "a" * 32),
        )
        self.assertEqual(
            engine_mod.resolve_api_credentials({"api_id": "12345", "api_hash": "b" * 32}),
            (12345, "b" * 32),
        )

    def test_env_override(self):
        old_id, old_hash = os.environ.get("TG_WASH_API_ID"), os.environ.get("TG_WASH_API_HASH")
        try:
            os.environ["TG_WASH_API_ID"] = "777777"
            os.environ["TG_WASH_API_HASH"] = "c" * 32
            self.assertEqual(
                engine_mod.resolve_api_credentials({}), (777777, "c" * 32)
            )
        finally:
            if old_id is None:
                os.environ.pop("TG_WASH_API_ID", None)
            else:
                os.environ["TG_WASH_API_ID"] = old_id
            if old_hash is None:
                os.environ.pop("TG_WASH_API_HASH", None)
            else:
                os.environ["TG_WASH_API_HASH"] = old_hash


class AccountValidationTests(unittest.TestCase):
    def _acc(self, **extra):
        item = {"id": "acc1", "session_name": "session_acc1", "phone": "+8613800000000"}
        item.update(extra)
        return {"accounts": [item]}

    def test_accepts_missing_credentials(self):
        out = lc._validate_accounts(self._acc())
        self.assertEqual(out["accounts"][0]["id"], "acc1")

    def test_accepts_placeholder_credentials(self):
        out = lc._validate_accounts(self._acc(api_id="YOUR_API_ID", api_hash="YOUR_API_HASH"))
        self.assertEqual(out["accounts"][0]["api_id"], "YOUR_API_ID")

    def test_rejects_partial_pair(self):
        with self.assertRaises(HTTPException) as ctx:
            lc._validate_accounts(self._acc(api_id=12345))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("api_id 和 api_hash 必须同时填写", ctx.exception.detail)

    def test_rejects_bad_id(self):
        for bad in ("abc", 0, -1, True):
            with self.assertRaises(HTTPException):
                lc._validate_accounts(self._acc(api_id=bad, api_hash="a" * 32))

    def test_accepts_real_pair(self):
        out = lc._validate_accounts(self._acc(api_id=12345, api_hash="a" * 32))
        self.assertEqual(out["accounts"][0]["api_id"], 12345)


class DiagnosticsFallbackTests(unittest.TestCase):
    def test_missing_credentials_are_not_a_problem(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            report = diagnostics.Report(tmp)
            cfg = {"accounts": [{"id": "acc1", "session_name": "session_acc1"}]}
            diagnostics._check_accounts(report, cfg)
            item = report.items[-1]
            self.assertNotIn("缺少", item["detail"])
            self.assertNotIn("api_hash", item["detail"])

    def test_partial_pair_is_flagged(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            report = diagnostics.Report(tmp)
            cfg = {"accounts": [{"id": "acc1", "session_name": "session_acc1", "api_id": 12345}]}
            diagnostics._check_accounts(report, cfg)
            item = report.items[-1]
            self.assertIn("只填了一个", item["detail"])


if __name__ == "__main__":
    unittest.main()
