#!/usr/bin/env python3
"""对独立候选逐条核验，安全时用原路径替换；失败保留旧件与旧标记。"""
import argparse
import hashlib
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

APP = Path('/vol1/1000/Docker/shiguangji')
MEDIA = Path('/vol1/1000/Downloads/拾光集')
DB = Path('/vol1/1000/Docker/shiguangji/media_library.db')
STATE = Path('/home/16675244747/.hermes/shiguangji-wmscan')
CAND = MEDIA / '.wm-recheck'
BACKUP = MEDIA / '.wm-backup'
sys.path.insert(0, str(APP))


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def probe(path):
    import json as j
    p = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                        'format=duration:stream=codec_type,codec_name,width,height,duration',
                        '-of', 'json', str(path)], capture_output=True, text=True, timeout=30)
    return j.loads(p.stdout) if p.returncode == 0 else {}


def frames(path, duration, n=8):
    import numpy as np
    from PIL import Image
    from wm_detect import _frame, _found_badge
    out = []
    for index in range(n):
        p = _frame(str(path), round(max(0.25, duration * (index + .5) / n), 2))
        if p is None:
            raise RuntimeError('候选画面无法解码')
        out.append(bool(_found_badge(p)))
    return out


def media(path):
    return sorted(x for x in path.iterdir() if x.is_file() and not x.name.startswith('.')
                  and '_thumb' not in x.name.lower() and x.suffix.lower() in ('.mp4', '.mov', '.m4v', '.webm'))


def verify_one(item):
    ident = int(item['id'])
    with sqlite3.connect(DB) as c:
        row = c.execute('SELECT local_path,original_url,wm_flag FROM items WHERE id=? AND platform=?', (ident, '小红书')).fetchone()
    if not row or row[2] not in ('recheck', 'suspect') or row[0] != item['local_path']:
        raise RuntimeError('旧记录状态不匹配')
    old_dir = MEDIA / row[0]
    old_files = media(old_dir)
    candidate = CAND / str(ident) / 'candidate.mp4'
    if len(old_files) != 1 or not candidate.is_file():
        raise RuntimeError('条目有多个媒体或候选不唯一')
    old = old_files[0]
    if digest(old) != item.get('expected_sha256'):
        raise RuntimeError('原件已改变；不自动覆盖')
    if digest(candidate) != item.get('candidate_sha256'):
        raise RuntimeError('候选回读哈希不符')
    a, b = probe(old), probe(candidate)
    av = [x for x in a.get('streams', []) if x.get('codec_type') == 'video']
    bv = [x for x in b.get('streams', []) if x.get('codec_type') == 'video']
    ad, bd = float(a.get('format', {}).get('duration') or 0), float(b.get('format', {}).get('duration') or 0)
    if not av or not bv or ad <= 0 or bd <= 0:
        raise RuntimeError('哈希前后有误：无法读取时长或视频')
    if abs(ad - bd) > max(1.5, ad * .015):
        raise RuntimeError(f'时长不一致：{ad:.2f} / {bd:.2f}')
    # 依据真实原视频源流；不要只看 URL 字面（CDC 可能重定向改路径）。
    if item.get('stream_tag') == '259':
        raise RuntimeError('候选来源是 259 水印流')
    if (av[0].get('width'), av[0].get('height')) != (bv[0].get('width'), bv[0].get('height')):
        raise RuntimeError('候选与原件画幅不同，保留旧件待人工复核')
    old_hits = frames(old, ad)
    new_hits = frames(candidate, bd)
    if any(new_hits):
        raise RuntimeError('新候选仍命中形状；保留旧件和疑似标记')
    if not any(old_hits):
        raise RuntimeError('原件已不再命中；需人工复核，不自动重下')
    return old, candidate, {'old_frames': old_hits, 'new_frames': new_hits,
                            'old_duration': ad, 'new_duration': bd,
                            'old_resolution': (av[0].get('width'), av[0].get('height')),
                            'new_resolution': (bv[0].get('width'), bv[0].get('height')),
                            'candidate_stream_tag': item.get('stream_tag', '')}


def backup(old, ident):
    d = BACKUP / str(ident)
    if d.exists():
        raise RuntimeError('已有备份，拒覆盖')
    d.mkdir(parents=True)
    h = digest(old)
    b = d / old.name
    # copyfile 而非 copy2；保证原备份与原文件一致且原 mtime 不必依赖。
    shutil.copyfile(old, b)
    if digest(b) != h:
        raise RuntimeError('备份校验失败')
    return b


def replace(old, ident):
    b = backup(old, ident)
    tmp = old.with_name('.' + old.name + '.wm-next')
    shutil.copyfile(CAND / str(ident) / 'candidate.mp4', tmp)
    os.replace(tmp, old)
    with sqlite3.connect(DB, timeout=30) as c:
        c.execute("UPDATE items SET wm_flag='' WHERE id=? AND wm_flag IN ('recheck','suspect')", (ident,))
    try:
        subprocess.run(['/usr/bin/python3', str(APP / 'gen_thumbs.py')],
                       capture_output=True, timeout=30)
    except Exception:
        pass
    return b


def process(apply=False, ids=()):
    path = STATE / 'redownload.json'
    with (STATE / 'verify.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        for item in data.get('items', {}).values():
            if item.get('stage') != 'candidate_ready' or (ids and int(item['id']) not in ids):
                continue
            try:
                old, cand, stats = verify_one(item)
                item['verify'] = stats
                if apply:
                    b = replace(old, int(item['id']))
                    item.update({'stage': 'done', 'backup': str(b), 'replaced_at': time.time(),
                                 'result': 'replaced'})
                else:
                    item['result'] = 'verified'
            except Exception as e:
                item['error'] = f'{type(e).__name__}: {e}'
                item['result'] = 'failed'
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--id', type=int, action='append', default=[])
    args = ap.parse_args()
    process(apply=args.apply, ids=args.id)


if __name__ == '__main__':
    main()
