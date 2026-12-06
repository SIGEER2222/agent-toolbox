#!/usr/bin/env python3
"""ChatGPT / Claude 网页版问答 lane：通过 tabbit-cli 驱动真实浏览器标签页。

用法：
  python webchat.py ask chatgpt "问题文本" [--timeout 180] [--json]
  python webchat.py ask claude --prompt-file q.txt --keep
  python webchat.py read chatgpt          # 只取当前会话最后一条回复
  python webchat.py status                # 两个站点的可达性与登录态

前提：Tabbit Browser 的 profile 已登录 chatgpt.com / claude.ai，且本机代理能出墙。
浏览器只有一个实例，同一时间只允许一个问答在跑；并发调用被锁挡下（退出码 4）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

TASK_NAME = "Web Chat Bridge"
LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".webchat.lock")
LOCK_STALE_S = 900

SITES = {
    "chatgpt": {
        "home": "https://chatgpt.com/",
        "new": "https://chatgpt.com/",
        # ChatGPT 网页版有两套 DOM：标准版带 data-message-author-role，
        # 免费/国内壳只渲染「你说：/ChatGPT 说：」纯文本，抽取必须分层兜底。
        "assistant": ['[data-message-author-role="assistant"]',
                      '[data-testid="assistant-message"]',
                      "article"],
        "answerLabels": ["ChatGPT 说：", "ChatGPT:", "Assistant:"],
        "userLabels": ["你说：", "You:"],
        "busyRe": "正在生成|生成中|thinking|thought for",
    },
    "claude": {
        "home": "https://claude.ai/",
        "new": "https://claude.ai/new",
        "assistant": ['[data-testid="agent-message-response-content"]',
                      ".font-claude-message",
                      "article"],
        "answerLabels": ["Claude:", "Assistant:"],
        "userLabels": ["You:", "Human:"],
        "busyRe": "thinking|writing|generating",
    },
}

NOISE_LINES = [
    "跳转到内容", "升级订阅", "分享", "新聊天", "图像", "定时任务", "插件", "健康",
    "Codex", "探索", "项目", "没有项目", "最近", "资料库", "聊天", "工作", "需要升级",
    "最新一条回复", "思考", "回答已完成", "生成图像", "撰写或编辑", "搜索网页",
    "ChatGPT 是 AI，可能会犯错。请核实重要信息。",
]

COMPOSER_SEL = ('div[contenteditable="true"][role="textbox"], textarea[name="prompt"], '
                '#pending-home-input, textarea[aria-label*="ChatGPT"], '
                'textarea[aria-label*="Ask"], textarea[placeholder*="ChatGPT"]')
STOP_SEL = '[data-testid="stop-button"], button[aria-label*="Stop"], button[aria-label*="停止"]'
SEND_SEL = 'button[aria-label*="Send"], button[aria-label*="发送"], [data-testid="send-button"]'
# 纯文本兜底抽取时按正则丢掉的运营噪声（满意度追问等）
NOISE_RE = "对你有帮助吗|回复有帮助吗|这段对话|How was this response|How can we make|Rate this|请为本次"

JS_HELPERS = r"""
const assistantSel = %(assistant)s;
const answerLabels = %(answerLabels)s;
const userLabels = %(userLabels)s;
const noise = %(noise)s;
const noiseRe = new RegExp(%(noiseRe)s, 'i');
const busyRe = new RegExp(%(busyRe)s, 'i');
const stopSel = %(stopSel)s;
const composerSel = %(composerSel)s;
const sendSel = %(sendSel)s;

async function extractText() {
  for (const sel of assistantSel) {
    const nodes = page.locator(sel);
    const n = await nodes.count();
    if (n > 0) {
      const t = ((await nodes.nth(n - 1).innerText()) || '').trim();
      if (t) return {how: 'dom', text: t};
    }
  }
  const main = await page.evaluate(() => {
    const el = document.querySelector('main') || document.body;
    return (el.innerText || '').trim();
  });
  if (!main) return {how: 'none', text: ''};
  const lines = main.split('\n').map(l => l.trim()).filter(l => l && !noise.includes(l) && !noiseRe.test(l));
  let start = -1, label = '';
  for (let i = lines.length - 1; i >= 0; i--) {
    const hit = answerLabels.find(m => lines[i].includes(m));
    if (hit) { start = i; label = hit; break; }
  }
  if (start < 0) return {how: 'none', text: ''};
  let body = lines[start].split(label).slice(1).join(label).trim();
  for (let i = start + 1; i < lines.length; i++) {
    if (userLabels.some(m => lines[i].includes(m))) break;
    body += (body ? '\n' : '') + lines[i];
  }
  return {how: 'text', text: body.trim()};
}

