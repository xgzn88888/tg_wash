"""离线验证两个入口，不启动监听或加载消息引擎。"""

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
        self.enterContext(patch.dict(sys.modules, engine=None, legacy_controller=None,
                                     ai_writer=None, telethon=None))
        sys.modules.pop('server', None)
        sys.modules.pop('preview', None)

    def test_import_shares_preview_app(self):
        import server
        import preview

        self.assertIs(server.app, preview.app)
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
                    self.run_server.assert_called_once_with(
                        namespace['app'], host='127.0.0.1', port=18765,
                        proxy_headers=False, access_log=False, ws='none',
                    )
