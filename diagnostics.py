"""运行环境自检。

这里的每一条都是真实探测：读取项目文件与权限、解析配置、连接 Telegram 与
AI 接口、查看运行时状态和主机资源。检查结果只包含判定与脱敏后的摘要，
不会把手机号、api_hash、api_key 等敏感值写进响应。
"""

import asyncio
import json
import os
import platform
import shutil
import socket
import time
from datetime import datetime

import httpx

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

CONFIG_FILE = "config.json"
ACCOUNTS_FILE = "accounts.json"
POOL_FILE = "pools.json"
TASKS_MODES = {"wash", "hype", "staff"}
SUGGESTED_POOL_SIZE = 5


def _mask(value, keep=2):
    text = str(value or "").strip()
    if not text:
        return "未设置"
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}{'*' * 6}{text[-keep:]}"


def _human_size(size):
    if size < 1024:
        return f"{size} B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024.0
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"


def _mode_text(path):
    try:
        return oct(os.stat(path).st_mode & 0o777)
    except OSError:
        return None


def _is_private(mode_text):
    return mode_text in ("0o600", "0o400")


def _read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _is_placeholder_chat(chat):
    low = chat.lower()
    return (
        "example" in low
        or low.startswith("@your")
        or chat in ("-1001234567890", "0", "-1")
        or set(chat.strip("-@")).issubset(set("0x"))
    )


class Report:
    """收集自检条目并汇总整体结论。"""

    def __init__(self, base):
        self.base = base
        self.items = []
        self.started = time.monotonic()

    def add(self, cid, title, status, detail, hint=""):
        self.items.append({
            "id": cid,
            "title": title,
            "status": status,
            "detail": detail,
            "hint": hint,
        })

    def build(self):
        counts = {OK: 0, WARN: 0, FAIL: 0, SKIP: 0}
        for item in self.items:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        if counts[FAIL]:
            overall = FAIL
        elif counts[WARN]:
            overall = WARN
        else:
            overall = OK
        return {
            "ok": overall == OK,
            "overall": overall,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "elapsed_ms": int((time.monotonic() - self.started) * 1000),
            "summary": counts,
            "checks": self.items,
        }


def _check_files(report):
    """配置文件是否存在、能否解析、多大、多久没动。"""
    details = []
    bad = []
    for name in (CONFIG_FILE, ACCOUNTS_FILE, POOL_FILE):
        path = os.path.join(report.base, name)
        if not os.path.isfile(path):
            bad.append(name)
            details.append(f"{name} 缺失")
            continue
        try:
            _read_json(path)
        except (OSError, ValueError) as exc:
            bad.append(name)
            details.append(f"{name} 解析失败（{type(exc).__name__}）")
            continue
        stat = os.stat(path)
        details.append(f"{name} {_human_size(stat.st_size)}，{_age_text(stat.st_mtime)}更新")
    if bad:
        report.add(
            "files", "配置文件", FAIL, "；".join(details),
            "缺少或损坏的配置文件会让引擎无法启动，请补齐后重试。",
        )
    else:
        report.add("files", "配置文件", OK, "；".join(details), "")


def _age_text(mtime):
    delta = max(0, int(time.time() - mtime))
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def _check_permissions(report):
    """账号与会话文件不应该让同组或其他用户读取。"""
    loose = []
    checked = 0
    for name in (ACCOUNTS_FILE, CONFIG_FILE):
        path = os.path.join(report.base, name)
        if not os.path.isfile(path):
            continue
        checked += 1
        mode = _mode_text(path)
        if mode and not _is_private(mode):
            loose.append(f"{name} {mode}")
    try:
        names = sorted(n for n in os.listdir(report.base) if n.endswith(".session"))
    except OSError:
        names = []
    for name in names:
        path = os.path.join(report.base, name)
        if not os.path.isfile(path):
            continue
        checked += 1
        mode = _mode_text(path)
        if mode and not _is_private(mode):
            loose.append(f"{name} {mode}")
    if not checked:
        report.add("permissions", "文件权限", SKIP, "没有可检查的文件", "")
    elif loose:
        report.add(
            "permissions", "文件权限", WARN, "；".join(loose),
            "这些文件包含登录凭据，建议执行 chmod 600 收紧权限。",
        )
    else:
        report.add("permissions", "文件权限", OK, f"{checked} 个敏感文件均为仅本人可读", "")


