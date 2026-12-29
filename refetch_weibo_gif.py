#!/usr/bin/env python3
"""重下微博图片，按文件头保留动图。用法 python3 refetch_weibo_gif.py <item_id> [...]

使用与 worker 相同的 MEDIA_ROOT、DB_PATH。每张新图校验通过后才备份并替换旧图。
"""
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

from config import MEDIA_ROOT, DB_PATH
from weibo_parse import parse, fetch_image

BACKUP = os.environ.get('WEIBO_GIF_BACKUP') or os.path.join(MEDIA_ROOT, '.weibo-jpg-backup')


def refetch(item_id, title, url, rel):
    base = (Path(MEDIA_ROOT) / rel).resolve()
    if not base.is_relative_to(Path(MEDIA_ROOT).resolve()) or not base.is_dir():
        raise ValueError('媒体目录不存在或越界')
    images = parse(url)['images']
    print(f'[{item_id}] 共 {len(images)} 张')
    backup = None
    for idx, image in enumerate(images, 1):
        blob, ext = fetch_image(image)
        if not blob:
            print(f'  第 {idx} 张下载失败，保留原图')
            continue
        # 同名目录可能有 _2 后缀，优先沿用原文件名，避免断开实况配对。
        matches = [p for p in base.iterdir() if p.is_file() and not p.is_symlink()
                   and re.search(rf'_{idx}\.(?:jpe?g|gif|png|webp)$', p.name, re.I)]
        if len(matches) > 1:
            print(f'  第 {idx} 张有多份本地文件，跳过')
            continue
        old = matches[0] if matches else None
        stem = old.stem if old else f'{Path(title or "微博").name}_{idx}'
        dst = base / (stem + ext)
        if old:
            if not backup:
                os.makedirs(BACKUP, exist_ok=True)
                backup = Path(tempfile.mkdtemp(prefix=f'{item_id}_', dir=BACKUP))
            shutil.copy2(old, backup / old.name)
        with tempfile.NamedTemporaryFile(dir=base, delete=False) as tmp:
            tmp.write(blob)
        os.chmod(tmp.name, 0o644)
        os.replace(tmp.name, dst)
        if old and old != dst:
            old.unlink()
        print(f'  {dst.name} {len(blob)} B')


def main():
    with sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=ro', uri=True) as con:
        for item_id in map(int, sys.argv[1:]):
            row = con.execute('SELECT title,original_url,local_path FROM items WHERE id=? AND platform=?',
                              (item_id, '微博')).fetchone()
            if not row:
                print(f'[{item_id}] 无此微博条目')
                continue
            try:
                refetch(item_id, *row)
            except Exception as exc:
                print(f'[{item_id}] 重抓失败 {type(exc).__name__}')


if __name__ == '__main__':
    main()
