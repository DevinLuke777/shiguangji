#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拾光集：水印回扫命中条目 → 慢速批量重下原片替换（断点续跑，后台记录）

- 读 wm_rescan 状态文件里 hit=true 的 id
- 逐条调 fix_watermark.py --ids <id> --apply
- 每步慢速（--sleep 秒），避免小红书风控
- 结果只写后台文件（不写 DB 新字段、不动页面显示）：
    state:  {"done": {id: {"status": "applied|deleted|failed", "at": ..., "detail": ...}}}
- 源笔记已删除（404/不存在）→ 不改动已有文件，状态记 "deleted"
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SCAN_STATE = os.path.expanduser("~/.hermes/shiguangji-wmscan/wm_rescan_20261226.json")
FIX_STATE = os.path.expanduser("~/.hermes/shiguangji-wmscan/wm_fix_20261227.json")
LOG = os.path.expanduser("~/.hermes/shiguangji-wmscan/wm_fix_20261227.log")

DELETED_PAT = re.compile(r"(404|不存在|已删除|已失效|not\s*found|笔记.*删|无法访问|NO_MEDIA|无媒体|笔记不可见|违规|已下架)", re.I)


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_state(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return {"done": {}}


def save_state(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, path)


def classify(out):
    """返回 applied | deleted | failed"""
    if "✅ 已替换" in out:
        return "applied"
    if "仅支持视频条目" in out:
        return "image_skip"
    m = DELETED_PAT.search(out)
    if m:
        return "unavailable"
    return "failed"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sleep", type=float, default=20, help="每条之间的等待秒数")
    ap.add_argument("--limit", type=int, default=0, help="本次最多处理多少条（0=全部）")
    ap.add_argument("--until", default="", help="每天几点前停（如 06:00）")
    ap.add_argument("--ids", default="", help="只处理这些 id（逗号分隔）")
    ap.add_argument("--scan-state", default=SCAN_STATE)
    ap.add_argument("--state", default=FIX_STATE)
    a = ap.parse_args()

    scan = json.load(open(a.scan_state, encoding="utf-8"))["done"]
    hits = sorted((int(k) for k, v in scan.items() if v.get("hit") is True), reverse=True)  # 新的先跑
    if a.ids:
        hits = [int(x) for x in a.ids.split(",") if x.strip()]

    st = load_state(a.state)
    done = st.setdefault("done", {})

    env = dict(os.environ)
    env.setdefault("HTTPS_PROXY", "http://127.0.0.1:2080")
    env.setdefault("HTTP_PROXY", "http://127.0.0.1:2080")
    env.setdefault("MEDIA_ROOT", "/vol1/1000/Downloads/拾光集")
    env.setdefault("DB_PATH", "/vol1/1000/Docker/shiguangji/media_library.db")
    env.setdefault("PROXY_URL", "http://127.0.0.1:2080")
    env.setdefault("LITE_PARSER_URL", "http://127.0.0.1:8086")

    todo = [i for i in hits if str(i) not in done]
    log(f"总命中 {len(hits)}，已处理 {len(done)}，待处理 {len(todo)}")
    if a.limit:
        todo = todo[:a.limit]

    n = 0
    for iid in todo:
        if a.until and time.strftime("%H:%M") >= a.until:
            log("到达 --until 时间，停止")
            break
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, os.path.join(APP_DIR, "fix_watermark.py"),
                                "--ids", str(iid), "--apply"],
                               capture_output=True, cwd=APP_DIR, env=env, timeout=600)
            out = (r.stdout or b"").decode("utf-8", "ignore") + (r.stderr or b"").decode("utf-8", "ignore")
        except subprocess.TimeoutExpired:
            out = "TIMEOUT"
        except Exception as e:
            out = f"EXC {e}"
        status = classify(out)
        detail = " | ".join([x.strip() for x in out.splitlines() if x.strip()][:6])[:400]
        done[str(iid)] = {"status": status, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "elapsed": round(time.time() - t0, 1), "detail": detail}
        save_state(a.state, st)
        n += 1
        log(f"[{n}/{len(todo)}] id={iid} {status} ({time.time()-t0:.0f}s)")
        if n < len(todo):
            time.sleep(max(0, a.sleep))
    log("本轮结束")


if __name__ == "__main__":
    main()
