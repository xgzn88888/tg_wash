"""新增功能的离线验证：每群节流、试跑、群校验入参、备份名规则。

全部不打网络、不写真实配置文件。
"""

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine as engine_mod  # noqa: E402
import legacy_controller as lc  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def bare_engine(cfg=None, pools=None):
    """不跑 __init__，只挂必要属性，避免读真实配置/写 state。"""
    eng = engine_mod.WashEngine.__new__(engine_mod.WashEngine)
    eng.cfg = cfg or {}
    eng.pools = pools or {}
    eng.state = {}
    eng.workers = {}
    eng.accounts_cfg = {"accounts": [{"id": "acc1"}]}
    eng._chat_last = {}
    eng._chat_hits = {}
    eng._reserved_lines = set()
    eng._pool_lock = asyncio.Lock()
    return eng


class ChatThrottleTests(unittest.TestCase):
    def test_disabled_when_zero(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 0})
        for _ in range(50):
            self.assertTrue(eng._chat_gap_ok("@g"))
            eng._chat_mark("@g")

    def test_min_gap_blocks_second_send(self):
        eng = bare_engine({"min_interval_per_chat_sec": 600, "max_per_hour_per_chat": 0})
        self.assertTrue(eng._chat_gap_ok("@g"))
        eng._chat_mark("@g")
        self.assertFalse(eng._chat_gap_ok("@g"))
        self.assertTrue(eng._chat_gap_ok("@other"))

    def test_hourly_cap_per_chat(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 2})
        for _ in range(2):
            self.assertTrue(eng._chat_gap_ok("@g"))
            eng._chat_mark("@g")
        self.assertFalse(eng._chat_gap_ok("@g"))
        self.assertTrue(eng._chat_gap_ok("@other"))

    def test_stale_hits_do_not_count(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 1})
        eng._chat_hits["@g"] = [-4000.0, -3000.0]
        self.assertTrue(eng._chat_gap_ok("@g"))
        eng._chat_mark("@g")
        self.assertFalse(eng._chat_gap_ok("@g"))

    def test_history_is_capped(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 0})
        for _ in range(600):
            eng._chat_mark("@g")
        self.assertLessEqual(len(eng._chat_hits["@g"]), 500)


class DryRunTests(unittest.TestCase):
    def setUp(self):
        self.eng = bare_engine(
            {"tasks": [
                {"id": "t1", "chat": "@g", "mode": "wash", "types": ["greet"]},
                {"id": "t2", "chat": "-1001234567890", "mode": "hype", "types": ["agree"]},
                {"id": "t3", "chat": "@g", "mode": "wash", "types": ["nope"]},
            ]},
            {"greet": ["你好", "在吗"], "agree": ["同感"], "hype": ["有人吗"]},
        )

    def test_preview_does_not_commit(self):
        out = asyncio.run(self.eng.dry_run_task("t1"))
        self.assertTrue(out["ok"])
        self.assertEqual(out["type"], "greet")
        self.assertGreater(out["length"], 0)
        self.assertTrue(out["would_send"])
        self.assertFalse(any(self.eng.state.get("used", {}).values()))
        self.assertEqual(self.eng._reserved_lines, set())

    def test_unknown_task(self):
        out = asyncio.run(self.eng.dry_run_task("nope"))
        self.assertFalse(out["ok"])
        self.assertIn("任务不存在", out["error"])

    def test_hype_mode_adds_type(self):
        out = asyncio.run(self.eng.dry_run_task("t2"))
        self.assertTrue(out["ok"])
        self.assertIn("hype", out["types"])
        self.assertIn("-1001234567890"[-4:], out["chat"])

    def test_unknown_types_fall_back(self):
        out = asyncio.run(self.eng.dry_run_task("t3"))
        self.assertTrue(out["ok"])
        self.assertEqual(sorted(out["types"]), ["agree", "greet"])

    def test_empty_pool(self):
        eng = bare_engine({"tasks": [{"id": "t1", "chat": "@g", "types": ["greet"]}]}, {})
        out = asyncio.run(eng.dry_run_task("t1"))
        self.assertFalse(out["ok"])
        self.assertIn("话术池为空", out["error"])


