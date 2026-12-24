"""旧控制器离线复检函数。不注册路由，不从项目配置自动装载账号。"""
import asyncio
import json
import os
import re
import shutil
import time
from datetime import datetime
from copy import deepcopy
from pathlib import Path

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from engine import data_path, load_json, save_json

BASE = Path(__file__).resolve().parent
# 仅由隔离测试显式注入，导入本模块不实例化引擎。
engine = None
_api_lock = asyncio.Lock()

_MASK = "••••••"
_SECRET_KEYS = {
    "api_key", "api_hash", "phone", "password", "ws_token",
    "phone_code_hash", "token", "authorization", "username",
}


def _mask_sensitive(value, key=None):
    """返回给浏览器的脱敏副本，保留非敏感配置的可编辑性。"""
    if key in _SECRET_KEYS:
        return _MASK if value not in (None, "") else value
    if isinstance(value, dict):
        return {k: _mask_sensitive(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_sensitive(v, key) for v in value]
    return value


def _merge_sensitive(old, new, key=None):
    """合并浏览器编辑，脱敏占位值继续沿用服务端旧值。"""
    if key in _SECRET_KEYS and (new is None or new == _MASK):
        return deepcopy(old)
    if isinstance(old, dict) and isinstance(new, dict):
        merged = deepcopy(old)
        for k, value in new.items():
            merged[k] = _merge_sensitive(old.get(k), value, k)
        return merged
    if isinstance(new, list):
        if key == "tasks" and isinstance(old, list):
            # 任务按 id 合并，避免重排/增删后按下标继承到别的任务字段。
            old_by_id = {
                str(item.get("id")): item for item in old
                if isinstance(item, dict) and item.get("id") is not None
            }
            merged = []
            for item in new:
                if isinstance(item, dict) and item.get("id") is not None:
                    old_item = old_by_id.get(str(item.get("id")))
                    merged.append(
                        _merge_sensitive(old_item, item)
                        if old_item is not None else deepcopy(item)
                    )
                else:
                    merged.append(deepcopy(item))
            return merged
        if isinstance(old, list) and key not in _SECRET_KEYS:
            return [
                _merge_sensitive(old[i] if i < len(old) else None, value)
                for i, value in enumerate(new)
            ]
        return deepcopy(new)
    return deepcopy(new)


def _merge_accounts(old, new):
    """按账号 id 合并列表，避免账号重排后把密钥合并到错误账号。"""
    if not isinstance(new, dict) or not isinstance(new.get("accounts"), list):
        return deepcopy(new)
    old_items = old.get("accounts", []) if isinstance(old, dict) else []
    old_by_id = {
        str(item.get("id")): item for item in old_items
        if isinstance(item, dict) and item.get("id") is not None
    }
    merged = deepcopy(new)
    merged["accounts"] = [
        _merge_sensitive(old_by_id.get(str(item.get("id")), {}), item)
        if isinstance(item, dict) else item
        for item in new["accounts"]
    ]
    return merged


def _require_dict(payload):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body 必须是对象")
    return payload


def _require_text(value, field, max_len=256, required=True):
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise HTTPException(status_code=400, detail=f"{field} 无效")
    text = str(value).strip()
    if required and not text:
        raise HTTPException(status_code=400, detail=f"{field} 无效")
    if len(text) > max_len:
        raise HTTPException(status_code=400, detail=f"{field} 过长")
    return text


def _bounded_int(value, field, low, high, default=None):
    if value is None and default is not None:
        return default
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{field} 无效")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} 无效")
    if not low <= result <= high:
        raise HTTPException(status_code=400, detail=f"{field} 超出范围")
    return result


def _safe_project_path(value, field):
    try:
        return data_path(BASE, field, value)
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="数据文件名或类型无效") from None


SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RESERVED_SESSION_NAMES = {
    "config", "accounts", "pools", "state", "server", "engine",
    "legacy_controller", "diagnostics", "ai_writer", "preview",
    "style_profile", "requirements", "readme",
}
RESERVED_SESSION_SUFFIXES = (".json", ".py", ".md", ".session")


def _validate_accounts(data):
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        raise HTTPException(status_code=400, detail="accounts 必须是 {accounts: []}")
    seen = set()
    seen_sessions = set()
    for account in data["accounts"]:
        if not isinstance(account, dict):
            raise HTTPException(status_code=400, detail="每个账号必须是对象")
        account_id = _require_text(account.get("id"), "账号 id", 80)
        if account_id in seen:
            raise HTTPException(status_code=400, detail=f"账号 id 重复: {account_id}")
        seen.add(account_id)
        session_name = _require_text(account.get("session_name"), "session_name", 128)
        if session_name.lower().endswith(".session"):
            session_name = session_name[:-len(".session")]
            account["session_name"] = session_name
        if not SESSION_NAME_RE.fullmatch(session_name):
            raise HTTPException(
                status_code=400,
                detail="session_name 只能包含字母、数字、下划线和连字符",
            )
        lowered = session_name.lower()
        if lowered in RESERVED_SESSION_NAMES or lowered.endswith(RESERVED_SESSION_SUFFIXES):
            raise HTTPException(
                status_code=400,
                detail=f"session_name 不能使用保留名: {session_name}",
            )
        session_key = lowered
        if session_key in seen_sessions:
            raise HTTPException(status_code=400, detail=f"session_name 重复: {session_name}")
        seen_sessions.add(session_key)
        api_id = account.get("api_id")
        raw_hash = account.get("api_hash")
        id_missing = api_id in (None, "", "YOUR_API_ID")
        hash_missing = raw_hash in (None, "", "YOUR_API_HASH")
        if id_missing and hash_missing:
            pass  # 都留空：运行时回退到内置默认凭据
        elif id_missing or hash_missing:
            raise HTTPException(
                status_code=400,
                detail=f"账号 {account_id} 的 api_id 和 api_hash 必须同时填写，或都留空使用内置凭据",
            )
        else:
            if isinstance(api_id, bool) or not isinstance(api_id, int) or api_id <= 0:
                raise HTTPException(status_code=400, detail=f"账号 {account_id} 的 api_id 无效")
            _require_text(api_hash := account.get("api_hash"), f"账号 {account_id} 的 api_hash", 128)
        phone = account.get("phone")
        if phone is not None and not isinstance(phone, str):
            raise HTTPException(status_code=400, detail=f"账号 {account_id} 的 phone 无效")
        if isinstance(phone, str) and len(phone) > 40:
            raise HTTPException(status_code=400, detail=f"账号 {account_id} 的 phone 过长")
        if "enabled" in account and not isinstance(account["enabled"], bool):
            raise HTTPException(status_code=400, detail=f"账号 {account_id} 的 enabled 必须是布尔值")
        if "role" in account and account["role"] is not None:
            if account["role"] not in ("normal", "broadcast"):
                raise HTTPException(
                    status_code=400,
                    detail=f"账号 {account_id} 的 role 只能是 normal 或 broadcast",
                )
        proxy = account.get("proxy")
        if proxy is not None:
            if not isinstance(proxy, dict):
                raise HTTPException(status_code=400, detail=f"账号 {account_id} 的 proxy 无效")
            _require_text(proxy.get("addr"), f"账号 {account_id} 的 proxy.addr", 255)
            _bounded_int(proxy.get("port"), f"账号 {account_id} 的 proxy.port", 1, 65535)
    return data


