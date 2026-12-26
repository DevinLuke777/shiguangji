#!/usr/bin/env python3
"""常驻水印 worker 的轻量节流器。与日常入库队列互斥，重下与验收分开。"""
import fcntl
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

APP = Path('/vol1/1000/Docker/shiguangji')
MEDIA = Path(os.environ.get('MEDIA_ROOT', '/vol1/1000/Downloads/拾光集'))
STATE = Path(os.environ.get('WM_STATE_DIR', '/home/16675244747/.hermes/shiguangji-wmscan'))
REDOWN = STATE / 'redownload.json'
sys.path.insert(0, str(APP))


def run_once():
    with (MEDIA / '.queue.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        qpath = MEDIA / '_queue.json'
        if qpath.is_file():
            try:
                q = json.loads(qpath.read_text(encoding='utf-8'))
            except Exception:
                return
            if any(x.get('status') in ('pending', 'processing') for x in q):
                return
        if not REDOWN.is_file():
            return
        try:
            data = json.loads(REDOWN.read_text(encoding='utf-8'))
        except Exception:
            return
        # 每 30 分钟最多尝试一条，不替用户的主队列发送请求。
        if time.time() - data.get('last_worker', 0) < 1800:
            return
        data['last_worker'] = time.time()
        tmp = REDOWN.with_name('.redownload.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, REDOWN)
    import wm_recheck
    try:
        wm_recheck.one()
    except Exception:
        pass
    try:
        import wm_verify
        wm_verify.process(apply=True)
    except Exception:
        pass


if __name__ == '__main__':
    run_once()
