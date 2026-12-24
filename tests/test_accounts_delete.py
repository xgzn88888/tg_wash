"""删除账号的离线验证：不写真实 accounts.json，不打网络。"""

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import legacy_controller as lc  # noqa: E402
from fastapi import HTTPException  # noqa: E402


ACCOUNT = {
    "id": "a1",
    "phone": "+8613800000001",
    "api_id": 12345,
    "api_hash": "b" * 32,
    "session_name": "session_a1",
    "enabled": True,
}


class FakeEngine:
    def __init__(self, accounts=None, tasks=None):
        self.accounts_cfg = {"accounts": [dict(ACCOUNT) for _ in range(accounts or 1)]}
        self.cfg = {"tasks": tasks if tasks is not None else []}
        self.workers = {}
        self.logins = {}
        self._login_lock = asyncio.Lock()
        self.reloaded = 0

    def _drop_login(self, key, disconnect=True):
        self.logins.pop(key, None)

    def _session_path(self, acc):
        return None

    async def _safe_disconnect(self, client):
        return None

    async def reload_config(self):
        self.reloaded += 1


class AccountsDeleteTests(unittest.TestCase):
    def setUp(self):
        self.saved = {}
        self.backed = []
        self._orig = (lc.engine, lc.save_json, lc._backup)

        async def fake_save(path, data):
            self.saved[path] = data

        lc.save_json = fake_save
        lc._backup = lambda path: self.backed.append(str(path))

    def tearDown(self):
        lc.engine, lc.save_json, lc._backup = self._orig

    def run_case(self, engine, payload):
        lc.engine = engine
        return asyncio.run(lc.api_accounts_delete(payload))

    def test_requires_confirm_when_task_links_account(self):
        engine = FakeEngine(tasks=[{"id": "task1", "accounts": ["a1"]}])
        result = self.run_case(engine, {"acc_id": "a1"})
        self.assertFalse(result["ok"])
        self.assertTrue(result["need_confirm"])
        self.assertEqual(result["tasks"], ["task1"])
        self.assertEqual(engine.reloaded, 0)
        self.assertEqual(len(engine.accounts_cfg["accounts"]), 1)

    def test_force_removes_account_and_reloads(self):
        engine = FakeEngine(tasks=[{"id": "task1", "accounts": ["a1"]}])
        result = self.run_case(engine, {"acc_id": "a1", "force": True})
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"], "a1")
        self.assertEqual(result["left"], 0)
        self.assertEqual(engine.reloaded, 1)
        self.assertEqual(engine.accounts_cfg["accounts"], [])
        saved = list(self.saved.values())[0]
        self.assertEqual(saved, {"accounts": []})
        self.assertTrue(self.backed)

    def test_unknown_account(self):
        engine = FakeEngine()
        with self.assertRaises(HTTPException) as ctx:
            self.run_case(engine, {"acc_id": "nope"})
        self.assertEqual(ctx.exception.status_code, 404)

    def test_missing_id(self):
        engine = FakeEngine()
        with self.assertRaises(HTTPException) as ctx:
            self.run_case(engine, {})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_worker_stopped_before_removal(self):
        engine = FakeEngine()

        class Worker:
            stopped = False

            async def stop(self):
                Worker.stopped = True

        engine.workers["a1"] = Worker()
        result = self.run_case(engine, {"acc_id": "a1"})
        self.assertTrue(result["ok"])
        self.assertTrue(Worker.stopped)
        self.assertNotIn("a1", engine.workers)

    def test_keeps_other_accounts(self):
        engine = FakeEngine()
        engine.accounts_cfg["accounts"].append({**ACCOUNT, "id": "a2", "session_name": "session_a2"})
        result = self.run_case(engine, {"acc_id": "a1"})
        self.assertTrue(result["ok"])
        self.assertEqual([a["id"] for a in engine.accounts_cfg["accounts"]], ["a2"])


if __name__ == "__main__":
    unittest.main()