ALLOWED_TASK_TYPES = {
    "greet", "agree", "question", "share", "light",
    "followup", "hype", "qa",
}


def _validate_config(data):
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="config 必须是对象")
    result = deepcopy(data)
    for field in ("pool_file", "state_file"):
        if field in result:
            result[field] = os.path.relpath(_safe_project_path(result[field], field), BASE)
    tasks = result.get("tasks", [])
    if not isinstance(tasks, list):
        raise HTTPException(status_code=400, detail="tasks 必须是数组")
    seen = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise HTTPException(status_code=400, detail="每个 task 必须是对象")
        tid = _require_text(task.get("id"), "任务 id", 80)
        if tid in seen:
            raise HTTPException(status_code=400, detail=f"任务 id 重复: {tid}")
        seen.add(tid)
        _require_text(task.get("chat"), f"任务 {tid} 的 chat", 512)
        if task.get("mode", "wash") not in {"wash", "hype", "staff"}:
            raise HTTPException(status_code=400, detail=f"任务 {tid} 的 mode 无效")
        if task.get("mode") == "staff":
            accounts = task.get("accounts")
            if not isinstance(accounts, list) or len(accounts) != 1:
                raise HTTPException(status_code=400, detail=f"任务 {tid} 的固定员工播报必须绑定 1 个账号")
            _clean_staff(task.get("staff"))
        if "enabled" in task and not isinstance(task["enabled"], bool):
            raise HTTPException(status_code=400, detail=f"任务 {tid} 的 enabled 必须是布尔值")
        if "types" in task:
            types = task.get("types")
            if (
                not isinstance(types, list)
                or not all(
                    isinstance(t, str) and t.strip() and t in ALLOWED_TASK_TYPES
                    for t in types
                )
            ):
                raise HTTPException(status_code=400, detail=f"任务 {tid} 的 types 含非法值")
        if "accounts" in task:
            accounts = task.get("accounts")
            if not isinstance(accounts, list) or not all(isinstance(a, str) for a in accounts):
                raise HTTPException(status_code=400, detail=f"任务 {tid} 的 accounts 无效")
            if engine is not None:
                known_accounts = _account_ids()
                missing = [a for a in accounts if a not in known_accounts]
                if missing:
                    raise HTTPException(
                        status_code=400,
                        detail=f"任务 {tid} 的 accounts 含不存在的账号: {', '.join(missing)}",
                    )
        if "weight" in task:
            try:
                weight = float(task["weight"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"任务 {tid} 的 weight 无效")
            if weight <= 0 or weight > 100:
                raise HTTPException(status_code=400, detail=f"任务 {tid} 的 weight 超出范围")
    quiet = result.get("quiet_hours")
    if quiet is not None:
        if not isinstance(quiet, list) or len(quiet) != 2:
            raise HTTPException(status_code=400, detail="quiet_hours 必须是两个小时组成的数组")
        for item in quiet:
            _bounded_int(item, "quiet_hours", 0, 24)
    for field, low, high in (
        ("min_interval_sec", 1, 3600), ("max_interval_sec", 1, 3600),
        ("max_per_hour", 1, 2000), ("min_interval_per_chat_sec", 0, 3600),
        ("max_per_hour_per_chat", 0, 2000),
    ):
        if field in result and result[field] is not None:
            result[field] = _bounded_int(result[field], field, low, high)
    if result.get("typing_cps") is not None:
        value = result["typing_cps"]
        if isinstance(value, bool):
            raise HTTPException(status_code=400, detail="typing_cps 无效")
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="typing_cps 无效")
        if not 1 <= value <= 200:
            raise HTTPException(status_code=400, detail="typing_cps 超出范围")
        result["typing_cps"] = value
    if "min_interval_sec" in result and "max_interval_sec" in result:
        if int(result["min_interval_sec"]) > int(result["max_interval_sec"]):
            raise HTTPException(status_code=400, detail="min_interval_sec 不能大于 max_interval_sec")
    if "banned_words" in result:
        words = result["banned_words"]
        if not isinstance(words, list):
            raise HTTPException(status_code=400, detail="banned_words 必须是数组")
        if len(words) > 500:
            raise HTTPException(status_code=400, detail="banned_words 最多 500 条")
        for word in words:
            if not isinstance(word, str):
                raise HTTPException(status_code=400, detail="banned_words 条目必须是字符串")
            _require_text(word, "banned_words 条目", 80)
    for field in ("hype", "style_learning"):
        if field in result and result[field] is not None and not isinstance(result[field], dict):
            raise HTTPException(status_code=400, detail=f"{field} 必须是对象")
    hype = result.get("hype")
    if isinstance(hype, dict):
        chain_min = _bounded_int(hype.get("chain_min", 2), "hype.chain_min", 1, 6)
        chain_max = _bounded_int(hype.get("chain_max", 3), "hype.chain_max", 1, 6)
        if chain_min > chain_max:
            raise HTTPException(status_code=400, detail="hype.chain_min 不能大于 hype.chain_max")
        hype["chain_min"] = chain_min
        hype["chain_max"] = chain_max
    style_cfg = result.get("style_learning")
    if isinstance(style_cfg, dict) and "chats" in style_cfg:
        chats = style_cfg["chats"]
        if not isinstance(chats, list) or len(chats) > 50:
            raise HTTPException(status_code=400, detail="style_learning.chats 最多 50 个群")
        for item in chats:
            _require_text(item, "style_learning.chats 条目", 512)
    for flag in ("pool_enabled", "staff_enabled"):
        if flag in result and not isinstance(result[flag], bool):
            raise HTTPException(status_code=400, detail=f"{flag} 必须是布尔值")
    ai = result.get("ai")
    if ai is not None and not isinstance(ai, dict):
        raise HTTPException(status_code=400, detail="ai 必须是对象")
    if isinstance(ai, dict):
        for flag in ("enabled", "pool_first", "persist_pool"):
            if flag in ai and not isinstance(ai[flag], bool):
                raise HTTPException(status_code=400, detail=f"ai.{flag} 必须是布尔值")
        if "base_url" in ai:
            base_url = ai["base_url"]
            if not isinstance(base_url, str):
                raise HTTPException(status_code=400, detail="ai.base_url 必须是字符串")
            if base_url and not base_url.startswith(("http://", "https://")):
                raise HTTPException(
                    status_code=400,
                    detail="ai.base_url 必须以 http:// 或 https:// 开头",
                )
        if "model" in ai:
            model = ai["model"]
            if not isinstance(model, str) or not model.strip():
                raise HTTPException(status_code=400, detail="ai.model 必须是非空字符串")
            if len(model.strip()) > 100:
                raise HTTPException(status_code=400, detail="ai.model 不能超过 100 个字符")
        if "temperature" in ai:
            value = ai["temperature"]
            if isinstance(value, bool):
                raise HTTPException(status_code=400, detail="ai.temperature 无效")
            try:
                temperature = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="ai.temperature 无效") from None
            if not 0 <= temperature <= 2:
                raise HTTPException(status_code=400, detail="ai.temperature 必须在 0 到 2 之间")
            ai["temperature"] = temperature
        if "max_tokens" in ai:
            value = ai["max_tokens"]
            if isinstance(value, bool):
                raise HTTPException(status_code=400, detail="ai.max_tokens 无效")
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="ai.max_tokens 无效") from None
            if not number.is_integer() or not 1 <= int(number) <= 4000:
                raise HTTPException(status_code=400, detail="ai.max_tokens 必须是 1 到 4000 的整数")
            ai["max_tokens"] = int(number)
        if "timeout_sec" in ai:
            value = ai["timeout_sec"]
            if isinstance(value, bool):
                raise HTTPException(status_code=400, detail="ai.timeout_sec 无效")
            try:
                timeout = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="ai.timeout_sec 无效") from None
            if not 1 <= timeout <= 120:
                raise HTTPException(status_code=400, detail="ai.timeout_sec 必须在 1 到 120 之间")
            ai["timeout_sec"] = int(timeout) if timeout.is_integer() else timeout
        if "context_messages" in ai:
            value = ai["context_messages"]
            if isinstance(value, bool):
                raise HTTPException(status_code=400, detail="ai.context_messages 无效")
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="ai.context_messages 无效") from None
            if not number.is_integer() or not 0 <= int(number) <= 50:
                raise HTTPException(
                    status_code=400,
                    detail="ai.context_messages 必须是 0 到 50 的整数",
                )
            ai["context_messages"] = int(number)
        if "ai_ratio" in ai:
            value = ai["ai_ratio"]
            if isinstance(value, bool):
                raise HTTPException(status_code=400, detail="ai.ai_ratio 无效")
            try:
                ratio = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="ai.ai_ratio 无效") from None
            if not 0 <= ratio <= 1:
                raise HTTPException(status_code=400, detail="ai.ai_ratio 必须在 0 到 1 之间")
            ai["ai_ratio"] = ratio
        if "extra_banned_words" in ai:
            extra = ai["extra_banned_words"]
            if not isinstance(extra, list):
                raise HTTPException(status_code=400, detail="ai.extra_banned_words 必须是数组")
            if len(extra) > 500:
                raise HTTPException(status_code=400, detail="ai.extra_banned_words 最多 500 条")
            for word in extra:
                if not isinstance(word, str):
                    raise HTTPException(
                        status_code=400,
                        detail="ai.extra_banned_words 条目必须是字符串",
                    )
                _require_text(word, "ai.extra_banned_words 条目", 80)
    return result