def _check_accounts(report, accounts_cfg):
    """逐个账号检查字段完整性与会话文件。"""
    accounts = accounts_cfg.get("accounts") if isinstance(accounts_cfg, dict) else None
    if not isinstance(accounts, list) or not accounts:
        report.add("accounts", "账号", WARN, "还没有配置任何账号", "在「账号」页添加账号后即可登录。")
        return
    problems = []
    ready = 0
    for acc in accounts:
        if not isinstance(acc, dict):
            problems.append("存在格式错误的账号条目")
            continue
        acc_id = str(acc.get("id") or "未命名")
        missing = [] if str(acc.get("session_name") or "").strip() else ["session_name"]
        session = str(acc.get("session_name") or "").strip()
        session_path = ""
        if session and os.path.basename(session) == session:
            # Telethon 实际使用 "<session>.session"；兼容无后缀的旧文件。
            candidates = [os.path.join(report.base, session + ".session"), os.path.join(report.base, session)]
            for candidate in candidates:
                if os.path.isfile(candidate):
                    session_path = candidate
                    break
        has_session = bool(session_path)
        size = os.path.getsize(session_path) if has_session else 0
        if missing:
            problems.append(f"{acc_id} 缺少 {'、'.join(missing)}")
            continue
        raw_id = acc.get("api_id")
        raw_hash = str(acc.get("api_hash") or "").strip()
        id_present = raw_id not in (None, "", "YOUR_API_ID")
        hash_present = raw_hash not in (None, "", "YOUR_API_HASH")
        if id_present and hash_present:
            id_ok = (isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0) or (
                isinstance(raw_id, str) and raw_id.strip().isdigit() and int(raw_id.strip()) > 0
            )
            if not id_ok:
                problems.append(f"{acc_id} 的 api_id 格式无效（可留空使用内置凭据）")
                continue
            if len(raw_hash) != 32:
                problems.append(f"{acc_id} 的 api_hash 格式无效（可留空使用内置凭据）")
                continue
        elif id_present or hash_present:
            problems.append(f"{acc_id} 的 api_id 和 api_hash 只填了一个，请同时填写或都留空使用内置凭据")
            continue
        if has_session and size > 0:
            ready += 1
        else:
            problems.append(f"{acc_id} 尚未登录（无会话文件）")
    detail = f"{len(accounts)} 个账号，{ready} 个已登录"
    if problems:
        report.add(
            "accounts", "账号", WARN if ready else FAIL, detail + "；" + "；".join(problems[:5]),
            "未登录的账号在「账号」页点「登录」，用手机 Telegram 扫码（或改用验证码）完成。",
        )
    else:
        report.add("accounts", "账号", OK, detail, "")


def _check_pools(report, pools):
    if not isinstance(pools, dict) or not pools:
        report.add("pools", "话术池", FAIL, "话术池为空，发送时会没有内容可用", "在「话术池」页粘贴句子并保存。")
        return
    empty = [k for k, v in pools.items() if not isinstance(v, list) or not v]
    counts = "、".join(f"{k} {len(v) if isinstance(v, list) else 0} 条" for k, v in pools.items())
    total = sum(len(v) for v in pools.values() if isinstance(v, list))
    if empty:
        report.add(
            "pools", "话术池", WARN, f"{counts}；空类型：{'、'.join(empty)}",
            "空类型在随机到时会跳过，补几条更自然。",
        )
    elif total:
        thin = [k for k, v in pools.items() if isinstance(v, list) and len(v) < SUGGESTED_POOL_SIZE]
        if thin:
            report.add(
                "pools", "话术池", WARN, f"{counts}；偏少：{'、'.join(thin)}",
                f"每个类型建议至少 {SUGGESTED_POOL_SIZE} 条，避免重复感。",
            )
        else:
            report.add("pools", "话术池", OK, f"共 {total} 条：{counts}", "")
    else:
        report.add("pools", "话术池", FAIL, "所有话术类型都是空的", "至少填写一类话术。")


