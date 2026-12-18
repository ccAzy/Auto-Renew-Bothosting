#!/usr/bin/env python3
"""读写调度状态：下次「真正尝试续期」的时间点。

为什么需要它：免费套餐 4 天一个周期，freeRenewalOpensAt 在到期前约 48h 打开。
如果每次 cron 触发都真的登录一遍，既浪费又把账号暴露在反复登录/风控里。
所以把「下次可续期的时间」存到仓库的 `state` 分支（就一个 renew-state.json）：

  每次 workflow 触发（每小时一次）先跑 `schedule.py due`：
    - 还没到 next_attempt_at → 退出码 1，workflow 直接结束，不装依赖、不登录、不开浏览器
    - 到了（或读不到状态）    → 退出码 0，才走完整流程：登录 → 读状态 → 续期 → 写回新时间

state JSON 字段：
  next_attempt_at  下次允许真正登录/续期的时间（epoch 秒）——门禁只看它
  opens_at         服务端 freeRenewalOpensAt
  due_at           服务端 freeRenewalDueAt
  tier / status    上次读到的状态
  result           waiting | renewed | failed | login_failed | not_free
  updated_at       写入时间

用法（workflow 里）：
  python3 scripts/schedule.py due
  python3 scripts/schedule.py show
  python3 scripts/schedule.py write --next-attempt-at 1797600000 \
      --opens-at 1797600000 --due-at 1797696000 --tier free --status active --result waiting

写 state 分支需要 contents: write（workflow 的 permissions 里已给）。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

STATE_BRANCH = "state"
STATE_FILE = "renew-state.json"

# next_attempt_at 是服务端时间换算的，客户端时钟差几秒可能刚好判成「还没到」，给点余量
GRACE_SECONDS = 60


def _git(*args, cwd=None, check=False, env=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check, env=env
    )


def _repo_root():
    r = _git("rev-parse", "--show-toplevel")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return os.getcwd()


def _show_state(root):
    return _git("show", f"origin/{STATE_BRANCH}:{STATE_FILE}", cwd=root)


def read_state(root=None):
    """读 state 分支里的 JSON；不存在/解析失败返回 None。

    actions/checkout 默认只拉当前 ref，所以本地可能没有 origin/state 引用；
    首次读不到就主动 fetch 一下这个分支（--depth=1）。
    """
    root = root or _repo_root()
    r = _show_state(root)
    if r.returncode != 0:
        _git("fetch", "--depth=1", "origin",
             f"{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}", cwd=root)
        r = _show_state(root)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return json.loads(r.stdout)
    except Exception:  # noqa: BLE001
        return None


def write_state(state, root=None):
    """把 JSON 写到 state 分支（单个 commit force-push，分支历史只有一条）。"""
    root = root or _repo_root()

    tmpdir = tempfile.mkdtemp(prefix="sch-")
    tmp_file = os.path.join(tmpdir, STATE_FILE)
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)

    try:
        # 用 plumbing 生成一个「只有 renew-state.json」的 commit，不碰工作区
        blob = _git("hash-object", "-w", tmp_file, cwd=root, check=True).stdout.strip()
        idx_env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmpdir, "index"))
        subprocess.run(["git", "read-tree", "--empty"], cwd=root,
                       capture_output=True, text=True, env=idx_env, check=True)
        subprocess.run(
            ["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{STATE_FILE}"],
            cwd=root, capture_output=True, text=True, env=idx_env, check=True,
        )
        tree = subprocess.run(["git", "write-tree"], cwd=root, capture_output=True,
                              text=True, env=idx_env, check=True).stdout.strip()
    finally:
        subprocess.run(["rm", "-rf", tmpdir], capture_output=True)

    bot_env = dict(
        os.environ,
        GIT_AUTHOR_NAME="github-actions[bot]",
        GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
        GIT_COMMITTER_NAME="github-actions[bot]",
        GIT_COMMITTER_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
    )
    commit = subprocess.run(
        ["git", "commit-tree", tree, "-m", "chore(state): update renew schedule"],
        cwd=root, capture_output=True, text=True, env=bot_env, check=True,
    ).stdout.strip()

    r = _git("push", "--force", "origin", f"{commit}:refs/heads/{STATE_BRANCH}", cwd=root)
    if r.returncode != 0:
        print(f"[state] 写入失败: {r.stderr.strip()[:300]}", file=sys.stderr)
        return False
    # 同步本地远端跟踪引用，否则同一轮里再读 state 会读到旧的
    _git("update-ref", f"refs/remotes/origin/{STATE_BRANCH}", commit, cwd=root)
    print(f"[state] 已写入 origin/{STATE_BRANCH}:{STATE_FILE} "
          f"next_attempt_at={state.get('next_attempt_at')}")
    return True


def cmd_due(args):
    """到点了 → 退出 0；还没到 → 退出 1。输出一行可读原因。"""
    st = read_state()
    if not st:
        print("no_state (无状态/首次运行，视为到点)")
        return 0
    nxt = st.get("next_attempt_at")
    if not isinstance(nxt, (int, float)):
        print("no_next_attempt (状态里没有 next_attempt_at，视为到点)")
        return 0
    now = time.time()
    if now + GRACE_SECONDS >= nxt:
        print(f"due now={int(now)} next_attempt_at={int(nxt)}")
        return 0
    left = int(nxt - now)
    print(f"not_due left={left}s ({left // 3600}h{left % 3600 // 60:02d}m) "
          f"next_attempt_at={int(nxt)} result={st.get('result')}")
    return 1


def cmd_show(args):
    st = read_state()
    print(json.dumps(st or {}, ensure_ascii=False, indent=1))
    return 0


def cmd_write(args):
    old = read_state() or {}
    st = dict(old)
    for key in ("next_attempt_at", "opens_at", "due_at"):
        val = getattr(args, key)
        if val is not None and str(val).strip() != "":
            st[key] = int(float(val))
    for key in ("tier", "status", "result"):
        val = getattr(args, key)
        if val is not None:
            st[key] = val
    st["updated_at"] = int(time.time())
    ok = write_state(st)
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("due")
    sub.add_parser("show")
    w = sub.add_parser("write")
    for key in ("next-attempt-at", "opens-at", "due-at", "tier", "status", "result"):
        w.add_argument(f"--{key}", dest=key.replace("-", "_"))

    args = p.parse_args()
    sys.exit({"due": cmd_due, "show": cmd_show, "write": cmd_write}[args.cmd](args))


if __name__ == "__main__":
    main()