PHRASE_SEPARATORS = re.compile(r"[\r\n]+|[。！？!?；;，,、]+|[“”\"「」『』《》]+")
PHRASE_MAX = 120
PHRASE_MAX_ITEMS = 2000


def split_phrases(text, limit=PHRASE_MAX):
    """把一整段话术原文按换行、句号、问号、逗号、引号等自动切成分条话术。"""
    if not isinstance(text, str):
        return []
    out = []
    for raw in PHRASE_SEPARATORS.split(text):
        part = raw.strip().strip("\u3000 \t")
        if not part:
            continue
        while len(part) > limit:
            out.append(part[:limit])
            part = part[limit:].strip()
        if part and part not in out:
            out.append(part)
    return out


def normalize_pools(data):
    """接受「字符串自动切分」或「数组」两种写法，统一成去重的分条数组。"""
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="pools 必须是对象")
    result = {}
    for kind, value in data.items():
        kind = _require_text(kind, "话术类型", 64)
        if isinstance(value, str):
            items = split_phrases(value)
        elif isinstance(value, list):
            items = []
            for line in value:
                if not isinstance(line, str):
                    continue
                part = line.strip()
                if not part:
                    continue
                # 数组里的每一项本身就是一条完整话术，不再按逗号/句号拆分。
                if len(part) > PHRASE_MAX:
                    items.extend(split_phrases(part))
                else:
                    items.append(part)
        else:
            raise HTTPException(status_code=400, detail=f"话术池 {kind} 必须是文本或句子数组")
        clean = []
        for text in items:
            text = _require_text(text, f"话术池 {kind} 的句子", PHRASE_MAX)
            if text not in clean:
                clean.append(text)
        if len(clean) > PHRASE_MAX_ITEMS:
            raise HTTPException(status_code=400, detail=f"话术池 {kind} 最多 {PHRASE_MAX_ITEMS} 条")
        result[kind] = clean
    return result


