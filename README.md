本项目为：TG炒群机器人
个人号接入api或扫码进行炒群。为群聊增加热度
# tg_wash — 本地完整控制台

`./start.sh` 和 `python server.py` 启动本地完整控制台（默认只监听 `127.0.0.1:8080`）：启动/停止引擎、任务启停、Telegram 官方登录流程（扫码 / 验证码 + 两步验证）、配置、账号、话术池、群聊风格学习、统计、实时日志与本机自检都在同一个页面里完成。配置和账号接口会对密钥、令牌和手机号脱敏，写请求会保留已保存的密钥并做输入校验。只读统计预览仍可通过 `python preview.py` 单独启动。

## 启动

在项目根目录运行 `./start.sh`。脚本会按需创建 `.venv`，缺少 FastAPI、Uvicorn、httpx 或 Telethon 时会从 [requirements.txt](requirements.txt) 安装完整依赖。若当前 Python 环境已有这些依赖，也可直接运行 `python server.py`。完整控制台需要项目根目录下的 `config.json`、`accounts.json` 和 `pools.json`（可先用 `*.example.json` 模板准备）。

在同一台机器上打开 <http://127.0.0.1:8080/>。两个入口都只监听 `127.0.0.1`，默认端口为 `8080`。环境变量 `PORT` 只改变端口，例如 `PORT=9000 ./start.sh`。旧版远程访问开关无效。

### 反向代理与域名（可选）

完整控制台默认拒绝任何代理请求。要让 Caddy、Nginx 之类的反向代理通过域名访问，需要在服务端进程里同时设置两个环境变量，二者缺一不可：

| 变量 | 作用 |
| --- | --- |
| `TG_WASH_PUBLIC_HOST` | 允许的对外域名，例如 `tg.example.com`；只允许这一个主机名 |
| `TG_WASH_PROXY_TOKEN` | 反代与被代理服务之间的共享令牌，反代必须加 `X-Tg-Proxy` 请求头原样转发 |

`./start.sh` 会自动读取项目根目录下的 `.proxy.env`（权限 `0600`，已在 `.gitignore` 中排除）：

```bash
TG_WASH_PUBLIC_HOST=tg.example.com
TG_WASH_PROXY_TOKEN=<随机长字符串>
```

Caddy 站点示例，登录鉴权交给独立的登录网关，未登录的请求不会到达控制台：

```caddyfile
tg.example.com {
	@auth_endpoints path /login /logout
	@protected not path /login /logout
	forward_auth @protected 127.0.0.1:13083 {
		uri /verify
		@unauth status 401
		handle_response @unauth {
			redir https://tg.example.com/login 302
		}
	}
	handle @auth_endpoints {
		reverse_proxy 127.0.0.1:13083
	}
	handle {
		reverse_proxy 127.0.0.1:8080 {
			header_up X-Forwarded-Proto {scheme}
			header_up X-Tg-Proxy <与 TG_WASH_PROXY_TOKEN 相同的值>
		}
	}
}
```

仍然保留的安全边界：请求必须来自回环地址、必须带正确令牌、`Host` 必须在允许列表内、`Origin` 与 `Host` 同源、`Sec-Fetch-Site` 只能是 `none` 或 `same-origin`。不设置这两个变量时，行为与纯本机模式完全一致。


| 接口 | 返回内容 |
|---|---|
| `GET /` | 完整控制台页面 |
| `GET /api/status` | 运行状态与任务状态 |
| `GET /api/config` | 脱敏后的配置、账号与话术池 |
| `GET /api/stats` | 运行统计 |
| `POST /api/start`、`POST /api/stop` | 启停引擎 |
| `POST /api/login/qr`、`POST /api/login/qr/refresh` | 扫码登录：生成/更换 `tg://login` 令牌 |
| `GET /api/login/qr/{acc_id}.png` | 当前令牌的二维码图片（本机生成） |
| `POST /api/login/send_code` | 按官方流程请求验证码，返回验证码渠道（App/短信/电话） |
| `POST /api/login/resend` | 验证码没收到时重发，可指定 `channel`（`auto`/`sms`） |
| `GET /api/login/status/{acc_id}` | 查询登录阶段：`need_qr`/`need_code`/`need_password`/`authorized`/`error` |
| `POST /api/login/submit` | 提交验证码或两步验证密码，错误会返回剩余次数 |
| `POST /api/logout` | 退出并删除该账号的会话文件 |
| `GET /api/diagnostics` | 本机自检报告：`overall`、`summary` 与 `checks[]`（见下文「自检」） |
| `POST /api/task/toggle`、`POST /api/config`、`POST /api/accounts`、`POST /api/pools` | 更新配置、任务、账号与话术池 |
| `POST /api/accounts/delete` | 删除账号：停 worker、清会话文件、从 accounts.json 移除；被任务引用时先返回 `need_confirm`，确认后带 `force:true` 再删 |
| `POST /api/style/learn`、`GET /api/style` | 学习/读取群聊风格 |
| `WS /ws` | 实时日志事件；如配置 `ws_token`，需要携带 `?token=` |

