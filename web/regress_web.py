#!/usr/bin/env python3
"""网页版全关卡回归：每一关都通过网页接口走一遍，确认能拿到满分。

与 tools/regress.sh（命令行版）并列，两者用的是同一套引擎，
所以这里能过，说明网页上每一关都是真的能通的。

跑法：
    python3 tools/regress.sh          # 先起网页版服务
    python3 web/regress_web.py       # 再跑这个
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("K8S_QUEST_URL") or "http://127.0.0.1:8770"
# 关卡列表从服务端取，不写死——
# 否则每加一关都要改脚本，漏改就会"新关卡没被测到"，
# 而这恰恰是最容易出事的地方。
LEVELS: List[str] = []

PASSED = 0
FAILED = 0


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def post(path, body):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def main() -> int:
    global PASSED, FAILED
    print("=" * 62)
    print("  网页版全关卡回归")
    print("=" * 62)

    try:
        levels = get("/api/levels")["levels"]
    except (urllib.error.URLError, OSError) as exc:
        print("连不上服务：%s" % exc)
        print("先在另一个终端跑： python3 web/server.py")
        return 2

    print("服务上有 %d 关\n" % len(levels))
    LEVELS.extend(lv["id"] for lv in levels)

    for lid in LEVELS:
        try:
            session = post("/api/session", {"level_id": lid, "probe": True})
            steps = 0
            wrong = 0
            while session.get("current"):
                cur = session["current"]
                steps += 1
                # 每次都选第一个候选：后端会判定对错，
                # 选错就换下一个，直到选到正确的为止。
                cmd = next((c for c in cur["choices"] if c.get("correct")), cur["choices"][0])["command"]
                tried = set()
                while True:
                    res = post("/api/action",
                               {"sid": session["sid"], "command": cmd})
                    session = res["state"]
                    if res.get("correct"):
                        break
                    wrong += 1
                    tried.add(cmd)
                    nxt = [c for c in cur["choices"]
                           if c["command"] not in tried]
                    if not nxt:
                        break
                    cmd = nxt[0]["command"]
                if res.get("finished"):
                    break
                if steps > 25:
                    break
            score = session.get("score", {})
            total = score.get("total", 0)
            mx = score.get("max", 100)
            ok = total >= mx and mx > 0
            print("  %-5s %-4s %3d/%-3d  步数 %d  走错 %d" % (
                lid, "PASS" if ok else "FAIL", total, mx, steps, wrong))
            if ok:
                PASSED += 1
            else:
                FAILED += 1
        except Exception as exc:
            print("  %-5s FAIL  异常：%s" % (lid, exc))
            FAILED += 1

    print("\n" + "-" * 62)
    print("通过 %d 关，失败 %d 关" % (PASSED, FAILED))
    print("=" * 62)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