def _validate_pools(data):
    return normalize_pools(data)


async def api_start():
    result = await engine.start()
    if isinstance(result, dict):
        return {"ok": bool(result.get("ok", True)), "workers": result.get("workers", 0),
                "msg": str(result.get("msg") or "")}
    return {"ok": True}


async def api_stop():
    await engine.stop()
    return {"ok": True}


async def api_status():
    return JSONResponse(engine.status())


async def api_config():
    async with engine._pool_lock:
        pools = deepcopy(engine.pools)
    return JSONResponse({
        "config": _mask_sensitive(deepcopy(engine.cfg)),
        "accounts": _mask_sensitive(deepcopy(engine.accounts_cfg)),
        "pools": pools,
    })


BACKUP_DIR = "backups"
BACKUP_KEEP = 20


def _backup(path):
    """覆盖前留一份时间戳副本，误操作可以直接回滚。"""
    try:
        source = str(path)
        if not os.path.isfile(source):
            return
        folder = os.path.join(str(BASE), BACKUP_DIR)
        os.makedirs(folder, exist_ok=True)
        os.chmod(folder, 0o700)
        base = os.path.basename(source)
        while True:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = os.path.join(folder, f"{base}.{stamp}.bak")
            if not os.path.exists(target):
                break
            time.sleep(0.2)
        shutil.copy2(source, target)
        os.chmod(target, 0o600)
        prefix = os.path.basename(source) + "."
        names = sorted(n for n in os.listdir(folder) if n.startswith(prefix))
        for old in names[:-BACKUP_KEEP]:
            os.remove(os.path.join(folder, old))
    except OSError:
        pass


async def _reload_saved(config=None, accounts=None):
    """串行保存配置并触发一次热更新。"""
    async with _api_lock:
        if config is not None:
            _backup(BASE / "config.json")
            await save_json(str(BASE / "config.json"), config)
        if accounts is not None:
            _backup(BASE / "accounts.json")
            await save_json(str(BASE / "accounts.json"), accounts)
        await engine.reload_config()


async def api_config_save(payload: dict):
    payload = _require_dict(payload)
    config = _validate_config(_merge_sensitive(engine.cfg, payload.get("config", engine.cfg)))
    accounts = _validate_accounts(_merge_accounts(engine.accounts_cfg, payload.get("accounts", engine.accounts_cfg)))
    await _reload_saved(config, accounts)
    return {"ok": True, "reloaded": True}


async def api_login_send(payload: dict):
    """登录第一步：向 Telegram 请求验证码（官方登录流程）。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    return JSONResponse(await engine.login_send_code(acc_id))


async def api_login_qr(payload: dict):
    """扫码登录：生成 tg:// 令牌二维码，等手机 Telegram 确认。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    return JSONResponse(await engine.login_qr(acc_id))


async def api_login_qr_refresh(payload: dict):
    """换取新的二维码令牌。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    return JSONResponse(await engine.login_qr_refresh(acc_id))


async def api_login_resend(payload: dict):
    """重新投递验证码：channel=auto 官方重发，channel=sms 强制短信。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    channel = str(payload.get("channel") or "auto")
    if channel not in ("auto", "sms"):
        raise HTTPException(status_code=400, detail="channel 只支持 auto 或 sms")
    return JSONResponse(await engine.login_resend(acc_id, channel))


async def api_login_status(acc_id: str):
    return JSONResponse(await engine.login_status(_require_text(acc_id, "acc_id", 80)))


