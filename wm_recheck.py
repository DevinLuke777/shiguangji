#!/usr/bin/env python3
"""拾光集：疑似水印小红书视频，每日至多 10 条、两条间隔 30 分钟；先落隔离区，不碰旧件。"""
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

APP = Path('/vol1/1000/Docker/shiguangji')
MEDIA = Path(os.environ.get('MEDIA_ROOT', '/vol1/1000/Downloads/拾光集'))
DB = Path(os.environ.get('DB_PATH', str(APP / 'media_library.db')))
STATE = Path(os.environ.get('WM_STATE_DIR', '/home/16675244747/.hermes/shiguangji-wmscan'))
CANDIDATES = MEDIA / '.wm-recheck'
sys.path.insert(0, str(APP))
PY = '/usr/bin/python3'


def read(path):
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def probe(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                        'format=duration:stream=codec_type,codec_name,width,height,duration',
                        '-of', 'json', str(path)], capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise RuntimeError('视频探测失败')
    info = json.loads(r.stdout)
    duration = float(info.get('format', {}).get('duration') or 0)
    streams = info.get('streams') or []
    vs = [s for s in streams if s.get('codec_type') == 'video']
    aus = [s for s in streams if s.get('codec_type') == 'audio']
    if duration <= 0 or not vs:
        raise RuntimeError('候选没有可解码视频/时长')
    return {'duration': duration, 'video': vs[0], 'audio': bool(aus)}


def enqueue(ids, confirmed=False, no_wait=False):
    """只登记已经确认是小花的原条目；按来源 ID 去重；单次一条、每日至多 10 条。"""
    link = STATE / 'redownload.json'
    with (STATE / 'redownload-day.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read(link)
        data.setdefault('items', {})
        rows = data['items']
        started = 0
        for ident in ids:
            key = str(ident)
            if key in rows or int(ident) not in ids:
                continue
            with sqlite3.connect(DB, timeout=30) as conn:
                row = conn.execute("SELECT id,platform,local_path,original_url,wm_flag FROM items WHERE id=? AND platform='小红书'", (ident,)).fetchone()
                if not row or row[4] not in (('suspect', 'recheck') if confirmed else ('suspect', 'recheck')):
                    continue
            url = row[3]
            if not str(url).startswith('http'):
                continue
            src = MEDIA / row[2]
            if not src.is_dir():
                continue
            src_files = sorted(x for x in src.iterdir() if x.is_file() and x.suffix.lower() in ('.mp4','.mov','.m4v','.webm'))
            if not src_files:
                continue
            rows[key] = {'id': ident, 'local_path': row[2],
                         'original_url': url, 'time': time.time(),
                         'stage': 'pending', 'attempts': 0, 'no_wait': no_wait,
                         'expected_sha256': next(h for h in [sha(x) for x in src_files] if h)}
            with sqlite3.connect(DB, timeout=30) as conn:
                conn.execute("UPDATE items SET wm_flag='recheck' WHERE id=? AND wm_flag IN ('suspect','recheck')", (ident,))
        write(link, data)


def one():
    """每轮一条，无任何改写原媒体；每日最多 10 条，两条之间至少间隔 30 分钟。"""
    import re
    link = STATE / 'redownload.json'
    with (STATE / 'redownload-run.lock').open('a') as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        data = read(link)
        rows = data.get('items', {})
        days = data.get('days', {})
        today = date.today().isoformat()
        # 正常重下每日最多 10 条，两条间隔至少 30 分钟。
        # 用户明确点名的 no_wait 项仅跳过等待；不绕过每日上限。
        # 每次尝试（无论成败）都计数，避免失败后循环刷新接口。
        if days.get(today, 0) >= 10:
            return 0
        recent = max((it.get('last_try') or 0 for it in rows.values()), default=0)
        if not any(it.get('stage') == 'pending' and it.get('no_wait') for it in rows.values()):
            if recent and time.time() - recent < 30 * 60:
                return 0
        delayed = [it for it in rows.values() if it.get('stage') == 'pending']
        item = next((it for it in delayed if it.get('no_wait')), None) or (
            next((it for it in delayed), None))
        if not item:
            return 0
        ident = str(item['id'])
        d = CANDIDATES / ident
        if d.exists():
            item['stage'] = 'failed'
            item['error'] = '已有同名候选，停下等人工核对'
            write(link, data)
            return 1
        item['attempts'] = int(item.get('attempts', 0)) + 1
        item['last_try'] = time.time()
        days[today] = days.get(today, 0) + 1
        data['days'] = days
        write(link, data)
        d.mkdir(parents=True)
        try:
            # 与项目现有 xhs 下载器采用相同的短链展开，不在状态文件记 token。
            import download_worker as w
            real, nid, tok, typ = w.xhs_expand(item['original_url'])
            if not re.fullmatch(r'[0-9a-f]{24}', nid or ''):
                raise RuntimeError('来源未给有效笔记 ID')
            html, _ = w.xhs_get_page(real, nid, tok)
            note = w.xhs_note_state(html, nid)
            if not note or (note.get('noteId') or '') != nid:
                raise RuntimeError('页面与目标笔记 ID 不一致')
            if (note.get('type') or '').lower() != 'video':
                raise RuntimeError('目标笔记不是视频')
            streams = w.xhs_stream_urls(html, nid)
            if not streams:
                raise RuntimeError('页面未提供目标视频流')
            last_error = ''
            for vurl, tag in streams:
                try:
                    req = __import__('urllib.request', fromlist=['Request']).Request(vurl, headers={
                        'User-Agent': w.UA_I, 'Referer': 'https://www.xiaohongshu.com/'})
                    blob = w._OPENER.open(req, timeout=180).read()
                    if len(blob) < 200 * 1024:
                        raise RuntimeError(f'文件过小（{len(blob)} 字节）')
                    candidate = d / 'candidate.mp4'
                    candidate.write_bytes(blob)
                    meta = probe(candidate)
                    item.update({'stage': 'candidate_ready', 'nid': nid,
                                 'candidate': str(candidate), 'candidate_sha256': sha(candidate),
                                 'candidate_duration': meta['duration'],
                                 'stream_tag': tag, 'finished': time.time()})
                    break
                except Exception as e:
                    last_error = str(e)
            else:
                raise RuntimeError(last_error or '视频流获取失败')
        except Exception as e:
            item.update({'stage': 'failed', 'error': f'{type(e).__name__}: {str(e)[:160]}',
                         'finished': time.time()})
        write(link, data)
        return 1


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == '--enqueue':
        enqueue([int(x) for x in sys.argv[2:]])
    elif len(sys.argv) >= 3 and sys.argv[1] == '--approved':
        enqueue([int(x) for x in sys.argv[2:]], no_wait=True)
    elif len(sys.argv) >= 2 and sys.argv[1] == '--run':
        one()
    else:
        from wm_worker import run_once
        run_once()


if __name__ == '__main__':
    main()
