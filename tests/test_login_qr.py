"""扫码登录的离线验证：假的 Telegram 客户端，不联网、不写会话文件。"""

import asyncio
import datetime
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import WashEngine  # noqa: E402


class FakeQR:
    def __init__(self):
        self.renews = 0
        self.url = "tg://login?token=TOKEN0"
        self.expires = datetime.datetime.now(tz=datetime.timezone.utc) + datetime.timedelta(seconds=30)

    async def recreate(self):
        self.renews += 1
        self.url = f"tg://login?token=TOKEN{self.renews}"
        self.expires = datetime.datetime.now(tz=datetime.timezone.utc) + datetime.timedelta(seconds=30)

    async def wait(self, timeout=None):
        await asyncio.sleep(min(timeout or 0.05, 0.05))
        raise asyncio.TimeoutError


class FakeClient:
    def __init__(self):
        self.qr = FakeQR()
        self.connected = True
        self.disconnected = False

    async def connect(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return False

    async def qr_login(self):
        return self.qr

    async def disconnect(self):
        self.connected = False
        self.disconnected = True


def build_engine():
    cfg = {"tasks": [], "ai": {"enabled": False}, "pools": {}}
    accounts = {
        "accounts": [
            {
                "id": "acc1",
                "phone": "+8613800000001",
                "api_id": 12345,
                "api_hash": "a" * 32,
                "session_name": "session_acc1",
                "enabled": True,
            }
        ]
    }
    engine = WashEngine(cfg, accounts)
    client = FakeClient()
    engine._login_client = lambda acc: client  # noqa: E731
    return engine, client


class QRLoginTests(unittest.TestCase):
    def test_generates_qr_and_reports_state(self):
        async def run():
            engine, client = build_engine()
            result = await engine.login_qr("acc1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["state"], "need_qr")
            self.assertEqual(result["mode"], "qr")
            self.assertTrue(result["qr"]["url"].startswith("tg://login?token="))
            self.assertEqual(result["qr"]["seq"], 1)

            status = await engine.login_status("acc1")
            self.assertEqual(status["state"], "need_qr")
            self.assertIsNotNone(status["qr"]["url"])

            engine._drop_login("acc1")
            await asyncio.sleep(0)

        asyncio.run(run())

    def test_refresh_renews_token(self):
        async def run():
            engine, client = build_engine()
            await engine.login_qr("acc1")
            result = await engine.login_qr_refresh("acc1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["qr"]["seq"], 2)
            self.assertIn("TOKEN1", result["qr"]["url"])
            engine._drop_login("acc1")
            await asyncio.sleep(0)

        asyncio.run(run())

    def test_refresh_without_pending_qr(self):
        async def run():
            engine, _ = build_engine()
            result = await engine.login_qr_refresh("acc1")
            self.assertFalse(result["ok"])
            self.assertIsNone(result["qr"])

        asyncio.run(run())

    def test_expiry_reports_error_then_cleans_up(self):
        async def run():
            os.environ["TG_WASH_QR_TTL_SEC"] = "2"
            os.environ["TG_WASH_QR_CLEANUP_SEC"] = "1"
            try:
                engine, client = build_engine()
                await engine.login_qr("acc1")
                await asyncio.sleep(2.4)
                status = await engine.login_status("acc1")
                self.assertEqual(status["state"], "need_qr")
                self.assertIn("过期", status["qr"]["error"] or "")
                await asyncio.sleep(1.6)
                self.assertNotIn("acc1", engine.logins)
                self.assertTrue(client.disconnected)
            finally:
                os.environ.pop("TG_WASH_QR_TTL_SEC", None)
                os.environ.pop("TG_WASH_QR_CLEANUP_SEC", None)

        asyncio.run(run())

    def test_unknown_account(self):
        async def run():
            engine, _ = build_engine()
            result = await engine.login_qr("nope")
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"], "error")

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