async def api_login_submit(payload: dict):
    """登录第二/三步：验证码或两步验证密码。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    code = _require_text(payload.get("code"), "code", 64, required=False)
    password = payload.get("password")
    if password is not None:
        password = _require_text(password, "password", 256, required=False)
    return JSONResponse(await engine.login_submit(acc_id, code, password))


async def api_logout(payload: dict):
    """退出登录：清 Telegram 授权并删除本地会话文件。"""
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    return JSONResponse(await engine.logout(acc_id))


async def api_task_toggle(payload: dict):
    payload = _require_dict(payload)
    tid = _require_text(payload.get("id"), "id", 80)
    if not isinstance(payload.get("enabled"), bool):
        raise HTTPException(status_code=400, detail="enabled 必须是布尔值")
    async with _api_lock:
        config = deepcopy(engine.cfg)
        found = False
        for task in config.get("tasks", []):
            if str(task.get("id")) == tid:
                task["enabled"] = payload["enabled"]
                found = True
                break
        if not found:
            raise HTTPException(status_code=404, detail="任务不存在")
        config = _validate_config(config)
        _backup(BASE / "config.json")
        await save_json(str(BASE / "config.json"), config)
        reload_fn = getattr(engine, "reload_config", None)
        if callable(reload_fn):
            await reload_fn()
        else:
            engine.cfg.clear()
            engine.cfg.update(config)
    return {"ok": True, "enabled": payload["enabled"]}


async def api_accounts_save(payload: dict):
    payload = _require_dict(payload)
    raw_accounts = payload.get("accounts", {})
    if isinstance(raw_accounts, list):
        raw_accounts = {"accounts": raw_accounts}
    elif (
        isinstance(raw_accounts, dict)
        and isinstance(raw_accounts.get("accounts"), dict)
        and isinstance(raw_accounts["accounts"].get("accounts"), list)
    ):
        raw_accounts = raw_accounts["accounts"]
    if not isinstance(raw_accounts, dict):
        raw_accounts = {}
    accounts = _validate_accounts(_merge_accounts(engine.accounts_cfg, raw_accounts))
    await _reload_saved(None, accounts)
    return {"ok": True}


async def api_accounts_delete(payload: dict):
    """删除账号：停 worker、丢登录态、删会话文件、从 accounts.json 移除。

    有任务显式引用该账号时先返回 need_confirm，确认后带 force=true 再删。
    """
    payload = _require_dict(payload)
    acc_id = _require_text(payload.get("acc_id"), "acc_id", 80)
    force = payload.get("force") is True
    drop_session = payload.get("delete_session", True) is not False

    accounts = engine.accounts_cfg.get("accounts") or []
    target = next((a for a in accounts if isinstance(a, dict) and str(a.get("id")) == acc_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    linked = []
    for task in engine.cfg.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        refs = task.get("accounts")
        if isinstance(refs, list) and any(str(x) == acc_id for x in refs):
            linked.append(str(task.get("id") or task.get("name") or "未命名任务"))
    if linked and not force:
        return {
            "ok": False,
            "need_confirm": True,
            "tasks": linked,
            "msg": f"有 {len(linked)} 个任务在用这个账号：{'、'.join(linked)}。确认后这些任务会失去该账号。",
        }

    removed_session = []
    async with _api_lock:
        async with engine._login_lock:
            engine._drop_login(acc_id, disconnect=False)
        worker = engine.workers.pop(acc_id, None)
        if worker is not None:
            try:
                await worker.stop()
            except Exception:
                pass
        info = engine.logins.pop(acc_id, None)
        if info and info.get("client") is not None:
            await engine._safe_disconnect(info["client"])
        remaining = [a for a in accounts if not (isinstance(a, dict) and str(a.get("id")) == acc_id)]
        new_accounts = dict(engine.accounts_cfg)
        new_accounts["accounts"] = remaining
        new_accounts = _validate_accounts(new_accounts) if remaining else {"accounts": []}
        try:
            _backup(BASE / "accounts.json")
            await save_json(str(BASE / "accounts.json"), new_accounts)
        except OSError:
            raise HTTPException(status_code=503, detail="账号文件未能写入，原内容已保留") from None
        # 先成功落盘再删会话文件，避免写盘失败时把会话也丢掉。
        if drop_session:
            path = engine._session_path(target)
            if path:
                # Telethon 实际写的是 <name>.session（及其 journal/wal 附属文件）。
                candidates = []
                for base in (path, path + ".session"):
                    candidates.extend(base + suffix for suffix in ("", "-journal", "-shm", "-wal"))
                for candidate in candidates:
                    try:
                        os.remove(candidate)
                        removed_session.append(os.path.basename(candidate))
                    except OSError:
                        pass
        # 内存与磁盘同时生效，避免热更新失败时仍能显示已删账号。
        engine.accounts_cfg.clear()
        engine.accounts_cfg.update(new_accounts)
        await engine.reload_config()

    return {
        "ok": True,
        "removed": acc_id,
        "left": len(remaining),
        "session_deleted": bool(removed_session),
        "files": removed_session,
        "tasks": linked,
        "msg": "账号已删除" + ("，本地会话文件已清理" if removed_session else ""),
    }


async def api_tasks_save(payload: dict):
    payload = _require_dict(payload)
    config = _validate_config(_merge_sensitive(engine.cfg, payload.get("config", {})))
    await _reload_saved(config, None)
    return {"ok": True}


async def api_pools_save(payload: dict):
    payload = _require_dict(payload)
    pools = _validate_pools(payload.get("pools"))
    async with _api_lock:
        async with engine._pool_lock:
            pool_path = _safe_project_path(engine.cfg.get("pool_file", "pools.json"), "pool_file")
            try:
                _backup(pool_path)
                await save_json(str(pool_path), pools)
            except OSError:
                raise HTTPException(status_code=503, detail="文本库未能写入，原内容已保留") from None
            engine.pools.clear()
            engine.pools.update(pools)
    return {"ok": True, "pools": pools}


async def api_style_learn(payload: dict):
    payload = _require_dict(payload)
    chats = payload.get("chats")
    if chats is not None and not isinstance(chats, (list, str)):
        raise HTTPException(status_code=400, detail="chats 必须是数组或字符串")
    limit = _bounded_int(payload.get("limit"), "limit", 1, 200, 100)
    sample = _bounded_int(payload.get("sample"), "sample", 1, 200, 60)
    if isinstance(chats, str):
        chats = [chats]
    out = await engine.learn_styles(chats=chats, limit=limit, sample=sample)
    return {"ok": True, "style": out}


async def api_style_get():
    return JSONResponse({"style": {k: v.to_dict() for k, v in engine.style_learners.items()}})


async def api_stats():
    stats = dict(engine.stats)
    mask = getattr(engine, "_mask_chat_dict", None)
    if callable(mask):
        stats["by_chat"] = mask(stats.get("by_chat") or {})
    return JSONResponse(stats)


# ---------------------------------------------------------------------------
# 任务 upsert/delete、备份列表/还原、AI 连通性测试
# ---------------------------------------------------------------------------
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
BACKUP_NAME_RE = re.compile(
    r"^(config|accounts|pools|state)\.json\.[0-9]{8}-[0-9]{6}\.bak$"
)
BACKUP_TARGETS = {
    "config": "config.json",
    "accounts": "accounts.json",
    "pools": "pools.json",
    "state": "state.json",
}
DEFAULT_TASK_TYPES = ["greet", "agree"]


def _pool_keys():
    """当前可用的话术类型：优先运行中引擎的 pools，其次 pools.json。"""
    keys = set()
    pools = getattr(engine, "pools", None) if engine is not None else None
    if isinstance(pools, dict):
        keys.update(str(k) for k in pools)
    if not keys:
        cfg = getattr(engine, "cfg", None) if engine is not None else None
        pool_file = (cfg or {}).get("pool_file", "pools.json")
        try:
            path = _safe_project_path(pool_file, "pool_file")
        except HTTPException:
            path = BASE / "pools.json"
        data = load_json(str(path), {})
        if isinstance(data, dict):
            keys.update(str(k) for k in data)
    # staff_* 是播报模板（staff_withdraw_zh 等），不是任务可选的话术类型。
    return {k for k in keys if not str(k).startswith("staff_")}


def _account_ids():
    """accounts.json 里已存在的账号 id 集合。"""
    ids = set()
    cfg = getattr(engine, "accounts_cfg", None) if engine is not None else None
    items = cfg.get("accounts") if isinstance(cfg, dict) else None
    if not isinstance(items, list):
        data = load_json(str(BASE / "accounts.json"), {})
        items = data.get("accounts") if isinstance(data, dict) else []
    for item in items or []:
        if isinstance(item, dict) and item.get("id") is not None:
            ids.add(str(item.get("id")))
    return ids


STAFF_DEFAULTS = {
    "withdraw_total_min": 400,
    "withdraw_total_max": 500,
    "employee_total_min": 30,
    "employee_total_max": 90,
    "employee_every_min": 3,
    "employee_every_max": 5,
    "withdraw_amount_min": 10.0,
    "withdraw_amount_max": 100.0,
    "intern_amount": 16,
    "deposit_amount": 180,
    "delay_min_sec": 10,
    "delay_max_sec": 120,
    "withdraw_delay_min_sec": 10,
    "withdraw_delay_max_sec": 30,
    "intern_delay_min_sec": 30,
    "intern_delay_max_sec": 60,
    "employee_delay_min_sec": 300,
    "employee_delay_max_sec": 400,
    "languages": ["zh", "en", "ar"],
}
STAFF_LANGS = ("zh", "en", "ar")


def _clean_staff(raw):
    """校验并规范化固定员工播报参数（缺省项用默认值补齐）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="任务 staff 必须是对象")
    out = dict(STAFF_DEFAULTS)
    out["languages"] = list(STAFF_DEFAULTS["languages"])

    def num(key, lo, hi, integer=False):
        val = raw.get(key, STAFF_DEFAULTS[key])
        if isinstance(val, bool):
            raise HTTPException(status_code=400, detail=f"staff.{key} 无效")
        try:
            val = float(val)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"staff.{key} 无效")
        if val != val or val in (float("inf"), float("-inf")):
            raise HTTPException(status_code=400, detail=f"staff.{key} 无效")
        if not lo <= val <= hi:
            raise HTTPException(status_code=400, detail=f"staff.{key} 必须在 {lo} 到 {hi} 之间")
        return int(round(val)) if integer else val

    out["withdraw_total_min"] = num("withdraw_total_min", 1, 100000, True)
    out["withdraw_total_max"] = num("withdraw_total_max", 1, 100000, True)
    out["employee_total_min"] = num("employee_total_min", 0, 100000, True)
    out["employee_total_max"] = num("employee_total_max", 0, 100000, True)
    out["employee_every_min"] = num("employee_every_min", 1, 1000, True)
    out["employee_every_max"] = num("employee_every_max", 1, 1000, True)
    out["withdraw_amount_min"] = num("withdraw_amount_min", 0, 1000000)
    out["withdraw_amount_max"] = num("withdraw_amount_max", 0, 1000000)
    out["intern_amount"] = num("intern_amount", 0, 1000000)
    out["deposit_amount"] = num("deposit_amount", 0, 1000000)
    out["delay_min_sec"] = num("delay_min_sec", 0, 86400)
    out["delay_max_sec"] = num("delay_max_sec", 0, 86400)
    out["withdraw_delay_min_sec"] = num("withdraw_delay_min_sec", 0, 86400)
    out["withdraw_delay_max_sec"] = num("withdraw_delay_max_sec", 0, 86400)
    out["intern_delay_min_sec"] = num("intern_delay_min_sec", 0, 86400)
    out["intern_delay_max_sec"] = num("intern_delay_max_sec", 0, 86400)
    out["employee_delay_min_sec"] = num("employee_delay_min_sec", 0, 86400)
    out["employee_delay_max_sec"] = num("employee_delay_max_sec", 0, 86400)
    for lo_key, hi_key in (
        ("withdraw_total_min", "withdraw_total_max"),
        ("employee_total_min", "employee_total_max"),
        ("employee_every_min", "employee_every_max"),
        ("withdraw_amount_min", "withdraw_amount_max"),
        ("delay_min_sec", "delay_max_sec"),
        ("withdraw_delay_min_sec", "withdraw_delay_max_sec"),
        ("intern_delay_min_sec", "intern_delay_max_sec"),
        ("employee_delay_min_sec", "employee_delay_max_sec"),
    ):
        if out[hi_key] < out[lo_key]:
            raise HTTPException(status_code=400, detail=f"staff.{hi_key} 不能小于 {lo_key}")
    langs = raw.get("languages")
    if langs is not None:
        if not isinstance(langs, list) or not all(isinstance(x, str) for x in langs):
            raise HTTPException(status_code=400, detail="staff.languages 必须是字符串数组")
        cleaned = []
        for item in langs:
            code = item.strip().lower()
            if code not in STAFF_LANGS:
                raise HTTPException(status_code=400, detail=f"staff.languages 只支持 zh / en / ar，收到: {item}")
            if code not in cleaned:
                cleaned.append(code)
        if not cleaned:
            raise HTTPException(status_code=400, detail="staff.languages 至少选择一种语言")
        out["languages"] = cleaned
    return out