def _check_tasks(report, cfg, accounts_cfg, pools):
    tasks = cfg.get("tasks") if isinstance(cfg, dict) else None
    if not isinstance(tasks, list) or not tasks:
        report.add("tasks", "任务", WARN, "还没有配置任务", "添加任务并指向要发送的群聊。")
        return
    acc_ids = {
        str(a.get("id"))
        for a in (accounts_cfg.get("accounts") or [])
        if isinstance(a, dict) and a.get("id") is not None
    }
    pool_keys = set(pools.keys()) if isinstance(pools, dict) else set()
    problems = []
    enabled = 0
    for task in tasks:
        if not isinstance(task, dict):
            problems.append("存在格式错误的任务条目")
            continue
        tid = str(task.get("id") or "未命名")
        if task.get("enabled"):
            enabled += 1
        chat = str(task.get("chat") or "").strip()
        if not chat:
            problems.append(f"{tid} 未填写群聊")
        elif _is_placeholder_chat(chat):
            problems.append(f"{tid} 的群聊仍是占位值 {chat}")
        mode = str(task.get("mode") or "").strip()
        if not mode:
            problems.append(f"{tid} 未填写模式")
        elif mode not in TASKS_MODES:
            problems.append(f"{tid} 模式 {mode} 不在已知范围（仅 wash / hype / staff）")
        bound = task.get("accounts")
        if isinstance(bound, list) and bound:
            unknown = [str(a) for a in bound if str(a) not in acc_ids]
            if unknown:
                problems.append(f"{tid} 引用了不存在的账号 {'、'.join(unknown[:3])}")
        if mode == "staff":
            if not isinstance(bound, list) or len(bound) != 1:
                problems.append(f"{tid} 固定员工播报必须绑定 1 个账号")
        types = task.get("types")
        if mode != "staff" and isinstance(types, list) and types and pool_keys:
            unknown = [str(t) for t in types if str(t) not in pool_keys]
            if unknown:
                problems.append(f"{tid} 引用了不存在的话术类型 {'、'.join(unknown[:3])}")
    detail = f"{len(tasks)} 个任务，{enabled} 个已启用"
    if problems:
        report.add("tasks", "任务", FAIL if not enabled else WARN, detail + "；" + "；".join(problems[:5]),
                   "修正后保存配置，任务会热更新。")
    else:
        report.add("tasks", "任务", OK, detail, "")


async def _tcp_probe(host, port, timeout=4.0):
    start = time.monotonic()
    reader = writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        return True, int((time.monotonic() - start) * 1000), ""
    except asyncio.TimeoutError:
        return False, int(timeout * 1000), "连接超时"
    except OSError as exc:
        return False, int((time.monotonic() - start) * 1000), exc.strerror or type(exc).__name__
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def _check_telegram(report, accounts_cfg):
    host, port = "api.telegram.org", 443
    loop = asyncio.get_running_loop()
    dns_start = time.monotonic()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), 4.0
        )
        dns_ms = int((time.monotonic() - dns_start) * 1000)
        addresses = sorted({info[4][0] for info in infos})
    except (asyncio.TimeoutError, OSError) as exc:
        report.add("telegram", "Telegram 连通性", FAIL, f"域名解析失败：{type(exc).__name__}",
                   "检查本机 DNS 与网络出口。")
        return
    ok, cost, err = await _tcp_probe(host, port)
    if ok:
        report.add("telegram", "Telegram 连通性", OK,
                   f"{host}:{port} 可连接，延迟 {cost} ms；解析到 {len(addresses)} 个地址（DNS {dns_ms} ms）", "")
    else:
        report.add("telegram", "Telegram 连通性", FAIL,
                   f"无法连接 {host}:{port}（{err}）",
                   "引擎发送依赖此连接；可使用代理或更换网络出口。")

    proxies = []
    for acc in (accounts_cfg.get("accounts") or []):
        if isinstance(acc, dict) and isinstance(acc.get("proxy"), dict):
            proxy = acc["proxy"]
            addr = str(proxy.get("addr") or "").strip()
            try:
                port_no = int(proxy.get("port") or 0)
            except (TypeError, ValueError):
                port_no = 0
            if addr and port_no:
                proxies.append((str(acc.get("id") or "?"), addr, port_no))
    if not proxies:
        report.add("proxies", "代理", SKIP, "没有账号配置代理，直接连接 Telegram", "")
        return
    problems = []
    good = 0
    for acc_id, addr, port_no in proxies:
        ok, cost, err = await _tcp_probe(addr, port_no)
        if ok:
            good += 1
        else:
            problems.append(f"{acc_id} → {addr}:{port_no} {err}")
    if problems:
        report.add("proxies", "代理", WARN, f"{good}/{len(proxies)} 个代理可连接；" + "；".join(problems[:4]),
                   "代理不可用时该账号无法上线。")
    else:
        report.add("proxies", "代理", OK, f"{len(proxies)} 个代理均可连接", "")


