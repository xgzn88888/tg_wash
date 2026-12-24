import asyncio
import unittest

import engine as engine_mod


class FakeDialog:
    def __init__(self, name, entity):
        self.name = name
        self.entity = entity


class FakeEntity:
    def __init__(self, title, eid=123, participants=10):
        self.title = title
        self.id = eid
        self.participants_count = participants


class FakeClient:
    def __init__(self, dialogs, authorized=True, direct=None):
        self.dialogs = dialogs
        self.authorized = authorized
        self.direct = direct

    async def get_entity(self, text):
        if self.direct is not None and text == self.direct[0]:
            return self.direct[1]
        raise ValueError("Cannot find any entity corresponding to the requested peer")

    async def get_dialogs(self, limit=300):
        return self.dialogs[:limit]

    async def is_user_authorized(self):
        return self.authorized


class FakeWorker:
    def __init__(self, client):
        self.client = client
        self.banned_chats = set()


def bare_engine(workers=None):
    eng = engine_mod.WashEngine.__new__(engine_mod.WashEngine)
    eng.workers = workers or {}
    eng.accounts_cfg = {"accounts": []}
    eng.cfg = {}
    return eng


class ChatResolveTests(unittest.TestCase):
    def test_find_dialog_exact_and_partial(self):
        client = FakeClient([
            FakeDialog("Other Group", FakeEntity("Other Group")),
            FakeDialog("Test Group", FakeEntity("target", 999)),
        ])
        ent = asyncio.run(engine_mod.WashEngine._find_dialog(client, "Test Group"))
        self.assertEqual(ent.id, 999)
        ent2 = asyncio.run(engine_mod.WashEngine._find_dialog(client, "test"))
        self.assertEqual(ent2.id, 999)
        self.assertIsNone(asyncio.run(engine_mod.WashEngine._find_dialog(client, "不存在")))

    def test_resolve_entity_falls_back_to_dialogs(self):
        client = FakeClient([FakeDialog("Target", FakeEntity("Target", 42))])
        ent = asyncio.run(bare_engine()._resolve_entity(client, "Target"))
        self.assertEqual(ent.id, 42)

    def test_resolve_entity_prefers_direct_lookup(self):
        direct = FakeEntity("Direct", 7)
        client = FakeClient([], direct=("@group", direct))
        ent = asyncio.run(bare_engine()._resolve_entity(client, "@group"))
        self.assertIs(ent, direct)

    def test_resolve_chat_accepts_group_name(self):
        ent = FakeEntity("Test Group", 1000000001, 5038)
        client = FakeClient([FakeDialog(ent.title, ent)])
        eng = bare_engine({"acc2": FakeWorker(client)})
        eng._mask_title = lambda t: (t[:1] + "***" + t[-1:]) if t else None
        out = asyncio.run(eng.resolve_chat(ent.title))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["id"], 1000000001)
        self.assertEqual(out["participants"], 5038)
        self.assertEqual(out["account"], "acc2")

    def test_resolve_chat_skips_unauthorized_account(self):
        ent = FakeEntity("Target", 55, 3)
        bad = FakeClient([], authorized=False)
        good = FakeClient([FakeDialog(ent.title, ent)])
        eng = bare_engine({"acc1": FakeWorker(bad), "acc2": FakeWorker(good)})
        eng._mask_title = lambda t: t
        out = asyncio.run(eng.resolve_chat("Target"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["account"], "acc2")


if __name__ == "__main__":
    unittest.main()