def _validate_task_payload(task):
    if not isinstance(task, dict):
        raise HTTPException(status_code=400, detail="task 必须是对象")
    tid = task.get("id")
    if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
        raise HTTPException(status_code=400, detail="任务 id 无效")
    chat = task.get("chat")
    if isinstance(chat, bool) or not isinstance(chat, (str, int)):
        raise HTTPException(status_code=400, detail="任务 chat 无效")
    if isinstance(chat, str):
        chat = chat.strip()
        if not chat:
            raise HTTPException(status_code=400, detail="任务 chat 无效")
    mode = task.get("mode", "wash")
    if mode is None:
        mode = "wash"
    if mode not in ("wash", "hype", "staff"):
        raise HTTPException(status_code=400, detail="任务 mode 只能是 wash、hype 或 staff")
    types = task.get("types")
    if types is None:
        types = list(DEFAULT_TASK_TYPES)
    if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
        raise HTTPException(status_code=400, detail="任务 types 必须是字符串数组")
    known_types = _pool_keys()
    bad_types = [t for t in types if t not in known_types]
    if bad_types:
        raise HTTPException(status_code=400, detail=f"非法的话术类型: {', '.join(bad_types)}")
    accounts = task.get("accounts")
    if accounts is None:
        accounts = []
    if not isinstance(accounts, list) or not all(isinstance(a, str) for a in accounts):
        raise HTTPException(status_code=400, detail="任务 accounts 必须是字符串数组")
    if mode == "staff" and len(accounts) != 1:
        raise HTTPException(status_code=400, detail="固定员工播报必须且只能绑定 1 个账号")
    known_accounts = _account_ids()
    bad_accounts = [a for a in accounts if a not in known_accounts]
    if bad_accounts:
        raise HTTPException(status_code=400, detail=f"不存在的账号: {', '.join(bad_accounts)}")
    if mode == "staff":
        staff = _clean_staff(task.get("staff"))
        weight = task.get("weight", 1)
        if weight is None:
            weight = 1
        if isinstance(weight, bool):
            raise HTTPException(status_code=400, detail="任务 weight 无效")
        try:
            weight = float(weight)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="任务 weight 无效")
        if not 0.1 <= weight <= 10:
            raise HTTPException(status_code=400, detail="任务 weight 必须在 0.1 到 10 之间")
        enabled = task.get("enabled", True)
        if enabled is None:
            enabled = True
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="任务 enabled 必须是布尔值")
        return {
            "id": tid,
            "chat": chat,
            "mode": "staff",
            "types": [],
            "accounts": list(accounts),
            "weight": weight,
            "enabled": enabled,
            "staff": staff,
        }
    weight = task.get("weight", 1)
    if weight is None:
        weight = 1
    if isinstance(weight, bool):
        raise HTTPException(status_code=400, detail="任务 weight 无效")
    try:
        weight = float(weight)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="任务 weight 无效")
    if not 0.1 <= weight <= 10:
        raise HTTPException(status_code=400, detail="任务 weight 必须在 0.1 到 10 之间")
    enabled = task.get("enabled", True)
    if enabled is None:
        enabled = True
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="任务 enabled 必须是布尔值")
    return {
        "id": tid,
        "chat": chat,
        "mode": mode,
        "types": list(types),
        "accounts": list(accounts),
        "weight": weight,
        "enabled": enabled,
    }