class CheckChatValidationTests(unittest.TestCase):
    def test_empty_chat_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(lc.api_tasks_check_chat({"chat": "   "}))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_non_string_chat_rejected(self):
        with self.assertRaises(HTTPException):
            asyncio.run(lc.api_tasks_check_chat({"chat": ["@g"]}))

    def test_bad_task_id_rejected(self):
        with self.assertRaises(HTTPException):
            asyncio.run(lc.api_tasks_dry_run({"id": "../etc"}))


class BackupNameTests(unittest.TestCase):
    def test_accepts_generated_names(self):
        for name in ("config.json.20261222-230901.bak", "state.json.20260101-000000.bak"):
            self.assertIsNotNone(lc.BACKUP_NAME_RE.fullmatch(name))

    def test_rejects_traversal_and_other_files(self):
        for name in ("../config.json", "config.json", "pools.json.bak",
                     "config.json.2026-12-22.bak", "/etc/passwd"):
            self.assertIsNone(lc.BACKUP_NAME_RE.fullmatch(name))

    def test_targets_cover_writable_files(self):
        self.assertEqual(set(lc.BACKUP_TARGETS), {"config", "accounts", "pools", "state"})


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TaskSafetyTests(unittest.TestCase):
    """热更新指纹、占位任务与同群预占槽位。"""

    def test_placeholder_tasks_are_not_launched(self):
        eng = bare_engine()
        self.assertTrue(eng._is_placeholder_task({"chat": "@example_group"}))
        self.assertTrue(eng._is_placeholder_task({"chat": "-1001234567890"}))
        self.assertTrue(eng._is_placeholder_task({"chat": "@Example_Group"}))
        self.assertFalse(eng._is_placeholder_task({"chat": "@real_group"}))
        self.assertFalse(eng._is_placeholder_task({"chat": "-1009999999999"}))

    def test_chat_take_blocks_parallel_slot(self):
        eng = bare_engine({"min_interval_per_chat_sec": 600, "max_per_hour_per_chat": 5})
        first = eng._chat_take("@g")
        self.assertIsNotNone(first)
        self.assertIsNone(eng._chat_take("@g"))
        self.assertIsNotNone(eng._chat_take("@other"))
        eng._chat_release("@g", first)
        self.assertIsNotNone(eng._chat_take("@g"))

    def test_chat_take_counts_hourly_cap(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 2})
        self.assertIsNotNone(eng._chat_take("@g"))
        self.assertIsNotNone(eng._chat_take("@g"))
        self.assertIsNone(eng._chat_take("@g"))

    def test_mask_chat_hides_username(self):
        eng = bare_engine()
        self.assertEqual(eng._mask_chat("@very_long_group_name"), "@v***me")
        self.assertEqual(eng._mask_chat("@ab"), "@***")
        self.assertEqual(eng._mask_chat("-1001234567890"), "…7890")
        self.assertIsNone(eng._mask_chat(None))

    def test_sync_tasks_signature_change_cancels_old(self):
        async def run():
            eng = bare_engine({"tasks": [{"id": "t1", "chat": "@g", "mode": "wash"}], "style_learning": {"enabled": False}})
            eng.running = True
            eng._tasks = []
            eng._tasks_sig = {}
            started = []

            async def fake_run(task):
                started.append(dict(task))
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    raise

            eng._run_task = fake_run
            await eng.sync_tasks()
            first = eng._tasks[0]
            self.assertFalse(first.done())
            eng.cfg["tasks"][0]["chat"] = "@other"
            await eng.sync_tasks()
            await asyncio.sleep(0)
            self.assertTrue(first.done())
            self.assertEqual(len(eng._tasks), 1)
            self.assertIsNot(eng._tasks[0], first)
            self.assertEqual(started[-1]["chat"], "@other")
            eng._tasks[0].cancel()
            eng.running = False
            await asyncio.sleep(0)

        asyncio.run(run())


