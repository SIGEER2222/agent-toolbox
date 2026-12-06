# web-chat-lane — ChatGPT/Claude 网页版问答（Tabbit 登录态，无 API key）

## 概述

用 `tabbit-cli` 往正在运行的 **Tabbit Browser** 标签页注入 Playwright，驱动 `chatgpt.com` / `claude.ai` 网页版完成「发问题 → 等回答 → 读最后一条回复」。不需要 API key，吃浏览器里已有的登录态；本质是「人看到的同一个页面」，所以网页改版、登录墙、Cloudflare 会直接表现为失败或 `no-composer`。

适合：研究/判读类任务要临时问一个网页模型；不适合高并发推理池或证据级取证。

## 环境前提

- OS：Windows（已装 Tabbit Browser；WSL/Git Bash 经 interop 调 Windows 侧 CLI 亦可）
- 依赖：
  - `tabbit-cli.exe`：默认 `%LOCALAPPDATA%\Tabbit\LocalAgent\bin\tabbit-cli.exe`，可用 `TABBIT_CLI` 覆盖
  - Python ≥3.10（本机实测 3.13.5）
  - Tabbit Browser profile 已登录 `chatgpt.com` / `claude.ai`，且本机代理能出墙
- 可选：nofocus 防抢焦点 guard。公开副本不猜本机路径，设 `NOFOCUS_PY` 或 `WEBCHAT_NOFOCUS` 指向 guard 脚本才启用；`NOFOCUS_OFF=1` 可临时关闭。

## 操作步骤

设 `CLI` = tabbit launcher 路径；脚本目录为本 runbook 的 `scripts/`。

### 1. 健康检查

```powershell
python scripts/webchat.py status
```

预期输出：JSON 里 `chatgpt.composer=true`、`claude.ai composer=true`（或至少目标站为 true）。`status` 会真实打开两站首页并探测输入框。

### 2. 另起新会话提问

```powershell
python scripts/webchat.py ask chatgpt --prompt-file q.txt --json --timeout 180
```

预期输出：`{"ok":true,"site":"chatgpt","answer":"...","how":"dom|text","waitedMs":...}`。默认不 `--keep` 时会导航到站点新会话页。

### 3. 当前会话追问 / 只读

```powershell
python scripts/webchat.py ask chatgpt --prompt-file q2.txt --keep --json
python scripts/webchat.py read chatgpt
```

`--keep` 不导航 `new`，在当前标签页会话里继续追问。`read` 不发送，只抽取最后一条 assistant 回复。

### 4. 中文与长等待

- 中文问题一律写 UTF-8 文件走 `--prompt-file`；命令行内联中文会被 Windows cp936 打花，tabbit stdin 也按系统码页解码（脚本已把注入 JS 转 `\uXXXX` 兜底，但 prompt 本身仍建议走文件）。
- `--timeout` 默认 180s；内部把等待拆成 ≤150s 的 tabbit `--timeout-ms` 切片，单次 CLI 不会被 60–180s 硬限掐死。
- 退出码：`0` 拿到回答；`2` 未登录/无输入框/发送失败；`3` 超时（`partial` 有半截）；`4` 锁被占；`read` 无回复返回 `5`。
- `.webchat.lock` 单飞锁（脚本同目录），900s 视为过期；并发被挡时可确认旧进程已死后 `--force` 或删锁。

## 验证方法

| 环节 | 命令 | 期望（2026-12-06 本机实测） |
|---|---|---|
| 站点登录态 | `python scripts/webchat.py status` | chatgpt `composer=true`；claude 当时停在 Cloudflare `Just a moment...`，`composer=false` |
| ChatGPT 端到端 | `ask chatgpt --prompt-file q2.txt --keep --json --timeout 180` | `ok:true`，`answer:"WEBCHAT_OK2_20261206"`，`how:"text"`，`waitedMs:10047` |
| 只读回读 | `python scripts/webchat.py read chatgpt` | stdout 为同一 token `WEBCHAT_OK2_20261206` |
| 语法 | `python -m py_compile scripts/webchat.py` | exit 0，无输出 |

## 已知坑

| 现象 | 原因 | 解法 |
|---|---|---|
| `BROWSER_RUNTIME_UNAVAILABLE` / tabbit-cli 超时 | Tabbit Runtime 未就绪或浏览器未完整启动 | 重启一次 Tabbit Browser 主程序/打开一个标签页；不要自己拉起 Runtime Service、不要读 `endpoint.json` `[实测 2026-12-06]` |
| `no-composer` 但页面能开 | ChatGPT DOM 改版：旧 `textarea[name=prompt]`/contenteditable 选择器失效 | 当前输入框是 ProseMirror `div[contenteditable][role=textbox]` / `textarea#pending-home-input`；发送优先点「发送/Send」按钮，Enter 只兜底 `[实测 2026-12-06]` |
| 发出去但 `read` 还是旧答案 | 抽取分 `dom`/`text` 两层，免费/国内壳只渲染「你说：/ChatGPT 说：」纯文本 | 看 `--json` 的 `how`；完成判据 = 无 stop + 无 generating/status + 文本连续稳定 `[实测]` |
| 中文 prompt 变乱码 | cp936 控制台/管道编码 | `--prompt-file` 用 UTF-8 文件；注入 JS 已 `\uXXXX` 转义 `[实测]` |
| 并发互相抢标签/锁 exit 4 | 浏览器单实例 + `.webchat.lock` 单飞 | 串行使用；确认旧进程已死再 `--force` `[实测]` |
| claude.ai `Just a moment...` | Cloudflare/未登录 | 在 Tabbit Browser 手工登录/过验证一次，再 `status`/`ask claude`；selector 是按公开 DOM 猜的，首次跑要校 `how`/`partial` `[实测 2026-12-06]` |
| 想当高并发推理池 | 每问 20–60s、串行、网页改版即失效 | 改走 API/中转站；本 lane 只做一次性网页判读位 `[需验证]` |

## 文件清单

| 文件 | 用途 |
|---|---|
| scripts/webchat.py | 脱敏可移植副本：`ask/read/status` CLI；`TABBIT_CLI` 定位 launcher，`NOFOCUS_PY`/`WEBCHAT_NOFOCUS` 启用防抢焦点 guard（不设则裸跑） |

> 本机已验证的完整实现还带「自动探测同级 nofocus」逻辑，位于工作区 `deliverables/web-chat-lane/webchat.py`；本目录脚本为公开副本，防抢焦点需显式给 `NOFOCUS_PY`。
