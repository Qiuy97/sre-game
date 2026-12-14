#!/usr/bin/env python3
"""审计用走读器：通过 web API 完整玩一关，输出叙事流供人工审读。

用法:
  python3 tools/playthrough_audit.py D02                 # 默认线上
  python3 tools/playthrough_audit.py D02 --base http://127.0.0.1:8770
  python3 tools/playthrough_audit.py L14 --wrong-first   # 第一步故意选错，看注解匹配
会话用 probe 模式（候选带 correct 标记，与回归工具同口径）。
只读审计：不写本地 state/progress，会话只存在于服务端内存。
"""
import argparse
import json
import sys
import urllib.request


def post(base, route, body):
    req = urllib.request.Request(base + route, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def get(base, route):
    with urllib.request.urlopen(base + route, timeout=30) as r:
        return json.loads(r.read().decode())


def fmt_out(out):
    if isinstance(out, dict):
        s = out.get("stdout") or ""
        if out.get("stderr"):
            s += "\n[stderr] " + out["stderr"]
        if out.get("code"):
            s += "\n[exit %s]" % out["code"]
        return s
    return str(out or "")


def show_step(step):
    print("\n### 步 %s [%s] %s" % (step.get("id"), step.get("kind"), step.get("title")))
    if step.get("description"):
        print("描述:", step["description"])
    if step.get("why"):
        print("why:", step["why"])
    if step.get("read"):
        print("read:", step["read"])
    if step.get("focus"):
        print("focus:", step["focus"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("level")
    ap.add_argument("--base", default="http://124.222.12.30:5001")
    ap.add_argument("--wrong-first", action="store_true")
    args = ap.parse_args()

    brief = get(args.base, "/api/level?id=" + args.level)
    print("=" * 70)
    print("关卡", args.level, ":", brief.get("title"))
    print("severity:", brief.get("severity"), " observation:", brief.get("observation"))
    inc = brief.get("incident") or {}
    if inc:
        print("--- 事故简报 ---")
        print(json.dumps(inc, ensure_ascii=False, indent=1)[:2500])

    st = post(args.base, "/api/session", {"level_id": args.level, "probe": True})
    sid = st["sid"]
    print("\n会话", sid, " 总步数", st.get("total_steps"))
    if st.get("initial_observation"):
        print("--- 初始现场 ---\n" + str(st["initial_observation"])[:2000])

    wrong_done = False
    guard = 0
    while guard < 40:
        guard += 1
        if st.get("finished"):
            break
        step = st.get("current")
        if not step:
            break
        show_step(step)
        choices = step.get("choices", [])
        correct = [c for c in choices if c.get("correct")]
        if args.wrong_first and not wrong_done and step.get("kind") != "decision":
            wrong = [c for c in choices if not c.get("correct")]
            if wrong:
                pick = wrong[0]
                wrong_done = True
                print(">>> 故意选错: %s" % pick["command"])
                res = post(args.base, "/api/run", {"sid": sid, "command": pick["command"]})
                print("--- 输出 ---\n" + fmt_out(res.get("output"))[:1500])
                print("--- read ---\n" + (res.get("read") or "(无)"))
                print("--- focus ---", res.get("focus") or "(无)")
                print("advanced:", res.get("advanced"))
                st = res.get("state", st)
                continue
        pick = correct[0] if correct else (choices[0] if choices else None)
        if not pick:
            break
        print(">>> 执行: %s" % pick["command"])
        res = post(args.base, "/api/run", {"sid": sid, "command": pick["command"]})
        print("--- 输出 ---\n" + fmt_out(res.get("output"))[:2500])
        if res.get("read"):
            print("--- read (step %s) ---\n%s" % (res.get("read_step"), res["read"]))
        if res.get("focus"):
            print("--- focus ---", res["focus"])
        print("advanced:", res.get("advanced"), " finished:", res.get("finished", False))
        st = res.get("state", st)
        if res.get("finished"):
            break

    fin = post(args.base, "/api/solve", {"sid": sid})
    print("\n=== 结算 ===")
    print(json.dumps(fin.get("score"), ensure_ascii=False, indent=1)[:1200])
    review = (fin.get("state") or {}).get("review")
    if review:
        print("=== 复盘 ===")
        print(json.dumps(review, ensure_ascii=False, indent=1)[:4000])


if __name__ == "__main__":
    main()