async function isBusy() {
  const statusText = await page.evaluate(() =>
    [...document.querySelectorAll('[role="status"],[aria-live]')].map(e => e.innerText || '').join('|'));
  const stop = await page.locator(stopSel).count();
  return stop > 0 || busyRe.test(statusText);
}
"""

JS_SEND = JS_HELPERS + r"""
if (%(target)s) await page.goto(%(target)s, {waitUntil: 'domcontentloaded', timeout: 60000});
const composer = page.locator(composerSel).first();
try {
  await composer.waitFor({state: 'visible', timeout: 60000});
} catch (e) {
  return {ok: false, reason: 'no-composer', url: page.url(), title: await page.title()};
}
const prev = await extractText();
await composer.click({timeout: 15000});
await page.keyboard.press('Control+A');
await page.keyboard.press('Delete');
await page.keyboard.insertText(%(prompt)s);
const sendBtn = page.locator(sendSel).first();
try {
  await sendBtn.click({timeout: 5000});
} catch (e) {
  await page.keyboard.press('Enter');
}
return {ok: true, baseline: prev.text, url: page.url()};
"""

JS_WAIT = JS_HELPERS + r"""
const baseline = %(baseline)s;
const deadline = Date.now() + %(sliceMs)d;
let last = '', stableMs = 0, sawBusy = false, busy = true, how = null, text = '';
while (Date.now() < deadline) {
  await page.waitForTimeout(2000);
  busy = await isBusy();
  if (busy) sawBusy = true;
  const r = await extractText();
  how = r.how; text = r.text;
  if (!text || busy || text.trim() === baseline.trim()) { last = ''; stableMs = 0; continue; }
  if (text === last) {
    stableMs += 2000;
    if (stableMs >= (sawBusy ? 4000 : 6000)) {
      return {done: true, how, answer: text, url: page.url()};
    }
  } else { last = text; stableMs = 0; }
}
return {done: false, busy, sawBusy, how, partial: text.slice(0, 4000), url: page.url()};
"""

JS_READ = JS_HELPERS + r"""
const r = await extractText();
return {how: r.how, answer: r.text, url: page.url(), title: await page.title()};
"""

JS_STATUS = JS_HELPERS + r"""
await page.goto(%(home)s, {waitUntil: 'domcontentloaded', timeout: 45000});
await page.waitForTimeout(4000);
const composerCount = await page.locator(composerSel).count();
return {url: page.url(), title: await page.title(), composer: composerCount > 0,
        head: (await page.evaluate(() => (document.body.innerText || '').trim())).slice(0, 160)};
