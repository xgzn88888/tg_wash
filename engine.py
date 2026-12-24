#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# =============================================================================
#  tg_wash — Telegram 个人号多账号群聊调度引擎
#  License: MIT (see LICENSE)
#
#  职责：
#    - AccountWorker：单个 Telegram 账号的会话管理、限速、打字模拟、发送与重试
#    - WashEngine：多账号/多任务调度（wash 洗群、hype 炒群链式接话）、
#      配置热更新、话术池去重、AI 生成降级、统计与日志
#
#  主要配置项见 config.json / docs/CONFIG.md
# =============================================================================
"""
多账号群聊调度引擎（修复版）
"""

import asyncio
import json
import hashlib
import os
import random
import re
import stat
import tempfile
import time
from datetime import datetime
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    ChatWriteForbiddenError,
    ChannelPrivateError,
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneNumberInvalidError,
    PasswordHashInvalidError,
)
from telethon.tl.functions.messages import SetTypingRequest
from telethon.tl.types import SendMessageTypingAction

from ai_writer import AIWriter


def _timestamp(value, default_offset=30):
    """QRLogin.expires 是 datetime，转成 epoch 秒；异常时给一个保守值。"""
    try:
        return float(value.timestamp())
    except Exception:
        return time.time() + default_offset


BASE = os.path.dirname(os.path.abspath(__file__))
EVENT_SUBS = []
_JSON_LOCKS = {}


def _file_lock(path):
    return _JSON_LOCKS.setdefault(path, asyncio.Lock())


def data_path(root, field, value):
    """按用途固定文件名。先比较原值，不能先 resolve() 再判断软链接。"""
    supported = {
        "pool_file": "pools.json",
        "state_file": "state.json",
        "style_profile": "style_profile.json",
    }
    expected = supported.get(field)
    if not expected or value != expected:
        raise ValueError("数据文件名与用途不符")
    path = Path(root) / expected
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("数据文件必须是独立的普通文件")
    return path


