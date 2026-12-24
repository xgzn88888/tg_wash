# tg_wash 配置与使用参考

本文面向第一次部署的新手：照着做就能把 `config.json`、`accounts.json`、`pools.json` 配好，并在本地控制台里登录账号、建任务、看日志。所有字段与接口均以当前代码为准（`server.py`、`legacy_controller.py`、`engine.py`、`ai_writer.py`、`web/overview.html`）。

> 文档里不出现任何真实密钥、手机号或 `api_hash`。示例中的 `YOUR_API_KEY`、`YOUR_API_ID`、`YOUR_API_HASH`、`YOUR_PHONE`、`<随机长字符串>` 都是占位符，请替换成自己的值。

## 目录

1. [快速开始](#1-快速开始)
2. [运行方式](#2-运行方式)
3. [config.json 配置项](#3-configjson-配置项)
4. [accounts.json 账号](#4-accountsjson-账号)
5. [pools.json 话术池](#5-poolsjson-话术池)
6. [控制台界面功能](#6-控制台界面功能)
7. [HTTP 与 WebSocket 接口](#7-http-与-websocket-接口)
8. [备份、恢复与状态迁移](#8-备份恢复与状态迁移)
9. [常见问题](#9-常见问题)

---

## 1. 快速开始

在项目根目录 `/root/gongzuoqu/tg_wash` 下执行：

```bash
cd /root/gongzuoqu/tg_wash

# 1) 准备三个配置文件（已存在则跳过）
[ -f config.json ]   || cp config.example.json   config.json
[ -f accounts.json ] || cp accounts.example.json accounts.json
[ -f pools.json ]    || echo '{}' > pools.json

# 2) 启动（首次会自动建 .venv 并安装 requirements.txt）
./start.sh
```

浏览器打开 <http://127.0.0.1:8080/>，按下面顺序操作：

1. **账号** → 「添加账号」（普通账号）或「添加播报账号」（`role: broadcast`，用于固定员工播报），填 `id`、登录方式（扫码登录不需要手机号；验证码登录需要带国家码的手机号）、`api_id`/`api_hash`（可留空，留空时使用内置的 Telegram 桌面端公开凭据）、可选代理 → 「添加」。手机号可留空（扫码账号）。
2. 在账号卡片上点「登录」，按弹窗完成 扫码 / 验证码 / 两步验证。
3. **配置** → 「常用设置」填发送间隔、每小时上限、免打扰时段、同群间隔与上限、AI 参数 → 「保存常用设置」。
4. **话术池** → 每个类型一个文本框，直接写句子 → 「保存话术池」。
5. **任务** → 「新增任务」填群聊（`@username` 或 `-100...` 数字 ID）、模式（`wash` / `hype` / `staff`）、权重、账号、话术类型 → 可先点「校验群聊」→ 「保存任务」。`staff` 模式用「播报账号」下拉单选绑定 1 个账号，并填固定员工参数。
6. 顶部点「启动」，在 **日志** 页看实时事件。

> 群聊必须是所选账号**已经加入**的群，否则校验和发送都会失败。

---

## 2. 运行方式

### 2.1 直接运行

```bash
.venv/bin/python server.py
```

- 默认监听 `127.0.0.1:8080`（只允许本机回环访问）。
- 端口用环境变量 `PORT` 修改，例如 `PORT=9000 .venv/bin/python server.py`。
- 只有显式设置 `TG_WASH_ALLOW_REMOTE=1` 才会监听 `0.0.0.0`：

```bash
TG_WASH_ALLOW_REMOTE=1 PORT=8080 .venv/bin/python server.py
```

> 开放到 `0.0.0.0` 后，请求来源校验仍只放行 `127.0.0.1`/`::1`，远程直连会返回 403；远程访问请走本机反向代理（带 `X-Tg-Proxy` 令牌）或 SSH 隧道。默认不要设置这个变量。

### 2.2 start.sh

```bash
./start.sh
PORT=9000 ./start.sh
```

`start.sh` 做的事：

1. 读取项目根目录的 `.proxy.env`（若存在，权限应为 `0600`），导出其中的 `TG_WASH_PUBLIC_HOST`、`TG_WASH_PROXY_TOKEN`。
2. 校验 `PORT` 为 1–65535 的十进制整数，默认 `8080`。
3. 没有 `.venv/bin/python` 时执行 `python3 -m venv .venv`；缺少 `fastapi`/`uvicorn` 时执行 `.venv/bin/python -m pip install -r requirements.txt`。
4. `exec .venv/bin/python server.py`。

### 2.3 systemd

单元名：`tg-wash`（文件 `/etc/systemd/system/tg-wash.service`）。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tg-wash
sudo systemctl status tg-wash
sudo systemctl restart tg-wash
journalctl -u tg-wash -f
```

单元关键配置：`WorkingDirectory=/root/gongzuoqu/tg_wash`、`EnvironmentFile=/root/gongzuoqu/tg_wash/.proxy.env`、`Environment=PORT=8080`、`ExecStart=/root/gongzuoqu/tg_wash/.venv/bin/python server.py`、`Restart=always`。

### 2.4 反向代理（可选）

默认拒绝任何非回环请求。要通过 Caddy/Nginx 用域名访问，需要同时设置：

| 变量 | 作用 |
| --- | --- |
| `TG_WASH_PUBLIC_HOST` | 允许的对外域名，例如 `tg.example.com` |
| `TG_WASH_PROXY_TOKEN` | 反代与控制台之间的共享令牌，反代需加请求头 `X-Tg-Proxy` 原样转发 |

请求还必须满足：来源为回环地址、`Host` 在允许列表、`Origin` 与 `Host` 同源、`Sec-Fetch-Site` 为 `none` 或 `same-origin`。不设置这两个变量时就是纯本机模式。

---

## 3. config.json 配置项

`config.json` 顶层是一个对象。下表列出代码实际读取的键（`engine.py` 的 `self.cfg.get(...)` 与 `ai_writer.py` 的 `self.cfg.get(...)`）。

### 3.1 发送节奏与限流

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `min_interval_sec` | 数字 | `20` | 两条消息之间的最小随机等待（秒） |
| `max_interval_sec` | 数字 | `90` | 两条消息之间的最大随机等待（秒） |
| `max_per_hour` | 整数 | `40` | 所有账号合计每小时最多发送条数（滑动 1 小时窗口，最小按 1 计） |
| `min_interval_per_chat_sec` | 数字 | `30` | **同一个群**两次发送的最小间隔（秒）；`0` 表示不限 |
| `max_per_hour_per_chat` | 整数 | `20` | **同一个群**每小时最多发送条数；`0` 表示不限 |
| `quiet_hours` | `[start, end]` | `[1, 7]` | 免打扰时段（按服务器本地时区，`tg-wash.service` 已设 `TZ=Asia/Shanghai`，即北京时间），24 小时制整点；支持跨午夜（如 `[23, 7]`）；空数组或 `null` 表示不启用。例：播报时段为北京时间 16:00–次日 05:00 时设为 `[5, 16]` |
| `activity_curve` | 数组 | 示例见下 | 按小时活跃度权重（0–1），不在任何区间的时段权重为 1 |
| `typing_simulate` | 布尔 | `true` | 发送前是否模拟输入耗时 |
| `typing_cps` | 数字 | `4.5` | 模拟输入速度（字符/秒） |
| `pool_file` | 字符串 | `pools.json` | 话术池文件，仅允许项目根目录内的文件名 |
| `state_file` | 字符串 | `state.json` | 状态文件，仅允许项目根目录内的文件名 |
| `ws_token` | 字符串 | 空 | 设置后 `WS /ws` 必须带 `?token=<值>`，否则关闭码 `4401` |

`activity_curve` 示例：

```json
"activity_curve": [
  {"start": 0, "end": 7, "weight": 0.2},
  {"start": 9, "end": 12, "weight": 1.0},
  {"start": 20, "end": 23, "weight": 0.6}
]
```

`quiet_hours` 校验规则：必须是长度为 2 的数组，两个元素为 0–24 的整数。

### 3.2 违禁词与 AI

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `banned_words` | 字符串数组 | `[]` | 全局违禁词；含这些词的句子不会被发出 |
| `ai.enabled` | 布尔 | `false` | AI 回复开关：是否启用 AI 生成话术（独立于 `pool_enabled`；关闭时只会走话术池，话术池也关闭则该轮无新消息） |
| `ai.model` | 字符串 | `gpt-4o-mini` | 模型名 |
| `ai.base_url` | 字符串 | `https://api.openai.com/v1` | 兼容 OpenAI 的接口根地址（实际请求 `<base_url>/chat/completions`） |
| `ai.api_key` | 字符串 | 空 | API Key；占位值（如 `YOUR_API_KEY`）时 AI 自动降级只走话术池 |
| `ai.ai_ratio` | 数字 0–1 | `0.4` | 按比例混入 AI 生成的比例 |
| `ai.pool_first` | 布尔 | `true` | `true`：先用话术池，用完再让 AI 生成；`false`：按 `ai_ratio` 直接混用 |
| `ai.extra_banned_words` | 字符串数组 | `[]` | 仅对 AI 生成结果生效的额外违禁词 |
| `ai.persona` | 字符串 | 空 | AI 人设；账号自身 `persona` 优先 |
| `ai.temperature` | 数字 | `0.9` | 采样温度 |
| `ai.max_tokens` | 整数 | `60` | 单次生成最大 token |
| `ai.timeout_sec` | 数字 | `20` | 请求超时（秒） |
| `ai.context_messages` | 整数 | `8` | 上下文消息数（上限 50） |
| `ai.persist_pool` | 布尔 | `false` | 是否把 AI 生成的话术写回话术池文件 |
| `ai.style_examples` | 数组 | `[]` | 风格示例（保留字段） |

`ai` 最小可用示例：

```json
"ai": {
  "enabled": true,
  "base_url": "https://api.openai.com/v1",
  "api_key": "YOUR_API_KEY",
  "model": "gpt-4o-mini",
  "ai_ratio": 0.4,
  "pool_first": true
}
```

> 控制台里 `api_key` 永远显示为 `••••••`。保存时如果该字段为空或仍是 `••••••`，服务端会保留原值，不会覆盖。

### 3.3 三个独立开关

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `pool_enabled` | 布尔 | `true` | 话术池开关。`false` 时 wash/hype 不再从 `pools.json` 取句（仅当 AI 开启并选到 AI 时才会生成） |
| `ai.enabled` | 布尔 | `false` | AI 回复开关，详见 3.2 |
| `staff_enabled` | 布尔 | `true` | 固定员工播报开关。`false` 时 `mode: staff` 的任务暂停发送（只等待，不发消息） |

- 三个开关**互相独立，不共用开关**，可单独关闭；在控制台「配置 → 常用设置」分别对应「话术池开关」「AI 回复开关」「播报开关」。
- 保存配置时校验必须是布尔值；引擎每轮热读，改完保存即生效。
- `ai.enabled` 缺省为 `false`，`pool_enabled` / `staff_enabled` 缺省为 `true`。

### 3.4 任务 `tasks[]`

`tasks` 是数组，每项：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | 字符串 | 是 | 任务 ID，`^[A-Za-z0-9_-]{1,32}$`；界面要求 2–32 位 |
| `chat` | 字符串或整数 | 是 | 群聊 `@username` 或数字 ID（如 `-1001234567890`） |
| `mode` | `wash` \| `hype` \| `staff` | 否 | `wash` 正常接话；`hype` 多账号接龙；`staff` 固定员工播报（默认 `wash`） |
| `types` | 字符串数组 | 否 | 话术类型，必须在 `pools.json` 的键里；默认 `["greet","agree"]`。`mode: staff` 时固定为空数组 `[]` |
| `accounts` | 字符串数组 | 否 | 参与该任务的账号 ID；空数组表示不限定账号。`mode: staff` 时**恰好 1 个**，且必须存在 |
| `weight` | 数字 | 否 | 权重，`0.1`–`10`，默认 `1`；越大越活跃 |
| `enabled` | 布尔 | 否 | 是否启用，默认 `true` |
| `staff` | 对象 | 仅 `mode: staff` | 固定员工播报参数，字段见 3.5；`staff` 模式下缺省项用默认值补齐，并校验 min ≤ max |

示例：

```json
"tasks": [
  {
    "id": "task1",
    "chat": "@example_group",
    "mode": "wash",
    "types": ["greet", "agree", "light", "question"],
    "accounts": ["acc1", "acc2"],
    "weight": 3,
    "enabled": true
  },
  {
    "id": "task2",
    "chat": -1001234567890,
    "mode": "hype",
    "types": ["agree", "share", "followup", "light"],
    "accounts": ["acc1", "acc2"],
    "weight": 2,
    "enabled": true
  }
]
```

### 3.5 staff 模式（固定员工播报）

`mode: staff` 的任务由**1 个固定账号**循环发送固定员工播报（随机摩洛哥姓名、提现金额等），不混入普通话术池与 AI；播报文案本身在 `pools.json` 的九类模板里编辑：`staff_withdraw_zh` / `staff_withdraw_en` / `staff_withdraw_ar`（正式会员提现）、`staff_intern_zh` / `staff_intern_en` / `staff_intern_ar`（培训提现费）、`staff_employee_zh` / `staff_employee_en` / `staff_employee_ar`（成为正式会员）（每条模板可用 `{name}` `{name_ar}` `{amount}` `{intern}` `{deposit}` 占位符，对应语言为空时回退内置文案；`staff_*` 键不会出现在任务话术类型选项里）：

- `types` 固定为空数组 `[]`，`accounts` **恰好 1 个**。界面用「播报账号」下拉单选绑定 1 个账号（下拉同时列出普通账号与播报账号并标注，播报账号排前面）；服务端校验该账号存在且恰好 1 个。
- `staff` 对象字段：

| 字段 | 类型 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- | --- |
| `withdraw_total_min` | 整数 | `400` | 1–100000 | 一轮中提现类播报目标条数下限 |
| `withdraw_total_max` | 整数 | `500` | 1–100000 | 提现类播报目标条数上限（实际在 min–max 间随机） |
| `employee_total_min` | 整数 | `30` | 0–100000 | 一轮中员工类播报目标条数下限 |
| `employee_total_max` | 整数 | `90` | 0–100000 | 员工类播报目标条数上限 |
| `employee_every_min` | 整数 | `3` | 1–1000 | 每累计多少条提现穿插 1 条员工播报的下限 |
| `employee_every_max` | 整数 | `5` | 1–1000 | 穿插间隔上限（每轮随机取 min–max） |
| `withdraw_amount_min` | 数字 | `10.0` | 0–1000000 | 提现金额下限（MAD） |
| `withdraw_amount_max` | 数字 | `100.0` | 0–1000000 | 提现金额上限（MAD） |
| `intern_amount` | 数字 | `16` | 0–1000000 | 实习费用金额（MAD） |
| `deposit_amount` | 数字 | `180` | 0–1000000 | 保证金金额（MAD） |
| `delay_min_sec` | 数字 | `10` | 0–86400 | 旧字段，作为提现间隔的兼容回退（新字段存在时不生效） |
| `delay_max_sec` | 数字 | `120` | 0–86400 | 旧字段，作为提现间隔的兼容回退 |
| `withdraw_delay_min_sec` | 数字 | `10` | 0–86400 | 正式会员提现播报：最小间隔（秒） |
| `withdraw_delay_max_sec` | 数字 | `30` | 0–86400 | 正式会员提现播报：最大间隔（秒），每 10–30 秒发一次 |
| `intern_delay_min_sec` | 数字 | `30` | 0–86400 | 培训提现费（实习费用）播报：最小间隔（秒） |
| `intern_delay_max_sec` | 数字 | `60` | 0–86400 | 培训提现费播报：最大间隔（秒），每 30–60 秒发送一次 |
| `employee_delay_min_sec` | 数字 | `300` | 0–86400 | 成为正式会员播报：最小间隔（秒） |
| `employee_delay_max_sec` | 数字 | `400` | 0–86400 | 成为正式会员播报：最大间隔（秒），每 300–400 秒播报一次 |
| `languages` | 字符串数组 | `["zh","en","ar"]` | 至少 1 种 | 播报输出语言，只允许 `zh` / `en` / `ar`（自动去重；全部非法时报错） |

- 每对 `min`/`max` 必须 `max ≥ min`（否则 400：`staff.<hi> 不能小于 <lo>`）；`staff` 不是对象、数值非法或 `languages` 非法时保存返回 400。
- 运行行为：固定账号按三类各自的间隔调度发送（正式会员提现 `withdraw_delay_*`、培训提现费 `intern_delay_*`、成为正式会员 `employee_delay_*`），每条播报按 `languages` 选中的语言各输出一行；每 3–5 条提现穿插 1 条员工播报；达到 `withdraw_total` 目标后本轮标记完成并等待。
- staff 模式**不套用**同群限流（`min_interval_per_chat_sec` / `max_per_hour_per_chat`）与账号每小时限流（`max_per_hour`、`min_interval_sec`/`max_interval_sec`），也不受每次发送前的账号间隔等待，只按三类播报自身的间隔调度。
- 进度保存在 `state.json` 的 `staff` 段（按任务 id），可在 `GET /api/status` 的 `task_states.<task_id>.staff` 查看 `withdraw_done` / `withdraw_target` / `intern_done` / `employee_done` / `employee_target` / `completed`。
- `POST /api/tasks/dry_run` 在 staff 模式下只预览一条播报（`type` 为 `withdraw` / `intern` / `employee`，`types` 返回 `["withdraw","intern","employee"]`），不发送、不推进计数。
- `staff_enabled` 为 `false` 时 staff 任务暂停发送（见 3.3）。

示例：

```json
{
  "id": "staff1",
  "chat": "@example_group",
  "mode": "staff",
  "types": [],
  "accounts": ["acc_broadcast"],
  "weight": 1,
  "enabled": true,
  "staff": {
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
    "withdraw_delay_min_sec": 10,
    "withdraw_delay_max_sec": 30,
    "intern_delay_min_sec": 30,
    "intern_delay_max_sec": 60,
    "employee_delay_min_sec": 300,
    "employee_delay_max_sec": 400,
    "languages": ["zh", "en", "ar"]
  }
}
```

### 3.6 hype 模式

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `hype.chain_min` | 整数 | `2` | 一轮接龙最少账号数（最小 1） |
| `hype.chain_max` | 整数 | `3` | 一轮接龙最多账号数（最小 1） |

> `hype.min_accounts` 出现在示例配置里，但当前代码不读取它；hype 任务实际需要至少 2 个可用账号才能接龙。

### 3.7 风格学习 `style_learning`

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `style_learning.enabled` | 布尔 | `true` | 是否启用后台定时学习 |
| `style_learning.chats` | 字符串数组 | `[]` | 要学习的群（`@username` 或数字 ID） |
| `style_learning.refresh_minutes` | 整数 | `30` | 定时刷新间隔（分钟，最小按 60 秒计） |
| `style_learning.limit` | 整数 | `100` | 示例配置里的字段；当前代码不读取，接口 `POST /api/style/learn` 可传 `limit`（1–200） |
| `style_learning.sample` | 整数 | `60` | 同上，接口可传 `sample`（1–200） |

只保存统计画像，不保存群聊原句。

### 3.8 完整示例

见项目根目录的 [config.example.json](../config.example.json)。复制后把 `YOUR_API_KEY` 换成真实值即可。

---

## 4. accounts.json 账号

顶层结构：

```json
{
  "_comment": "备注，可删",
  "accounts": [
    {
      "id": "acc1",
      "phone": "+8613800000000",
      "api_id": 12345678,
      "api_hash": "YOUR_API_HASH",
      "session_name": "session_acc1",
      "enabled": true,
      "role": "normal",
      "persona": "老群友，说话随意，爱接话",
      "proxy": {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 1080,
        "username": "user",
        "password": "pass"
      }
    }
  ]
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | 字符串 | 账号 ID，唯一；界面要求 2–32 位字母、数字、`_`、`-` |
| `phone` | 字符串 | 带国家码的手机号，如 `+8613800000000`；**扫码登录的账号可留空**（空串或省略，状态里显示 `—`），验证码登录必须填 |
| `api_id` | 整数 | 可选。留空时使用内置的 Telegram 桌面端公开凭据；填写时须为正整数，且与 `api_hash` 成对填写。自己的值可在 my.telegram.org → API development tools 创建 |
| `api_hash` | 字符串 | 可选。留空时与 `api_id` 一起回退到内置凭据；填写时须为 32 位字符串，且与 `api_id` 成对填写 |
| `session_name` | 字符串 | 会话文件名（不带路径），如 `session_acc1`；登录后生成 `<session_name>.session` |
| `enabled` | 布尔 | `false` 时引擎不会用该账号发消息 |
| `role` | 字符串 | 可选：`normal` 普通账号（话术/互动，缺省或省略均视为 `normal`）或 `broadcast` 播报账号（用于固定员工播报）；其他值保存时 400 |
| `persona` | 字符串 | 可选，AI 人设描述 |
| `proxy` | 对象或 `null` | 代理；`null` 表示直连 |

### 4.1 代理 `proxy` 是对象，不是 URL 字符串

`accounts.json` 里 `proxy` 必须是对象：

```json
"proxy": {
  "proxy_type": "socks5",
  "addr": "127.0.0.1",
  "port": 1080,
  "username": "user",
  "password": "pass"
}
```

- `proxy_type`：`socks5`、`http`、`https` 等（默认 `socks5`）。
- `addr`：主机名或 IP。
- `port`：1–65535 的整数。
- `username` / `password`：可空。
- 不要把 `"socks5://user:pass@host:port"` 这种字符串直接写进 `accounts.json`，校验会拒绝。

### 4.2 界面里可以填 URL，会自动转换

在「账号 → 添加账号」的「代理（可选）」输入框里，可以直接填：

```text
socks5://user:pass@127.0.0.1:1080
```

支持 `socks5://`、`socks5h://`（自动转成 `socks5`）、`http://`、`https://`，用户名密码可省略。提交时前端会把它转换成上面的对象再保存。

### 4.3 脱敏与留空不覆盖

- `GET /api/config` 返回的 `accounts` 中，`api_hash`、`phone`、`password`、`username` 等敏感字段会变成 `••••••`。
- 用 `POST /api/accounts` 保存时，按账号 `id` 合并：敏感字段为 `null` 或 `••••••` 时保留服务端旧值；所以界面里留空不会把已保存的密钥清掉。
- 想真正清空某个敏感字段，请直接在服务器上编辑 `accounts.json`（或先停服务再改）。

### 4.4 账号角色与登录方式

- **账号角色 `role`**：`normal`（普通账号，用于 wash/hype 话术互动）、`broadcast`（播报账号，用于固定员工播报）。缺省视为 `normal`。账号页有「添加账号」和「添加播报账号」两个入口，分别创建 `normal` 与 `broadcast` 账号；账号列表按「普通账号 / 播报账号」分组展示，卡片上显示「用途：普通」或「用途：播报」。
- **任务绑定**：普通任务从账号多选中挑账号；`staff` 任务用「播报账号」下拉单选绑定 1 个账号（下拉同时列出普通与播报账号并标注，播报账号优先排序）。服务端在 staff 模式下只校验 `accounts` 存在且恰好 1 个，不强制 `role` 必须为 `broadcast`。
- **登录方式二选一**：添加账号时选「扫码登录」（**不需要手机号**）或「验证码登录」（**需要手机号**）。添加后直接进入所选登录方式。
- **手机号留空**：扫码账号可以不填手机号（`phone` 为空串）；这类账号调用验证码登录会返回「账号缺少手机号」，请改用扫码登录。手机号一旦填写，后续仍可用于验证码登录与脱敏展示。

---

## 5. pools.json 话术池

结构是「类型 → 字符串数组」：

```json
{
  "greet": ["大家好", "刚来，冒个泡"],
  "agree": ["确实", "我也这么觉得"],
  "question": ["这个怎么弄的？"],
  "share": ["我前两天也遇到过"],
  "light": ["哈哈", "笑死"],
  "followup": ["后来呢？"],
  "hype": ["冲冲冲", "来了来了"],
  "qa": ["可以试试看"]
}
```

- 类型键就是任务 `types` 里能选的值；界面上的中文标签：`greet` 打招呼、`agree` 附和、`question` 提问、`share` 分享、`light` 轻互动、`followup` 追问、`hype` 起哄、`qa` 答疑。
- `POST /api/pools` 接受两种写法：每个类型给一段文本（按换行、句号、问号、逗号、引号等自动切分并去重），或直接给字符串数组。
- 单条最长 120 字，每类最多 2000 条，类型名最长 64 字。

---

## 6. 控制台界面功能

打开 <http://127.0.0.1:8080/>，左侧导航依次为：**总览 / 每日明细 / 任务 / 账号 / 配置 / 话术池 / 日志 / 自检**（导航文字为「自检」，即本地检查页）。顶部有运行状态、启动、停止、深色模式切换、使用说明。

### 总览

- 展示已发送消息、错误数、在线账号、任务发送分布、账号分布。
- 支持近 7 / 14 / 30 天切换、刷新、导出统计。

### 每日明细

- 按天展示真实任务统计（发送数、错误数等），无数据时显示零值。

### 任务

- 「新增任务」/「刷新」；每行可 **启停、试跑、编辑、删除**。
- 任务弹窗字段：任务 ID、群聊、模式（`wash` 正常接话 / `hype` 多账号接龙 / `staff` 固定员工播报）、权重、启用、使用账号（不勾=不限定）、话术类型（至少一类）。
- 选 `staff` 时隐藏「使用账号」与「话术类型」，改为「播报账号」下拉（单选 1 个，选项标注普通/播报、播报账号排前）和固定员工参数（提现/员工条数、穿插间隔、提现金额、实习费用、保证金、三类播报间隔——正式会员提现 10–30 秒、培训提现费 30–60 秒、成为正式会员 300–400 秒——以及语言 `zh`/`en`/`ar` 多选）。
- 「校验群聊」按钮：只读检查该群是否可访问，不发消息。
- 「试跑」：只预览将使用的话术类型与字数，**不发送**、不写已用记录、不调用 AI。

### 账号

- 「添加账号」「添加播报账号」/「刷新」；每行可 **登录（或重新登录）、退出登录、启用/禁用、删除账号**。两个入口分别创建 `role: normal` 与 `role: broadcast` 的账号；列表按「普通账号 / 播报账号」分组。
- 添加弹窗：登录方式二选一——扫码登录（不需要手机号）/ 验证码登录（需要手机号）；手机号可留空（仅扫码账号）。
- 账号卡片「登录」弹窗第一步「选择方式」同样给两个选项（默认扫码），之后支持：**扫码登录**（二维码约 30 秒过期，可「换一张」）、**App 内验证码**（可重发到 App 或短信）、**两步验证密码**。验证码连续输错 3 次需重新发送。
- 「高级：直接编辑 accounts.json」：已脱敏显示，保存时保留原密钥。
- 「群聊风格学习」：点「立即学习」生成统计画像（不保存原句）。

### 配置

- **常用设置**：发送间隔（最小/最大）、每小时最多发送、免打扰时段、同一个群最小间隔、同一个群每小时上限、AI 混入比例、话术池优先、炒群接龙人数、违禁词、风格学习群、三个独立开关（话术池开关 `pool_enabled`、AI 回复开关 `ai.enabled`、播报开关 `staff_enabled`）、AI 接口地址、AI 模型、AI Key（留空不修改）。可点「测试 AI 连接」「学习群风格」「保存常用设置」。
- **高级：config.json 完整编辑**：直接改 JSON 后「保存配置」，保存后热更新。
- **备份与恢复**（页面底部）：每次保存前自动备份，最多保留 20 份；恢复前会先把当前文件再备份一次，再覆盖还原。

### 话术池

- 按类型一个文本框，直接写句子，自动切分去重；「保存话术池」立即生效。
- 「高级：pools.json 完整编辑」可改原始 JSON 后「保存 JSON」。

### 日志

- 通过 `WS /ws` 实时接收事件，含 **级别筛选**（全部 / 信息 / 警告 / 错误）、清空显示。
- 事件字段：时间、级别、动作、任务、账号、脱敏群标识、类型、结果、详情。
- 筛选在前端完成：页面载入 `GET /api/status` 的 `events`（最近 200 条）并合并 `WS /ws` 推送，可按 `level`、`task`、`result` 过滤；「下载日志」把当前筛选结果导出为 `.txt`。日志只含时间、级别、动作、任务/账号/脱敏群名、结果与字数，不含消息原文。

### 自检（本地检查）

- 实时执行 10 项探测：配置文件、文件权限、账号、话术池、任务、Telegram 连通性、代理、AI 生成、引擎状态、运行环境；每条给出结论与建议。
- 可「复制报告」「重新检测」；页面下方显示项目目录计数（来自 `GET /api/overview`）。报告中不含明文手机号与密钥。

---

## 7. HTTP 与 WebSocket 接口

所有接口都在同一端口，默认 `http://127.0.0.1:8080`。POST 请求体为 JSON（`Content-Type: application/json`）。敏感字段统一脱敏为 `••••••`。

### 7.1 GET

| 路径 | 说明 |
| --- | --- |
| `GET /` | 控制台页面（`web/overview.html`） |
| `GET /api/status` | 运行状态：`running`、`accounts`（在线 worker 的账号 ID 列表）、`tasks`（任务 ID 列表）、`task_states`（每个任务 `enabled`/`mode`/`chat`/`sent`；`mode: staff` 的任务还带 `staff: {withdraw_done, withdraw_target, employee_done, employee_target, completed}`）、`warnings`、`stats`、`logs`（最近 100 条文本日志）、`events`（最近 200 条结构化事件）、`pools`（话术类型名列表）、`style` |
| `GET /api/stats` | 运行统计：`sent`、`errors`、`started_at`、`by_task`、`by_account`、`by_chat`、`by_type`、`error_kinds` |
| `GET /api/config` | 脱敏后的 `{config, accounts, pools}` |
| `GET /api/overview` | 项目目录计数 `{"counts": {...}}` |
| `GET /api/backups` | 备份列表 `{"ok": true, "items": [{"name", "size", "mtime"}]}`，按修改时间倒序 |
| `GET /api/style` | 群聊风格画像 `{"style": {chat: profile}}` |
| `GET /api/login/status/{acc_id}` | 登录状态：`state` 取 `need_qr` / `need_code` / `need_password` / `authorized` / `error`。登录接口返回 `ok`、`state`、`msg`、脱敏 `phone`、`code_type`/`code_label`、`next_type`、`timeout`、`attempts_left`、`need_password`、`mode`；扫码模式还带 `qr: {url, seq, expires, error}`，已授权时带 `name`/`username`/`tg_id` |
| `GET /api/login/qr/{acc_id}.png` | 当前扫码令牌的二维码图片（本机生成；没有可用令牌时 404） |
| `GET /api/diagnostics` | 本机自检报告：`{ok, overall, generated_at, elapsed_ms, summary: {ok, warn, fail, skip}, checks: [{id, title, status, detail, hint}]}`；`overall`/`status` 取 `ok`、`warn`、`fail`、`skip` |

### 7.2 POST

| 路径 | 请求体字段 | 说明 |
| --- | --- | --- |
| `POST /api/config` | `{config, accounts?}` | 保存配置（可同时保存账号）；脱敏字段留空保留旧值；`pool_enabled`、`staff_enabled`、`ai.enabled` 为独立布尔开关（缺省 `true`/`true`/`false`）；返回 `{ok: true, reloaded: true}` |
| `POST /api/accounts` | `{accounts: {accounts: [...]}}` | 保存账号列表（按 `id` 合并）；账号可带 `role`（`normal`/`broadcast`，缺省 `normal`）；返回 `{ok: true}` |
| `POST /api/accounts/delete` | `{acc_id, force?, delete_session?}` | 删除账号；被任务引用时先返回 `{ok: false, need_confirm: true, tasks: [...], msg}`，带 `force: true` 再删；`delete_session` 默认 `true`；成功返回 `{ok, removed, left, session_deleted, files, tasks, msg}` |
| `POST /api/pools` | `{pools}` | 保存话术池（文本或数组）；返回 `{ok: true, pools}`（规范化去重后的结果） |
| `POST /api/tasks/upsert` | `{task: {id, chat, mode, types, accounts, weight, enabled, staff?}}` | 新增或按 `id` 覆盖任务；`mode: staff` 时 `types` 为 `[]`、`accounts` 恰好 1 个并校验 `staff` 字段；返回 `{ok, tasks}`（保存后的完整任务数组） |
| `POST /api/tasks/delete` | `{id}` | 删除任务；返回 `{ok, tasks}`；不存在时 400 |
| `POST /api/tasks/check_chat` | `{chat, account?}` | 只读校验群聊是否可访问；成功返回 `{ok: true, title, id, username, participants}`，失败返回 `{ok: false, error, result?}` |
| `POST /api/tasks/dry_run` | `{id}` | 试跑：预览话术类型与字数，不发送；返回 `{ok, task, mode, chat(脱敏), account, types, would_send, type, length, note}`；staff 模式预览一条播报（`types: ["withdraw","intern","employee"]`），不推进计数 |
| `POST /api/task/toggle` | `{id, enabled: bool}` | 启用/停用任务；返回 `{ok, enabled}`；任务不存在时 404 |
| `POST /api/tasks` | `{config}` | 旧接口，保存整份配置（合并脱敏字段），返回 `{ok: true}`（新代码请用 `/api/tasks/upsert`） |
| `POST /api/start` | 无 | 启动引擎 |
| `POST /api/stop` | 无 | 停止引擎 |
| `POST /api/login/send_code` | `{acc_id}` | 请求验证码，返回投递渠道（`code_type`/`code_label`）；已登录时返回 `{ok: true, state: "authorized", already: true, ...}` |
| `POST /api/login/resend` | `{acc_id, channel?}` | 重发验证码，`channel` 为 `auto` 或 `sms`（其他值 400） |
| `POST /api/login/submit` | `{acc_id, code?}` 或 `{acc_id, password?}` | 提交验证码或两步验证密码；验证码连续输错 3 次后返回 `need_code` 并提示重新发送 |
| `POST /api/login/qr` | `{acc_id}` | 生成扫码登录令牌；返回 `state: "need_qr"` 与 `qr: {url, seq, expires, error}` |
| `POST /api/login/qr/refresh` | `{acc_id}` | 更换扫码令牌；`qr.seq` 递增 |
| `POST /api/logout` | `{acc_id}` | 退出并删除该账号会话文件；返回 `{ok, state: "need_code", removed, msg}` |
| `POST /api/style/learn` | `{chats?, limit?, sample?}` | 学习群聊风格；`chats` 省略时用 `style_learning.chats`，可传字符串或数组；`limit`/`sample` 为 1–200（默认 100/60）；返回 `{ok: true, style: {chat: profile}}` |
| `POST /api/backups/restore` | `{name}` | 从 `backups/` 还原指定备份；返回 `{ok, restored, target, reload}` |
| `POST /api/ai/test` | 无（前端发 `{}`） | 用最小请求测试 AI 接口连接；返回 `{ok, status, detail}` |

### 7.3 WebSocket

| 路径 | 说明 |
| --- | --- |
| `WS /ws` | 实时事件流；若 `config.json` 设置了 `ws_token`，连接需带 `?token=<ws_token>`，否则以 `4401` 关闭。每条推送为 `{"type": "event", "data": {...}}`（另带 `ts`） |

事件格式：

```json
{"type": "event", "ts": 1730000000.0, "data": {"ts": 1730000000.0, "level": "info", "action": "send", "task": "task1", "account": "acc1", "chat": "@example_group", "type": "greet", "result": "ok", "detail": ""}}
```

`level` 取值：`info`、`warn`、`error`。

### 7.4 curl 示例

```bash
# 查看状态
curl -s http://127.0.0.1:8080/api/status

# 启动 / 停止
curl -s -X POST http://127.0.0.1:8080/api/start
curl -s -X POST http://127.0.0.1:8080/api/stop

# 试跑任务
curl -s -X POST http://127.0.0.1:8080/api/tasks/dry_run \
  -H 'Content-Type: application/json' -d '{"id":"task1"}'

# 校验群聊
curl -s -X POST http://127.0.0.1:8080/api/tasks/check_chat \
  -H 'Content-Type: application/json' -d '{"chat":"@example_group"}'

# 测试 AI 连接
curl -s -X POST http://127.0.0.1:8080/api/ai/test \
  -H 'Content-Type: application/json' -d '{}'

# 查看备份
curl -s http://127.0.0.1:8080/api/backups
```

---

## 8. 备份、恢复与状态迁移

### 8.1 自动备份

- 保存 `config.json`、`accounts.json`、`pools.json` 前，会把原文件复制到 `backups/`，命名为 `<文件名>.<YYYYMMDD-HHMMSS>.bak`，权限 `0600`，每个文件只保留最近 20 份。
- 还原前会先把当前文件再备份一次。
- 目录权限 `0700`；`backups/` 已在 `.gitignore` 中排除。

### 8.2 从界面恢复

「配置」页底部「备份与恢复」→「刷新」列出可用备份 → 点「还原」。也可用接口：

```bash
curl -s -X POST http://127.0.0.1:8080/api/backups/restore \
  -H 'Content-Type: application/json' \
  -d '{"name":"config.json.20260101-120000.bak"}'
```

> 只识别形如 `(config|accounts|pools|state).json.YYYYMMDD-HHMMSS.bak` 的备份文件；旧格式或 `state.json.legacy.*.bak` 不会出现在列表里，需要时手动复制。

### 8.3 旧明文 `sent_log` 自动迁移

旧版 `state.json` 的 `sent_log` 可能包含 `chat`、`type`、`text` 等明文。引擎加载状态时会自动清洗：

- 每条记录只保留 `{"ts": 时间戳}`，丢弃其余字段；非对象或缺少数字 `ts` 的条目会被丢弃。
- 清洗前把原文件另存为 `backups/state.json.legacy.<YYYYMMDD-HHMMSS>.bak`（权限 `0600`）。
- 清洗结果原子写回 `state.json`。

无需手动操作；升级后第一次启动引擎即完成。

---

## 9. 常见问题

### 群聊校验失败 / 发送报无权限

- 任务里的群必须是所选账号**已经加入**的群；先让账号手动加入，再点「校验群聊」。
- 校验只读、不发消息；失败时会提示原因（如找不到群、无权限）。
- 数字 ID 群请填完整 `-100...` 形式；公开群可填 `@username`。
- 账号被禁用或未登录时，该账号不会参与发送。

### 试跑为什么没有真的发消息？

「试跑」只预览将使用的话术类型和字数，不发送、不写已用记录、不调用 AI。要真正发送请顶部点「启动」。

### 密钥为什么显示成 `••••••`？

接口返回时会脱敏 `api_key`、`api_hash`、`phone`、`password`、`username`、`ws_token` 等字段。保存时留空或保持 `••••••` 不会覆盖原值；想修改就填新值。

### 保存后密钥被清空了？

不会。`POST /api/config` 与 `POST /api/accounts` 都会合并敏感字段：`null` 或 `••••••` 时沿用服务端旧值。若确实要清空，请直接编辑服务器上的 JSON 文件。

### 改了配置不生效？

- 通过界面或接口保存会热更新；直接手改文件后需要重启服务（`sudo systemctl restart tg-wash` 或重跑 `./start.sh`）。
- 任务启停用任务行的开关或 `POST /api/task/toggle`。

### 同群发得太快 / 被限流？

调大 `min_interval_per_chat_sec`（默认 30）或调小 `max_per_hour_per_chat`（默认 20）；设为 `0` 表示不限。全局还有 `min_interval_sec`/`max_interval_sec`/`max_per_hour` 与 `quiet_hours`。

### 页面打不开或提示 Local access only

- 默认只监听 `127.0.0.1`，请在本机打开 <http://127.0.0.1:8080/>。
- 通过反向代理访问时，必须同时设置 `TG_WASH_PUBLIC_HOST` 与 `TG_WASH_PROXY_TOKEN`，反代加 `X-Tg-Proxy` 头，且 `Origin` 与 `Host` 同源。
- 需要局域网/公网直接访问时才设置 `TG_WASH_ALLOW_REMOTE=1`（会监听 `0.0.0.0`）。

### 登录时验证码收不到？

Telegram 优先把验证码发到已登录的 Telegram App（「Telegram 服务」对话），App 不可达才走短信。可点「重发到 App」或选择短信渠道；验证码连续输错 3 次需重新发送。两步验证开启时，验证码通过后还要输入两步验证密码。

### AI 测试失败怎么排查？

「测试 AI 连接」会区分：未填 `api_key`、缺少 `base_url`/`model`、鉴权失败（401/403）、接口不存在（404，检查 `base_url`）、请求过于频繁或额度不足（429）、超时、连接失败。

### 添加账号时手机号可以留空吗？

可以。手机号只对**验证码登录**必需；选**扫码登录**（不需要手机号）时手机号可留空，之后该账号走验证码登录会提示「账号缺少手机号」。播报账号只是 `role: broadcast` 的标记，同样支持扫码或验证码二选一登录。

### 固定员工播报（staff）不发消息？

按顺序检查：配置里 `staff_enabled` 是否为 `true`（默认 `true`）；任务 `enabled` 是否为 `true`；任务 `accounts` 是否恰好 1 个且该账号已登录、未禁用；该群是否可访问（可先「校验群聊」）；若本轮播报目标已完成（`task_states.<id>.staff.completed` 为 `true`），任务会等待而不是继续发送。日志里搜索 `staff_send_fail` / `staff_done` 可定位。