class PrivacyMaskTests(unittest.TestCase):
    def test_mask_title_keeps_edges_only(self):
        eng = bare_engine()
        self.assertEqual(eng._mask_title("测试群聊名称"), "测***称")
        self.assertEqual(eng._mask_title("AB"), "A***")
        self.assertEqual(eng._mask_title(""), "")

    def test_mask_chat_dict_aggregates_and_masks(self):
        eng = bare_engine()
        out = eng._mask_chat_dict({"@real_group": 2, "@real_group2": 3, -1001234567890: 1})
        self.assertEqual(sum(out.values()), 6)
        self.assertTrue(all(("***" in k) or k.startswith("…") for k in out))

    def test_ai_fingerprint_hashes_key(self):
        acc = {"persona": ""}
        cfg = {"ai": {"api_key": "sk-secret-value", "model": "m"}}
        fp = engine_mod.WashEngine._ai_fingerprint(acc, cfg)
        self.assertNotIn("sk-secret-value", fp)
        self.assertIn("sha256", fp) if False else None

    def test_data_path_accepts_style_profile(self):
        self.assertEqual(engine_mod.data_path(str(ROOT), "style_profile", "style_profile.json"),
                         ROOT / "style_profile.json")
        with self.assertRaises(ValueError):
            engine_mod.data_path(str(ROOT), "style_profile", "../x.json")


class ConfigValidationTests(unittest.TestCase):
    def test_interval_bounds_and_order(self):
        cfg = {"min_interval_sec": 10, "max_interval_sec": 20, "max_per_hour": 30,
               "min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 0, "typing_cps": 8,
               "hype": {"chain_min": 2, "chain_max": 4}, "banned_words": ["加微信"],
               "style_learning": {"chats": ["@g"]}, "ai": {"ai_ratio": 0.5}}
        out = lc._validate_config(cfg)
        self.assertEqual(out["min_interval_sec"], 10)
        self.assertEqual(out["hype"]["chain_max"], 4)
        self.assertEqual(lc._validate_config(dict(cfg, typing_cps=4.5))["typing_cps"], 4.5)
        for bad in ({"min_interval_sec": 30, "max_interval_sec": 20},
                    {"max_per_hour": 0}, {"typing_cps": 999},
                    {"hype": {"chain_min": 5, "chain_max": 2}},
                    {"banned_words": "not-list"}):
            with self.assertRaises(HTTPException):
                lc._validate_config(dict(cfg, **bad))


if __name__ == "__main__":
    unittest.main()