def save_json_sync(path, obj):
    """同步原子写盘（0600）：仅用于初始化期的状态迁移。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path, default=None):
    """读取 JSON，文件缺失、半写入或格式错误时回退到调用方提供的默认值。"""
    try:
        def open_private(name, flags):
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        with open(path, "r", encoding="utf-8", opener=open_private) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return default
            return json.load(f)
    except (OSError, ValueError, TypeError, RecursionError):
        return default


async def save_json(path, data):
    """原子保存 JSON，并在写入失败时清理临时文件。"""
    target = Path(path)
    async with _file_lock(str(target)):
        # 同目录独占创建，避免常见 umask 022 让新文件或临时副本可被其他用户读取。
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent,
                prefix=f".{target.name}.", suffix=".tmp", delete=False,
            ) as f:
                tmp = Path(f.name)
                json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            # 序列化、同步、关闭或替换失败时，先关闭文件再清理。
            if tmp is not None:
                tmp.unlink(missing_ok=True)


# Telegram 官方桌面端公开的 API 凭据，仅作为账号未填写 api_id/api_hash 时的兜底。
# 可通过环境变量 TG_WASH_API_ID / TG_WASH_API_HASH 覆盖。
_FALLBACK_API_ID = 2040
_FALLBACK_API_HASH = "b18441a1ff607e10a989891a5462e627"


def _default_api_credentials():
    raw_id = os.environ.get("TG_WASH_API_ID", "").strip()
    raw_hash = os.environ.get("TG_WASH_API_HASH", "").strip()
    try:
        api_id = int(raw_id)
        if api_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        api_id = _FALLBACK_API_ID
    api_hash = raw_hash if len(raw_hash) >= 16 else _FALLBACK_API_HASH
    return api_id, api_hash


def resolve_api_credentials(acc):
    """返回账号可用的 (api_id, api_hash)；留空或占位时回退到内置默认凭据。"""
    raw_id = (acc or {}).get("api_id")
    api_id = None
    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
        api_id = raw_id
    elif isinstance(raw_id, str) and raw_id.strip().isdigit() and int(raw_id.strip()) > 0:
        api_id = int(raw_id.strip())
    raw_hash = (acc or {}).get("api_hash")
    api_hash = raw_hash.strip() if isinstance(raw_hash, str) else ""
    if api_hash.startswith("YOUR_") or set(api_hash) <= {"*", "•"} or len(api_hash) < 16:
        api_hash = ""
    fallback_id, fallback_hash = _default_api_credentials()
    return (api_id or fallback_id, api_hash or fallback_hash)


def _proxy(proxy_cfg):
    if not proxy_cfg:
        return None
    return {
        "proxy_type": proxy_cfg.get("proxy_type", "socks5"),
        "addr": proxy_cfg["addr"],
        "port": int(proxy_cfg["port"]),
        "username": proxy_cfg.get("username") or None,
        "password": proxy_cfg.get("password") or None,
        "rdns": False,
    }


class AccountWorker:
    def __init__(self, acc, cfg):
        """初始化账号 worker：创建 TelegramClient、AIWriter、限速与锁。"""
        self.acc = acc
        self.cfg = cfg
        proxy_cfg = _proxy(acc.get("proxy")) if acc.get("proxy") else None
        api_id, api_hash = resolve_api_credentials(acc)
        self.client = TelegramClient(
            os.path.join(BASE, acc["session_name"]),
            api_id,
            api_hash,
            proxy=proxy_cfg,
        )
        self.ai = AIWriter({
            **(cfg.get("ai") or {}),
            "persona": acc.get("persona", (cfg.get("ai") or {}).get("persona", "")),
            "banned_words": cfg.get("banned_words", []),
        })
        self.hour_log = []
        self.lock = asyncio.Lock()
        self.banned_chats = set()
        self.connected = False
        self._stopped = False
        self._reconnect_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self.ai_lock = asyncio.Lock()

    async def start(self):
        """启动账号 worker，只复用已授权会话，不在服务进程里等待终端输入。"""
        await self.client.connect()
        if not await self.client.is_user_authorized():
            await self.client.disconnect()
            raise RuntimeError("会话未登录，请先通过 Web 登录流程完成验证码或 2FA")
        self.connected = True
        return await self.client.get_me()

    async def ensure_connected(self):
        """断线重连保护：加锁检查连接，失败后重试一次；已停止的 worker 不再重连。"""
        if self._stopped:
            raise RuntimeError("账号 worker 已停止")
        if self.client.is_connected():
            self.connected = True
            return
        async with self._reconnect_lock:
            if self.client.is_connected():
                self.connected = True
                return
            last_error = None
            for attempt in range(2):
                try:
                    await self.client.connect()
                    self.connected = True
                    return
                except Exception as exc:
                    last_error = exc
                    self.connected = False
                    try:
                        await self.client.disconnect()
                    except Exception:
                        pass
                    if attempt == 0:
                        await asyncio.sleep(1)
            self.connected = False
            raise last_error

    async def reconfigure(self, acc=None, cfg=None):
        """在 AI 生成临界区外更新账号与 AI 配置。"""
        if acc is not None:
            self.acc = acc
        if cfg is not None:
            self.cfg = cfg
        async with self.ai_lock:
            old_ai = self.ai
            self.ai = AIWriter({
                **(self.cfg.get("ai") or {}),
                "persona": self.acc.get("persona", (self.cfg.get("ai") or {}).get("persona", "")),
                "banned_words": self.cfg.get("banned_words", []),
            })
            try:
                await old_ai.close()
            except Exception:
                pass

    async def stop(self):
        """停止账号 worker：标记停止，等待正在发送的消息结束，再关闭客户端。"""
        self._stopped = True
        async with self._lifecycle_lock:
            async with self.ai_lock:
                try:
                    await self.ai.close()
                except Exception:
                    pass
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.connected = False

    def hour_ok(self):
        """滑动窗口限速：返回最近 1 小时发送数是否低于 max_per_hour。"""
        now = time.time()
        self.hour_log = [x for x in self.hour_log if x > now - 3600]
        try:
            limit = max(1, int(self.cfg.get("max_per_hour", 40)))
        except (TypeError, ValueError):
            limit = 40
        return len(self.hour_log) < limit

    async def human_delay(self, text):
        """发送前等待：随机间隔 + 按字数模拟输入耗时（typing_cps）。"""
        try:
            lo = max(0.0, float(self.cfg.get("min_interval_sec", 20)))
            hi = max(0.0, float(self.cfg.get("max_interval_sec", 90)))
        except (TypeError, ValueError):
            lo, hi = 20.0, 90.0
        if hi < lo:
            lo, hi = hi, lo
        await asyncio.sleep(random.uniform(lo, hi))
        if self.cfg.get("typing_simulate", True):
            try:
                cps = max(1.0, float(self.cfg.get("typing_cps", 4.5)))
            except (TypeError, ValueError):
                cps = 4.5
            await asyncio.sleep(min(12.0, max(1.0, len(text) / cps)))

    async def learn_style(self, entity, limit=30):
        """从群聊里采样最近消息作为风格示例（活人感），返回文本列表。"""
        try:
            msgs = await self.client.get_messages(entity, limit=limit)
            out = []
            for m in reversed(msgs):
                if not m or not m.message:
                    continue
                t = m.message.strip().replace("\n", " ")
                if 2 <= len(t) <= 60:
                    out.append(t)
            return out
        except Exception:
            return []

    async def fetch_context(self, entity):
        """读取该群最近 context_messages 条消息，作为 AI 上下文。"""
        try:
            limit = max(0, min(50, int((self.cfg.get("ai") or {}).get("context_messages", 8))))
        except (TypeError, ValueError):
            limit = 8
        if limit == 0:
            return []
        try:
            msgs = await self.client.get_messages(entity, limit=limit)
            return [(m.sender_id, m.message.strip()) for m in reversed(msgs) if m and m.message]
        except Exception:
            return []

    @staticmethod
    async def _find_dialog(client, text):
        """按群名在最近会话里找群（委托 WashEngine 的实现）。"""
        return await WashEngine._find_dialog(client, text)

    async def _resolve_entity(self, client, chat):
        """解析群聊：先按 @username/ID/链接，找不到再按最近会话标题匹配。"""
        text = str(chat or "").strip()
        try:
            return await client.get_entity(text)
        except FloodWaitError:
            raise
        except Exception as exc:
            entity = await self._find_dialog(client, text)
            if entity is not None:
                return entity
            raise exc

    async def send(self, chat, text, respect_limits=True):
        """发送消息：限速检查、模拟正在输入、FloodWait 重试；respect_limits=False 时不套用账号/间隔限流。"""
        async with self.lock:
            if self._stopped:
                return False
            if respect_limits and not self.hour_ok():
                return False
            await self.ensure_connected()
            entity = await self._resolve_entity(self.client, chat)
            if self.cfg.get("typing_simulate", True):
                try:
                    await self.client(SetTypingRequest(entity, SendMessageTypingAction()))
                except Exception:
                    pass
            if respect_limits:
                await self.human_delay(text)
            if self._stopped:
                return False
            last = None
            for _ in range(3):
                try:
                    await self.client.send_message(entity, text)
                    break
                except FloodWaitError as e:
                    last = e
                    await asyncio.sleep(min(int(e.seconds) + 1, 900))
                    await self.ensure_connected()
                except (ChatWriteForbiddenError, ChannelPrivateError):
                    self.banned_chats.add(str(chat))
                    raise
            else:
                raise last
            self.hour_log.append(time.time())
            return True


class StyleLearner:
    """只学习群聊的“说话方式”，不学习内容。

    从指定群聊采样消息，统计：
      - 平均消息长度、短句占比、带标点/表情/语气词的比例
      - 常用语气词（哈哈/嗯/啊/吧/嘛/哦/诶/草/笑死…）
      - 高频开头词与句尾语气
    输出一段“风格画像”文本，供 AI 提示词模仿语感；不保存、不引用原句内容。
    """

    # 语气词/口头禅（用于统计，不保存原句）
    PARTICLES = (
        "哈哈", "哈哈哈", "笑死", "嗯", "啊", "吧", "嘛", "哦", "诶", "哎",
        "草", "确实", "真的", "感觉", "其实", "反正", "离谱", "绝了", "牛",
        "好家伙", "我靠", "卧槽", "咋", "啥", "咋回事", "行吧", "可以",
    )
    # 表情/符号
    EMOJI_RE = re.compile(
        r"[\U0001F300-\U0001FAFF\u2600-\u27BF]|\[[\u4e00-\u9fff]{1,3}\]|"
        r"[:;=]-?[)D(]|\^_\^|>_<|T_T|QAQ|233+"
    )

    def __init__(self):
        self.sample_count = 0
        self.avg_len = 0.0
        self.short_ratio = 0.0
        self.particle_rate = 0.0
        self.emoji_rate = 0.0
        self.question_rate = 0.0
        self.exclaim_rate = 0.0
        self.top_particles = []
        self.top_starts = []
        self.top_ends = []
        self.updated_at = None

    @classmethod
    def from_messages(cls, texts):
        """从一组消息文本统计风格画像（只取统计量，不保留原句）。"""
        sl = cls()
        clean = []
        for t in texts or []:
            t = (t or "").strip().replace("\n", " ")
            if 2 <= len(t) <= 80:
                clean.append(t)
        if not clean:
            return sl
        sl.sample_count = len(clean)
        sl.avg_len = round(sum(len(t) for t in clean) / len(clean), 1)
        sl.short_ratio = round(sum(1 for t in clean if len(t) <= 12) / len(clean), 2)
        sl.emoji_rate = round(sum(1 for t in clean if cls.EMOJI_RE.search(t)) / len(clean), 2)
        sl.question_rate = round(sum(1 for t in clean if "?" in t or "？" in t) / len(clean), 2)
        sl.exclaim_rate = round(sum(1 for t in clean if "!" in t or "！" in t) / len(clean), 2)
        pc = {}
        for t in clean:
            for p in cls.PARTICLES:
                if p in t:
                    pc[p] = pc.get(p, 0) + 1
        sl.particle_rate = round(sum(1 for t in clean if any(p in t for p in cls.PARTICLES)) / len(clean), 2)
        sl.top_particles = [k for k, _ in sorted(pc.items(), key=lambda x: -x[1])[:6]]
        starts, ends = {}, {}
        for t in clean:
            # 只取语气词/口头禅作为开头结尾，不保留内容片段
            st = next((p for p in cls.PARTICLES if t.startswith(p)), None)
            en = next((p for p in cls.PARTICLES if t.endswith(p)), None)
            if st:
                starts[st] = starts.get(st, 0) + 1
            if en:
                ends[en] = ends.get(en, 0) + 1
        sl.top_starts = [k for k, _ in sorted(starts.items(), key=lambda x: -x[1])[:5]]
        sl.top_ends = [k for k, _ in sorted(ends.items(), key=lambda x: -x[1])[:5]]
        sl.updated_at = datetime.now().isoformat()
        return sl

    def to_prompt(self):
        """生成给 AI 的风格画像文本（只描述语感，不含任何原句）。"""
        if not self.sample_count:
            return ""
        parts = [
            f"样本 {self.sample_count} 条",
            f"平均 {self.avg_len} 字",
            f"短句(≤12字)占 {int(self.short_ratio * 100)}%",
            f"带表情/符号占 {int(self.emoji_rate * 100)}%",
            f"带问号占 {int(self.question_rate * 100)}%",
            f"带感叹号占 {int(self.exclaim_rate * 100)}%",
            f"带语气词占 {int(self.particle_rate * 100)}%",
        ]
        if self.top_particles:
            parts.append("常用语气词：" + "、".join(self.top_particles))
        if self.top_starts:
            parts.append("常见开头：" + "、".join(self.top_starts))
        if self.top_ends:
            parts.append("常见结尾：" + "、".join(self.top_ends))
        return "；".join(parts)

    def to_dict(self):
        return {
            "sample_count": self.sample_count,
            "avg_len": self.avg_len,
            "short_ratio": self.short_ratio,
            "emoji_rate": self.emoji_rate,
            "question_rate": self.question_rate,
            "exclaim_rate": self.exclaim_rate,
            "particle_rate": self.particle_rate,
            "top_particles": self.top_particles,
            "top_starts": self.top_starts,
            "top_ends": self.top_ends,
            "updated_at": self.updated_at,
        }


class WashEngine:
    def __init__(self, cfg, accounts_cfg):
        """初始化引擎：加载话术池与 state，初始化统计、锁和登录态缓存。"""
        self.cfg = cfg
        self.accounts_cfg = accounts_cfg
        pool_path = data_path(BASE, "pool_file", cfg.get("pool_file", "pools.json"))
        self.state_path = str(data_path(BASE, "state_file", cfg.get("state_file", "state.json")))
        self.pools = load_json(pool_path, {})
        if not isinstance(self.pools, dict):
            self.pools = {}
        raw_state = load_json(self.state_path, {})
        self.state = raw_state if isinstance(raw_state, dict) else {}
        if not isinstance(self.state.get("used"), dict):
            self.state["used"] = {}
        if not isinstance(self.state.get("sent_log"), list):
            self.state["sent_log"] = []
        if not isinstance(self.state.get("last_speaker"), dict):
            self.state["last_speaker"] = {}
        self.workers = {}
        self.running = False
        self._tasks = []
        self.logs = []
        self.events = []
        self.stats = {
            "sent": 0, "errors": 0, "started_at": None,
            "by_task": {}, "by_account": {}, "by_chat": {}, "by_type": {},
            "error_kinds": {},
        }
        self._load_persisted_stats()
        self._migrate_legacy_state(raw_state)
        self.state["stats"] = self.stats
        self.logins = {}
        self._pool_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        # (chat, type, line) reservations prevent concurrent tasks from selecting one line.
        # A reservation is committed only after Telegram confirms the send.
        self._reserved_lines = set()
        # 每群节流：避免多任务打同一个群造成连发。
        self._chat_last = {}
        self._chat_hits = {}
        # 占位任务不启动：示例群/示例账号只用于演示，不能对真实聊天发起操作。
        self._tasks_sig = {}
        self._start_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self._login_account_locks = {}
        self._worker_sync_lock = asyncio.Lock()
        self._style_learners = {}
        self.style_learners = self._style_learners
        self._style_lock = asyncio.Lock()
        try:
            prof_path = data_path(BASE, "style_profile", "style_profile.json")
            prof = load_json(prof_path, {}) or {}
            for chat, d in prof.items():
                sl = StyleLearner()
                for k, v in d.items():
                    if hasattr(sl, k):
                        setattr(sl, k, v)
                self.style_learners[chat] = sl
        except Exception:
            pass

    def emit(self, evt, data):
        """向所有 WebSocket 订阅者广播事件（日志等）。"""
        payload = {"type": evt, "ts": time.time(), "data": data}
        for q in list(EVENT_SUBS):
            try:
                q.put_nowait(payload)
            except Exception:
                pass

    EVENT_KEEP = 500

    def _load_persisted_stats(self):
        """从 state 恢复累计统计，服务重启不清零。"""
        saved = self.state.get("stats")
        if not isinstance(saved, dict):
            return
        st = self.stats

        def _num(v):
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                return 0

        st["sent"] = _num(saved.get("sent"))
        st["errors"] = _num(saved.get("errors"))
        started = saved.get("started_at")
        st["started_at"] = started if isinstance(started, (str, int, float)) else None
        for field in ("by_task", "by_account", "by_chat", "by_type", "error_kinds"):
            src = saved.get(field)
            if isinstance(src, dict):
                st[field] = {str(k): _num(v) for k, v in src.items() if _num(v) > 0}

    def _migrate_legacy_state(self, raw):
        """清洗旧版 sent_log 里的明文（chat/type/text），保留时间戳并原子落盘。"""
        history = self.state.get("sent_log")
        if not isinstance(history, list):
            return
        cleaned, dirty = [], False
        for item in history:
            if isinstance(item, dict):
                ts = item.get("ts")
                if set(item.keys()) - {"ts"}:
                    dirty = True
                if isinstance(ts, (int, float)):
                    cleaned.append({"ts": ts})
                else:
                    dirty = True
            else:
                dirty = True
        self.state["sent_log"] = cleaned
        if not dirty:
            return
        try:
            bak_dir = os.path.join(BASE, "backups")
            os.makedirs(bak_dir, mode=0o700, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = os.path.join(bak_dir, "state.json.legacy.%s.bak" % stamp)
            fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw if isinstance(raw, dict) else {}, fh, ensure_ascii=False)
            payload = dict(self.state)
            payload["stats"] = self.stats
            save_json_sync(self.state_path, payload)
        except Exception:
            pass

    def _mask_chat_dict(self, values):
        """把 {群: 计数} 的键统一脱敏，避免真实群名下发到浏览器。"""
        out = {}
        for key, value in (values or {}).items():
            label = self._mask_chat(key)
            if label is None:
                continue
            out[label] = out.get(label, 0) + value if isinstance(value, (int, float)) else value
        return out

    @staticmethod
    def _mask_title(title):
        """群标题只留首尾各一个字，避免真实群名直接出现在接口响应里。"""
        text = str(title or "").strip()
        if not text:
            return ""
        if len(text) <= 2:
            return text[0] + "***"
        return text[0] + "***" + text[-1]

    def _mask_chat(self, chat):
        """群标识脱敏：@用户名只留首尾，数字 ID 只留后 4 位。"""
        if chat is None:
            return None
        text = str(chat).strip()
        if not text:
            return text
        if text.startswith("@"):
            name = text[1:]
            return "@" + (name[:1] + "***" + name[-2:] if len(name) > 3 else "***")
        digits = text.lstrip("-")
        if digits.isdigit():
            if len(digits) > 4:
                return "…" + digits[-4:]
            return "…" + digits[-2:] if len(digits) > 2 else "…***"
        return "…" + text[-4:] if len(text) > 4 else "…***"

    def audit(self, level, action, task=None, account=None, chat=None,
              mtype=None, result=None, detail=None):
        """记录结构化审计事件：不含消息原文、异常文本与手机号。"""
        evt = {
            "ts": time.time(), "level": str(level), "action": str(action),
            "task": None if task is None else str(task),
            "account": None if account is None else str(account),
            "chat": self._mask_chat(chat),
            "type": None if mtype is None else str(mtype),
            "result": None if result is None else str(result),
            "detail": None if detail is None else str(detail)[:200],
        }
        self.events.append(evt)
        del self.events[:-self.EVENT_KEEP]
        self.logs.append(self._event_line(evt))
        del self.logs[:-self.EVENT_KEEP]
        self.emit("event", evt)
        return evt

    @staticmethod
    def _event_line(evt):
        mark = {"info": "·", "warn": "!", "error": "x"}.get(evt["level"], "·")
        parts = [datetime.fromtimestamp(evt["ts"]).strftime("%H:%M:%S"), mark, evt["action"]]
        for key in ("task", "account", "chat", "type", "result", "detail"):
            if evt.get(key):
                parts.append("%s=%s" % (key, evt[key]))
        return " ".join(parts)

    def _error_kind(self, exc):
        """把异常归类，用于失败原因统计。"""
        name = type(exc).__name__
        if name == "FloodWaitError":
            return "flood_wait"
        if name in ("ChatWriteForbiddenError", "ChannelPrivateError", "ChatAdminRequiredError"):
            return "no_permission"
        if name in ("UsernameNotOccupiedError", "UsernameInvalidError", "ChannelInvalidError"):
            return "chat_not_found"
        if name in ("AuthKeyUnregisteredError", "UserDeactivatedBanError", "SessionRevokedError",
                    "UnauthorizedError", "UserDeactivatedError"):
            return "account_invalid"
        if name in ("TimeoutError", "ConnectionError", "OSError", "ClientOSError",
                    "ServerError", "RpcError"):
            return "network"
        return "other"

    def _error(self, exc):
        """错误总数 + 分类累加，返回归类结果。"""
        self.stats["errors"] += 1
        kinds = self.stats.setdefault("error_kinds", {})
        kind = self._error_kind(exc)
        kinds[kind] = kinds.get(kind, 0) + 1
        return kind

    def log(self, msg):
        """兼容旧调用：转成审计事件，不写入原文。"""
        try:
            size = len(str(msg))
        except Exception:
            size = 0
        return self.audit("info", "note", detail="%d字" % size)

    def _chat_take(self, chat_key):
        """原子检查并预占一个同群发送槽位；返回预占时间戳，失败返回 None。

        预占发生在选话术与等待发送之前，因此多任务打同一个群时不会因为
        「先检查、后发送」的窗口穿透间隔或每小时上限。发送失败时调用
        ``_chat_release`` 归还槽位。
        """
        chat_key = str(chat_key)
        try:
            gap = max(0.0, float(self.cfg.get("min_interval_per_chat_sec", 30) or 0))
        except (TypeError, ValueError):
            gap = 30.0
        now = time.time()
        last = self._chat_last.get(chat_key)
        if last and gap and now - last < gap:
            return None
        try:
            cap = int(self.cfg.get("max_per_hour_per_chat", 20) or 0)
        except (TypeError, ValueError):
            cap = 20
        hits = [t for t in self._chat_hits.get(chat_key, []) if now - t < 3600]
        if cap > 0 and len(hits) >= cap:
            self._chat_hits[chat_key] = hits
            return None
        hits.append(now)
        if len(hits) > 500:
            del hits[:-500]
        self._chat_hits[chat_key] = hits
        self._chat_last[chat_key] = now
        return now

    def _chat_gap_ok(self, chat_key):
        """同一群的最小间隔与每小时上限检查（只读，不占槽位）。"""
        chat_key = str(chat_key)
        try:
            gap = max(0.0, float(self.cfg.get("min_interval_per_chat_sec", 30) or 0))
        except (TypeError, ValueError):
            gap = 30.0
        last = self._chat_last.get(chat_key)
        now = time.time()
        if last and gap and now - last < gap:
            return False
        try:
            cap = int(self.cfg.get("max_per_hour_per_chat", 20) or 0)
        except (TypeError, ValueError):
            cap = 20
        if cap > 0:
            hits = [t for t in self._chat_hits.get(chat_key, []) if now - t < 3600]
            self._chat_hits[chat_key] = hits
            if len(hits) >= cap:
                return False
        return True

    def _chat_release(self, chat_key, stamped):
        """发送失败时归还预占的槽位。"""
        if stamped is None:
            return
        chat_key = str(chat_key)
        now = time.time()
        hits = [t for t in self._chat_hits.get(chat_key, []) if not (abs(t - stamped) < 1e-6)]
        self._chat_hits[chat_key] = hits
        if abs(float(self._chat_last.get(chat_key) or 0) - float(stamped)) < 1e-6:
            self._chat_last[chat_key] = hits[-1] if hits else 0.0

    def _chat_mark(self, chat_key):
        """记录一次成功发送（保留给外部调用与离线测试）。"""
        chat_key = str(chat_key)
        now = time.time()
        self._chat_last[chat_key] = now
        hits = self._chat_hits.setdefault(chat_key, [])
        hits.append(now)
        if len(hits) > 500:
            del hits[:-500]

    def _bump(self, tid, acc_id, chat, mtype):
        """发送成功后的统计累加（总数/任务/账号/群/类型）。"""
        self._chat_last[str(chat)] = time.time()
        st = self.stats
        st["sent"] += 1
        st["by_task"][str(tid)] = st["by_task"].get(str(tid), 0) + 1
        st["by_account"][str(acc_id)] = st["by_account"].get(str(acc_id), 0) + 1
        st["by_chat"][str(chat)] = st["by_chat"].get(str(chat), 0) + 1
        st["by_type"][str(mtype)] = st["by_type"].get(str(mtype), 0) + 1

    def _active_factor(self):
        """按 activity_curve 返回当前小时的活跃度权重（0~1）。"""
        curve = self.cfg.get("activity_curve") or []
        if not isinstance(curve, list) or not curve:
            return 1.0
        h = datetime.now().hour
        for item in curve:
            if not isinstance(item, dict):
                continue
            try:
                start = int(item.get("start", 0))
                end = int(item.get("end", 0))
                weight = min(1.0, max(0.0, float(item.get("weight", 1.0))))
            except (TypeError, ValueError):
                continue
            if 0 <= start <= 24 and 0 <= end <= 24 and start <= h < end:
                return weight
        return 1.0

    def _in_quiet_hours(self):
        """判断当前是否处于 quiet_hours 静默时段（支持跨午夜）。"""
        qh = self.cfg.get("quiet_hours") or []
        if not isinstance(qh, (list, tuple)) or len(qh) != 2:
            return False
        try:
            start, end = (int(qh[0]), int(qh[1]))
        except (TypeError, ValueError):
            return False
        if not (0 <= start <= 24 and 0 <= end <= 24):
            return False
        h = datetime.now().hour
        if start <= end:
            return start <= h < end
        return h >= start or h < end

    async def _reserve_line(self, chat_key, mtype, line):
        """Reserve a line without marking it used until Telegram confirms delivery."""
        mtype = str(mtype)
        line = str(line or "").strip()
        if not line:
            return False
        async with self._pool_lock:
            used = self.state.setdefault("used", {}).setdefault(str(chat_key), {})
            if line in used.get(mtype, []):
                return False
            key = (str(chat_key), mtype, line)
            if key in self._reserved_lines:
                return False
            self._reserved_lines.add(key)
            return True

    async def pick_from_pool(self, chat_key, types, allow_reset=True):
        """Reserve one unused local pool line. Commit only after a successful send.

        allow_reset=False 时只读预览，不会在话术用尽时清空已用记录（试跑使用）。
        """
        chat_key = str(chat_key)
        async with self._pool_lock:
            used_root = self.state.get("used")
            if not isinstance(used_root, dict):
                used_root = self.state.setdefault("used", {}) if allow_reset else {}
            used = used_root.setdefault(chat_key, {}) if allow_reset else used_root.get(chat_key, {})
            valid = [str(t) for t in types or [] if self.pools.get(str(t))]
            if not valid:
                return None, None

            def available():
                return [
                    (t, line) for t in valid for line in self.pools.get(t, [])
                    if line not in used.get(t, [])
                    and (chat_key, t, line) not in self._reserved_lines
                ]

            candidates = available()
            if not candidates and allow_reset:
                # Only committed lines are reset. Active reservations remain protected.
                for t in valid:
                    used[t] = []
                candidates = available()
            if not candidates:
                return None, None
            t, line = random.choice(candidates)
            self._reserved_lines.add((chat_key, t, line))
            return t, line

    async def release_line(self, chat_key, mtype, line):
        async with self._pool_lock:
            self._reserved_lines.discard((str(chat_key), str(mtype), line))

    async def _record_sent(self, chat_key, mtype, line):
        """Commit a confirmed line and append a bounded send history atomically."""
        chat_key, mtype, line = str(chat_key), str(mtype), str(line)
        async with self._pool_lock:
            self._reserved_lines.discard((chat_key, mtype, line))
            used = self.state.setdefault("used", {}).setdefault(chat_key, {})
            bucket = used.setdefault(mtype, [])
            if line not in bucket:
                bucket.append(line)
            history = self.state.setdefault("sent_log", [])
            history.append({"ts": time.time()})
            if len(history) > 500:
                del history[:-500]
        await self._persist_ai(mtype, line)

    async def _set_last_speaker(self, chat_key, acc_id):
        async with self._pool_lock:
            self.state.setdefault("last_speaker", {})[str(chat_key)] = str(acc_id)

    async def _clear_reservations(self):
        async with self._pool_lock:
            self._reserved_lines.clear()
            # 停止后重新启动时，旧的同群节流窗口不应阻塞新的发送。
            self._chat_last.clear()
            self._chat_hits.clear()

    async def _persist_state(self):
        """按固定锁顺序获取一致快照，避免并发持久化把新状态回退。"""
        async with self._state_lock:
            async with self._pool_lock:
                snapshot = json.loads(json.dumps(self.state, ensure_ascii=False))
            path = data_path(BASE, "state_file", self.cfg.get("state_file", "state.json"))
            await save_json(path, snapshot)

    async def _persist_ai(self, mtype, line):
        """AI 生成且 persist_pool=true 时，把新话术去重回写 pools.json（每类上限 200 条）。"""
        if not (self.cfg.get("ai") or {}).get("persist_pool"):
            return
        try:
            pool_file = data_path(BASE, "pool_file", self.cfg.get("pool_file", "pools.json"))
            changed = False
            async with self._pool_lock:
                bucket = self.pools.setdefault(str(mtype), [])
                if line not in bucket:
                    bucket.append(line)
                    if len(bucket) > 200:
                        del bucket[:-200]
                    snapshot = json.loads(json.dumps(self.pools, ensure_ascii=False))
                    changed = True
            if changed:
                await save_json(pool_file, snapshot)
        except Exception as e:
            self.audit("warn", "ai_pool_persist_fail", result=self._error_kind(e))

    async def pick_line(self, worker, chat_key, entity, types):
        """选择并预占一条话术，发送成功前不写入已用记录。"""
        chat_key = str(chat_key)
        types = [str(t) for t in (types or []) if str(t)]
        if not types:
            return None, None
        ai_cfg = self.cfg.get("ai") or {}
        try:
            ratio = min(1.0, max(0.0, float(ai_cfg.get("ai_ratio", 0.4))))
        except (TypeError, ValueError):
            ratio = 0.4
        async with self._pool_lock:
            used = self.state.setdefault("used", {}).setdefault(chat_key, {})
            pool_left = any(
                line not in used.get(t, [])
                and (chat_key, t, line) not in self._reserved_lines
                for t in types for line in self.pools.get(t, [])
            )
        use_ai = bool(worker.ai.enabled) and (
            random.random() < ratio if (not ai_cfg.get("pool_first", True) or pool_left)
            else True
        )
        if use_ai:
            t = random.choice(types)
            async with worker.ai_lock:
                # 不为外部请求读取聊天上下文。历史仅用于本地比对。
                async with self._pool_lock:
                    used_lines = [line for tt in types for line in
                                  self.state.setdefault("used", {}).setdefault(chat_key, {}).get(tt, [])]
                for _ in range(2):
                    line = await worker.ai.generate(t, used_lines=used_lines)
                    if line and await self._reserve_line(chat_key, t, line):
                        return t, line
                    await asyncio.sleep(0.5)
        pool_on = bool(self.cfg.get("pool_enabled", True))
        if pool_on:
            return await self.pick_from_pool(chat_key, types)
        return None, None

    async def _send_reserved(self, worker, chat, chat_key, mtype, line):
        """发送一条已预占话术，并在结果确定后提交或释放预占。"""
        try:
            sent = await worker.send(chat, line)
        except asyncio.CancelledError:
            await self.release_line(chat_key, mtype, line)
            raise
        except Exception:
            await self.release_line(chat_key, mtype, line)
            raise
        if not sent:
            await self.release_line(chat_key, mtype, line)
            return False
        await self._record_sent(chat_key, mtype, line)
        return True

    _CODE_KINDS = {
        "SentCodeTypeApp": ("app", "Telegram App"),
        "SentCodeTypeSms": ("sms", "短信"),
        "SentCodeTypeCall": ("call", "语音电话"),
        "SentCodeTypeFlashCall": ("flash_call", "闪信"),
        "SentCodeTypeMissedCall": ("missed_call", "未接来电"),
        "SentCodeTypeFragmentSms": ("fragment", "Fragment"),
        "SentCodeTypeEmailCode": ("email", "邮箱"),
    }
    MAX_CODE_ATTEMPTS = 3

    @classmethod
    def _code_kind(cls, sent_type):
        """把 Telegram 的验证码投递类型映射成前端可读的 code/标签。"""
        if sent_type is None:
            return None, None
        return cls._CODE_KINDS.get(type(sent_type).__name__, (None, None))

    @staticmethod
    def _mask_phone(phone):
        """手机号只回前 4 位与后 2 位，前端不需要明文。"""
        digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
        if len(digits) < 7:
            return "—"
        head = digits[:4] if str(phone).strip().startswith("+") else digits[:3]
        return f"+{head}****{digits[-2:]}"

    def _find_account(self, acc_id):
        key = str(acc_id)
        return next(
            (a for a in self.accounts_cfg.get("accounts", [])
             if isinstance(a, dict) and str(a.get("id")) == key),
            None,
        )

    def _session_path(self, acc):
        session_name = str(acc.get("session_name", "")).strip()
        if not session_name or os.path.basename(session_name) != session_name:
            return None
        if session_name in (".", ".."):
            return None
        return os.path.join(BASE, session_name)

    def _login_client(self, acc):
        """为尚未登录的账号建一个临时客户端，连接参数与正式 worker 一致。"""
        path = self._session_path(acc)
        if path is None:
            return None
        api_id, api_hash = resolve_api_credentials(acc)
        return TelegramClient(
            path,
            api_id,
            api_hash,
            proxy=_proxy(acc.get("proxy")) if acc.get("proxy") else None,
        )

    async def _safe_disconnect(self, client):
        try:
            if client is not None and client.is_connected():
                await client.disconnect()
        except Exception:
            pass

    def _drop_login(self, key, disconnect=True):
        """丢弃进行中的登录上下文；连接在后台关闭，避免阻塞当前请求。"""
        info = self.logins.pop(key, None)
        if info and disconnect:
            client = info.get("client")
            try:
                asyncio.get_running_loop().create_task(self._safe_disconnect(client))
            except RuntimeError:
                pass
        return info

    def _login_payload(self, key, info, state, msg, ok=True):
        code, label = self._code_kind(info.get("sent_type")) if info else (None, None)
        payload = {
            "ok": ok,
            "state": state,
            "msg": msg,
            "phone": self._mask_phone(info.get("phone")) if info else None,
            "code_type": info.get("code_type") if info else None,
            "code_label": label,
            "next_type": info.get("next_type") if info else None,
            "timeout": info.get("timeout") if info else None,
            "attempts_left": max(0, self.MAX_CODE_ATTEMPTS - int(info.get("attempts", 0) or 0)) if info else None,
            "need_password": bool(info.get("need_password")) if info else False,
            "mode": info.get("mode", "code") if info else None,
            "qr": None,
        }
        if info and info.get("mode") == "qr":
            payload["qr"] = {
                "url": info.get("qr_url"),
                "seq": int(info.get("qr_seq", 0) or 0),
                "expires": info.get("qr_expires"),
                "error": info.get("qr_error"),
            }
        return payload

    async def login_status(self, acc_id):
        """返回某账号的登录状态：authorized（会话有效）/need_code（需验证码）/need_password/error。"""
        key = str(acc_id)
        async with self._login_lock:
            acc = self._find_account(key)
            if acc is None:
                return {"ok": False, "state": "error", "msg": "账号不存在"}
            phone = self._mask_phone(acc.get("phone"))
            pending = self.logins.get(key)
            if pending and pending.get("client") and pending["client"].is_connected():
                if pending.get("need_password"):
                    return self._login_payload(key, pending, "need_password", "请输入两步验证密码")
                if pending.get("mode") == "qr":
                    if pending.get("qr_error"):
                        return self._login_payload(key, pending, "need_qr", pending["qr_error"], ok=False)
                    if pending.get("qr_done"):
                        return self._login_payload(key, pending, "need_qr", "扫码已确认，正在完成登录…")
                    return self._login_payload(key, pending, "need_qr", "用手机 Telegram 扫描二维码并确认")
                return self._login_payload(key, pending, "need_code", "验证码已发送，等待输入")
            worker = self.workers.get(key)
            if worker is not None:
                try:
                    if worker.client.is_connected() and await worker.client.is_user_authorized():
                        me = await worker.client.get_me()
                        return {"ok": True, "state": "authorized", "phone": phone,
                                "name": me.first_name, "username": me.username, "tg_id": me.id}
                except Exception:
                    return {"ok": False, "state": "error", "phone": phone, "msg": "会话状态读取失败"}
                return {"ok": True, "state": "need_code", "phone": phone, "msg": "会话未登录，需要验证码"}
            client = self._login_client(acc)
            if client is None:
                return {"ok": False, "state": "error", "phone": phone, "msg": "session_name 无效"}
            try:
                await client.connect()
                if await client.is_user_authorized():
                    me = await client.get_me()
                    return {"ok": True, "state": "authorized", "phone": phone,
                            "name": me.first_name, "username": me.username, "tg_id": me.id}
                return {"ok": True, "state": "need_code", "phone": phone, "msg": "会话未登录，需要验证码"}
            except Exception:
                return {"ok": False, "state": "error", "phone": phone, "msg": "无法连接 Telegram，请检查网络或代理"}
            finally:
                await self._safe_disconnect(client)

    async def login_qr(self, acc_id):
        """扫码登录：生成 tg://login 令牌二维码，等待手机 Telegram 确认。

        Telegram 官方「已登录设备扫码」流程不经过短信，也不需要手输验证码；
        若账号开启两步验证，扫码后会进入 need_password 阶段。
        """
        key = str(acc_id)
        async with self._login_lock:
            acc = self._find_account(key)
            if acc is None:
                return {"ok": False, "state": "error", "msg": "账号不存在"}
            masked = self._mask_phone(acc.get("phone"))
            worker = self.workers.get(key)
            if worker is not None:
                try:
                    if worker.client.is_connected() and await worker.client.is_user_authorized():
                        me = await worker.client.get_me()
                        return {"ok": True, "state": "authorized", "phone": masked, "already": True,
                                "name": me.first_name, "username": me.username,
                                "msg": "该账号已登录，无需扫码"}
                except Exception:
                    pass
            self._drop_login(key)
            client = self._login_client(acc)
            if client is None:
                return {"ok": False, "state": "error", "phone": masked, "msg": "session_name 无效"}
            try:
                await client.connect()
                if await client.is_user_authorized():
                    await self._safe_disconnect(client)
                    return {"ok": True, "state": "authorized", "phone": masked, "already": True,
                            "msg": "该账号已登录，无需扫码"}
                qr = await client.qr_login()
            except FloodWaitError as e:
                await self._safe_disconnect(client)
                return {"ok": False, "state": "error", "phone": masked,
                        "msg": f"请求过于频繁，请 {int(getattr(e, 'seconds', 0) or 0)} 秒后再试"}
            except Exception:
                await self._safe_disconnect(client)
                return {"ok": False, "state": "error", "phone": masked,
                        "msg": "生成二维码失败，请检查网络或代理"}
            info = {
                "client": client,
                "phone": acc.get("phone"),
                "mode": "qr",
                "qr": qr,
                "qr_url": qr.url,
                "qr_seq": 1,
                "qr_expires": qr.expires.isoformat(),
                "qr_expires_ts": _timestamp(qr.expires),
                "qr_error": None,
                "qr_done": False,
                "attempts": 0,
                "need_password": False,
                "submitting": False,
                "task": None,
            }
            self.logins[key] = info
            info["task"] = asyncio.get_running_loop().create_task(self._qr_wait_loop(key, info, acc))
            self.audit("info", "login_qr_ready", account=key)
            return self._login_payload(key, info, "need_qr", "手机 Telegram 扫码并在 App 内确认")

    def _qr_ttl(self):
        try:
            return max(1.0, float(os.environ.get("TG_WASH_QR_TTL_SEC", "300")))
        except ValueError:
            return 300.0

    def _qr_expire(self, key, info, client, msg):
        """二维码失效：先把原因告诉前端，过一会儿再释放连接。"""
        info["qr_error"] = msg
        info["qr_done"] = False
        try:
            delay = max(1.0, float(os.environ.get("TG_WASH_QR_CLEANUP_SEC", "120")))
        except ValueError:
            delay = 120.0

        async def _later():
            await asyncio.sleep(delay)
            if self.logins.get(key) is info:
                self.logins.pop(key, None)
                await self._safe_disconnect(client)

        try:
            asyncio.get_running_loop().create_task(_later())
        except RuntimeError:
            pass

    async def _qr_wait_loop(self, key, info, acc):
        """后台等待扫码结果：令牌快过期时自动换新，整个会话超过 TTL 才结束。"""
        qr = info["qr"]
        client = info["client"]
        deadline = time.time() + self._qr_ttl()
        try:
            while True:
                if self.logins.get(key) is not info:
                    return
                now = time.time()
                if now >= deadline:
                    self._qr_expire(key, info, client, "二维码已过期，请重新生成")
                    return
                token_left = float(info.get("qr_expires_ts", now + 30)) - now
                if token_left <= 1:
                    if not await self._qr_renew(key, info, qr):
                        return
                    continue
                try:
                    await qr.wait(timeout=max(1.0, min(20.0, deadline - now, token_left)))
                    break
                except asyncio.TimeoutError:
                    continue
            if self.logins.get(key) is not info:
                return
            info["qr_done"] = True
            info["qr_expires_ts"] = 0
            try:
                me = await client.get_me()
            except SessionPasswordNeededError:
                info["need_password"] = True
                self.audit("info", "login_need_password", account=key)
                return
            except Exception:
                info["qr_error"] = "扫码后读取账号信息失败，请重试"
                return
            await self._finish_qr_login(key, info, client, me)
        except asyncio.CancelledError:
            raise
        except Exception:
            info["qr_error"] = "扫码登录失败，请重新生成二维码"

    async def _qr_renew(self, key, info, qr):
        """换一张二维码；失败时写入错误并结束本次扫码。"""
        info["qr_done"] = False
        for attempt in range(2):
            try:
                await qr.recreate()
            except FloodWaitError as e:
                await asyncio.sleep(min(5, int(getattr(e, "seconds", 3) or 3)))
                continue
            except Exception:
                await asyncio.sleep(1)
                continue
            info["qr_url"] = qr.url
            info["qr_seq"] = int(info.get("qr_seq", 0) or 0) + 1
            info["qr_expires"] = qr.expires.isoformat()
            try:
                info["qr_expires_ts"] = qr.expires.timestamp()
            except Exception:
                info["qr_expires_ts"] = time.time() + 30
            info["qr_error"] = None
            return True
        self._qr_expire(key, info, info["client"], "二维码刷新失败，请重新生成")
        return False

    async def _finish_qr_login(self, key, info, client, me):
        """扫码成功后清理临时连接，并让账号进入可发送状态。"""
        if self.logins.get(key) is info:
            self.logins.pop(key, None)
        try:
            name, username, tg_id = me.first_name, me.username, me.id
        except Exception:
            name = username = tg_id = None
        self.audit("info", "login_ok", account=key, result="qr")
        await self._safe_disconnect(client)

    async def login_qr_refresh(self, acc_id):
        """手动换一张二维码（令牌过期或手机没扫上时）。"""
        key = str(acc_id)
        async with self._login_lock:
            info = self.logins.get(key)
            if not info or info.get("mode") != "qr" or not info.get("qr"):
                return {"ok": False, "state": "need_qr",
                        "msg": "当前没有进行中的扫码登录，请先点「扫码登录」", "qr": None}
            try:
                await info["qr"].recreate()
            except FloodWaitError as e:
                return self._login_payload(key, info, "need_qr",
                                           f"请求过于频繁，请 {int(getattr(e, 'seconds', 0) or 0)} 秒后再试", ok=False)
            except Exception:
                return self._login_payload(key, info, "need_qr", "刷新二维码失败，请重新生成", ok=False)
            info["qr_url"] = info["qr"].url
            info["qr_seq"] = int(info.get("qr_seq", 0) or 0) + 1
            info["qr_expires"] = info["qr"].expires.isoformat()
            info["qr_expires_ts"] = _timestamp(info["qr"].expires)
            info["qr_error"] = None
            return self._login_payload(key, info, "need_qr", "二维码已刷新，请用手机重新扫描")

    async def login_send_code(self, acc_id):
        """登录第一步：连接 Telegram 请求验证码，缓存 phone_code_hash 与投递方式。"""
        key = str(acc_id)
        async with self._login_lock:
            acc = self._find_account(key)
            if acc is None:
                return {"ok": False, "state": "error", "msg": "账号不存在"}
            phone = str(acc.get("phone", "")).strip()
            masked = self._mask_phone(phone)
            if not phone:
                return {"ok": False, "state": "error", "phone": masked, "msg": "账号缺少手机号"}
            worker = self.workers.get(key)
            if worker is not None:
                try:
                    if worker.client.is_connected() and await worker.client.is_user_authorized():
                        me = await worker.client.get_me()
                        return {"ok": True, "state": "authorized", "phone": masked, "already": True,
                                "name": me.first_name, "username": me.username,
                                "msg": "该账号已登录，无需验证码"}
                except Exception:
                    pass
            self._drop_login(key)
            client = self._login_client(acc)
            if client is None:
                return {"ok": False, "state": "error", "phone": masked, "msg": "session_name 无效"}
            try:
                await client.connect()
                if await client.is_user_authorized():
                    await self._safe_disconnect(client)
                    return {"ok": True, "state": "authorized", "phone": masked, "already": True,
                            "msg": "该账号已登录，无需验证码"}
                sent = await client.send_code_request(phone)
            except FloodWaitError as e:
                await self._safe_disconnect(client)
                return {"ok": False, "state": "error", "phone": masked,
                        "msg": f"请求过于频繁，请 {int(getattr(e, 'seconds', 0) or 0)} 秒后再试"}
            except PhoneNumberInvalidError:
                await self._safe_disconnect(client)
                return {"ok": False, "state": "error", "phone": masked, "msg": "手机号格式不被 Telegram 接受"}
            except Exception:
                await self._safe_disconnect(client)
                return {"ok": False, "state": "error", "phone": masked,
                        "msg": "发送验证码失败，请检查手机号与网络"}
            info = {
                "client": client,
                "phone": phone,
                "phone_code_hash": sent.phone_code_hash,
                "sent_type": sent.type,
                "code_type": self._code_kind(sent.type)[0],
                "next_type": self._code_kind(sent.next_type)[0],
                "timeout": sent.timeout,
                "attempts": 0,
                "need_password": False,
                "submitting": False,
            }
            self.logins[key] = info
            self.audit("info", "login_code_sent", account=key)
            label = self._code_kind(sent.type)[1] or "Telegram"
            return self._login_payload(key, info, "need_code", f"验证码已通过{label}发送，请查收")

    async def login_resend(self, acc_id, channel="auto"):
        """重新投递验证码：auto 走官方重发，sms 强制短信。"""
        key = str(acc_id)
        channel = str(channel or "auto").strip().lower()
        async with self._login_lock:
            info = self.logins.get(key)
            if not info or not info.get("client") or not info["client"].is_connected():
                return {"ok": False, "state": "need_code", "msg": "登录已超时，请重新发送验证码"}
            if info.get("submitting"):
                return self._login_payload(key, info, "need_code", "正在处理上一次请求，请稍候")
            client = info["client"]
            try:
                if channel == "sms":
                    sent = await client.send_code_request(info["phone"], force_sms=True)
                else:
                    sent = await client.resend_code_request(info["phone"], info["phone_code_hash"])
            except FloodWaitError as e:
                return self._login_payload(key, info, "need_code",
                                           f"请求过于频繁，请 {int(getattr(e, 'seconds', 0) or 0)} 秒后再试", ok=False)
            except Exception:
                return self._login_payload(key, info, "need_code", "重发失败，请稍后再试", ok=False)
            info.update({
                "phone_code_hash": sent.phone_code_hash,
                "sent_type": sent.type,
                "code_type": self._code_kind(sent.type)[0],
                "next_type": self._code_kind(sent.next_type)[0],
                "timeout": sent.timeout,
                "attempts": 0,
            })
            label = self._code_kind(sent.type)[1] or "Telegram"
            self.audit("info", "login_code_resent", account=key)
            return self._login_payload(key, info, "need_code", f"验证码已重新通过{label}发送")

    async def login_submit(self, acc_id, code, password=None):
        """登录第二/三步：串行提交验证码与 2FA 密码，成功后清理临时连接。"""
        key = str(acc_id)
        async with self._login_lock:
            info = self.logins.get(key)
            if not info:
                return {"ok": False, "state": "need_code", "msg": "请先发送验证码"}
            if info.get("submitting"):
                return self._login_payload(key, info, "need_code", "正在处理上一次请求，请稍候", ok=False)
            info["submitting"] = True
            client = info["client"]
            try:
                if info.get("need_password"):
                    await client.sign_in(password=str(password or ""))
                else:
                    await client.sign_in(
                        phone=info["phone"],
                        code=str(code or "").strip(),
                        phone_code_hash=info["phone_code_hash"],
                    )
            except SessionPasswordNeededError:
                info["need_password"] = True
                info["submitting"] = False
                return self._login_payload(key, info, "need_password",
                                           "该账号开启了两步验证，请输入二次验证密码")
            except PasswordHashInvalidError:
                info["submitting"] = False
                return self._login_payload(key, info, "need_password", "两步验证密码错误，请重新输入", ok=False)
            except PhoneCodeInvalidError:
                attempts = int(info.get("attempts", 0) or 0) + 1
                info["attempts"] = attempts
                info["submitting"] = False
                if attempts >= self.MAX_CODE_ATTEMPTS:
                    self._drop_login(key, disconnect=False)
                    await self._safe_disconnect(client)
                    return {"ok": False, "state": "need_code",
                            "msg": "验证码错误次数过多，请重新发送验证码"}
                return self._login_payload(
                    key, info, "need_code",
                    f"验证码错误，还可尝试 {self.MAX_CODE_ATTEMPTS - attempts} 次", ok=False,
                )
            except PhoneCodeExpiredError:
                self._drop_login(key, disconnect=False)
                await self._safe_disconnect(client)
                return {"ok": False, "state": "need_code", "msg": "验证码已过期，请重新发送"}
            except FloodWaitError as e:
                info["submitting"] = False
                return self._login_payload(
                    key, info, "need_code",
                    f"请求过于频繁，请 {int(getattr(e, 'seconds', 0) or 0)} 秒后再试", ok=False,
                )
            except Exception:
                info["submitting"] = False
                return self._login_payload(key, info, "need_code", "登录失败，请重试", ok=False)
            name = username = None
            tg_id = None
            try:
                me = await client.get_me()
                name, username, tg_id = me.first_name, me.username, me.id
            except Exception:
                pass
            self.logins.pop(key, None)
            await self._safe_disconnect(client)
            self.audit("info", "login_ok", account=key, result="code")
            return {"ok": True, "state": "authorized", "name": name, "username": username,
                    "tg_id": tg_id, "phone": self._mask_phone(info.get("phone")),
                    "msg": "登录成功"}

    async def logout(self, acc_id):
        """退出登录并删除本地会话文件，避免下次启动复用旧授权。"""
        key = str(acc_id)
        async with self._login_lock:
            acc = self._find_account(key)
            if acc is None:
                return {"ok": False, "msg": "账号不存在"}
            path = self._session_path(acc)
            if path is None:
                return {"ok": False, "msg": "session_name 无效"}
            self._drop_login(key, disconnect=False)
            worker = self.workers.get(key)
            client = worker.client if worker is not None else self._login_client(acc)
            if client is None:
                return {"ok": False, "msg": "无法创建客户端"}
            try:
                if not client.is_connected():
                    await client.connect()
                if await client.is_user_authorized():
                    await client.log_out()
            except Exception:
                return {"ok": False, "msg": "退出登录失败，请稍后再试"}
            finally:
                if worker is None:
                    await self._safe_disconnect(client)
            # Telethon 的真实文件名是 <session_name>.session，两套都尝试删除。
            removed = False
            for base in (path, path + ".session"):
                for suffix in ("", "-journal", "-shm", "-wal"):
                    try:
                        os.remove(base + suffix)
                        removed = True
                    except OSError:
                        pass
            self.audit("info", "logout", account=key)
            return {"ok": True, "state": "need_code", "removed": removed, "msg": "已退出登录，会话文件已删除" if removed else "已退出登录（本地没有会话文件）"}

    @staticmethod
    def _account_fingerprint(acc):
        """只比较 Telegram 连接参数。persona 变化由 reconfigure 原地更新。"""
        return json.dumps({
            "session_name": acc.get("session_name"),
            "api_id": acc.get("api_id"),
            "api_hash": acc.get("api_hash"),
            "phone": acc.get("phone"),
            "proxy": acc.get("proxy"),
        }, ensure_ascii=False, sort_keys=True, default=str)

    @staticmethod
    def _ai_fingerprint(acc, cfg):
        ai = dict((cfg or {}).get("ai") or {})
        if ai.get("api_key"):
            ai["api_key"] = hashlib.sha256(str(ai["api_key"]).encode("utf-8")).hexdigest()
        return json.dumps({
            "ai": ai,
            "persona": acc.get("persona", ai.get("persona", "")),
            "banned_words": cfg.get("banned_words", []),
        }, ensure_ascii=False, sort_keys=True, default=str)

    async def _start_worker(self, acc):
        key = str(acc.get("id"))
        worker = None
        try:
            worker = AccountWorker(acc, self.cfg)
            me = await worker.start()
        except Exception as e:
            if worker is not None:
                try:
                    await worker.stop()
                except Exception:
                    pass
            self.audit("warn", "login_fail", account=key, result=self._error_kind(e))
            return None
        self.workers[key] = worker
        self.audit("info", "login_state", account=key, result="authorized")
        return worker

    async def _sync_workers(self):
        """按最新账号配置增删 worker，连接参数变化时安全重建。"""
        if not self.running:
            return
        accounts = self.accounts_cfg.get("accounts", [])
        desired = {
            str(a.get("id")): a for a in accounts
            if isinstance(a, dict) and a.get("id") is not None and a.get("enabled", True)
        }
        for key, worker in list(self.workers.items()):
            acc = desired.get(key)
            if not acc or self._account_fingerprint(acc) != self._account_fingerprint(worker.acc):
                await worker.stop()
                self.workers.pop(key, None)
        for key, acc in desired.items():
            if key in self.workers:
                worker = self.workers[key]
                old_ai_fp = getattr(worker, "_ai_fingerprint", None)
                new_ai_fp = self._ai_fingerprint(acc, self.cfg)
                worker.acc = acc
                worker.cfg = self.cfg
                if old_ai_fp != new_ai_fp:
                    await worker.reconfigure(acc, self.cfg)
                    worker._ai_fingerprint = new_ai_fp
                continue
            worker = await self._start_worker(acc)
            if worker:
                worker._ai_fingerprint = self._ai_fingerprint(acc, self.cfg)

    async def start(self):
        """启动引擎：登录所有启用账号、创建启用任务协程、输出配置警告。

        返回 {"ok": bool, "workers": n, "msg": str}；全部账号登录失败或初始化
        异常时回滚 running，避免卡在「已启动但无任务」。
        """
        async with self._start_lock:
            if self.running:
                return {"ok": True, "workers": len(self.workers), "msg": "引擎已在运行"}
            self.running = True
            self.stats["started_at"] = datetime.now().isoformat()
            try:
                await self._sync_workers()
            except Exception as e:
                self.running = False
                for w in list(self.workers.values()):
                    try:
                        await w.stop()
                    except Exception:
                        pass
                self.workers.clear()
                self.audit("error", "start_fail", result=self._error_kind(e))
                return {"ok": False, "workers": 0, "msg": "启动失败：初始化账号出错（%s）" % self._error_kind(e)}
            enabled_accounts = [
                a for a in self.accounts_cfg.get("accounts", [])
                if isinstance(a, dict) and a.get("id") is not None and a.get("enabled", True)
            ]
            if enabled_accounts and not self.workers:
                self.running = False
                self.audit("error", "start_fail", result="no_account")
                return {"ok": False, "workers": 0,
                        "msg": "启动失败：没有账号登录成功，请检查账号会话或先完成登录"}
            try:
                await self.sync_tasks()
            except Exception as e:
                self.running = False
                for w in list(self.workers.values()):
                    try:
                        await w.stop()
                    except Exception:
                        pass
                self.workers.clear()
                self.audit("error", "start_fail", result=self._error_kind(e))
                return {"ok": False, "workers": 0, "msg": "启动失败：任务初始化出错"}
            for w in self.warnings():
                self.audit("warn", "start_warning", detail=w)
            self.audit("info", "engine_start")
            return {"ok": True, "workers": len(self.workers), "msg": "引擎已启动"}

    async def stop(self):
        """停止引擎：取消任务、停止所有 worker、断开并清空登录态。"""
        async with self._start_lock:
            self.running = False
            tasks, self._tasks = self._tasks, []
            for t in tasks:
                t.cancel()
            if tasks:
                # 有界等待：任务在不可取消的 await 中时不让 /api/stop 挂死。
                try:
                    done, pending = await asyncio.wait(tasks, timeout=5)
                except Exception:
                    pending = []
                for t in pending:
                    t.cancel()
                if pending:
                    try:
                        await asyncio.wait(pending, timeout=2)
                    except Exception:
                        pass
            for w in list(self.workers.values()):
                try:
                    await asyncio.wait_for(w.stop(), timeout=5)
                except Exception:
                    pass
            self.workers.clear()
            for info in list(self.logins.values()):
                try:
                    await info["client"].disconnect()
                except Exception:
                    pass
            self.logins.clear()
            await self._clear_reservations()
            self.audit("info", "engine_stop")

    async def reload_config(self):
        """配置热更新：同步配置、worker、AI 客户端和任务协程。"""
        async with self._config_lock:
            data_path(BASE, "state_file", (self.cfg or {}).get("state_file", "state.json"))
            new_cfg = load_json(os.path.join(BASE, "config.json"), self.cfg)
            new_accounts = load_json(os.path.join(BASE, "accounts.json"), self.accounts_cfg)
            if not isinstance(new_cfg, dict):
                new_cfg = self.cfg
            if not isinstance(new_accounts, dict) or not isinstance(new_accounts.get("accounts"), list):
                new_accounts = self.accounts_cfg
            # 校验先于更新共享配置，拒绝以热更新重定向数据文件。
            data_path(BASE, "state_file", new_cfg.get("state_file", "state.json"))
            pool_path = data_path(BASE, "pool_file", new_cfg.get("pool_file", "pools.json"))
            # 读取失败不能把当前字典当作 clear/update 的输入；空对象则是有效快照。
            new_pools = load_json(pool_path)
            if not isinstance(new_pools, dict) or not all(
                isinstance(lines, list) and all(isinstance(line, str) for line in lines)
                for lines in new_pools.values()
            ):
                new_pools = None
                self.audit("warn", "pool_invalid")
            # Preserve object identity because the FastAPI layer and workers may hold
            # references to these dictionaries while a reload is in progress.
            if new_cfg is not self.cfg:
                self.cfg.clear()
                self.cfg.update(new_cfg)
            if new_accounts is not self.accounts_cfg:
                self.accounts_cfg.clear()
                self.accounts_cfg.update(new_accounts)
            if isinstance(new_pools, dict):
                async with self._pool_lock:
                    self.pools.clear()
                    self.pools.update(new_pools)
            if self.running:
                await self._sync_workers()
                await self.sync_tasks()
            else:
                for worker in self.workers.values():
                    await worker.reconfigure(worker.acc, self.cfg)
                    worker._ai_fingerprint = self._ai_fingerprint(worker.acc, self.cfg)
        self.audit("info", "config_reload")

    _PLACEHOLDER_CHATS = {"@example_group", "@example", "@your_group", "-1001234567890"}

    # 固定员工播报：随机摩洛哥姓名（拉丁/阿拉伯双语），每条播报输出多语言版本。
    _MOROCCAN_FIRST_NAMES = [
        ("Youssef", "يوسف"), ("Mohamed", "محمد"), ("Ahmed", "أحمد"), ("Hamza", "حمزة"),
        ("Ayoub", "أيوب"), ("Anas", "أنس"), ("Oussama", "أسامة"), ("Ibrahim", "إبراهيم"),
        ("Zakaria", "زكرياء"), ("Mehdi", "مهدي"), ("Reda", "رضا"), ("Yassine", "ياسين"),
        ("Amine", "أمين"), ("Soufiane", "سفيان"), ("Khalid", "خالد"), ("Rachid", "رشيد"),
        ("Hassan", "حسن"), ("Hicham", "هشام"), ("Ismail", "إسماعيل"), ("Karim", "كريم"),
        ("Tarik", "طارق"), ("Adil", "عادل"), ("Mounir", "منير"), ("Walid", "وليد"),
        ("Samir", "سمير"), ("Achraf", "أشرف"), ("Salma", "سلمى"), ("Fatima", "فاطمة"),
        ("Khadija", "خديجة"), ("Aicha", "عائشة"), ("Zineb", "زينب"), ("Imane", "إيمان"),
        ("Meryem", "مريم"), ("Sanae", "سناء"), ("Naima", "نعيمة"), ("Latifa", "لطيفة"),
        ("Hanane", "حنان"), ("Souad", "سعاد"), ("Karima", "كريمة"), ("Nawal", "نوال"),
        ("Samira", "سميرة"), ("Malika", "ملكة"), ("Jamila", "جميلة"), ("Hind", "هند"),
        ("Loubna", "لبنى"), ("Oumaima", "أميمة"), ("Chaimae", "شيماء"), ("Ikram", "إكرام"),
        ("Kenza", "كنزة"), ("Manal", "منال"), ("Rania", "رانيا"), ("Yasmine", "ياسمين"),
        ("Sara", "سارة"), ("Hafsa", "حفصة"),
    ]
    _MOROCCAN_LAST_NAMES = [
        ("El Amrani", "العمراني"), ("Alaoui", "العلوي"), ("Bennani", "البناني"),
        ("Bouazza", "بوعزة"), ("Cherkaoui", "الشرقاوي"), ("El Idrissi", "الإدريسي"),
        ("El Mansouri", "المنصوري"), ("Lahlou", "اللحلو"), ("Lamrani", "اللمراني"),
        ("Naciri", "الناصري"), ("Ouazzani", "الوزاني"), ("Rachidi", "الرشيدي"),
        ("Saidi", "السعيدي"), ("Tazi", "التازي"), ("Ziani", "الزياني"), ("Berrada", "برادة"),
        ("Bennis", "بنيس"), ("El Ghazi", "الغازي"), ("El Khattabi", "الخطابي"),
        ("El Malki", "المالكي"), ("Gueddari", "الكداري"), ("Hafidi", "الحفيدي"),
        ("Hajji", "الحاجي"), ("Hassani", "الحسني"), ("Iraqi", "العراقي"), ("Kabbaj", "القباج"),
        ("Kadiri", "القادري"), ("Kettani", "الكتاني"), ("Lakhdar", "الأخضر"),
        ("Mekouar", "المكوار"), ("Naji", "الناجي"), ("Sabri", "الصبري"), ("Salhi", "الصالحي"),
        ("Sefrioui", "السفريوي"), ("Tahiri", "الطاهري"), ("Zeroual", "الزروال"),
        ("Benjelloun", "بنجلون"), ("Filali", "الفيلالي"), ("Choukri", "الشكري"),
        ("Daoudi", "الداوودي"), ("Fassi", "الفاسي"), ("Bouhaddou", "بوحدو"),
        ("Ait Taleb", "آيت طالب"), ("Ait Ali", "آيت علي"), ("Hammouchi", "الحموشي"),
        ("El Yousfi", "اليوسفي"), ("Moutaouakkil", "المتوكّل"),
    ]
    _STAFF_WITHDRAW_TEMPLATES = [
        {
            "kind": "withdraw",
            "zh": "🎉 恭喜{name}用户，今日提取{amount} MAD 💰👍",
            "en": "🎉 Congratulations to user {name}, today withdrew {amount} MAD 💰❤️",
            "ar": "🎉 مبروك للمستخدم {name_ar}، سحب اليوم {amount} درهم 💰👍",
        },
    ]
    _STAFF_INTERN_TEMPLATES = [
        {
            "kind": "intern",
            "zh": "🎉 恭喜{name}用户提取{intern}MAD实习费用 💰👍",
            "en": "🎉 Congratulations to user {name}, withdrew {intern} MAD internship fee 💰👍",
            "ar": "🎉 مبروك للمستخدم {name_ar}، سحب {intern} درهم مصاريف التدريب 💰❤️",
        },
    ]
    _STAFF_EMPLOYEE_TEMPLATES = [
        {
            "kind": "employee",
            "zh": "恭喜{name}用户，成功的加入Vcic。成为正式员工",
            "en": "Congratulations to user {name}, successfully joined Vcic and became a regular employee",
            "ar": "مبروك للمستخدم {name_ar}، انضم بنجاح إلى Vcic وأصبح موظفاً رسمياً",
        },
        {
            "kind": "employee",
            "zh": "恭喜{name}用户缴纳保证金{deposit}MAD，成为V1会员。",
            "en": "Congratulations to user {name}, paid a deposit of {deposit} MAD and became a V1 member.",
            "ar": "مبروك للمستخدم {name_ar}، أدى ضمانة {deposit} درهم وأصبح عضواً في V1.",
        },
    ]
    _STAFF_LANGS = ("zh", "en", "ar")

    def _staff_settings(self, task):
        """读取固定员工播报参数并做容错（配置非法时回退默认值）。"""
        raw = task.get("staff") if isinstance(task.get("staff"), dict) else {}

        def num(key, default):
            try:
                val = raw.get(key, default)
                if isinstance(val, bool):
                    return float(default)
                val = float(val)
                if val != val or val in (float("inf"), float("-inf")):
                    return float(default)
                return val
            except (TypeError, ValueError):
                return float(default)

        def rng(lo_key, hi_key, dlo, dhi):
            lo = num(lo_key, dlo)
            hi = num(hi_key, dhi)
            if hi < lo:
                lo, hi = hi, lo
            return lo, hi

        wtotal = rng("withdraw_total_min", "withdraw_total_max", 400, 500)
        etotal = rng("employee_total_min", "employee_total_max", 30, 90)
        every = rng("employee_every_min", "employee_every_max", 3, 5)
        amount = rng("withdraw_amount_min", "withdraw_amount_max", 10.0, 100.0)
        delay = rng("delay_min_sec", "delay_max_sec", 10, 120)
        if "withdraw_delay_min_sec" in raw or "withdraw_delay_max_sec" in raw:
            wdelay = rng("withdraw_delay_min_sec", "withdraw_delay_max_sec", 10, 30)
        else:
            wdelay = delay
        idelay = rng("intern_delay_min_sec", "intern_delay_max_sec", 30, 60)
        edelay = rng("employee_delay_min_sec", "employee_delay_max_sec", 300, 400)
        langs = raw.get("languages")
        if isinstance(langs, list):
            langs = [str(x).strip().lower() for x in langs
                     if str(x).strip().lower() in self._STAFF_LANGS]
        if not langs:
            langs = list(self._STAFF_LANGS)
        langs = list(dict.fromkeys(langs))
        return {
            "withdraw_total_min": max(1, int(round(wtotal[0]))),
            "withdraw_total_max": max(1, int(round(wtotal[1]))),
            "employee_total_min": max(0, int(round(etotal[0]))),
            "employee_total_max": max(0, int(round(etotal[1]))),
            "employee_every_min": max(1, int(round(every[0]))),
            "employee_every_max": max(1, int(round(every[1]))),
            "withdraw_amount_min": max(0.0, amount[0]),
            "withdraw_amount_max": max(0.0, amount[1]),
            "intern_amount": max(0.0, num("intern_amount", 16)),
            "deposit_amount": max(0.0, num("deposit_amount", 180)),
            "delay_min_sec": max(0.0, delay[0]),
            "delay_max_sec": max(0.0, delay[1]),
            "withdraw_delay_min_sec": max(0.0, wdelay[0]),
            "withdraw_delay_max_sec": max(0.0, wdelay[1]),
            "intern_delay_min_sec": max(0.0, idelay[0]),
            "intern_delay_max_sec": max(0.0, idelay[1]),
            "employee_delay_min_sec": max(0.0, edelay[0]),
            "employee_delay_max_sec": max(0.0, edelay[1]),
            "languages": langs,
        }

    @staticmethod
    def _staff_fixed_amount(value):
        """把 16/180 这类固定金额格式化成不带多余小数的文本。"""
        try:
            val = float(value)
        except (TypeError, ValueError):
            return "0"
        if val.is_integer():
            return str(int(val))
        return ("%.2f" % val).rstrip("0").rstrip(".")

    @staticmethod
    def _staff_format(tpl, vals):
        """填充模板占位符；未知占位符原样保留，格式异常时回退原文。"""
        class _Keep(dict):
            def __missing__(self, key):
                return "{" + str(key) + "}"

        try:
            return tpl.format_map(_Keep(vals)).strip()
        except (ValueError, IndexError, KeyError, AttributeError):
            return tpl.strip()

    def _staff_message(self, kind, settings):
        """生成一条固定员工播报：随机姓名 + 随机金额/固定金额，多语言各一行。

        模板优先取话术池里的 staff_<kind>_<语言>（如 staff_withdraw_zh），
        该语言没有配置时回退到内置模板。
        """
        first = random.choice(self._MOROCCAN_FIRST_NAMES)
        last = random.choice(self._MOROCCAN_LAST_NAMES)
        name = "%s %s" % (first[0], last[0])
        name_ar = "%s %s" % (first[1], last[1])
        low = settings["withdraw_amount_min"]
        high = max(low, settings["withdraw_amount_max"])
        amount = random.uniform(low, high)
        amount = max(10.0, round(amount, 1)) if low <= 10.0 else round(amount, 1)
        vals = {
            "name": name,
            "name_ar": name_ar,
            "amount": "%.1f" % amount,
            "intern": self._staff_fixed_amount(settings["intern_amount"]),
            "deposit": self._staff_fixed_amount(settings["deposit_amount"]),
        }
        pools = getattr(self, "pools", None) or {}
        if kind == "employee":
            templates = self._STAFF_EMPLOYEE_TEMPLATES
        elif kind == "intern":
            templates = self._STAFF_INTERN_TEMPLATES
        else:
            templates = self._STAFF_WITHDRAW_TEMPLATES
        tpl = random.choice(templates)
        lines = []
        for lang in settings["languages"]:
            raw_pool = pools.get("staff_%s_%s" % (kind, lang))
            candidates = [
                str(item).strip() for item in raw_pool
                if isinstance(item, str) and str(item).strip()
            ] if isinstance(raw_pool, list) else []
            source = random.choice(candidates) if candidates else str(tpl.get(lang) or "")
            text = self._staff_format(source, vals)
            if text:
                lines.append(text)
        return "\n".join(lines)

    def _staff_state(self, tid):
        """固定员工播报的持久进度（按任务 id 存 state["staff"]）。"""
        staff = self.state.get("staff")
        if not isinstance(staff, dict):
            staff = {}
            self.state["staff"] = staff
        st = staff.get(str(tid))
        if not isinstance(st, dict):
            st = {}
            staff[str(tid)] = st
        return st

    async def _staff_record(self, chat_key):
        """记录一条已发送的播报时间戳（不写话术原文/类型，不写 used）。"""
        async with self._pool_lock:
            history = self.state.get("sent_log")
            if not isinstance(history, list):
                history = []
                self.state["sent_log"] = history
            history.append({"ts": time.time()})
            if len(history) > 500:
                del history[:-500]

    async def _staff_step(self, task, tid, acc_id, worker, entity, chat, chat_key):
        """固定员工播报的一轮：按三类各自的间隔调度并发送，不套用同群/账号限流。"""
        settings = self._staff_settings(task)
        st = self._staff_state(tid)
        now = time.time()
        if "withdraw_target" not in st:
            st["withdraw_target"] = random.randint(
                settings["withdraw_total_min"], max(settings["withdraw_total_min"],
                                                    settings["withdraw_total_max"]))
            st["employee_target"] = random.randint(
                settings["employee_total_min"], max(settings["employee_total_min"],
                                                    settings["employee_total_max"]))
            st["withdraw_done"] = 0
            st["intern_done"] = 0
            st["employee_done"] = 0
            st["since_employee"] = 0
            st["next_employee_at"] = random.randint(
                settings["employee_every_min"],
                max(settings["employee_every_min"], settings["employee_every_max"]))
            st["completed"] = False
            st["started_at"] = now
            st["due"] = {}
            st["last_sent"] = {}
        if st.get("completed"):
            await asyncio.sleep(30)
            return
        withdraw_target = max(1, int(st.get("withdraw_target") or 1))
        employee_target = max(0, int(st.get("employee_target") or 0))
        withdraw_done = int(st.get("withdraw_done") or 0)
        intern_done = int(st.get("intern_done") or 0)
        employee_done = int(st.get("employee_done") or 0)
        if withdraw_done >= withdraw_target:
            st["completed"] = True
            self.audit("info", "staff_done", task=tid, account=acc_id, chat=chat,
                       detail="提现 %d 条（培训 %d 条），员工 %d 条" % (withdraw_done, intern_done, employee_done))
            await self._persist_state()
            return
        since = int(st.get("since_employee") or 0)
        next_at = int(st.get("next_employee_at") or 1)
        ranges = {
            "withdraw": (settings["withdraw_delay_min_sec"], settings["withdraw_delay_max_sec"]),
            "intern": (settings["intern_delay_min_sec"], settings["intern_delay_max_sec"]),
            "employee": (settings["employee_delay_min_sec"], settings["employee_delay_max_sec"]),
        }
        due = st.get("due")
        if not isinstance(due, dict):
            due = {}
            st["due"] = due
        for kind_name, (lo, hi) in ranges.items():
            if kind_name not in due:
                due[kind_name] = now + random.uniform(lo, max(lo, hi))
        candidates = ["withdraw", "intern"]
        if employee_done < employee_target and since >= next_at:
            candidates.append("employee")
        last_sent = st.get("last_sent")
        if not isinstance(last_sent, dict):
            last_sent = {}
            st["last_sent"] = last_sent
        kind = min(candidates, key=lambda k: (float(due.get(k, now)), float(last_sent.get(k, 0) or 0)))
        lo, hi = ranges[kind]
        try:
            wait = float(due.get(kind, now)) - time.time()
        except (TypeError, ValueError):
            wait = 0.0
        if wait > 0:
            await asyncio.sleep(wait)
        line = self._staff_message(kind, settings)
        try:
            sent = await worker.send(chat, line, respect_limits=False)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            due[kind] = time.time() + random.uniform(lo, max(lo, hi))
            kind_name = self._error(e)
            self.audit("warn", "staff_send_fail", task=tid, account=acc_id, chat=chat,
                       mtype=kind, result=kind_name, detail=type(e).__name__)
            return
        if not sent:
            due[kind] = time.time() + random.uniform(lo, max(lo, hi))
            return
        if kind == "employee":
            st["employee_done"] = employee_done + 1
            st["since_employee"] = 0
            st["next_employee_at"] = random.randint(
                settings["employee_every_min"],
                max(settings["employee_every_min"], settings["employee_every_max"]))
        else:
            st["withdraw_done"] = withdraw_done + 1
            st["since_employee"] = since + 1
            if kind == "intern":
                st["intern_done"] = intern_done + 1
        due[kind] = time.time() + random.uniform(lo, max(lo, hi))
        last_sent[kind] = time.time()
        await self._staff_record(chat_key)
        self._bump(tid, acc_id, chat, kind)
        await self._set_last_speaker(chat_key, acc_id)
        self.audit("info", "send_ok", task=tid, account=acc_id, chat=chat, mtype=kind,
                   result="ok", detail="%d字" % len(line))
        await self._persist_state()

    @classmethod
    def _is_placeholder_task(cls, task):
        """示例群/示例账号只用于演示，不进入真实发送循环。"""
        chat = str(task.get("chat") or "").strip().lower()
        if chat in {c.lower() for c in cls._PLACEHOLDER_CHATS}:
            return True
        if chat.startswith("@example") or chat in {"example_group", "your_group", "group_link"}:
            return True
        return False

    @staticmethod
    def _task_signature(task):
        """任务完整指纹：配置变化时重建协程，避免旧参数继续生效。"""
        return json.dumps(task, ensure_ascii=False, sort_keys=True, default=str)

    async def sync_tasks(self):
        """按当前配置创建新增任务并取消已禁用、移除或参数变化的任务。"""
        if not hasattr(self, "_sync_lock"):
            self._sync_lock = asyncio.Lock()
        async with self._sync_lock:
            await self._sync_tasks_locked()

    async def _sync_tasks_locked(self):
        try:
            if not self.running:
                return
            wanted = {}
            for task in self.cfg.get("tasks", []):
                if not isinstance(task, dict) or task.get("id") is None:
                    continue
                if not task.get("enabled", True) or not task.get("chat"):
                    continue
                if self._is_placeholder_task(task):
                    continue
                wanted[str(task.get("id"))] = task
            style_enabled = (self.cfg.get("style_learning") or {}).get("enabled", True)
            # 固定播报（staff）是固定话术，不需要学习群聊语气；只有存在 wash/hype 任务时才跑风格学习。
            if style_enabled and not any(
                str(task.get("mode") or "wash") in ("wash", "hype")
                for task in wanted.values()
            ):
                style_enabled = False
            current = {str(getattr(t, "_task_id", "")): t for t in self._tasks if not t.done()}
            cancelled = []
            for tid, task in list(current.items()):
                if tid == "__style__":
                    if not style_enabled:
                        task.cancel()
                        cancelled.append(task)
                    continue
                if tid not in wanted or self._tasks_sig.get(tid) != self._task_signature(wanted[tid]):
                    task.cancel()
                    cancelled.append(task)
            pending_tids = set()
            if cancelled:
                try:
                    await asyncio.wait_for(asyncio.gather(*cancelled, return_exceptions=True), timeout=5)
                except Exception:
                    pass
                await asyncio.sleep(0)
                # 超时仍未退出的旧任务必须保留，否则会为同一 id 再起一个协程造成双发。
                pending_tids = {tid for tid, t in current.items() if not t.done()}
            self._tasks = [
                t for tid, t in current.items()
                if tid in pending_tids or not (
                    (tid == "__style__" and not style_enabled)
                    or (tid != "__style__" and (tid not in wanted or self._tasks_sig.get(tid) != self._task_signature(wanted[tid])))
                )
            ]
            existing = {str(getattr(t, "_task_id", "")) for t in self._tasks}
            for tid, task_cfg in wanted.items():
                if tid not in existing:
                    task = asyncio.create_task(self._run_task(task_cfg))
                    setattr(task, "_task_id", tid)
                    self._tasks_sig[tid] = self._task_signature(task_cfg)
                    self._tasks.append(task)
            if style_enabled and "__style__" not in existing:
                task = asyncio.create_task(self._style_loop())
                setattr(task, "_task_id", "__style__")
                self._tasks.append(task)
            if pending_tids:
                pending_list = [current[tid] for tid in pending_tids]
                async def _resync():
                    try:
                        await asyncio.gather(*pending_list, return_exceptions=True)
                    except Exception:
                        pass
                    if self.running:
                        await self.sync_tasks()
                asyncio.create_task(_resync())
        except Exception as e:
            self.audit("warn", "task_sync_fail", result=self._error_kind(e))

    def _task_cfg(self, tid):
        """按 id（字符串比较）查找任务配置，返回 None 表示任务已被移除。"""
        for t in self.cfg.get("tasks", []):
            if str(t.get("id")) == str(tid):
                return t
        return None

    def _staff_allowed(self):
        """固定员工播报开关：运行中热读配置，缺省开启。"""
        return bool(self.cfg.get("staff_enabled", True))

    async def _run_task(self, task):
        """任务主循环：每轮热读配置、检查静默/活跃度、选账号选话术并发送；wash 单发，hype 走链式接话。"""
        if isinstance(task, str):
            task = self._task_cfg(task) or {"id": task, "chat": task, "accounts": []}
        if "chat" not in task or not task.get("chat"):
            self.audit("warn", "task_no_chat", task=task.get("id"))
            return
        tid = str(task.get("id"))
        last_acc = None
        while self.running:
            try:
                tcfg = self._task_cfg(tid)
                if tcfg is None:
                    self.audit("info", "task_exit", task=tid)
                    break
                chat = tcfg.get("chat")
                if not chat:
                    await asyncio.sleep(5)
                    continue
                chat_key = str(chat)
                if tcfg.get("enabled") is False:
                    await asyncio.sleep(5)
                    continue
                mode = tcfg.get("mode", "wash")
                if mode not in ("wash", "hype", "staff"):
                    mode = "wash"
                if mode == "staff":
                    types = []
                else:
                    raw_types = tcfg.get("types") or ["greet", "agree"]
                    if isinstance(raw_types, str):
                        raw_types = [raw_types]
                    types = [str(item) for item in raw_types if str(item).strip()]
                    if mode == "hype" and self.pools.get("hype"):
                        types = list(dict.fromkeys(types + ["hype"]))
                if self._in_quiet_hours():
                    await asyncio.sleep(random.uniform(10, 30))
                    continue
                factor = self._active_factor()
                if factor <= 0 or random.random() > factor:
                    await asyncio.sleep(random.uniform(10, 30))
                    continue
                accs = [str(a) for a in (tcfg.get("accounts") or []) if str(a) in self.workers]
                if not accs:
                    await asyncio.sleep(5)
                    continue
                if mode == "staff":
                    acc_id = accs[0]
                elif mode == "hype" and len(accs) > 1:
                    acc_id = random.choice([a for a in accs if a != last_acc] or accs)
                else:
                    acc_id = random.choice(accs)
                worker = self.workers.get(acc_id)
                if not worker or (mode != "staff" and not worker.hour_ok()):
                    await asyncio.sleep(5)
                    continue
                if chat_key in worker.banned_chats:
                    await asyncio.sleep(5)
                    continue
                try:
                    entity = await self._resolve_entity(worker.client, chat)
                except FloodWaitError as e:
                    await asyncio.sleep(min(int(e.seconds) + 1, 900))
                    continue
                except (ChatWriteForbiddenError, ChannelPrivateError) as e:
                    worker.banned_chats.add(chat_key)
                    self.audit("warn", "chat_blocked", task=tid, chat=chat, result="no_permission")
                    continue
                except Exception as e:
                    # DNS、网络抖动、FloodWait 之外的临时错误不应永久封禁群。
                    self.audit("warn", "chat_unreachable", task=tid, chat=chat, result=self._error_kind(e))
                    await asyncio.sleep(5)
                    continue
                if mode == "staff":
                    if not self._staff_allowed():
                        await asyncio.sleep(5)
                        continue
                    last_acc = acc_id
                    await self._staff_step(task=tcfg, tid=tid, acc_id=acc_id, worker=worker,
                                           entity=entity, chat=chat, chat_key=chat_key)
                elif mode == "hype":
                    last_acc = await self._hype_chain(task=tcfg, acc_id=acc_id, worker=worker, entity=entity, chat=chat, chat_key=chat_key, types=types, last_acc=last_acc)
                else:
                    last_acc = acc_id
                    stamped = self._chat_take(chat_key)
                    if stamped is None:
                        await asyncio.sleep(3)
                        continue
                    try:
                        t, line = await self.pick_line(worker, chat_key, entity, types)
                    except asyncio.CancelledError:
                        self._chat_release(chat_key, stamped)
                        raise
                    except Exception as e:
                        self._chat_release(chat_key, stamped)
                        kind = self._error(e)
                        self.audit("warn", "pick_fail", task=tid, account=acc_id,
                                   chat=chat, result=kind)
                        line = None
                    if line:
                        try:
                            sent = await self._send_reserved(worker, chat, chat_key, t, line)
                        except asyncio.CancelledError:
                            self._chat_release(chat_key, stamped)
                            raise
                        except Exception as e:
                            kind = self._error(e)
                            self.audit("warn", "send_fail", task=tid, account=acc_id,
                                       chat=chat, mtype=t, result=kind)
                            sent = False
                        if sent:
                            self._bump(tid, acc_id, chat, t)
                            await self._set_last_speaker(chat_key, acc_id)
                            self.audit("info", "send_ok", task=tid, account=acc_id,
                                       chat=chat, mtype=t, result="ok", detail="%d字" % len(line))
                        else:
                            self._chat_release(chat_key, stamped)
                    else:
                        self._chat_release(chat_key, stamped)
                await self._persist_state()
            except asyncio.CancelledError:
                break
            except Exception as e:
                kind = self._error(e)
                self.audit("error", "task_error", task=tid, result=kind)
            try:
                weight = max(0.2, float((self._task_cfg(tid) or {}).get("weight", 1) or 1))
            except (TypeError, ValueError):
                weight = 1.0
            cur_mode = str((self._task_cfg(tid) or {}).get("mode") or "wash")
            if cur_mode == "staff":
                await asyncio.sleep(0.2)
            else:
                await asyncio.sleep(random.uniform(5, 20) / weight)

    async def _hype_chain(self, task, acc_id, worker, entity, chat, chat_key, types, last_acc):
        """炒群链式接话：连续多个账号按 chain_min~chain_max 依次发言，避免同一账号连发。"""
        hype_cfg = self.cfg.get("hype") or {}
        try:
            chain_min = max(1, int(hype_cfg.get("chain_min", 2)))
            chain_max = max(1, int(hype_cfg.get("chain_max", 3)))
        except (TypeError, ValueError):
            chain_min, chain_max = 2, 3
        chain = random.randint(min(chain_min, chain_max), max(chain_min, chain_max))
        raw_accounts = task.get("accounts") or []
        if isinstance(raw_accounts, str):
            raw_accounts = [raw_accounts]
        accounts = [str(item) for item in raw_accounts if str(item) in self.workers]
        if len(accounts) < 2:
            return last_acc

        last_effective = last_acc
        for index in range(chain):
            if not self.running:
                break
            if index > 0:
                choices = [item for item in accounts if item != last_effective] or accounts
                acc_id = random.choice(choices)
                worker = self.workers.get(acc_id)
            last_effective = acc_id
            if not worker or not worker.hour_ok():
                continue
            if chat_key in worker.banned_chats:
                continue
            try:
                entity = await self._resolve_entity(worker.client, chat)
            except FloodWaitError as exc:
                await asyncio.sleep(min(max(1, int(exc.seconds)) + 1, 900))
                continue
            except (ChatWriteForbiddenError, ChannelPrivateError) as exc:
                worker.banned_chats.add(chat_key)
                self.audit("warn", "chat_blocked", task=task.get("id"), chat=chat, result="no_permission")
                continue
            except Exception as exc:
                self.audit("warn", "chat_unreachable", task=task.get("id"), chat=chat, result=self._error_kind(exc))
                await asyncio.sleep(5)
                continue
            stamped = self._chat_take(chat_key)
            if stamped is None:
                await asyncio.sleep(3)
                continue
            try:
                msg_type, line = await self.pick_line(worker, chat_key, entity, types)
            except asyncio.CancelledError:
                self._chat_release(chat_key, stamped)
                raise
            except Exception as exc:
                self._chat_release(chat_key, stamped)
                kind = self._error(exc)
                self.audit("warn", "pick_fail", task=task.get("id"), account=acc_id,
                           chat=chat, result=kind)
                continue
            if not line:
                self._chat_release(chat_key, stamped)
                continue
            try:
                sent = await self._send_reserved(worker, chat, chat_key, msg_type, line)
            except asyncio.CancelledError:
                self._chat_release(chat_key, stamped)
                raise
            except FloodWaitError as exc:
                self._chat_release(chat_key, stamped)
                await asyncio.sleep(min(max(1, int(exc.seconds)) + 1, 900))
                continue
            except (ChatWriteForbiddenError, ChannelPrivateError) as exc:
                self._chat_release(chat_key, stamped)
                worker.banned_chats.add(chat_key)
                self.audit("warn", "hype_blocked", task=task.get("id"), account=acc_id, result="no_permission")
                continue
            except Exception as exc:
                self._chat_release(chat_key, stamped)
                kind = self._error(exc)
                self.audit("warn", "send_fail", task=task.get("id"), account=acc_id,
                           chat=chat, mtype=msg_type, result=kind)
                continue
            if not sent:
                self._chat_release(chat_key, stamped)
                continue
            self._bump(task.get("id"), acc_id, chat, msg_type)
            await self._set_last_speaker(chat_key, acc_id)
            self.audit("info", "send_ok", task=task.get("id"), account=acc_id,
                       chat=chat, mtype=msg_type, result="ok", detail="%d字" % len(line))
            if index + 1 < chain and self.running:
                await asyncio.sleep(random.uniform(3, 12))
        return last_effective

    @staticmethod
    async def _find_dialog(client, text):
        """按群名在最近会话里找群（get_entity 只认用户名/ID/链接，不认群名）。"""
        target = str(text or "").strip().lower()
        if not target:
            return None
        try:
            dialogs = await client.get_dialogs(limit=300)
        except Exception:
            return None
        partial = None
        for dialog in dialogs:
            name = str(getattr(dialog, "name", "") or "").strip().lower()
            if not name:
                continue
            if name == target:
                return dialog.entity
            if partial is None and target in name:
                partial = dialog.entity
        return partial

    async def _resolve_entity(self, client, chat):
        """解析群聊：先按 @username/ID/链接，找不到再按最近会话标题匹配。"""
        text = str(chat or "").strip()
        try:
            return await client.get_entity(text)
        except FloodWaitError:
            raise
        except Exception as exc:
            entity = await self._find_dialog(client, text)
            if entity is not None:
                return entity
            raise exc

    async def resolve_chat(self, chat, acc_id=None):
        """校验群聊可达性：返回标题与成员数，不发送任何消息。

        支持 @username、t.me 链接、-100... 数字 ID；填群名时会在有会话的
        账号里按最近对话标题查找（get_entity 本身不认识群名）。
        """
        text = str(chat or "").strip()
        if not text:
            return {"ok": False, "error": "群聊不能为空"}
        candidates = []
        seen = set()
        for aid, worker in self.workers.items():
            if acc_id and str(aid) != str(acc_id):
                continue
            if getattr(worker, "client", None) is not None:
                candidates.append((str(aid), worker.client, False))
                seen.add(str(aid))
        for acc in self.accounts_cfg.get("accounts", []):
            aid = str(acc.get("id"))
            if acc_id and aid != str(acc_id):
                continue
            if aid in seen:
                continue
            path = self._session_path(acc)
            if path and os.path.exists(path + ".session"):
                candidates.append((aid, None, True))
        if not candidates:
            return {"ok": False, "error": "没有可用账号：先登录一个账号，或启动引擎后再校验"}
        last_error = None
        for aid, client, own in candidates:
            created = client is None
            if created:
                acc = self._find_account(aid)
                client = self._login_client(acc) if acc else None
                if client is None:
                    continue
                try:
                    await client.connect()
                except Exception as exc:
                    last_error = {"ok": False, "error": "连接失败：" + self._error_kind(exc)}
                    continue
            try:
                if not await client.is_user_authorized():
                    last_error = {"ok": False, "error": "账号 %s 未登录或会话已失效" % aid}
                    continue
                try:
                    entity = await self._resolve_entity(client, text)
                except FloodWaitError:
                    raise
                except Exception:
                    last_error = {
                        "ok": False,
                        "error": "群不存在，或账号不在该群里；填群名时会查最近会话，找不到请先用该账号打开一次群，或改用 @username / 数字 ID",
                        "result": "chat_not_found",
                    }
                    continue
            except FloodWaitError as exc:
                return {"ok": False, "error": "Telegram 限流，请 %d 秒后重试" % int(getattr(exc, "seconds", 30) or 30)}
            except Exception as exc:
                kind = self._error_kind(exc)
                hint = {
                    "chat_not_found": "群不存在，或账号不在该群里",
                    "no_permission": "账号在该群没有发言权限",
                    "account_invalid": "账号会话失效，需要重新登录",
                    "network": "网络异常，稍后重试",
                }.get(kind, "无法访问该群")
                last_error = {"ok": False, "error": hint, "result": kind}
                continue
            finally:
                if created and client is not None:
                    await self._safe_disconnect(client)
            raw_title = str(getattr(entity, "title", "") or "")
            return {
                "ok": True,
                "title": self._mask_title(raw_title) or None,
                "id": getattr(entity, "id", None),
                "username": None,
                "participants": getattr(entity, "participants_count", None),
                "account": aid,
            }
        return last_error or {"ok": False, "error": "账号未登录或会话已失效"}

    async def dry_run_task(self, tid):
        """试跑：预览将发送的话术类型与字数，不真正发送。"""
        task = self._task_cfg(tid)
        if not isinstance(task, dict) or not task:
            return {"ok": False, "error": "任务不存在"}
        chat = str(task.get("chat") or "").strip()
        if not chat:
            return {"ok": False, "error": "任务缺少 chat"}
        raw_mode = str(task.get("mode") or "wash")
        if raw_mode == "staff":
            settings = self._staff_settings(task)
            acc_ids = [str(a) for a in (task.get("accounts") or [])]
            acc_id = acc_ids[0] if acc_ids else None
            kind = random.choice(["withdraw", "intern", "employee"])
            line = self._staff_message(kind, settings)
            return {
                "ok": True,
                "task": str(tid),
                "mode": "staff",
                "chat": self._mask_chat(chat),
                "account": acc_id,
                "types": ["withdraw", "intern", "employee"],
                "would_send": True,
                "type": kind,
                "length": len(line),
                "preview": line,
                "note": "试跑只预览固定员工播报，不发送消息、不推进计数；AI 生成不会在试跑中调用。",
            }
        mode = raw_mode
        if mode not in ("wash", "hype"):
            mode = "wash"
        types = [str(t) for t in (task.get("types") or []) if str(t) in self.pools]
        if not types:
            types = [t for t in ("greet", "agree") if t in self.pools]
        if mode == "hype" and "hype" in self.pools and "hype" not in types:
            types.append("hype")
        if not types:
            return {"ok": False, "error": "话术池为空：请先在「话术池」里补充内容"}
        acc_ids = [str(a) for a in (task.get("accounts") or [])]
        if not acc_ids:
            acc_ids = list(self.workers) or [str(a.get("id")) for a in self.accounts_cfg.get("accounts", [])]
        acc_id = acc_ids[0] if acc_ids else None
        mtype, line = await self.pick_from_pool(chat, types, allow_reset=False)
        if line:
            await self.release_line(chat, mtype, line)
        return {
            "ok": True,
            "task": str(tid),
            "mode": mode,
            "chat": self._mask_chat(chat),
            "account": acc_id,
            "types": types,
            "would_send": bool(line),
            "type": mtype,
            "length": len(line) if line else 0,
            "note": "试跑只预览池内话术，不发送消息、不写入已用记录；AI 生成不会在试跑中调用。",
        }

    async def learn_styles(self, chats=None, limit=100, sample=60):
        """从指定群聊学习“说话风格”（只统计语感，不保存原句内容）。

        chats: 群名/群链接/群 ID 列表；为空时取配置 style_learning.chats。
        返回 {chat: StyleLearner.to_dict()}；不写入任何原始消息文本。
        """
        sl_cfg = self.cfg.get("style_learning") or {}
        targets = chats or sl_cfg.get("chats") or []
        if not targets:
            return {}
        worker = next(iter(self.workers.values()), None)
        if not worker:
            self.audit("info", "style_skip", result="no_account")
            return {}
        out = {}
        for chat in targets:
            try:
                entity = await self._resolve_entity(worker.client, chat)
                msgs = await worker.client.get_messages(entity, limit=limit)
                texts = [m.message for m in msgs if m and m.message]
                random.shuffle(texts)
                texts = texts[:sample]
                sl = StyleLearner.from_messages(texts)
                if not sl.sample_count:
                    self.audit("info", "style_empty", chat=chat)
                    continue
                self.style_learners[str(chat)] = sl
                out[str(chat)] = sl.to_dict()
                self.audit("info", "style_learned", chat=chat,
                           detail="样本%d条 平均%s字 短句%d%% 语气词%d%%" % (
                               sl.sample_count, sl.avg_len,
                               int(sl.short_ratio * 100), int(sl.particle_rate * 100)))
            except Exception as e:
                self.audit("warn", "style_fail", chat=chat, result=self._error_kind(e))
        if out:
            await save_json(data_path(BASE, "style_profile", "style_profile.json"), {
                k: v.to_dict() for k, v in self.style_learners.items()
            })
        return out

    async def _style_loop(self):
        """后台循环：按 style_learning.refresh_minutes 定期刷新群聊风格画像。"""
        sl_cfg = self.cfg.get("style_learning") or {}
        interval = max(60, int(sl_cfg.get("refresh_minutes", 30)) * 60)
        while self.running:
            try:
                if sl_cfg.get("enabled", True):
                    await self.learn_styles()
            except Exception as e:
                self.audit("warn", "style_loop_error", result=self._error_kind(e))
            for _ in range(interval):
                if not self.running:
                    break
                await asyncio.sleep(1)

    def style_prompt(self):
        """把已学到的风格画像拼成一段提示词文本（只含统计量，不含原句）。"""
        parts = []
        for chat, sl in self.style_learners.items():
            p = sl.to_prompt()
            if p:
                parts.append(f"[{chat}] {p}")
        return "\n".join(parts)

    def warnings(self):
        """检查占位配置（api_hash/api_key 等）并返回警告列表。"""
        out = []
        for acc in self.accounts_cfg.get("accounts", []):
            raw_id = acc.get("api_id")
            if raw_id not in (None, "", "YOUR_API_ID"):
                if isinstance(raw_id, bool) or not (isinstance(raw_id, int) and raw_id > 0):
                    out.append(f"账号 {acc.get('id')} 的 api_id 不是正整数，已回退到内置默认凭据")
            raw_hash = str(acc.get("api_hash") or "").strip()
            if raw_hash and not raw_hash.startswith("YOUR_") and len(raw_hash) != 32:
                out.append(f"账号 {acc.get('id')} 的 api_hash 不是 32 位字符串，已回退到内置默认凭据")
            if not acc.get("phone"):
                out.append(f"账号 {acc.get('id')} 未填写 phone（仅验证码登录需要；扫码登录可留空）")
        ai = self.cfg.get("ai") or {}
        if ai.get("enabled") and (not ai.get("api_key") or str(ai.get("api_key")).startswith("YOUR_")):
            out.append("ai.api_key 仍为占位值：AI 不可用时自动降级走话术池")
        for task in self.cfg.get("tasks", []):
            if isinstance(task, dict) and self._is_placeholder_task(task):
                out.append(f"任务 {task.get('id')} 仍是示例群 {self._mask_chat(task.get('chat'))}，不会启动；请改成真实群聊")
        return out

    def _task_state_view(self, task):
        """单个任务的展示状态；staff 模式附带播报进度。"""
        tid = str(task.get("id"))
        view = {
            "enabled": bool(task.get("enabled", True)),
            "mode": task.get("mode", "wash"),
            "chat": self._mask_chat(task.get("chat")),
            "sent": self.stats["by_task"].get(tid, 0),
        }
        if str(task.get("mode") or "") == "staff":
            staff = self.state.get("staff") if isinstance(self.state.get("staff"), dict) else {}
            st = staff.get(tid) if isinstance(staff.get(tid), dict) else {}
            if st:
                view["staff"] = {
                    "withdraw_done": int(st.get("withdraw_done") or 0),
                    "withdraw_target": int(st.get("withdraw_target") or 0),
                    "intern_done": int(st.get("intern_done") or 0),
                    "employee_done": int(st.get("employee_done") or 0),
                    "employee_target": int(st.get("employee_target") or 0),
                    "completed": bool(st.get("completed")),
                }
        return view

    def status(self):
        """返回 /api/status 所需状态：运行态、任务状态、警告、统计、日志、话术池类型。"""
        return {
            "running": self.running,
            "accounts": list(self.workers.keys()),
            "tasks": [t.get("id") for t in self.cfg.get("tasks", [])],
            "task_states": {
                str(t.get("id")): self._task_state_view(t)
                for t in self.cfg.get("tasks", [])
            },
            "warnings": self.warnings(),
            "stats": dict(self.stats, by_chat=self._mask_chat_dict(self.stats.get("by_chat") or {})),
            "logs": self.logs[-100:],
            "events": self.events[-200:],
            "pools": list(self.pools.keys()),
            "style": {self._mask_chat(k): v.to_dict() for k, v in self.style_learners.items()},
        }