只读概览页面请运行 `python preview.py`，其 `GET /`、`GET /overview` 和 `GET /api/overview` 不加载引擎。

### 任务与备份接口

| 接口 | 请求体 | 返回内容 |
|---|---|---|
| `POST /api/tasks/upsert` | `{"task": {"id", "chat", "mode", "types", "accounts", "weight", "enabled", "staff"?}}` | 新增或按 `id` 覆盖任务；`mode` 取 `wash` / `hype` / `staff`，staff 模式 `types` 为空数组、`accounts` 恰好 1 个，可带 `staff` 对象（缺省项用默认值补齐，见 docs/CONFIG.md 3.5） |
| `POST /api/tasks/delete` | `{"id"}` | 删除任务 |
| `POST /api/tasks/check_chat` | `{"chat", "account"?}` | 只读校验群聊是否可访问 |
| `POST /api/tasks/dry_run` | `{"id"}` | 试跑：预览话术类型与字数，不发送 |
| `POST /api/task/toggle` | `{"id", "enabled": bool}` | 启用/停用任务 |
| `POST /api/tasks` | `{"config"}` | 旧接口，保存整份配置（新代码用 `/api/tasks/upsert`） |
| `GET /api/backups` | — | 备份列表 `{"ok", "items": [{"name", "size", "mtime"}]}` |
| `POST /api/backups/restore` | `{"name"}` | 从 `backups/` 还原指定备份，返回 `{"ok", "restored", "target", "reload"}` |
| `POST /api/ai/test` | 无（前端发 `{}`） | 测试 AI 接口连接，返回 `{"ok", "status", "detail"}` |
| `GET /api/overview` | — | 项目目录计数 `{"counts": {...}}` |

完整字段说明与逐接口请求体见 [配置与使用参考](docs/CONFIG.md)。

配置与账号字段概览：配置根键包括 `pool_enabled`（话术池开关，布尔，默认 `true`）、`staff_enabled`（固定员工播报开关，布尔，默认 `true`）与 `ai.enabled`（AI 回复开关，布尔，默认 `false`），三者互相独立、不共用开关；账号字段包括 `id`、`phone`（扫码登录的账号可留空）、`api_id`、`api_hash`（可留空，留空时使用内置默认凭据）、`session_name`、`enabled`、`persona`、`proxy` 与可选 `role`（`normal` 普通账号 / `broadcast` 播报账号，缺省视为 `normal`）。完整字段与取值见 [配置与使用参考](docs/CONFIG.md)。

## 最近更新

