"""Create the v2.3.0 GitHub Release and upload its assets (api-only path).

Same reason as gh_push_via_api: github.com is blocked, api.github.com and
uploads.github.com are not.

Usage: python tools/gh_release.py --tag v2.3.0 [--draft]
"""

from __future__ import annotations

import json
import mimetypes
import os
import subprocess
import sys
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
OWNER = "arui841015-creator"
REPO = "codex-status-monitor"

BODY = """推送日志里从来读不到真实的工作状态。这次找到的不是一处 bug，而是三层叠加。

## 一、窗口兜底是「假成功」（根因）

调试端口没开时 CDP 失败，程序退到 UIA 读窗口。UIA 确实能拿到窗口标题，
于是程序认为「已读到，当前空闲」—— 但「工作」模式的正文画在 **WebView** 里，
控件树既没有计时器也没有停止控件，UIA 每一次都只能返回 `idle`。

结果就是：你在豆包跑任务，程序一直报空闲，设备端永远挂着上一次的 `COMPLETED`。
看起来像通道坏了，实际上是读瞎了还自以为读到了。

现在不再因为「窗口能读到」就放弃争取真通道：**只要端口没开且豆包在运行，
就自动以调试模式重启它**。实测 14 秒切到 `cdp`。

## 二、豆包自己重启会丢端口，程序不会自愈

豆包是单实例，调试参数只能在启动时带上。它每次更新、崩溃、或被重新打开
都会以普通模式回来，端口随之消失。旧版本只打一行「暂不可读」就永久沉默。

- 新增 `watch.doubao.auto_relaunch`，默认开启，界面有开关
- 连续失败 3 次即停止尝试并说明原因，不会反复关掉你正在用的豆包
- 每次尝试间隔 180 秒

## 三、标题和会话标识取到了 URL

没打开会话时 `document.title` 是 `doubao://doubao-chat/chat`，
被当成会话名后 `session` 变成 URL 字面量，发布出去就成了 `DB-DOUBAO:/`。

- `conversation_title` 拒绝任何形如位置的值
- `session_key` 在没有 conversation id 时归为 `main`，
  不再把「豆包」hash 成一串随页面加载漂移的假 id

## 另外

- **首次读通即发布一次**（含 idle）：此前空闲态一条消息都不发，
  设备端会一直挂着上次的状态，跟「读不到」完全无法区分
- 状态灯区分「调试端口」和「窗口读取（不可靠）」，
  后者明说只能报空闲、读不到执行中
- 新增 `tools/doubao_log_probe.py`：只读解析 `agent_infra` 明文日志，
  可还原工具调用时间线（排障用，未接入主流程）

## 验证

真机从「豆包普通模式」开始跑引擎：

```
00:22:50  豆包已读到（窗口读取），当前 空闲
00:22:50  豆包在运行但没开调试端口 19226，正在以调试模式重启它…
00:23:04  已用调试端口 19226 重启豆包
00:23:08  source=cdp        ← 通道真正可用
```

单测 41 项通过。

## 说明

- 本版仅 Windows x64；macOS 仍停在 v2.2.0
- 升级：托盘退出旧版 → 新包覆盖 → 点「启动监听」
- 若不想让程序重启豆包，取消勾选「没端口时自动重启」即可
"""


def token() -> str:
    payload = "protocol=https\nhost=github.com\n\n".encode()
    out = subprocess.run(
        ["git", "credential", "fill"], input=payload, capture_output=True, check=True
    ).stdout.decode()
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1]
    raise SystemExit("no stored GitHub credential")


def call(method: str, url: str, tok: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("Accept", "application/vnd.github+json")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else {}


def upload(url: str, tok: str, path: str) -> dict:
    with open(path, "rb") as handle:
        payload = handle.read()
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    tag = "v2.3.0"
    draft = "--draft" in sys.argv
    args = sys.argv[1:]
    if "--tag" in args:
        tag = args[args.index("--tag") + 1]
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    files = [
        os.path.join(root, "releases", "Windows", tag if tag.startswith("v") else f"v{tag}",
                     f"CodexStatusMonitor-{tag}-win64.zip"),
        os.path.join(root, "releases", "Source", tag,
                     f"codex-status-monitor-source-{tag}.zip"),
    ]
    missing = [f for f in files if not os.path.isfile(f)]
    if missing:
        raise SystemExit("missing asset: " + "; ".join(missing))

    tok = token()
    try:
        existing = call("GET", f"{API}/repos/{OWNER}/{REPO}/releases/tags/{tag}", tok)
        raise SystemExit(f"release {tag} already exists: {existing.get('html_url')}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise

    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=os.path.join(root, "codex-status-monitor"),
        capture_output=True, check=True,
    ).stdout.decode().strip()
    release = call(
        "POST",
        f"{API}/repos/{OWNER}/{REPO}/releases",
        tok,
        {
            "tag_name": tag,
            "target_commitish": commit,
            "name": f"{tag} · 窗口兜底假成功，修掉永远读不到状态",
            "body": BODY,
            "draft": draft,
            "prerelease": False,
        },
    )
    print(f"release={release['html_url']} id={release['id']}")

    for path in files:
        name = os.path.basename(path)
        size = os.path.getsize(path)
        asset = upload(
            f"{UPLOADS}/repos/{OWNER}/{REPO}/releases/{release['id']}/assets?name={name}",
            tok,
            path,
        )
        state = asset.get("state")
        print(f"  {name}: local={size} remote={asset.get('size')} state={state} "
              f"{'OK' if asset.get('size') == size and state == 'uploaded' else 'MISMATCH'}")
    return 0


if __name__ == "__main__":
    import urllib.error  # noqa: PLC0415 - only needed for the 404 probe

    raise SystemExit(main())
