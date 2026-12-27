from collections.abc import Iterable as IterableABC, Mapping
from dataclasses import dataclass
from typing import Any, Optional, Tuple

STATUS_COMPLETE = "complete"
STATUS_MISSING = "missing"
STATUS_UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class GalleryCheckResult:
    """图集完整性核对结果（不可变纯数据结构）。"""

    status: str
    expected_count: Optional[int]
    missing_indices: Tuple[int, ...] = ()
    duplicate_indices: Tuple[int, ...] = ()
    extra_indices: Tuple[int, ...] = ()
    invalid_source_indices: Tuple[int, ...] = ()
    invalid_downloaded_indices: Tuple[Any, ...] = ()
    reason: str = ""

    @property
    def is_complete(self) -> bool:
        return self.status == STATUS_COMPLETE


def _is_valid_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = (
        value.strip()
        .replace("\\u002F", "/")
        .replace("\\u002f", "/")
        .replace("\\/", "/")
    )
    if not text or any(ch.isspace() for ch in text):
        return False
    lower = text.lower()
    for prefix in ("https://", "http://", "//"):
        if lower.startswith(prefix):
            rest = text[len(prefix):]
            host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
            return bool(host)
    return False


def _is_valid_file_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    if text.startswith("/") or "?" in text or "#" in text or ".." in text:
        return False
    return True


def _is_valid_image_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for key in ("urlDefault", "urlPre", "url"):
        if _is_valid_url(entry.get(key)):
            return True
    info_list = entry.get("infoList")
    if isinstance(info_list, list):
        for info in info_list:
            if isinstance(info, dict) and _is_valid_url(info.get("url")):
                return True
    return _is_valid_file_id(entry.get("fileId"))


def check_gallery_completeness(image_list: Any, downloaded_indices: Any) -> GalleryCheckResult:
    """纯函数：按原帖 imageList 核对已下载图片索引是否与 1..N 严格一一对应。

    - 仅当 imageList 非空、所有源图条目合法且已下载索引与 1..N 一一对应时返回 STATUS_COMPLETE。
    - 源图合法但缺少部分或全部索引（且无重复/越界/非法索引）时返回 STATUS_MISSING。
    - 来源为空/非序列/含非法条目，或已下载索引含非法值/重复/越界时返回 STATUS_UNVERIFIABLE。
    """
    if not isinstance(image_list, (list, tuple)):
        return GalleryCheckResult(
            status=STATUS_UNVERIFIABLE,
            expected_count=None,
            reason="imageList 不是有效的列表，无法核对图集来源",
        )
    if len(image_list) == 0:
        return GalleryCheckResult(
            status=STATUS_UNVERIFIABLE,
            expected_count=None,
            reason="imageList 为空，无法核对图集数量",
        )

    invalid_source = tuple(
        idx for idx, entry in enumerate(image_list, 1) if not _is_valid_image_entry(entry)
    )
    if invalid_source:
        return GalleryCheckResult(
            status=STATUS_UNVERIFIABLE,
            expected_count=None,
            invalid_source_indices=invalid_source,
            reason=f"imageList 存在非法条目（位置: {list(invalid_source)}），拒绝忽略并无法核对",
        )

    expected_count = len(image_list)

    if (
        downloaded_indices is None
        or isinstance(downloaded_indices, (str, bytes, bytearray, Mapping))
        or not isinstance(downloaded_indices, IterableABC)
    ):
        return GalleryCheckResult(
            status=STATUS_UNVERIFIABLE,
            expected_count=expected_count,
            reason="已下载索引不是有效的可迭代集合，无法核对",
        )

    seen = set()
    duplicates_set = set()
    extra_set = set()
    invalid_downloaded = []

    for item in downloaded_indices:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            invalid_downloaded.append(item)
            continue
        if item in seen:
            duplicates_set.add(item)
        else:
            seen.add(item)
        if item > expected_count:
            extra_set.add(item)

    missing = tuple(i for i in range(1, expected_count + 1) if i not in seen)
    duplicates = tuple(sorted(duplicates_set))
    extras = tuple(sorted(extra_set))
    invalid_dl = tuple(invalid_downloaded)

    if invalid_dl or duplicates or extras:
        parts = []
        if invalid_dl:
            parts.append(f"非法索引 {list(invalid_dl)}")
        if duplicates:
            parts.append(f"重复索引 {list(duplicates)}")
        if extras:
            parts.append(f"越界索引 {list(extras)}")
        if missing:
            parts.append(f"缺失索引 {list(missing)}")
        return GalleryCheckResult(
            status=STATUS_UNVERIFIABLE,
            expected_count=expected_count,
            missing_indices=missing,
            duplicate_indices=duplicates,
            extra_indices=extras,
            invalid_downloaded_indices=invalid_dl,
            reason="已下载索引无法与 1..N 一一对应：" + "，".join(parts),
        )

    if missing:
        return GalleryCheckResult(
            status=STATUS_MISSING,
            expected_count=expected_count,
            missing_indices=missing,
            reason=f"缺少 {len(missing)}/{expected_count} 张图片",
        )

    return GalleryCheckResult(
        status=STATUS_COMPLETE,
        expected_count=expected_count,
        reason=f"图集完整（共 {expected_count} 张）",
    )