- **三个独立开关**：`pool_enabled`（话术池开关，默认 `true`）、`ai.enabled`（AI 回复开关，默认 `false`）与 `staff_enabled`（固定员工播报开关，默认 `true`）互相独立、不共用开关，在「配置」页分别控制；运行中热读配置。
- **账号角色**：账号对象新增可选 `role`：`normal`（普通账号，缺省）或 `broadcast`（播报账号，用于固定员工播报）。账号页有「添加账号」和「添加播报账号」两个入口，账号列表按普通/播报分组展示。
- **登录方式二选一**：添加账号时选「扫码登录」（不需要手机号）或「验证码登录」（需要手机号）；手机号可留空（扫码账号）。添加后直接进入所选登录方式。
- **固定员工播报（staff 模式）**：任务 `mode: staff` 时 `types` 为空数组、`accounts` 恰好 1 个，用「播报账号」下拉单选绑定；`staff` 对象配置提现/员工条数、提现金额、实习费用、保证金、间隔与语言（`zh`/`en`/`ar`）。播报文案在「话术池」页编辑：`staff_withdraw_zh/en/ar`（正式会员提现）、`staff_intern_zh/en/ar`（培训提现费）与 `staff_employee_zh/en/ar`（成为正式会员）九类模板，可用 `{name}`、`{name_ar}`、`{amount}`、`{intern}`、`{deposit}` 占位符；某语言留空则回退内置文案。播报间隔按类型分开设置：正式会员提现 `withdraw_delay_*`（默认 10–30 秒）、培训提现费 `intern_delay_*`（默认 30–60 秒）、成为正式会员 `employee_delay_*`（默认 300–400 秒）；staff 模式不套用同群/账号限流与发送间隔等待。
- **同群限流**：新增 `min_interval_per_chat_sec`（同群最小间隔，默认 30 秒，`0` 不限）与 `max_per_hour_per_chat`（同群每小时上限，默认 20，`0` 不限），多个任务打同一个群时也会节流。
- **任务管理**：控制台「任务」页支持新增、编辑、试跑、删除、启停；试跑只预览话术类型与字数，不发送、不写已用记录。
- **群聊校验**：任务弹窗增加「校验群聊」，只读检查账号是否已加入该群。
- **备份与恢复**：配置页底部可查看并还原 `backups/` 里的备份；每次保存前自动备份，每个文件保留最近 20 份，还原前会再备份当前文件。
- **旧状态清洗**：`state.json` 里旧版明文 `sent_log` 会自动迁移为仅保留时间戳，原文件另存为 `backups/state.json.legacy.<时间戳>.bak`。
- **账号代理**：界面可填 `socks5://user:pass@host:port`（也支持 `socks5h`/`http`/`https`），保存时自动转换为 `{proxy_type, addr, port, username, password}` 对象。
- **AI 测试**：配置页可一键测试 AI 接口连接，区分鉴权失败、地址错误、额度不足与超时。
- **AI 与风控**：常用设置可直接调「AI 混入比例」「话术池优先」「炒群接龙人数」「违禁词」「风格学习群」，并可一键学习群风格（只学语感，不存原句）。
- **日志与自检**：日志页支持按级别、任务、结果筛选，并可把当前筛选结果下载为文本；「自检」页给出配置文件、权限、账号、话术池、任务、Telegram 连通性、代理、AI、引擎与运行环境的检查结论。
- **配置提醒**：总览顶部会列出引擎的配置提醒（例如 AI Key 仍是占位值、群聊是占位群），不用翻日志找原因。
- **首次配置引导**：登录后按「账号 → 任务 → 配置 → 话术池 → 启停」的提示顺序即可跑起来，每一处都有行内说明。
- **远程监听**：默认仅监听 `127.0.0.1`；设置 `TG_WASH_ALLOW_REMOTE=1` 会监听 `0.0.0.0`，但请求校验仍只放行本机回环来源，远程访问请用本机反向代理或 SSH 隧道并带上代理令牌。
- **启动校验**：`/api/start` 会返回真实结果 `{"ok", "workers", "msg"}`；账号初始化失败或没有账号登录成功时回滚运行状态并给出原因，不再“假成功”。
- **会话安全**：账号 `session_name` 只允许字母、数字、下划线和连字符（1–64 位），拒绝 `config.json` 等保留名与重名，避免删除账号/登出时误删项目文件。
- **试跑只读**：试跑在话术池全部用过时也不会清空已用记录；同群节流槽位在选话术失败/取消时自动归还。
- 配置项、账号字段、界面功能、接口清单与常见问题已整理到 [配置与使用参考](docs/CONFIG.md)。


## 界面截图

以下截图使用去敏后的示例配置在本地运行（`YOUR_API_KEY` / `YOUR_GROUP_CHAT` / `acc1`，无真实群聊、账号或历史数据）。

![总览](docs/screenshots/01-overview.png)

![每日明细](docs/screenshots/02-daily.png)

![任务管理](docs/screenshots/03-tasks.png)

![账号管理](docs/screenshots/04-accounts.png)

![配置](docs/screenshots/05-config.png)

![话术池](docs/screenshots/06-pools.png)

![运行日志](docs/screenshots/07-logs.png)

