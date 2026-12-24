"""本地完整控制台入口：保留旧控制台路由，但沿用脱敏与输入校验。

默认只监听 127.0.0.1。若需要远程访问，明确设置 TG_WASH_ALLOW_REMOTE=1，
并在受信任的反向代理或 SSH 隧道后使用；不要直接暴露到公网。
"""
import asyncio
import io
import os
import sys
import logging
from pathlib import Path

import segno

from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

import diagnostics
import legacy_controller as controller
from engine import EVENT_SUBS, WashEngine, load_json
import preview
from preview import LocalOnly, inventory

BASE = Path(__file__).resolve().parent
app = FastAPI(title="TG 群聊总控制台", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(LocalOnly)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    if any(err.get("type") == "json_invalid" for err in errors):
        return JSONResponse({"ok": False, "error": "请求体不是合法 JSON"}, status_code=400)
    return JSONResponse({"detail": jsonable_errors(errors)}, status_code=422)


def jsonable_errors(errors):
    out = []
    for err in errors:
        item = {k: v for k, v in err.items() if k != "ctx"}
        out.append(item)
    return out

cfg = load_json(BASE / "config.json", {})
if not isinstance(cfg, dict):
    cfg = {}
accounts_cfg = load_json(BASE / "accounts.json", {"accounts": []})
if not isinstance(accounts_cfg, dict):
    accounts_cfg = {"accounts": []}
engine = WashEngine(cfg, accounts_cfg)
controller.engine = engine


@app.get("/", response_class=HTMLResponse)
async def index():
    page = preview.BASE / "web" / "overview.html"
    try:
        info = page.lstat()
        if not page.is_file() or page.is_symlink() or info.st_nlink != 1:
            raise HTTPException(status_code=404)
        return HTMLResponse(page.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(status_code=404) from None


@app.post("/api/start")
async def api_start():
    return await controller.api_start()


@app.post("/api/stop")
async def api_stop():
    await controller.api_stop()
    return {"ok": True}


@app.get("/api/status")
async def api_status():
    return await controller.api_status()


@app.get("/api/config")
async def api_config():
    return await controller.api_config()


@app.post("/api/config")
async def api_config_save(payload: dict):
    return await controller.api_config_save(payload)


@app.post("/api/login/send_code")
async def api_login_send(payload: dict):
    return await controller.api_login_send(payload)


@app.get("/api/login/status/{acc_id}")
async def api_login_status(acc_id: str):
    return await controller.api_login_status(acc_id)


@app.post("/api/login/resend")
async def api_login_resend(payload: dict):
    return await controller.api_login_resend(payload)


@app.post("/api/login/qr")
async def api_login_qr(payload: dict):
    """扫码登录：不需要短信验证码，用已登录的手机 Telegram 扫一下即可。"""
    return await controller.api_login_qr(payload)


@app.post("/api/login/qr/refresh")
async def api_login_qr_refresh(payload: dict):
    return await controller.api_login_qr_refresh(payload)


@app.get("/api/login/qr/{acc_id}.png")
async def api_login_qr_png(acc_id: str):
    """把当前账号的 tg://login 令牌渲染成二维码 PNG。"""
    info = engine.logins.get(str(acc_id)) or {}
    url = info.get("qr_url")
    if not url:
        raise HTTPException(status_code=404, detail="没有可用的二维码")
    buffer = io.BytesIO()
    segno.make(url, error="m").save(buffer, kind="png", scale=6, border=2)
    return Response(
        content=buffer.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.post("/api/login/submit")
async def api_login_submit(payload: dict):
    return await controller.api_login_submit(payload)


@app.post("/api/logout")
async def api_logout(payload: dict):
    return await controller.api_logout(payload)


@app.post("/api/task/toggle")
async def api_task_toggle(payload: dict):
    return await controller.api_task_toggle(payload)


@app.post("/api/accounts/delete")
async def accounts_delete(payload: dict = Body(...)):
    return await controller.api_accounts_delete(payload)


@app.post("/api/accounts")
async def api_accounts_save(payload: dict):
    return await controller.api_accounts_save(payload)


@app.post("/api/tasks")
async def api_tasks_save(payload: dict):
    return await controller.api_tasks_save(payload)


@app.post("/api/pools")
async def api_pools_save(payload: dict):
    return await controller.api_pools_save(payload)


@app.post("/api/style/learn")
async def api_style_learn(payload: dict):
    return await controller.api_style_learn(payload)


@app.get("/api/style")
async def api_style_get():
    return await controller.api_style_get()


@app.get("/api/stats")
async def api_stats():
    return await controller.api_stats()

@app.post("/api/tasks/upsert")
async def api_tasks_upsert(payload: dict = Body(...)):
    return await controller.api_tasks_upsert(payload)


@app.post("/api/tasks/delete")
async def api_tasks_delete(payload: dict = Body(...)):
    return await controller.api_tasks_delete(payload)


@app.post("/api/tasks/check_chat")
async def api_tasks_check_chat(payload: dict = Body(...)):
    return await controller.api_tasks_check_chat(payload)


@app.post("/api/tasks/dry_run")
async def api_tasks_dry_run(payload: dict = Body(...)):
    return await controller.api_tasks_dry_run(payload)


@app.get("/api/backups")
async def api_backups_list():
    return controller.api_backups_list()


@app.post("/api/backups/restore")
async def api_backups_restore(payload: dict = Body(...)):
    return await controller.api_backups_restore(payload)


@app.post("/api/ai/test")
async def api_ai_test():
    return await controller.api_ai_test()




@app.get("/api/diagnostics")
async def api_diagnostics():
    """真实自检：配置文件、权限、账号、话术池、任务、网络、AI 与运行环境。"""
    return JSONResponse(await diagnostics.run(str(preview.BASE), engine))


@app.get("/api/overview")
async def api_overview():
    """只读目录计数，供完整控制台的本地检查页使用。"""
    return {"counts": inventory(BASE)}


@app.websocket("/ws")
async def ws(websocket: WebSocket, token: str = ""):
    want = str((engine.cfg.get("ws_token") or "")).strip()
    if want and token != want:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    q = asyncio.Queue(maxsize=500)
    EVENT_SUBS.append(q)

    async def _watch_disconnect():
        try:
            while True:
                await websocket.receive_text()
        except Exception:
            return

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        while not watcher.done():
            try:
                item = await asyncio.wait_for(q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if watcher.done():
                break
            await websocket.send_text(__import__("json").dumps(item, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        watcher.cancel()
        if q in EVENT_SUBS:
            EVENT_SUBS.remove(q)


def main():
    import uvicorn
    port = os.environ.get("PORT") or "8080"
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise SystemExit("PORT 必须是 1 至 65535 的十进制整数。")
    host = "0.0.0.0" if os.environ.get("TG_WASH_ALLOW_REMOTE") == "1" else "127.0.0.1"
    uvicorn.run(
        app,
        host=host,
        port=int(port),
        proxy_headers=False,
        access_log=False,
        ws="auto",
        log_config=None,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
