#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拾光集 · 水印检测（形状识别版，不依赖 OCR）

原理：小红书水印是「白底圆角药丸 + 深色『小红书』字」的固定徽标，
      会在画面底部（右下）与顶部（左上）之间随时间切换。
      在画面顶部 30% 与底部 30% 条带里找满足以下条件的近白连通块：
        · 宽高比 1.55–4.5（药丸形）
        · 尺寸随分辨率成比例（宽度占画幅 3.5%–16%）
        · 药丸填充率 0.55–0.98
        · 位于左 32% 或右 32% 区域（排除居中字幕白框）
        · 内部有 8%–45% 的深色像素（字）
      多帧采样命中即判定带水印，避免背景白块误报。

对外函数：
  detect(path, is_video=True) -> bool
"""
import os
import subprocess
import tempfile

try:
    import numpy as np
    from PIL import Image
except ImportError:
    np = None
    Image = None

BAND_FRAC = 0.30         # 顶部与底部各扫描 30%
BAND_TOP = 0.70          # 底部条带起点
WHITE_MIN = 185          # 近白阈值
SAT_MAX = 34             # 近白要求低饱和
DARK_MAX = 120           # 字色阈值
SAMPLE_FRACTIONS = (0.08, 0.25, 0.42, 0.58, 0.75, 0.92)


def _frame(path, ss):
    t = tempfile.NamedTemporaryFile(suffix=".png", delete=False).name
    try:
        r = subprocess.run(["ffmpeg", "-y", "-ss", str(ss), "-i", path, "-frames:v", "1",
                            "-vf", "scale=480:-2", t], capture_output=True, timeout=60)
        if r.returncode != 0 or not os.path.exists(t) or os.path.getsize(t) == 0:
            return None
        return np.asarray(Image.open(t).convert("RGB"), dtype=np.uint8)
    except Exception:
        return None
    finally:
        if os.path.exists(t):
            try:
                os.unlink(t)
            except OSError:
                pass


def _components(mask):
    """4 邻域连通块，返回 [(x0,y0,x1,y1,area)]（mask 很小，纯 Python 够快）"""
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out = []
    for y in range(h):
        for x in range(w):
            if not mask[y, x] or seen[y, x]:
                continue
            stack = [(y, x)]
            seen[y, x] = True
            x0 = x1 = x
            y0 = y1 = y
            area = 0
            while stack:
                cy, cx = stack.pop()
                area += 1
                if cx < x0: x0 = cx
                if cx > x1: x1 = cx
                if cy < y0: y0 = cy
                if cy > y1: y1 = cy
                for ny, nx in ((cy-1, cx), (cy+1, cx), (cy, cx-1), (cy, cx+1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            out.append((x0, y0, x1, y1, area))
    return out


def badge_ok(cw, ch, bw, fill, dark_ratio, x0, x1) -> bool:
    """判断单个候选白框是否符合小红书药丸徽标判据"""
    if cw <= 0 or ch <= 0 or bw <= 0:
        return False
    ratio = cw / ch
    if not (1.55 <= ratio <= 4.5):
        return False
    if not (0.035 * bw <= cw <= 0.16 * bw):
        return False
    if not (0.55 <= fill <= 0.98):
        return False
    if not (x0 > 0.68 * bw or x1 < 0.32 * bw):
        return False
    if not (0.08 <= dark_ratio <= 0.45):
        return False
    return True


def _band_has_badge(band) -> bool:
    """在单个条带里查找符合小红书徽标判据的白框"""
    if band.size == 0:
        return False
    r = band[:, :, 0].astype(np.int32)
    g = band[:, :, 1].astype(np.int32)
    b = band[:, :, 2].astype(np.int32)
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    white = (mn > WHITE_MIN) & ((mx - mn) < SAT_MAX)
    lum = (r * 299 + g * 587 + b * 114) // 1000
    dark = lum < DARK_MAX

    bw = band.shape[1]
    for x0, y0, x1, y1, area in _components(white):
        cw, ch = x1 - x0 + 1, y1 - y0 + 1
        if ch < 6 or cw < 24:
            continue
        fill = area / (cw * ch)
        inner = dark[y0:y1 + 1, x0:x1 + 1]
        if inner.size == 0:
            continue
        dark_ratio = float(inner.mean())
        if badge_ok(cw, ch, bw, fill, dark_ratio, x0, x1):
            return True
    return False


def _found_badge(img) -> bool:
    """在单帧顶部 30% 与底部 30% 条带里找小红书徽标"""
    h = img.shape[0]
    top_band = img[:int(h * BAND_FRAC), :, :]
    bottom_band = img[int(h * BAND_TOP):, :, :]
    return _band_has_badge(top_band) or _band_has_badge(bottom_band)


def _duration(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def sample_times(dur: float, n_frames: int = 6) -> list:
    """按固定比例生成采样时刻（最多 6 帧，且不超过视频时长）"""
    if dur <= 0 or n_frames <= 0:
        return []
    count = min(int(n_frames), len(SAMPLE_FRACTIONS))
    times = []
    for frac in SAMPLE_FRACTIONS[:count]:
        raw = dur * frac
        t = round(raw, 2)
        if t >= dur:
            t = raw
        times.append(t)
    return times


def detect(path: str, is_video: bool = True, frames: int = 6) -> bool:
    if not path or not os.path.exists(path):
        return False
    if not is_video:
        img = _frame(path, 0)
        return bool(img is not None and _found_badge(img))

    dur = _duration(path) or 30.0
    n = 0
    hits = 0
    for ss in sample_times(dur, frames):
        img = _frame(path, ss)
        if img is None:
            continue
        n += 1
        if _found_badge(img):
            hits += 1
    return hits >= 2 or (n <= 1 and hits >= 1)


if __name__ == "__main__":
    import sys
    p = sys.argv[1]
    print("带水印" if detect(p, p.lower().endswith((".mp4", ".mov", ".m4v"))) else "未检测到")
