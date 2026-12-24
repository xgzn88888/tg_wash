"""使用虚拟配置、临时目录及进程内 ASGI 调用检查隐私边界。"""
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from test_preview import HOST, request
from test_storage import load_module


class PrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for target in ('socket.socket.connect', 'socket.socket.connect_ex', 'socket.getaddrinfo',
                       'socket.socket.sendto', 'telethon.TelegramClient'):
            self.enterContext(patch(target, side_effect=AssertionError(f'禁止调用 {target}')))
        self.storage = load_module('engine')
        self.storage.BASE = str(self.root)
        with patch.dict(sys.modules, engine=self.storage):
            self.controller = load_module('legacy_controller')
        self.controller.BASE = self.root
        self.controller.engine = self.storage.WashEngine({}, {'accounts': []})

    def test_data_paths_cannot_target_other_files(self):
        for field, valid in [('pool_file', 'pools.json'), ('state_file', 'state.json')]:
            self.assertEqual(self.controller._safe_project_path(valid, field), self.root / valid)
            for name in ('accounts.json', 'config.json', 'engine.py', 'style_profile.json',
                         'state.json' if field == 'pool_file' else 'pools.json',
                         'user.session', '../other.json', 'web/overview.html', 'bad\x00path'):
                with self.subTest(field=field, name=name):
                    with self.assertRaises(self.controller.HTTPException) as error:
                        self.controller._safe_project_path(name, field)
                    self.assertEqual(error.exception.status_code, 400)
            (self.root / valid).symlink_to('accounts.json')
            with self.assertRaises(self.controller.HTTPException):
                self.controller._safe_project_path(valid, field)

    async def test_reject_hardlinked_template_and_data(self):
        import preview
        private = self.root / 'accounts.json'
        private.write_text('private-fixture', encoding='utf-8')
        (self.root / 'web').mkdir()
        (self.root / 'web' / 'overview.html').hardlink_to(private)
        (self.root / 'pools.json').hardlink_to(private)
        with patch.object(preview, 'BASE', self.root):
            response = await request(HOST, path='/', app=load_module('server').app)
            self.assertEqual(response[0]['status'], 404)
            self.assertNotIn(b'private-fixture', response[1]['body'])
        with self.assertRaises(self.controller.HTTPException):
            await self.controller.api_pools_save({'pools': {}})
        self.assertEqual(private.read_text(encoding='utf-8'), 'private-fixture')

    async def test_sensitive_routes_not_exposed(self):
        import preview
        with patch.object(preview, 'BASE', self.root), patch.dict(os.environ, TG_WASH_ALLOW_REMOTE='1'):
            app = load_module('server').app
            remote = await request(HOST, app=app, client=('192.0.2.1', 1234))
            self.assertEqual(remote[0]['status'], 403)
            self.assertEqual((await request(HOST, app=app))[0]['status'], 200)
            # 完整控制台的敏感路由必须存在，但对非本机来源一律 403。
            for path in ('/api/config', '/api/status', '/api/stats', '/api/style'):
                with self.subTest(path=path):
                    self.assertEqual((await request(HOST, path=path, app=app))[0]['status'], 200)
                    self.assertEqual(
                        (await request(HOST, path=path, app=app, client=('192.0.2.1', 1234)))[0]['status'],
                        403,
                    )
            self.assertTrue([route.path for route in app.routes if 'POST' in (getattr(route, 'methods', None) or ())])

    def test_no_sensitive_log_fanout(self):
        marker = 'private-fixture-93811'
        instance = self.controller.engine
        output = io.StringIO()
        with redirect_stdout(output), patch.object(instance, 'emit') as emit:
            instance.log(marker)
        self.assertNotIn(marker, output.getvalue())
        self.assertNotIn(marker, str(instance.logs))
        self.assertNotIn(marker, str(emit.call_args_list))
        self.assertFalse((self.root / 'logs').exists())

    async def test_no_chat_data_in_outbound_payload(self):
        marker = 'private-fixture-93811'
        writer = self.storage.AIWriter({'enabled': True, 'api_key': 'fake', 'style_examples': [marker], 'persona': marker})
        self.addAsyncCleanup(writer.close)
        writer.style_profile = marker
        captured = []

        def intercept(req):
            captured.append((str(req.url), dict(req.headers), req.content.decode('utf-8')))
            return httpx.Response(200, json={'choices': [{'message': {'content': ''}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(intercept)) as client:
            with patch.object(writer, '_client', client):
                await writer.generate(marker, context=[marker], used_lines=[marker], last_speaker=marker)
        self.assertTrue(captured, '应实际检查 HTTP 客户端序列化后的请求')
        self.assertNotIn(marker, repr(captured))

    async def test_reload_rejects_redirect_before_mutation(self):
        instance = self.controller.engine
        for field in ('state_file', 'pool_file'):
            with self.subTest(field=field):
                (self.root / 'config.json').write_text('{"%s":"accounts.json"}' % field)
                with self.assertRaises(ValueError):
                    await instance.reload_config()
                self.assertEqual(instance.cfg, {})
                self.assertFalse((self.root / 'accounts.json').exists())

    async def test_error_log_omits_service_details(self):
        marker = 'private-network-error'
        writer = self.storage.AIWriter({'enabled': True, 'api_key': 'fake'})
        self.addAsyncCleanup(writer.close)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(writer._client, 'post', side_effect=OSError(marker)):
            self.assertIsNone(await writer._request({}))
        self.assertNotIn(marker, output.getvalue())
