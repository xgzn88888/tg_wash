"""本机只读预览。只按目录项计数，不加载账号、引擎或消息内容。"""

import hmac
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse

BASE = Path(__file__).resolve().parent
GROUPS = ('settings', 'sessions', 'history', 'logs', 'pool', 'examples')
LOCAL_HOST = re.compile(rb'(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?')
ANY_HOST = re.compile(rb'([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?|\[[0-9a-f:.]+\])(?::([0-9]{1,5}))?')

# 反向代理模式：仅当设置了共享令牌时启用，且请求必须来自回环地址并带该令牌。
PROXY_TOKEN = os.environ.get('TG_WASH_PROXY_TOKEN', '').strip()
PUBLIC_HOST = os.environ.get('TG_WASH_PUBLIC_HOST', '').strip().lower().encode()
ALLOWED_HOSTS = {b'localhost', b'127.0.0.1', b'[::1]'}
if PUBLIC_HOST:
    ALLOWED_HOSTS.add(PUBLIC_HOST)


def _authority(value, scheme, allowed=None):
    pattern = ANY_HOST if allowed is not None else LOCAL_HOST
    match = pattern.fullmatch(value.lower())
    if not match:
        return None
    host, port = match.groups()
    if allowed is not None and host not in allowed:
        return None
    port = int(port) if port else (443 if scheme == b'https' else 80)
    if 1 <= port <= 65535:
        return host, port
    return None


def _local_request(scope):
    peer = scope.get('client')
    if not peer or peer[0] not in ('127.0.0.1', '::1'):
        return False
    if scope['type'] == 'websocket':
        scheme = {'ws': b'http', 'wss': b'https'}.get(scope.get('scheme', 'ws'))
    else:
        scheme = {'http': b'http', 'https': b'https'}.get(scope.get('scheme', 'http'))
    if not scheme:
        return False

    headers = {}
    token = None
    forwarded = False
    for key, value in scope.get('headers', ()):
        key = key.lower()
        if key == b'x-tg-proxy':
            if token is not None:
                return False
            token = value
            continue
        if key == b'x-forwarded-proto':
            if key in headers:
                return False
            headers[key] = value
            continue
        if key in (b'forwarded', b'x-real-ip') or key.startswith(b'x-forwarded-'):
            forwarded = True
            continue
        if key in (b'host', b'origin', b'sec-fetch-site'):
            if key in headers:
                return False
            headers[key] = value

    proxied = bool(PROXY_TOKEN) and token is not None and hmac.compare_digest(
        token, PROXY_TOKEN.encode()
    )
    if proxied:
        proto = headers.pop(b'x-forwarded-proto', b'').lower()
        if proto not in (b'http', b'https'):
            return False
        scheme = proto
        allowed = ALLOWED_HOSTS
    else:
        if token is not None or forwarded or b'x-forwarded-proto' in headers:
            return False
        allowed = None

    if headers.get(b'sec-fetch-site', b'none').lower() not in (b'none', b'same-origin'):
        return False
    host = _authority(headers.get(b'host', b''), scheme, allowed)
    if host is None:
        return False
    if b'origin' not in headers:
        return True
    origin_scheme, _, authority = headers[b'origin'].partition(b'://')
    return origin_scheme.lower() == scheme and _authority(authority, scheme, allowed) == host


class LocalOnly:
    """HTTP 与 WebSocket 共用本机边界；不信任代理头或跨站页面。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        if not _local_request(scope):
            if scope['type'] == 'websocket':
                return await send({'type': 'websocket.close', 'code': 1008})
            return await PlainTextResponse('Local access only', status_code=403)(scope, receive, send)

        async def private_send(message):
            if message['type'] == 'http.response.start':
                message['headers'] = [
                    *message.get('headers', ()),
                    (b'cache-control', b'no-store'), (b'x-content-type-options', b'nosniff'),
                    (b'referrer-policy', b'no-referrer'), (b'x-frame-options', b'DENY'),
                ]
            await send(message)

        await self.app(scope, receive, private_send)


def group_for(name):
    if name in ('config.json', 'accounts.json', '.env') or name.startswith('.env.'):
        return 'settings'
    if name.endswith(('.session', '.session-journal', '.session-shm', '.session-wal')):
        return 'sessions'
    if name in ('state.json', 'style_profile.json'):
        return 'history'
    if name == 'pools.json':
        return 'pool'
    if name in ('accounts.example.json', 'config.example.json'):
        return 'examples'
    return None


@contextmanager
def _directory(name, parent=None):
    """用描述符固定目录，避免检查与访问之间被替换成符号链接。"""
    if not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd:
        raise OSError('No safe directory access')
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _log_count(root_fd):
    count = 0
    try:
        with _directory('logs', root_fd) as fd, os.scandir(fd) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    return None
                count += 1
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    return count


def inventory(root):
    """限定项目根目录和 logs 的直接文件。None 表示未知，不能当成零。"""
    counts = dict.fromkeys(GROUPS, 0)
    if os.scandir not in os.supports_fd:
        return dict.fromkeys(GROUPS, None)
    try:
        with _directory(root) as root_fd, os.scandir(root_fd) as entries:
            for entry in entries:
                key = group_for(entry.name)
                if key and counts[key] is not None:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            counts[key] += 1
                        else:
                            counts[key] = None
                    except OSError:
                        counts[key] = None
            counts['logs'] = _log_count(root_fd)
    except OSError:
        return dict.fromkeys(GROUPS, None)
    return counts


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(LocalOnly)


@app.get('/', response_class=HTMLResponse)
@app.get('/overview', response_class=HTMLResponse)
def overview():
    try:
        with _directory(BASE) as root_fd, _directory('web', root_fd) as web_fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open('overview.html', flags, dir_fd=web_fd), 'rb') as page:
                info = os.fstat(page.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise HTTPException(status_code=404)
                html = page.read()
    except OSError:
        raise HTTPException(status_code=404) from None
    return HTMLResponse(html, headers={
        'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                   "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    })


@app.get('/api/overview')
def summary():
    return {'counts': inventory(BASE)}


def main():
    import uvicorn
    port = os.environ.get('PORT') or '8080'
    if not re.fullmatch(r'[1-9][0-9]{0,4}', port) or int(port) > 65535:
        raise SystemExit('PORT 必须是 1 至 65535 的十进制整数。')
    uvicorn.run(app, host='127.0.0.1', port=int(port),
                proxy_headers=False, access_log=False, ws='none')


if __name__ == '__main__':
    main()
