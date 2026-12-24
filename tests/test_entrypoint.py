"""离线验证完整控制台入口与只读预览入口；不启动监听或加载消息引擎。"""

import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.run_server = self.enterContext(patch('uvicorn.run'))
        self.enterContext(patch('engine.WashEngine.start', new=None))
        sys.modules.pop('server', None)
        sys.modules.pop('preview', None)

    def test_import_complete_console_app(self):
        import server
        import preview

        self.assertIsNot(server.app, preview.app)
        self.assertTrue(any(route.path == '/api/config' for route in server.app.routes))
        self.run_server.assert_not_called()

    def test_direct_start_stays_local(self):
        for entry in ('server.py', 'preview.py'):
            for remote in ({}, {'TG_WASH_ALLOW_REMOTE': '1'}):
                with self.subTest(entry=entry, remote=remote), patch.dict(
                    os.environ, PORT='18765', clear=True, **remote
                ):
                    sys.modules.pop('preview', None)
                    self.run_server.reset_mock()
                    namespace = runpy.run_path(str(ROOT / entry), run_name='__main__')
                    expected_index = 'preview.py' if entry == 'preview.py' else 'server.py'
                    self.assertIn(expected_index, namespace.get('__file__', expected_index))
                    kwargs = self.run_server.call_args.kwargs
                    expected_host = '0.0.0.0' if entry == 'server.py' and remote.get('TG_WASH_ALLOW_REMOTE') == '1' else '127.0.0.1'
                    self.assertEqual(kwargs['host'], expected_host)
                    self.assertEqual(kwargs['port'], 18765)
                    self.assertFalse(kwargs['proxy_headers'])
                    self.assertFalse(kwargs['access_log'])
                    self.assertEqual(kwargs.get('ws', 'auto'), 'auto' if entry == 'server.py' else 'none')
