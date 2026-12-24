"""只向进程内 ASGI 应用发送请求，所有目录项均为临时构造。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import preview


HOST = (b'host', b'localhost:8080')
ORIGIN = (b'origin', b'http://localhost:8080')


async def request(*headers, client=('127.0.0.1', 12345), scheme='http', method='GET',
                  path='/api/overview', app=preview.app, kind='http'):
    scope = {
        'type': kind, 'http_version': '1.1', 'method': method, 'scheme': scheme,
        'path': path, 'query_string': b'', 'headers': list(headers), 'client': client,
    }
    sent = []

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / 'preview'
        self.root.mkdir()
        self.enterContext(patch.object(preview, 'BASE', self.root))

    async def test_local_requests(self):
        for peer, scheme, host, origin in (
            ('127.0.0.1', 'http', b'localhost', None),
            ('127.0.0.1', 'http', b'LOCALHOST:1', b'http://localhost:1'),
            ('127.0.0.1', 'https', b'127.0.0.1:65535', b'https://127.0.0.1:65535'),
            ('127.0.0.1', 'http', b'localhost:80', b'http://localhost'),
            ('::1', 'https', b'[::1]', b'https://[::1]:443'),
            ('::1', 'http', b'[::1]:8080', b'http://[::1]:8080'),
        ):
            with self.subTest(host=host, origin=origin):
                headers = [(b'Host', host), (b'sec-fetch-site', b'none')]
                if origin is not None:
                    headers = [(b'host', host), (b'origin', origin), (b'sec-fetch-site', b'same-origin')]
                sent = await request(*headers, scheme=scheme, client=(peer, 12345))
                self.assertEqual(sent[0]['status'], 200)
                self.assertIn((b'cache-control', b'no-store'), sent[0]['headers'])

    async def test_reject_invalid_host(self):
        for host in (b'', b'localhost:', b'localhost:0', b'localhost:65536', b'localhost:+1',
                     b'localhost:1234567890', b'localhost:80 ', b'localhost.', b'localhost.invalid',
                     b'127.1', b'127.0.0.2', b'0.0.0.0', b'::1', b'[::1]:', b'[::1]:0',
                     b'[::1]:65536', b'[::1]extra', b'[::1%lo]', b'[::]', b'[127.0.0.1]'):
            with self.subTest(host=host):
                self.assertEqual((await request((b'host', host)))[0]['status'], 403)

    async def test_reject_invalid_origin(self):
        for origin in (b'', b'null', b'https://localhost:8080', b'http://localhost',
                       b'http://127.0.0.1:8080', b'http://localhost:8081', b'http://localhost:',
                       b'http://user@localhost:8080', b'http://localhost:8080/', b'http://localhost:8080?',
                       b'http://localhost:8080#', b'http://localhost:8080\n', b' http://localhost:8080',
                       b'http://localhost:8080,http://localhost:8080'):
            with self.subTest(origin=origin):
                self.assertEqual((await request(HOST, (b'origin', origin)))[0]['status'], 403)
        self.assertEqual((await request(HOST, ORIGIN, scheme='https'))[0]['status'], 403)

    async def test_reject_missing_duplicate_cross_site_or_forwarded_headers(self):
        for headers in (
            (), (HOST, HOST), ((b'Host', b'other.invalid'), HOST), (HOST, ORIGIN, ORIGIN),
            (HOST, (b'Origin', b''), ORIGIN), (HOST, (b'Sec-Fetch-Site', b'Cross-Site')),
            (HOST, (b'sec-fetch-site', b'same-site')), (HOST, (b'sec-fetch-site', b'')),
            (HOST, (b'sec-fetch-site', b'cross-site'), (b'sec-fetch-site', b'none')),
            (HOST, (b'forwarded', b'for=127.0.0.1')), (HOST, (b'X-Forwarded-Host', b'localhost')),
            (HOST, (b'x-forwarded-proto', b'https')), (HOST, (b'x-real-ip', b'127.0.0.1')),
        ):
            with self.subTest(headers=headers):
                self.assertEqual((await request(*headers))[0]['status'], 403)
        for client in (None, ('192.0.2.1', 80), ('::ffff:127.0.0.1', 80)):
            with self.subTest(client=client):
                sent = await request(HOST, client=client)
                self.assertEqual(sent[0]['status'], 403)
                sent = await request(HOST, (b'x-forwarded-for', b'127.0.0.1'), client=client)
                self.assertEqual(sent[0]['status'], 403)

    async def test_proxy_mode_requires_shared_token(self):
        host = (b'host', b'tg.example.test')
        origin = (b'origin', b'https://tg.example.test')
        proto = (b'x-forwarded-proto', b'https')
        with patch.object(preview, 'PROXY_TOKEN', 'fixture-token'), \
                patch.object(preview, 'ALLOWED_HOSTS', {b'tg.example.test'}):
            good = await request(host, origin, proto, (b'x-tg-proxy', b'fixture-token'))
            self.assertEqual(good[0]['status'], 200)
            for headers in (
                (host, origin, proto),
                (host, origin, proto, (b'x-tg-proxy', b'wrong')),
                (host, origin, proto, (b'x-tg-proxy', b'fixture-token'), (b'x-tg-proxy', b'fixture-token')),
                ((b'host', b'other.test'), origin, proto, (b'x-tg-proxy', b'fixture-token')),
                (host, (b'origin', b'https://other.test'), proto, (b'x-tg-proxy', b'fixture-token')),
                (host, origin, (b'x-forwarded-proto', b'ftp'), (b'x-tg-proxy', b'fixture-token')),
            ):
                with self.subTest(headers=headers):
                    self.assertEqual((await request(*headers))[0]['status'], 403)
            remote = await request(host, origin, proto, (b'x-tg-proxy', b'fixture-token'),
                                   client=('192.0.2.1', 1234))
            self.assertEqual(remote[0]['status'], 403)
        self.assertEqual((await request(host, origin, proto))[0]['status'], 403)

    async def test_websocket_guard(self):
        async def accept(scope, receive, send):
            await send({'type': 'websocket.accept'})

        for scheme, origin, allowed in (('ws', ORIGIN[1], True), ('wss', ORIGIN[1], False),
                                        ('wss', b'https://localhost:8080', True), ('ws', b'', False)):
            with self.subTest(scheme=scheme, origin=origin):
                sent = await request(HOST, (b'origin', origin), scheme=scheme,
                                     kind='websocket', app=preview.LocalOnly(accept))
                self.assertEqual(sent, [{'type': 'websocket.accept'}] if allowed else
                                 [{'type': 'websocket.close', 'code': 1008}])

    async def test_counts_only_and_read_only(self):
        (self.root / 'logs').mkdir()
        for name in ('config.json', '.env.test', 'fixture.session', 'state.json',
                     'logs/fixture.log', 'pools.json', 'config.example.json', 'ignored'):
            (self.root / name).write_text('private-fixture', encoding='utf-8')
        with patch.object(Path, 'open', side_effect=AssertionError('unexpected file read')):
            sent = await request(HOST)
        self.assertEqual(sent[0]['status'], 200)
        self.assertEqual(json.loads(sent[1]['body']), {'counts': {
            'settings': 2, 'sessions': 1, 'history': 1, 'logs': 1, 'pool': 1, 'examples': 1,
        }})
        for method in ('POST', 'PUT', 'DELETE', 'PATCH'):
            with self.subTest(method=method):
                self.assertEqual((await request(HOST, method=method))[0]['status'], 405)
        self.assertEqual((await request(HOST, path='/config.json'))[0]['status'], 404)

    async def test_overview_only_serves_regular_template(self):
        web = self.root / 'web'
        web.mkdir()
        template = web / 'overview.html'
        template.write_text('fixture', encoding='utf-8')
        self.assertEqual((await request(HOST, path='/'))[1]['body'], b'fixture')
        outside = self.root.parent / 'outside'
        outside.mkdir()
        target = outside / 'overview.html'
        target.write_text('private-fixture', encoding='utf-8')
        template.unlink()
        template.symlink_to(target)
        self.assertEqual((await request(HOST, path='/overview'))[0]['status'], 404)
        template.unlink()
        web.rmdir()
        web.symlink_to(outside, target_is_directory=True)
        self.assertEqual((await request(HOST, path='/'))[0]['status'], 404)

    async def test_no_symlinks(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        target = outside / 'fixture.session'
        target.touch()
        (self.root / 'link.session').symlink_to(target)
        logs = self.root / 'logs'
        logs.symlink_to(outside, target_is_directory=True)
        sent = await request(HOST)
        counts = json.loads(sent[1]['body'])['counts']
        self.assertIsNone(counts['sessions'])
        self.assertIsNone(counts['logs'])
        logs.unlink()
        logs.mkdir()
        (logs / 'link').symlink_to(target)
        self.assertIsNone(preview.inventory(self.root)['logs'])
        alias = self.root.parent / 'alias'
        alias.symlink_to(outside, target_is_directory=True)
        self.assertEqual(preview.inventory(alias), dict.fromkeys(preview.GROUPS))