"""


def tabbit_bin() -> str:
    path = os.environ.get("TABBIT_CLI") or os.path.expandvars(
        r"%LOCALAPPDATA%\Tabbit\LocalAgent\bin\tabbit-cli.exe")
    if not os.path.exists(path):
        raise SystemExit("tabbit-cli 不存在：%s（用 TABBIT_CLI 覆盖路径）" % path)
    return path


# 自动化不得抢焦点：tabbit 驱动的是用户正在用的同一个浏览器实例，切标签/建分组会把前台抢走。
# 用 nofocus guard 包一层，被抢就在 40ms 内还回原前台窗口。公开副本不猜本机 nofocus 路径：
# 设 NOFOCUS_PY 或 WEBCHAT_NOFOCUS 指向你的 guard 脚本才启用；NOFOCUS_OFF=1 可临时关闭。
NOFOCUS = os.environ.get("NOFOCUS_PY") or os.environ.get("WEBCHAT_NOFOCUS") or ""


def _guard(cmd: list[str]) -> list[str]:
    if os.environ.get("NOFOCUS_OFF") or not NOFOCUS or not os.path.exists(NOFOCUS):
        return cmd
    return [sys.executable, NOFOCUS, "guard", "--watch-exe", "Tabbit Browser", "--"] + cmd


def render(template: str, site: str, **extra) -> str:
    """tabbit-cli 按系统码页(cp936)解码 stdin，非 ASCII 载荷必花 —— 全部转 \\uXXXX 送出。"""
    cfg = SITES[site]
    params = {
        "assistant": json.dumps(cfg["assistant"]),
        "answerLabels": json.dumps(cfg["answerLabels"]),
        "userLabels": json.dumps(cfg["userLabels"]),
        "noise": json.dumps(NOISE_LINES),
        "noiseRe": json.dumps(NOISE_RE),
        "busyRe": json.dumps(cfg["busyRe"]),
        "stopSel": json.dumps(STOP_SEL),
        "composerSel": json.dumps(COMPOSER_SEL),
        "sendSel": json.dumps(SEND_SEL),
        "home": json.dumps(cfg["home"]),
    }
    params.update(extra)
    js = template % params
    try:
        js.encode("ascii")
    except UnicodeEncodeError as e:
        raise SystemExit("注入的 JS 含非 ASCII 字符（tabbit 会按 cp936 解码成乱码）：%s" % e)
    return js


def run_js(js: str, request_id: str, timeout_s: int) -> dict:
    # tabbit 只接受 60_000..180_000 ms 的 --timeout-ms，长等待靠 python 侧分片轮询
    ms = min(180000, max(60000, timeout_s * 1000))
    cmd = [tabbit_bin(), "nodejs", "--task", TASK_NAME,
           "--request-id", request_id, "--timeout-ms", str(ms)]
    cmd = _guard(cmd)
    try:
        proc = subprocess.run(cmd, input=js.encode("utf-8"),
                              capture_output=True, timeout=ms / 1000 + 30)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "error": "tabbit-cli 进程超时 %ds" % (ms // 1000 + 30)}
    raw = proc.stdout.decode("utf-8", errors="replace")
    res: dict = {}
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                res = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if not res:
        res = {"status": "failed",
               "error": (raw or proc.stderr.decode("utf-8", "replace"))[-800:].strip()}
    # tabbit 把执行期异常放在 result.error，不在顶层
    result = res.get("result") or {}
    if res.get("status") != "succeeded" and not res.get("error"):
        res["error"] = result.get("error") or result.get("errorName") or "tabbit 调用失败"
    if res.get("status") != "succeeded":
        res["nextAction"] = result.get("nextAction")
    return res


def value_of(res: dict) -> dict:
    if res.get("status") != "succeeded":
        return {}
    return res.get("result", {}).get("value", {}) or {}


def acquire_lock(force: bool) -> None:
    if os.path.exists(LOCK_PATH):
        age = time.time() - os.path.getmtime(LOCK_PATH)
        if age > LOCK_STALE_S or force:
            os.remove(LOCK_PATH)
        else:
            print("另一个网页问答正占用浏览器（锁建于 %.0fs 前，pid=%s）；"
                  "确认它已死可加 --force 或删 %s"
                  % (age, open(LOCK_PATH, encoding="utf-8", errors="replace").read().strip(),
                     LOCK_PATH), file=sys.stderr)
            raise SystemExit(4)
    with open(LOCK_PATH, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def release_lock() -> None:
    if os.path.exists(LOCK_PATH):
        os.remove(LOCK_PATH)


def read_prompt(args) -> str:
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as f:
            return f.read().strip()
    if not args.text:
        raise SystemExit("缺问题：给位置参数或用 --prompt-file（中文走文件更稳）")
    return args.text.strip()


def cmd_ask(args) -> int:
    prompt = read_prompt(args)
    site_cfg = SITES[args.site]
    target = None if args.keep else site_cfg["new"]
    started = time.time()
    out = {"ok": False, "site": args.site, "answer": "", "url": None,
           "how": None, "reason": None, "partial": "", "error": None}
    acquire_lock(args.force)
    try:
        send = run_js(render(JS_SEND, args.site, target=json.dumps(target),
                             prompt=json.dumps(prompt)),
                      "send-%s-%d" % (args.site, int(started)), 150)
        v = value_of(send)
        out["url"] = v.get("url")
        if send.get("status") != "succeeded" or not v.get("ok"):
            out["error"] = send.get("error")
            out["reason"] = v.get("reason") or "send-failed"
            finish_ask(args, out, started)
            return 2
        baseline = v.get("baseline") or ""
        while True:
            left = args.timeout - (time.time() - started)
            if left <= 0:
                out["reason"] = "timeout"
                break
            slice_s = int(min(150, left))
            wait = run_js(render(JS_WAIT, args.site, baseline=json.dumps(baseline),
                                 sliceMs=slice_s * 1000),
                          "wait-%s-%d" % (args.site, int(time.time())), slice_s + 25)
            wv = value_of(wait)
            if wait.get("status") != "succeeded":
                out["error"] = wait.get("error")
                out["reason"] = "wait-failed"
                break
            if wv.get("done"):
                out.update(ok=True, how=wv.get("how"), answer=wv.get("answer"),
                           url=wv.get("url"))
                break
            out["url"] = wv.get("url") or out["url"]
            if not wv.get("sawBusy") and not (wv.get("partial") or ""):
                out["reason"] = "no-generation"
                out["partial"] = wv.get("partial") or ""
                break
            print("… 等待 %s 回答（已 %.0fs）" % (args.site, time.time() - started),
                  file=sys.stderr, flush=True)
    finally:
        release_lock()
    return finish_ask(args, out, started)


def finish_ask(args, out: dict, started: float) -> int:
    out["waitedMs"] = int((time.time() - started) * 1000)
    if out["reason"] == "no-composer":
        out["hint"] = ("输入框没出现，多半是没登录或网页改版：%s；"
                       "在 Tabbit Browser 里手工登录后重试" % out["url"])
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif out["ok"]:
        print(out["answer"])
    else:
        print(json.dumps(out, ensure_ascii=False), file=sys.stderr)
    if out["ok"]:
        return 0
    return 3 if out["reason"] in ("timeout", "wait-failed") else 2


def cmd_read(args) -> int:
    res = run_js(render(JS_READ, args.site), "read-%s-%d" % (args.site, int(time.time())), 60)
    v = value_of(res)
    if not v.get("answer"):
        print(json.dumps({"site": args.site, "error": res.get("error") or "页面上没有可抽取的回复",
                          "url": v.get("url")}, ensure_ascii=False), file=sys.stderr)
        return 5
    print(v["answer"])
    return 0


def cmd_status(args) -> int:
    report = {}
    acquire_lock(args.force)
    try:
        for site in SITES:
            res = run_js(render(JS_STATUS, site),
                         "status-%s-%d" % (site, int(time.time())), 90)
            v = value_of(res)
            report[site] = {"logged_in": bool(v.get("composer")), "url": v.get("url"),
                            "title": v.get("title"), "head": v.get("head"),
                            "error": res.get("error")}
    finally:
        release_lock()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(r["logged_in"] for r in report.values()) else 2


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="ChatGPT/Claude 网页版问答 lane（tabbit 驱动真实浏览器标签页）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ask = sub.add_parser("ask", help="发一个问题并等回答")
    ask.add_argument("site", choices=sorted(SITES))
    ask.add_argument("text", nargs="?", help="问题文本（中文建议改用 --prompt-file）")
    ask.add_argument("--prompt-file", help="UTF-8 文本文件路径")
    ask.add_argument("--timeout", type=int, default=180, help="等回答秒数，默认 180")
    ask.add_argument("--keep", action="store_true", help="在当前会话继续追问（默认另起新会话）")
    ask.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ask.add_argument("--force", action="store_true", help="抢占过期锁")
    ask.set_defaults(func=cmd_ask)

    rd = sub.add_parser("read", help="只读当前会话最后一条回复，不发消息")
    rd.add_argument("site", choices=sorted(SITES))
    rd.set_defaults(func=cmd_read)

    st = sub.add_parser("status", help="查两站点可达性与登录态")
    st.add_argument("--force", action="store_true", help="抢占过期锁")
    st.set_defaults(func=cmd_status)
    return ap


def main(argv=None) -> int:
    # 本机 console 码页是 cp936，脚本/agent 侧按 UTF-8 读，输出必须自己出 UTF-8
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