async def api_tasks_upsert(payload: dict):
    payload = _require_dict(payload)
    if "task" not in payload:
        raise HTTPException(status_code=400, detail="缺少 task")
    task = _validate_task_payload(payload.get("task"))
    async with _api_lock:
        config = deepcopy(engine.cfg)
        tasks = config.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        replaced = False
        for i, existing in enumerate(tasks):
            if isinstance(existing, dict) and str(existing.get("id")) == task["id"]:
                tasks[i] = task
                replaced = True
                break
        if not replaced:
            tasks.append(task)
        config["tasks"] = tasks
        config = _validate_config(config)
        _backup(BASE / "config.json")
        await save_json(str(BASE / "config.json"), config)
        reload = getattr(engine, "reload_config", None)
        if callable(reload):
            await reload()
    return {"ok": True, "tasks": config["tasks"]}


async def api_tasks_delete(payload: dict):
    payload = _require_dict(payload)
    tid = payload.get("id")
    if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
        raise HTTPException(status_code=400, detail="任务 id 无效")
    async with _api_lock:
        config = deepcopy(engine.cfg)
        tasks = config.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        remaining = [
            t for t in tasks
            if not (isinstance(t, dict) and str(t.get("id")) == tid)
        ]
        if len(remaining) == len(tasks):
            raise HTTPException(status_code=400, detail="任务不存在")
        config["tasks"] = remaining
        config = _validate_config(config)
        _backup(BASE / "config.json")
        await save_json(str(BASE / "config.json"), config)
        reload = getattr(engine, "reload_config", None)
        if callable(reload):
            await reload()
    return {"ok": True, "tasks": config["tasks"]}


