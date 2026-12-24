"""仅用临时目录和虚拟数据验证存储，不启动服务。"""

import importlib.util
import os
import stat
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def load_module(name):
    # 独立加载，避免复用或覆盖其他测试持有的引擎和服务实例。
    path = Path(__file__).resolve().parents[1] / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StorageTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        for target in ('socket.socket.connect', 'socket.socket.connect_ex',
                       'socket.socket.sendto', 'socket.getaddrinfo', 'telethon.TelegramClient'):
            cls.enterClassContext(patch(target, side_effect=AssertionError(f'禁止调用 {target}')))
        cls.storage = load_module('engine')

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.pool_file = self.root / 'pools.json'
        self.state_file = self.root / 'state.json'
        self.enterContext(patch.object(self.storage, 'BASE', str(self.root)))
        with patch.dict(sys.modules, engine=self.storage):
            self.controller = load_module('legacy_controller')
        self.controller.BASE = self.root
        self.controller.engine = self.storage.WashEngine({}, {'accounts': []})
        self.engine = self.controller.engine
        self.enterContext(patch.object(self.engine, 'log'))
        self.original = self.engine.pools
        self.original['old'] = ['before']

    def assert_pools_preserved(self):
        self.assertIs(self.engine.pools, self.original)
        self.assertEqual(self.engine.pools, {'old': ['before']})

    async def test_reload_preserves_pools_on_missing_corrupt_or_invalid_data(self):
        for raw in (None, '{', 'null', '[]', '{"new":"text"}', '{"new":["ok", 1]}'):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.pool_file.write_text(raw, encoding='utf-8')
                await self.engine.reload_config()
                self.assert_pools_preserved()

    async def test_reload_empty_object_clears_pools_in_place(self):
        self.pool_file.write_text('{}', encoding='utf-8')
        await self.engine.reload_config()
        self.assertIs(self.engine.pools, self.original)
        self.assertEqual(self.engine.pools, {})

    async def test_api_write_error_preserves_pools_and_hides_path(self):
        original = b'{"old":["before"]}\n'
        self.pool_file.write_bytes(original)
        new = {'new': ['after']}
        error = OSError(f'write failed: {self.pool_file}')
        with patch.object(self.controller, 'save_json', side_effect=error) as save:
            with self.assertRaises(self.controller.HTTPException) as caught:
                await self.controller.api_pools_save({'pools': new})
        save.assert_awaited_once_with(str(self.pool_file), new)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertNotIn(str(self.root), str(caught.exception.detail))
        self.assertNotIn(self.pool_file.name, str(caught.exception.detail))
        self.assertEqual(self.pool_file.read_bytes(), original)
        self.assert_pools_preserved()

    async def test_api_rejects_missing_pools_key(self):
        with patch.object(self.controller, 'save_json') as save:
            with self.assertRaises(self.controller.HTTPException) as caught:
                await self.controller.api_pools_save({})
        self.assertEqual(caught.exception.status_code, 400)
        save.assert_not_called()
        self.assertFalse(self.pool_file.exists())
        self.assert_pools_preserved()

    async def test_replace_failure_preserves_file_and_removes_temp(self):
        original = b'{"version":1}\n'
        self.state_file.write_bytes(original)
        with patch('os.replace', side_effect=OSError('replace failed')) as replace:
            with self.assertRaises(OSError):
                await self.storage.save_json(str(self.state_file), {'version': 2})
        replace.assert_called_once()
        self.assertEqual(self.state_file.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.state_file])

    async def test_serialization_failure_preserves_file_and_removes_temp(self):
        original = b'{"version":1}\n'
        self.state_file.write_bytes(original)
        with self.assertRaises(TypeError):
            await self.storage.save_json(str(self.state_file), {'version': 2, 'bad': object()})
        self.assertEqual(self.state_file.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.state_file])

    async def test_new_file_is_private_with_umask_022(self):
        previous = os.umask(0o022)
        try:
            await self.storage.save_json(str(self.state_file), {'version': 1})
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(self.state_file.stat().st_mode), 0o600)
