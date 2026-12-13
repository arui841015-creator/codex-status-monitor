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

BODY = """客户在 Windows 上装了程序，`workbuddy.db` 位置也确认过没问题，却一个任务、一个状态都收不到。

不是环境问题，是读取层有三条会让通道**彻底静默**的路径。三条都在本机复现出来了。

## 一、一个不认识的状态就能占满唯一的槽位（最隐蔽）

`max_tasks` 默认 1。旧代码先按时间取窗口、再看状态映射：

```python
window = rank_items(rows, limit, workbuddy_recency)   # 先取最新 1 个
for row in window:
    state = workbuddy_state(row["status"])
    if not state:
        continue                                      # 认识不了就跳过 —— 窗口已经空了
```

只要最新那个会话的状态不在映射表里（本机就有 `archived`），唯一的槽位被它占着，
**整条通道一条消息都不发，也不打一行日志**。表现就是：位置对、没报错、设备上什么都没有。

现在先剔除不认识的状态再排序，并且每个陌生状态只记一行「忽略状态「x」」，
下次换版出现新状态时能立刻看出来。

## 二、旧版库没有 `deleted_at` 列

`SELECT ... WHERE deleted_at IS NULL` 是写死的。客户的库如果是早期版本建的，
没有这一列，SQL 直接 `no such column: deleted_at`，每 2 秒刷一次
「Workbuddy 通道重试」，通道永久不可用。

现在按 `PRAGMA table_info` 的真实列拼 SELECT，缺哪列就少查哪列，
`deleted_at` 缺失时只是不再过滤已删除会话，不影响读取。

## 三、库被独占，或配置目录只读

Workbuddy 一直开着库，若它以独占方式加锁，或 profile 目录不允许创建 `-shm`
（WAL 库只读连接必须能建共享内存文件），只读连接直接失败，同样每 2 秒刷一条重试。

现在失败时自动把 `.db` 与 `-wal`/`-shm` 复制到临时目录读副本，读完即删。

## 顺带修掉两处会“挑错任务”的地方

- 窗口排序改为 **进行中 > 非练习场 > 最近活动**：设备只显示一行，
  跑着的任务必须抢到那一行，不能被刚点开的旧会话挤掉。
- 练习场（`is_playground`）会话只在同状态下才参与比较，不再顶掉真实任务。

## 新增「诊断 Workbuddy」按钮

Workbuddy 行右侧一键生成报告，写入：

```
%LOCALAPPDATA%\CodexStatusMonitor\workbuddy-diagnose.txt
```

报告内容：device_id 是否就绪、库路径/大小/WAL、能否打开、`sessions` 缺哪些列、
会话数与状态分布、未识别的状态、当前可发布任务、最新一条会话的活动时间
（一天以上没动就说明「位置对但不是活库」）、别处找到的 `workbuddy.db`、最近 15 行日志。

给客户装新版后点一下这个按钮，把文件发回来就能定位，不用再反复问现象。

## 验证

- 单测 47 项通过，新增：未知状态占位、旧 schema 无 `deleted_at`、独占锁回退快照、诊断报告四组
- 本机诊断输出：`会话数 109 / 状态分布 completed×101、working×1、archived×2 / 可发布 107 个 / 最新活动 0 分钟前`

## 说明

- 本版仅 Windows x64；macOS 仍停在 v2.2.0
- 升级：托盘退出旧版 → 新包覆盖 → 点「启动监听」
- 版本号已收敛到 `monitor_engine.APP_VERSION`，打包脚本从源码读取，包名与程序自报不会再不一致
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
            "name": f"{tag} · Workbuddy 通道静默修复与一键诊断",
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
