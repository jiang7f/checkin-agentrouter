# AgentRouter 自动签到（checkin-agentrouter）

AgentRouter 自动签到脚本，支持本地多账号每日签到、GitHub OAuth、签到前后余额查询、实时进度条和飞书通知。项目为每个账号独立保存 GitHub 登录状态，每次执行时重新完成 GitHub OAuth，从而触发 AgentRouter 每日签到。

English summary: Local AgentRouter daily check-in automation with multi-account GitHub OAuth, balance tracking, Rich progress and Feishu notifications.

## 功能

- 多个 AgentRouter 账号并行执行
- 每个账号独立保存 GitHub 登录状态
- 官网确认本次 GitHub OAuth 身份后记录签到
- 签到前、签到后余额分别重试，不因余额查询失败重复 OAuth
- 使用保存的会话查询余额，也会读取本次 OAuth 后官网控制台返回的余额。核对账号 ID，钱包需要网页验证时用该账号的官网流水核算余额，支持零余额
- 交互终端使用实时多账号进度条
- 非交互终端使用普通逐行日志，适合 `launchd` 和日志文件
- 飞书通知余额、签到增量和失败原因
- 仅在浏览器明确进入 GitHub 登录页时标记登录过期
- 调试模式保存详细日志和失败截图

## 运行要求

