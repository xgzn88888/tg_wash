"""安全加固回归：试跑不清已用、启动失败回滚、会话名限制、自检会话路径。"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import diagnostics  # noqa: E402
import engine as engine_mod  # noqa: E402
import legacy_controller as lc  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def bare_engine(cfg=None, pools=None):
    eng = engine_mod.WashEngine.__new__(engine_mod.WashEngine)
    eng.cfg = cfg or {}
    eng.pools = pools or {}
    eng.state = {}
    eng.workers = {}
    eng.accounts_cfg = {"accounts": []}
    eng._chat_last = {}
    eng._chat_hits = {}
    eng._reserved_lines = set()
    eng._pool_lock = asyncio.Lock()
    eng._tasks = []
    eng._tasks_sig = {}
    eng.running = False
    eng._start_lock = asyncio.Lock()
    eng.events = []
    eng.logs = []
    eng.stats = {"sent": 0, "errors": 0, "started_at": None, "by_task": {},
                 "by_account": {}, "by_chat": {}, "by_type": {}, "error_kinds": {}}
    eng.emit = lambda *a, **k: None
    return eng


class DryRunDoesNotResetUsed(unittest.TestCase):
    def test_exhausted_pool_is_not_cleared(self):
        eng = bare_engine(
            {"tasks": [{"id": "t1", "chat": "@g", "mode": "wash", "types": ["greet"]}]},
            {"greet": ["你好"]},
        )
        eng.state = {"used": {"@g": {"greet": ["你好"]}}}

        async def run():
            out = await eng.dry_run_task("t1")
            self.assertTrue(out["ok"])
            self.assertFalse(out["would_send"])
            # 试跑不得清空已用记录
            self.assertEqual(eng.state["used"]["@g"]["greet"], ["你好"])
            self.assertEqual(eng._reserved_lines, set())

        asyncio.run(run())


class StartRollbackTests(unittest.TestCase):
    def test_no_worker_rolls_back_running(self):
        eng = bare_engine()
        eng.accounts_cfg = {"accounts": [{"id": "acc1", "enabled": True}]}

        async def fake_sync():
            return None

        eng._sync_workers = fake_sync

        async def run():
            out = await eng.start()
            self.assertFalse(out["ok"])
            self.assertFalse(eng.running)
            self.assertEqual(out["workers"], 0)

        asyncio.run(run())

    def test_constructor_error_rolls_back(self):
        eng = bare_engine()
        eng.accounts_cfg = {"accounts": [{"id": "acc1", "enabled": True}]}

        async def boom():
            raise ValueError("bad config")

        eng._sync_workers = boom

        async def run():
            out = await eng.start()
            self.assertFalse(out["ok"])
            self.assertFalse(eng.running)
            self.assertIn("初始化账号出错", out["msg"])

        asyncio.run(run())

    def test_start_ok_with_worker(self):
        eng = bare_engine()
        eng.accounts_cfg = {"accounts": [{"id": "acc1", "enabled": True}]}

        async def fake_sync():
            eng.workers["acc1"] = object()

        async def fake_tasks():
            return None

        eng._sync_workers = fake_sync
        eng.sync_tasks = fake_tasks

        async def run():
            out = await eng.start()
            self.assertTrue(out["ok"])
            self.assertTrue(eng.running)
            self.assertEqual(out["workers"], 1)

        asyncio.run(run())


class SessionNameValidationTests(unittest.TestCase):
    def _acc(self, session_name, acc_id="acc1"):
        return {"accounts": [{
            "id": acc_id, "session_name": session_name, "api_id": 12345,
            "api_hash": "a" * 32, "phone": "+8613800000000",
        }]}

    def test_rejects_project_files(self):
        for bad in ("config.json", "accounts.json", "server.py", "README", "../x", "a b"):
            with self.assertRaises(HTTPException):
                lc._validate_accounts(self._acc(bad))

    def test_rejects_duplicate_session(self):
        data = {"accounts": [
            {"id": "a1", "session_name": "sess_a", "api_id": 1, "api_hash": "a" * 32, "phone": "+861"},
            {"id": "a2", "session_name": "SESS_A", "api_id": 2, "api_hash": "b" * 32, "phone": "+862"},
        ]}
        with self.assertRaises(HTTPException):
            lc._validate_accounts(data)

    def test_accepts_safe_name(self):
        out = lc._validate_accounts(self._acc("session_acc1"))
        self.assertEqual(out["accounts"][0]["session_name"], "session_acc1")

    def test_strips_session_suffix(self):
        out = lc._validate_accounts(self._acc("session_acc1.session"))
        self.assertEqual(out["accounts"][0]["session_name"], "session_acc1")


class ConfigValidationHardeningTests(unittest.TestCase):
    def test_ai_types_and_ranges(self):
        base = {"ai": {"enabled": True, "base_url": "https://api.openai.com/v1",
                       "model": "gpt-4o-mini", "temperature": 0.9, "max_tokens": 60,
                       "timeout_sec": 20, "context_messages": 8, "ai_ratio": 0.4}}
        lc._validate_config(base)
        for bad in (
            {"ai": dict(base["ai"], temperature="abc")},
            {"ai": dict(base["ai"], temperature=True)},
            {"ai": dict(base["ai"], max_tokens=0)},
            {"ai": dict(base["ai"], base_url="ftp://x")},
            {"ai": dict(base["ai"], enabled="false")},
        ):
            with self.assertRaises(HTTPException):
                lc._validate_config(bad)

    def test_task_types_validated(self):
        cfg = {"tasks": [{"id": "t1", "chat": "@g", "types": ["greet", "bogus"]}]}
        with self.assertRaises(HTTPException):
            lc._validate_config(cfg)

    def test_tasks_merge_by_id_not_index(self):
        old = {"tasks": [
            {"id": "t1", "chat": "@old1"},
            {"id": "t2", "chat": "@old2"},
        ]}
        new = {"tasks": [
            {"id": "t2", "chat": "@new2"},
            {"id": "t1", "chat": "@new1"},
        ]}
        merged = lc._merge_sensitive(old, new)
        by_id = {t["id"]: t["chat"] for t in merged["tasks"]}
        self.assertEqual(by_id, {"t1": "@new1", "t2": "@new2"})


class DiagnosticsSessionTests(unittest.TestCase):
    def test_finds_telethon_session_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session_acc1.session")
            with open(path, "wb") as fh:
                fh.write(b"x" * 16)
            report = diagnostics.Report(tmp)
            accounts = {"accounts": [{
                "id": "acc1", "phone": "+8613800000000", "api_id": 123,
                "api_hash": "a" * 32, "session_name": "session_acc1",
            }]}
            diagnostics._check_accounts(report, accounts)
            item = report.items[-1]
            self.assertIn("1 个已登录", item["detail"])
            self.assertNotIn("尚未登录", item["detail"])


if __name__ == "__main__":
    unittest.main()