![自检](docs/screenshots/08-diagnostics.png)

## 登录 Telegram

账号页右上角有「添加账号」和「添加播报账号」两个入口：前者创建普通账号（话术/互动），后者创建播报账号（`role: broadcast`，用于固定员工播报）。添加时登录方式二选一：**扫码登录**（不需要手机号）或 **App 验证码登录**（需要手机号）；手机号可以留空（仅限扫码账号），验证码登录必须填写带国家码的手机号。添加后会直接进入所选登录方式。

账号卡片上的「登录」按钮打开登录弹窗，第一步「选择方式」同样给出两个选项（默认选扫码）：

- **扫码登录（推荐）**：页面显示 `tg://login` 令牌二维码，手机 Telegram → 设置 → 设备 → 扫描二维码 → 确认。全程不需要短信验证码；二维码约 30 秒过期，后台会自动换新并递增 `seq`，也可以点「换一张」。
- **App 内验证码**：Telegram 优先把验证码发到已登录的 Telegram App（「Telegram 服务」对话），而不是短信；只有 Telegram 判 App 不可达时才回落到短信，界面会显示实际投递渠道。没收到可以点「重发到 App」。

扫码或验证码通过后，如果账号开了两步验证，界面会切到密码步骤，输入的是**两步验证密码**（不是验证码）；输错会提示重新输入，验证码连续输错 3 次则要求重新发送。

接口：`POST /api/login/qr` 生成令牌、`POST /api/login/qr/refresh` 换新、`GET /api/login/qr/{acc}.png` 取二维码图片、`GET /api/login/status/{acc}` 轮询阶段、`POST /api/login/submit` 提交验证码或两步验证密码。二维码图片由 `segno` 在本机生成，不依赖任何在线服务。

## 数据从哪里来？

页面全部使用真实数据，没有示例或模拟内容：`/api/status`、`/api/stats`、`/api/config`、`/api/style`、`/api/diagnostics` 与 `WS /ws` 实时拉取，图表由引擎累计的发送记录生成。没有发送记录时显示零值和空状态，不会伪造曲线。刷新页面即重新读取当前状态。

## 自检

「自检」页在本机实时执行 10 项探测，每条都给出结论和下一步建议，不读取或输出明文手机号与密钥：

| 检查 | 内容 |
| --- | --- |
| 配置文件 | `config.json`、`accounts.json`、`pools.json` 是否存在、能否解析、大小与更新时间 |
| 文件权限 | 配置、账号与会话文件是否为仅本人可读（`0600`） |
| 账号 | 字段完整性、占位值、会话文件是否存在（即是否真的登录过） |
| 话术池 | 各类型条数、空类型、偏少的类型 |
| 任务 | 群聊是否仍为占位值、模式是否合法、引用的账号与话术类型是否存在 |
| Telegram 连通性 | 解析 `api.telegram.org` 并测量 TCP 连接延迟 |
| 代理 | 逐个账号探测其代理地址与端口 |
| AI 生成 | 用最小请求真实调用一次模型接口，区分鉴权失败、地址错误与额度问题 |
| 引擎状态 | 是否运行、已发送/错误数、启动时间与告警 |
| 运行环境 | Python 版本、系统、时区、磁盘剩余空间 |

## 写入前自动备份

保存配置、账号或话术池前，`legacy_controller._backup()` 会把原文件复制到 `backups/`，命名为 `<文件名>.<时间戳>.bak`，权限 `0600`，只保留最近 20 份。改错了直接从该目录取回覆盖即可。

## 历史数据与隐私

旧引擎的话术池和状态路径分别限于项目根目录的 `pools.json` 和 `state.json`。群聊原句、消息历史、风格画像和发言人信息不进入 AI 请求。旧引擎的日志只在内存中保留固定事件，不清理历史文件。

`backups/` 与 `.venv/` 都在 `.gitignore` 中；不要把它们或任何会话文件提交进版本库。

**完整控制台只脱敏接口返回，不等于历史数据已脱敏。** 旧状态可能仍含明文消息、群组或账号标识；配置、会话和历史日志也可能含敏感信息。分享项目前请排除这些文件。字段含义及汇总格式见 [配置与历史字段参考](docs/CONFIG.md)。

## 许可证

[MIT](LICENSE) © 2026 tg_wash contributors