async def _check_ai(report, cfg):
    ai = cfg.get("ai") if isinstance(cfg, dict) else None
    if not isinstance(ai, dict) or not ai.get("enabled"):
        report.add("ai", "AI 生成", SKIP, "AI 生成已关闭，仅使用话术池", "")
        return
    base_url = str(ai.get("base_url") or "").strip().rstrip("/")
    model = str(ai.get("model") or "").strip()
    key = str(ai.get("api_key") or "").strip()
    if not base_url or not model:
        report.add("ai", "AI 生成", FAIL, "AI 已开启但缺少 base_url 或 model",
                   "在「配置 → 常用设置」填写模型名称，或关闭 AI 生成。")
        return
    if not key or key.startswith("YOUR_") or set(key) <= {"*", "•"}:
        report.add("ai", "AI 生成", FAIL, f"模型 {model} 缺少可用的 API Key",
                   "在「配置 → 常用设置」填写 AI Key 后保存。")
        return
    timeout = float(ai.get("timeout_sec") or 20)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    start = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=min(timeout, 15)) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
            )
        cost = int((time.monotonic() - start) * 1000)
    except httpx.HTTPError as exc:
        report.add("ai", "AI 生成", FAIL, f"调用 {base_url} 失败：{type(exc).__name__}",
                   "检查 base_url、网络出口与代理设置。")
        return
    if resp.status_code == 200:
        report.add("ai", "AI 生成", OK, f"{model} 调用成功，{cost} ms", "")
    elif resp.status_code in (401, 403):
        report.add("ai", "AI 生成", FAIL, f"{model} 鉴权失败（HTTP {resp.status_code}）",
                   "API Key 无效或已过期，请重新填写。")
    elif resp.status_code == 404:
        report.add("ai", "AI 生成", FAIL, f"接口返回 404：{base_url}/chat/completions",
                   "base_url 需要指向兼容 OpenAI 的地址，通常以 /v1 结尾。")
    else:
        report.add("ai", "AI 生成", WARN, f"{model} 返回 HTTP {resp.status_code}",
                   "接口可达但返回异常，检查模型名与额度。")


def _check_runtime(report, engine):
    if engine is None:
        report.add("runtime", "引擎状态", SKIP, "引擎尚未初始化", "")
        return
    try:
        status = engine.status()
    except Exception as exc:
        report.add("runtime", "引擎状态", FAIL, f"读取状态失败：{type(exc).__name__}", "")
        return
    stats = status.get("stats") or {}
    running = bool(status.get("running"))
    detail = (
        f"{'运行中' if running else '已停止'}；"
        f"已发送 {stats.get('sent', 0)} 条，错误 {stats.get('errors', 0)} 条，"
        f"任务 {len(status.get('tasks') or [])} 个"
    )
    started = stats.get("started_at")
    if started:
        detail += f"，启动于 {started}"
    warnings = status.get("warnings") or []
    if warnings:
        report.add("runtime", "引擎状态", WARN, detail + "；" + "；".join(str(w) for w in warnings[:3]), "")
    else:
        report.add("runtime", "引擎状态", OK, detail, "")


def _check_host(report):
    try:
        usage = shutil.disk_usage(report.base)
        free_gb = usage.free / (1024 ** 3)
    except OSError:
        free_gb = None
    parts = [
        f"Python {platform.python_version()}",
        platform.platform(terse=True),
        datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
    ]
    if free_gb is not None:
        parts.append(f"磁盘剩余 {free_gb:.1f} GB")
    status = OK
    hint = ""
    if free_gb is not None and free_gb < 1:
        status = WARN
        hint = "磁盘空间不足可能影响会话与日志写入。"
    report.add("host", "运行环境", status, "；".join(parts), hint)


async def run(base, engine=None):
    """执行全部自检并返回可 JSON 序列化的报告。"""
    report = Report(base)
    _check_files(report)
    _check_permissions(report)

    config = accounts = pools = None
    for name, attr in ((CONFIG_FILE, "config"), (ACCOUNTS_FILE, "accounts"), (POOL_FILE, "pools")):
        path = os.path.join(base, name)
        try:
            data = _read_json(path)
        except (OSError, ValueError):
            data = None
        if attr == "config":
            config = data if isinstance(data, dict) else {}
        elif attr == "accounts":
            accounts = data if isinstance(data, dict) else {}
        else:
            pools = data if isinstance(data, dict) else {}

    if not pools and engine is not None:
        pools = dict(getattr(engine, "pools", {}) or {})

    _check_accounts(report, accounts)
    _check_pools(report, pools)
    _check_tasks(report, config, accounts, pools)
    await _check_telegram(report, accounts)
    await _check_ai(report, config)
    _check_runtime(report, engine)
    _check_host(report)
    return report.build()