async def api_tasks_check_chat(payload: dict):
    """校验群聊是否可访问（只读，不发消息）。"""
    payload = _require_dict(payload)
    chat = payload.get("chat")
    if isinstance(chat, bool) or not isinstance(chat, (str, int)):
        raise HTTPException(status_code=400, detail="群聊不能为空")
    text = str(chat).strip()
    if not text:
        raise HTTPException(status_code=400, detail="群聊不能为空")
    account = payload.get("account")
    if account is not None and not isinstance(account, str):
        raise HTTPException(status_code=400, detail="account 无效")
    return await engine.resolve_chat(text, account)


async def api_tasks_dry_run(payload: dict):
    """试跑任务：只预览话术类型与字数，不发送。"""
    payload = _require_dict(payload)
    tid = payload.get("id")
    if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
        raise HTTPException(status_code=400, detail="任务 id 无效")
    return await engine.dry_run_task(tid)


def _backup_folder():
    return BASE / BACKUP_DIR


def api_backups_list():
    folder = _backup_folder()
    items = []
    try:
        names = os.listdir(folder)
    except OSError:
        names = []
    for name in names:
        if not BACKUP_NAME_RE.fullmatch(name):
            continue
        path = folder / name
        try:
            info = path.lstat()
        except OSError:
            continue
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        items.append({
            "name": name,
            "size": info.st_size,
            "mtime": datetime.fromtimestamp(info.st_mtime).isoformat(),
            "_mtime": info.st_mtime,
        })
    items.sort(key=lambda item: item["_mtime"], reverse=True)
    for item in items:
        item.pop("_mtime", None)
    return {"ok": True, "items": items}


async def api_backups_restore(payload: dict):
    payload = _require_dict(payload)
    name = payload.get("name")
    if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name):
        raise HTTPException(status_code=400, detail="备份文件名无效")
    if os.path.basename(name) != name or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="备份文件名无效")
    folder = _backup_folder()
    source = folder / name
    if source.is_symlink() or not source.is_file():
        raise HTTPException(status_code=400, detail="备份文件不存在")
    kind = BACKUP_NAME_RE.fullmatch(name).group(1)
    if kind == "state" and engine is not None and getattr(engine, "running", False):
        raise HTTPException(status_code=400, detail="运行中不能恢复 state 备份，请先停止引擎")
    target_name = BACKUP_TARGETS[kind]
    target = BASE / target_name
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="备份文件无法解析") from None
    if kind == "config":
        data = _validate_config(data)
    elif kind == "accounts":
        data = _validate_accounts(data)
    elif kind == "pools":
        data = _validate_pools(data)
    elif kind == "state" and not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="备份文件无法解析")
    async with _api_lock:
        try:
            _backup(target)
            await save_json(str(target), data)
        except OSError:
            raise HTTPException(status_code=503, detail="还原失败，原文件已保留") from None
        reload_note = "未触发热更新"
        if kind == "config":
            reload_fn = getattr(engine, "reload_config", None) if engine is not None else None
            if callable(reload_fn):
                try:
                    await reload_fn()
                    reload_note = "已热更新"
                except Exception:
                    reload_note = "需要重启服务"
            else:
                reload_note = "需要重启服务"
        elif kind == "accounts" and engine is not None:
            reload_fn = getattr(engine, "reload_config", None)
            if callable(reload_fn):
                try:
                    await reload_fn()
                    reload_note = "已热更新"
                except Exception:
                    reload_note = "需要重启服务"
            else:
                reload_note = "需要重启服务"
        elif kind == "pools" and engine is not None:
            try:
                engine.pools.clear()
                engine.pools.update(data)
                reload_note = "已热更新"
            except Exception:
                reload_note = "需要重启服务"
        elif kind == "state" and engine is not None:
            state = getattr(engine, "state", None)
            if isinstance(state, dict):
                try:
                    state.clear()
                    state.update(deepcopy(data))
                    if not isinstance(state.get("used"), dict):
                        state["used"] = {}
                    if not isinstance(state.get("sent_log"), list):
                        state["sent_log"] = []
                    if not isinstance(state.get("last_speaker"), dict):
                        state["last_speaker"] = {}
                    reload_note = "已热更新"
                except Exception:
                    reload_note = "需要重启服务"
            else:
                reload_note = "需要重启服务"
    return {"ok": True, "restored": name, "target": target_name, "reload": reload_note}


async def api_ai_test():
    cfg = getattr(engine, "cfg", None) if engine is not None else None
    if not isinstance(cfg, dict):
        cfg = load_json(str(BASE / "config.json"), {})
    ai = cfg.get("ai") if isinstance(cfg, dict) else None
    if not isinstance(ai, dict):
        ai = {}
    api_key = str(ai.get("api_key") or "").strip()
    if not api_key or api_key.startswith("YOUR_"):
        return {"ok": False, "status": None, "detail": "尚未填写 api_key"}
    base_url = str(ai.get("base_url") or "").strip().rstrip("/")
    model = str(ai.get("model") or "").strip()
    if not base_url or not model:
        return {"ok": False, "status": None, "detail": "缺少 base_url 或 model"}
    try:
        timeout = float(ai.get("timeout_sec") or 20)
    except (TypeError, ValueError):
        timeout = 20.0
    timeout = max(1.0, min(timeout, 30.0))
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
            )
    except httpx.TimeoutException:
        return {"ok": False, "status": None, "detail": "请求超时"}
    except httpx.HTTPError as exc:
        return {"ok": False, "status": None, "detail": f"连接失败: {type(exc).__name__}"}
    if 200 <= resp.status_code < 300:
        return {"ok": True, "status": resp.status_code, "detail": "连接正常"}
    if resp.status_code in (401, 403):
        detail = "鉴权失败，api_key 无效"
    elif resp.status_code == 404:
        detail = "接口不存在，请检查 base_url"
    elif resp.status_code == 429:
        detail = "请求过于频繁或额度不足"
    else:
        detail = f"接口返回 HTTP {resp.status_code}"
    if api_key in detail:
        detail = "接口返回异常"
    return {"ok": False, "status": resp.status_code, "detail": detail}