- macOS
- Python 3.11 或更高版本
- [uv](https://docs.astral.sh/uv/)
- 可正常访问 GitHub 和 AgentRouter 的网络环境

项目当前要求 `cloakbrowser>=0.6.4,<0.7`，具体安装版本由 `uv.lock` 锁定。

## 快速开始

### 1. 安装依赖

```bash
git clone https://github.com/jiang7f/checkin-agentrouter.git
cd checkin-agentrouter
uv sync --dev
uv run python -m cloakbrowser install
```

升级 `cloakbrowser` Python 包后，需要再次执行浏览器安装命令，使 Python 包和浏览器运行时保持一致。

### 2. 创建配置

```bash
cp .env.example .env
```

推荐基础配置如下，可以直接写入 `.env`：

```dotenv
AGENTROUTER_ACCOUNTS=[]
CHECKIN_PROXY_URL=http://127.0.0.1:7890
PROVIDERS={"agentrouter":{"domain":"https://agentrouter.org","use_proxy":true}}

# 可选：配置后发送签到结果到飞书
# FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/replace-with-your-token

# 可选：每次运行都发送通知。默认 false，只在失败、首次运行或余额变化时通知
# ALWAYS_NOTIFY=false
```

`add` 命令会自动把账号名称写入 `AGENTROUTER_ACCOUNTS`。`PROVIDERS` 必须保持为一行合法 JSON，并使用双引号。

`CHECKIN_PROXY_URL` 填本机代理的 HTTP 或 mixed 端口，不是订阅链接。如果代理端口不是 `7890`，修改配置后再检查连接：

```bash
nc -z 127.0.0.1 7890
curl -I --proxy http://127.0.0.1:7890 https://github.com
curl -I --proxy http://127.0.0.1:7890 https://agentrouter.org
```

`curl` 的 HTTP 状态可能受 WAF 影响，只要没有代理连接失败或超时即可。

### 3. 添加账号

```bash
uv run python checkin.py add main
```

运行 `add <名称>` 会在启用 Chromium 沙箱的窗口中绑定账号。已有账号会复用该名称的浏览器资料。GitHub 可能直接返回 AgentRouter，也可能要求登录、授权或双重验证，按窗口提示操作即可。收到 AgentRouter 的成功回调并确认登录会话后，临时绑定窗口会自动关闭，终端显示“授权已确认，账号已保存”。

`main` 只是本地显示名称，不需要与 GitHub 用户名相同。添加第二个账号时，要在新窗口中确认登录的是目标 GitHub 账号。

添加完成后检查状态：

```bash
uv run python checkin.py list
```

正常结果应包含：

```text
✅ main  已配置 · 已保存 · 最近验证有效
```

每个名称对应一个 GitHub 账号。添加其他账号时使用不同名称：

```bash
uv run python checkin.py add backup
```

### 4. 执行签到

```bash
uv run python checkin.py
```

每次签到会显示最终余额和本次入账的额度。重复签到时，官网流水可同时确认本次新增为零，以及今天早些时候已经到账的奖励。

如果首次运行失败，先看进度停在哪个阶段：

- `等待 GitHub 登录` 表示前一个账号正在登录，轮到本账号后会继续。
- `GitHub OAuth 登录`：优先检查 GitHub 登录状态和代理连接。
- `查询签到前余额`：首次运行或临时查询失败，不影响后续 OAuth 签到。
- `查询签到后余额`：OAuth 已成功，脚本正在独立重试余额查询。

## 本地短命令

当前机器可以使用以下短命令：

```bash
checkin-agentrouter
checkin-agentrouter add <name>
checkin-agentrouter list
checkin-agentrouter balance [name]
checkin-agentrouter delete <name>
```

它等价于在项目目录运行 `uv run python checkin.py`。新机器可以创建同样的本地包装命令：

```bash
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/checkin-agentrouter" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd "$PWD"
exec uv run python checkin.py "\$@"
EOF
chmod +x "$HOME/.local/bin/checkin-agentrouter"
```

确认 `~/.local/bin` 已加入 `PATH`：

```bash
export PATH="$HOME/.local/bin:$PATH"
```

## 签到流程

1. 查询签到前余额，最多 3 次。已有这个账号的精确钱包读数时，先用官网流水核对后续收支；流水不完整或含有无法核实的调整时，再打开钱包。
2. 每次运行都通过官网 GitHub 登录入口触发签到，包括当天重跑。收到服务端确认授权和身份的回执后才算本次成功。需要人工验证时提示该账号的 `add` 命令。
3. 查询签到后余额，最多 3 次。余额查询失败不会重新 OAuth。
4. 核对这个账号在本次签到期间新增的签到流水，按官网入账金额显示奖励。到账延迟时只补查一次钱包和流水。

## 并发和优先级

账号任务默认最多同时运行 3 个：

```dotenv
CHECKIN_CONCURRENCY=3
```

GitHub OAuth 默认最多同时运行 2 个：

```dotenv
CHECKIN_OAUTH_CONCURRENCY=2
```

余额查询会串行执行，签到后余额优先。余额查询不会占用 OAuth 并发槽位。

官网返回 HTTP 429 时，同一站点的账号共享等待时间。脚本按 `Retry-After` 等待，缺少该字段时默认 60 秒。冷却后逐个恢复受影响的操作，最多重试两次，每步最多主动等待 180 秒。已经确认授权的账号只补查余额。

建议先使用默认值。提高并发不一定更快，同一 IP 下反而可能增加 OAuth 或 WAF 失败率。

## 进度显示

多个账号在交互终端运行时，每个账号固定占一行：

```text
main    ━━━━━━━━━╺━━━━━━━━ 步骤 2/4 GitHub OAuth 登录     0:00:12
backup  ━━━━━━━━━━━━━╺━━━━ 步骤 3/4 查询签到后余额 1/3    0:00:17
spare                      步骤 0/4 等待
```

- 等待账号并发槽位时不开始计时。
- 账号真正开始执行后才显示耗时。
- 成功后保留最终余额和签到增量。
- 失败后在进度条结束时输出该账号的详细日志。
- `DEBUG_MODE=true` 时，成功账号的缓冲日志也会输出。

以下情况使用普通逐行日志，不显示动态进度条：

- `launchd` 定时运行
- 输出重定向到文件
- 单账号运行
- `CHECKIN_CONCURRENCY=1`

因此，在 `launchd` 日志中看不到进度条是正常行为。

## 账号管理

添加或重新登录：

```bash
checkin-agentrouter add main
```

查看状态：

```bash
checkin-agentrouter list
```

删除账号配置和本地数据：

```bash
checkin-agentrouter delete main
```

`list` 中的状态含义：

| 状态 | 含义 |
| --- | --- |
| `valid` | 最近一次绑定或授权成功 |
| `verification_required` | 运行 `checkin-agentrouter add <name>`，在已有账号的窗口中完成 GitHub 要求的验证 |
| `expired` | GitHub 登录已失效，需要重新执行 `add` |
| `saved` | 本地账号数据存在 |
| `configured` | 账号名称已写入 `.env` |

网络错误、WAF 失败、HTTP 429 或 OAuth 临时失败不会把账号标记为 `expired`。重新登录成功后会自动恢复为 `valid`。

## 环境变量

常用配置：

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `AGENTROUTER_ACCOUNTS` | 无 | AgentRouter 账号名称数组 |
| `FEISHU_WEBHOOK` | 无 | 飞书机器人 Webhook |
| `CHECKIN_PROXY_URL` | 无 | AgentRouter 和 GitHub OAuth 使用的 HTTP 代理 |
| `PROVIDERS` | 内置配置 | AgentRouter 地址和代理开关 |
| `CHECKIN_CONCURRENCY` | `3` | 同时执行的账号数 |
| `CHECKIN_OAUTH_CONCURRENCY` | `2` | 同时执行的 GitHub OAuth 数 |
| `ALWAYS_NOTIFY` | `false` | 每次运行都发送通知 |
| `DEBUG_MODE` | `false` | 输出详细日志并保存调试截图 |

AgentRouter 推荐明确配置代理地址和 Provider 开关：

```dotenv
CHECKIN_PROXY_URL=http://127.0.0.1:7890
PROVIDERS={"agentrouter":{"domain":"https://agentrouter.org","use_proxy":true}}
```

签到脚本读取的是本地代理地址 `CHECKIN_PROXY_URL`，不读取代理订阅链接。

## 飞书通知

配置 Webhook：

```dotenv
FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/replace-with-your-token
```

通知示例：

```text
每日签到成功
时间: 2026-11-11 12:12:14
结果: 2/2

余额：
✅ main    $56.80  （本次签到+25）
✅ backup  $75.20  （本次签到+0）
```

默认在以下情况发送通知：

- 有账号签到失败或未查到实时余额
- 当前余额相对上次运行记录发生变化
- 首次运行尚无余额记录

飞书每个账号一行，显示账号、签到后的余额和本次奖励。确认零奖励时显示 `+0`，金额尚未确认时显示“本次奖励待核实”。终端显示可用的历史读数和飞书发送状态。设置 `ALWAYS_NOTIFY=true` 后每次运行都会通知。

## macOS 定时任务

仓库提供 `launchd` 模板，默认每天 10:00 执行：

```text
launchd/com.checkin.agentrouter.plist
```

`launchd` 只启动签到脚本，不会自动启动 Clash、Mihomo 等代理程序。定时执行时必须保证 `CHECKIN_PROXY_URL` 对应的本地代理仍在运行，否则 GitHub OAuth 和 AgentRouter 请求会失败。

先确认 `checkin-agentrouter` 短命令可以正常运行，然后安装任务：

```bash
mkdir -p ~/Library/Logs/checkin-agentrouter
sed -e "s#__HOME__#$HOME#g" \
  -e "s#__REPO_DIR__#$(pwd)#g" \
  launchd/com.checkin.agentrouter.plist > ~/Library/LaunchAgents/com.checkin.agentrouter.plist
plutil -lint ~/Library/LaunchAgents/com.checkin.agentrouter.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.checkin.agentrouter.plist
```

查看任务：

```bash
launchctl list | rg com.checkin.agentrouter
```

日志位置：

```text
~/Library/Logs/checkin-agentrouter/stdout.log
~/Library/Logs/checkin-agentrouter/stderr.log
```

完整安装和卸载说明见 [`launchd/README.md`](launchd/README.md)。

## 常见问题

### `list` 显示 `expired`

GitHub 登录已经失效。重新添加同名账号：

```bash
checkin-agentrouter add <name>
```

### 显示签到成功，但余额获取失败

签到自动调用与 `checkin-agentrouter balance [名称]` 相同的钱包和流水查询。脚本可以用上次确认的钱包余额，加上此后官网流水中的签到入账、减去消费，得到当前余额。只有在没有起始余额、流水不全、遇到无法核实的调整或发生网络错误时，才可能只显示上次余额和核实时间。

飞书和终端都按本次新增的签到流水显示奖励，金额保留官网精度。消费只会把余额转为已用额度，所以核对钱包时比较两者之和。若没有新增签到流水，补查后只有在同一账号的实时钱包总额度确实未变、且本次流水完整且无其他调整时才显示 `+0`。若只能看到旧流水、发生了无法归因的额度变化，或同时出现多笔无法区分的签到，显示“本次奖励待核实”。单独运行 `balance` 只查询余额和已用额度。

需要只在终端查看完整签到结果时，运行 `checkin-agentrouter --no-notify`。

### OAuth 很慢或容易失败

先保持默认并发：

```dotenv
CHECKIN_CONCURRENCY=3
CHECKIN_OAUTH_CONCURRENCY=2
```

同一 IP 下继续增加 OAuth 并发通常不会更快。检查代理是否稳定，并使用 `DEBUG_MODE=true` 查看详细阶段日志。

### 定时日志里没有进度条

这是预期行为。动态进度条只在交互 TTY 中启用，`launchd` 和重定向日志使用逐行输出，避免日志中出现重复刷新字符。

### 签到时 Dock 轻微跳动

macOS 可能在无窗口 Chromium 启动时短暂显示它的 Dock 图标。自动签到现在会使用标记为后台应用的浏览器副本，避免这个启动动画。副本首次运行时创建，缓存在 `~/Library/Caches/checkin-agentrouter/browsers/`，后续直接复用，浏览器内核更新后自动重新生成。

`add` 添加账号时仍打开正常浏览器窗口。设置 `CHECKIN_HEADLESS=false` 或自行指定 `CLOAKBROWSER_BINARY_PATH` 时，使用你指定的启动方式。如果后台副本准备失败，脚本会输出警告并使用原浏览器继续签到。

### CloakBrowser 提示有新版本

拉取仓库更新后，同步锁定的依赖并检查浏览器运行时：

```bash
git pull --ff-only
uv sync --locked --dev
uv run python -m cloakbrowser install
uv run python -m cloakbrowser info
```

如果要自行升级 CloakBrowser Python 包，可以执行 `uv sync --upgrade-package cloakbrowser --dev`，然后重新执行上面的 `install` 和 `info` 命令。该操作会更新 `uv.lock`。

Python 包版本和 Chromium 内核版本是两回事。CloakBrowser 0.6.5 在未配置许可证的 macOS 上仍使用 Chromium 145。提示中的 Pro 新内核需要单独登录或配置许可证，升级 Python 包不会自动启用，Pro 提示也不代表依赖更新失败。

## 本地状态和安全

以下内容包含登录态或本机状态，不应提交到 Git：

- `.env`
- `.env.*`
- `.browser_profiles/`
- `last_sessions.json`
- `balance_hash.txt`
- `balance_history.sqlite3`（按官网和账号身份记录最近一次确认的余额与时间）
- `checkin_screenshots/`
- `.venv/`
- coverage 和缓存目录

仓库是公开的，提交前确认没有包含登录信息、飞书 Webhook 或代理配置。

## 开发和测试

```bash
uv sync --dev
uv run ruff check .
uv run pytest -q
```

测试覆盖账号并发、OAuth 并发、余额查询优先级、账号状态、进度输出和通知格式。

## 第三方来源

本地版基于 [`millylee/anyrouter-check-in`](https://github.com/millylee/anyrouter-check-in) 修改。

原项目版权和许可证声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

### 浏览器版本兼容

当前锁定 CloakBrowser 0.6.5，并限制在 0.7 以下。0.7.0 开始要求许可证，不适合直接替换当前无需许可证的多账号后台服务。升级前需单独验证许可证和并发限制。