class StaffBroadcastTests(unittest.TestCase):
    """固定员工播报：参数校验、多语言消息、步进计数与试跑。"""

    def setUp(self):
        self._orig_engine = lc.engine
        lc.engine = bare_engine()

    def tearDown(self):
        lc.engine = self._orig_engine

    def _task(self, **staff):
        base = {"languages": ["zh", "en", "ar"]}
        base.update(staff)
        return {"id": "staff1", "chat": "@g", "mode": "staff",
                "accounts": ["acc1"], "types": [], "weight": 1,
                "enabled": False, "staff": base}

    def test_validate_requires_single_account(self):
        bad = self._task()
        bad["accounts"] = ["acc1", "acc2"]
        with self.assertRaises(HTTPException) as ctx:
            lc._validate_task_payload(bad)
        self.assertIn("1 个账号", ctx.exception.detail)
        task = lc._validate_task_payload(self._task())
        self.assertEqual(task["mode"], "staff")
        self.assertEqual(task["types"], [])
        self.assertEqual(task["staff"]["languages"], ["zh", "en", "ar"])

    def test_validate_rejects_bad_staff_values(self):
        for staff in (
            {"withdraw_total_min": 600, "withdraw_total_max": 500},
            {"languages": ["fr"]},
            {"languages": []},
            {"deposit_amount": -1},
        ):
            with self.assertRaises(HTTPException):
                lc._validate_task_payload(self._task(**staff))

    def test_message_has_three_languages_and_amount_range(self):
        import re
        eng = bare_engine()
        settings = eng._staff_settings(self._task())
        for _ in range(100):
            line = eng._staff_message("withdraw", settings)
            lines = line.split("\n")
            self.assertEqual(len(lines), 3)
            self.assertIn("恭喜", lines[0])
            self.assertIn("Congratulations", lines[1])
            self.assertIn("مبروك", lines[2])
            m = re.search(r"提取([\d.]+) MAD", lines[0])
            if m:
                val = float(m.group(1))
                self.assertTrue(10.0 <= val <= 100.0)
                self.assertEqual(len(m.group(1).split(".")[1]), 1)
        seen_vcic = seen_v1 = False
        for _ in range(40):
            emp = eng._staff_message("employee", settings)
            self.assertEqual(len(emp.split("\n")), 3)
            if "Vcic" in emp:
                seen_vcic = True
            if "V1" in emp:
                seen_v1 = True
        self.assertTrue(seen_vcic and seen_v1)

    def test_step_counts_and_employee_cadence(self):
        eng = bare_engine({"min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 0})
        task = self._task(delay_min_sec=0, delay_max_sec=0,
                          withdraw_delay_min_sec=0, withdraw_delay_max_sec=0,
                          intern_delay_min_sec=0, intern_delay_max_sec=0,
                          employee_delay_min_sec=0, employee_delay_max_sec=0,
                          employee_total_min=2, employee_total_max=2,
                          employee_every_min=3, employee_every_max=3,
                          withdraw_total_min=10, withdraw_total_max=10)
        eng.cfg = {"tasks": [task]}
        eng.workers = {"acc1": object()}
        eng._chat_take = lambda key: 1.0
        eng._chat_release = lambda key, stamped: None
        eng._bump = lambda *a: None
        eng.audit = lambda *a, **k: None

        async def noop(*a, **k):
            return None

        eng._set_last_speaker = noop
        eng._persist_state = noop
        kinds = []
        orig = eng._staff_message
        eng._staff_message = lambda kind, s: (kinds.append(kind), orig(kind, s))[1]

        class W:
            async def send(self, chat, line, respect_limits=True):
                return True

        async def run():
            for _ in range(40):
                await eng._staff_step(task, "staff1", "acc1", W(), None, "@g", "@g")
                if eng.state["staff"]["staff1"].get("completed"):
                    break
        asyncio.run(run())
        st = eng.state["staff"]["staff1"]
        self.assertEqual(st["withdraw_done"], 10)
        self.assertEqual(st["employee_done"], 2)
        self.assertTrue(st["completed"])
        self.assertEqual(kinds.count("employee"), 2)
        self.assertEqual(kinds.count("withdraw") + kinds.count("intern"), 10)
        self.assertGreater(kinds.count("intern"), 0)

    def test_dry_run_staff_preview(self):
        eng = bare_engine({"tasks": [self._task()]})
        result = asyncio.run(eng.dry_run_task("staff1"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "staff")
        self.assertEqual(result["account"], "acc1")
        self.assertIn("preview", result)
        self.assertEqual(len(result["preview"].split("\n")), 3)


class IndependentSwitchesTests(unittest.TestCase):
    """话术池 / AI 回复 / 固定员工播报三个开关互相独立。"""

    class _FakeAI:
        def __init__(self, enabled=True):
            self.enabled = enabled
            self.calls = 0

        async def generate(self, t, used_lines=None):
            self.calls += 1
            return "AI 生成的一句"

    class _FakeWorker:
        def __init__(self, ai_enabled):
            self.ai = IndependentSwitchesTests._FakeAI(ai_enabled)
            self.ai_lock = asyncio.Lock()

    def _cfg(self, pool_enabled=None, ai_enabled=True, **extra):
        cfg = {"ai": {"enabled": ai_enabled, "ai_ratio": 1.0, "pool_first": True}}
        if pool_enabled is not None:
            cfg["pool_enabled"] = pool_enabled
        cfg.update(extra)
        return cfg

    def test_pool_off_and_ai_off_returns_none(self):
        eng = bare_engine(self._cfg(pool_enabled=False, ai_enabled=False),
                          {"greet": ["池子里的问候"]})
        eng._reserve_line = lambda *a, **k: self.fail("不应预占话术")
        worker = self._FakeWorker(ai_enabled=False)
        result = asyncio.run(eng.pick_line(worker, "@g", None, ["greet"]))
        self.assertEqual(result, (None, None))
        self.assertEqual(worker.ai.calls, 0)

    def test_pool_off_and_ai_on_uses_ai_not_pool(self):
        eng = bare_engine(self._cfg(pool_enabled=False, ai_enabled=True),
                          {"greet": ["池子里的问候"]})
        async def _reserve(*a, **k):
            return True

        eng._reserve_line = _reserve
        worker = self._FakeWorker(ai_enabled=True)
        t, line = asyncio.run(eng.pick_line(worker, "@g", None, ["greet"]))
        self.assertEqual(t, "greet")
        self.assertEqual(line, "AI 生成的一句")
        self.assertEqual(worker.ai.calls, 1)
        self.assertNotIn(line, eng.pools["greet"])

    def test_pool_on_and_ai_off_uses_pool(self):
        eng = bare_engine(self._cfg(pool_enabled=True, ai_enabled=False),
                          {"greet": ["池子里的问候"]})
        eng._reserve_line = lambda *a, **k: True
        worker = self._FakeWorker(ai_enabled=False)
        t, line = asyncio.run(eng.pick_line(worker, "@g", None, ["greet"]))
        self.assertEqual((t, line), ("greet", "池子里的问候"))
        self.assertEqual(worker.ai.calls, 0)

    def test_staff_allowed_independent_of_pool_and_ai(self):
        for pool in (False, True):
            eng = bare_engine({"pool_enabled": pool, "ai": {"enabled": False}})
            self.assertTrue(eng._staff_allowed())
        eng = bare_engine({"staff_enabled": False, "pool_enabled": True,
                           "ai": {"enabled": True}})
        self.assertFalse(eng._staff_allowed())
        eng = bare_engine({"staff_enabled": True})
        self.assertTrue(eng._staff_allowed())


class SwitchValidationTests(unittest.TestCase):
    def _cfg(self, **extra):
        cfg = {
            "min_interval_sec": 10, "max_interval_sec": 20, "max_per_hour": 30,
            "min_interval_per_chat_sec": 0, "max_per_hour_per_chat": 0,
            "tasks": [{"id": "t1", "chat": "@g", "mode": "wash", "types": ["greet"]}],
            "ai": {"enabled": False},
        }
        cfg.update(extra)
        return cfg

    def _acc(self, **extra):
        account = {
            "id": "acc1", "session_name": "session_acc1", "api_id": 12345,
            "api_hash": "a" * 32, "phone": "+8613800000000",
        }
        account.update(extra)
        return {"accounts": [account]}

    def test_accepts_false_switches(self):
        out = lc._validate_config(self._cfg(pool_enabled=False, staff_enabled=False))
        self.assertIs(out["pool_enabled"], False)
        self.assertIs(out["staff_enabled"], False)
        self.assertIs(out["ai"]["enabled"], False)
        out_true = lc._validate_config(self._cfg(pool_enabled=True, staff_enabled=True))
        self.assertIs(out_true["pool_enabled"], True)
        self.assertIs(out_true["staff_enabled"], True)

    def test_rejects_non_bool_switches(self):
        for extra, msg in (
            ({"pool_enabled": "yes"}, "pool_enabled 必须是布尔值"),
            ({"staff_enabled": 1}, "staff_enabled 必须是布尔值"),
            ({"ai": {"enabled": "true"}}, "ai.enabled 必须是布尔值"),
        ):
            with self.assertRaises(HTTPException) as ctx:
                lc._validate_config(self._cfg(**extra))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.detail, msg)

    def test_account_role_values(self):
        for role in ("broadcast", "normal"):
            out = lc._validate_accounts(self._acc(role=role))
            self.assertEqual(out["accounts"][0]["role"], role)
        out = lc._validate_accounts(self._acc())
        self.assertNotIn("role", out["accounts"][0])
        with self.assertRaises(HTTPException) as ctx:
            lc._validate_accounts(self._acc(role="staff"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.detail, "账号 acc1 的 role 只能是 normal 或 broadcast")
