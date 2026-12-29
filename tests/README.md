# 拾光集回归测试

放代码快照的方式在隔离临时目录里跑（不要直接对着生产库跑）：

```bash
# 1) 准备一个空目录：拷入生产源码（*.py、templates、static）和本目录的 test_*.py 到 tests/
q=$(mktemp -d); P=/vol1/1000/Docker/shiguangji
cp -p $P/*.py $q/; cp -rp $P/templates $P/static $q/; mkdir $q/tests $q/media $q/logs
cp -p $P/tests/test_*.py $q/tests/
# 2) 用镜像里的 python（容器内自带 flask）跑
docker run --rm --entrypoint python3 -v $q:/qa -w /qa/tests \
  -e PYTHONPATH=/qa -e DB_PATH=/qa/t.db -e MEDIA_ROOT=/qa/media \
  -e COMPAT_CACHE_DIR=/qa/cache -e LOG_DIR=/qa/logs \
  7802dcbc9878 -B -m unittest test_filters test_browse test_favorite \
  test_history_random test_health test_repair test_fix_watermark test_wm_detect
# 2026-12-27 实测：Ran 131 tests OK（约 30 秒）
```

## 测试与功能对应

| 文件 | 覆盖 |
|---|---|
| test_filters.py | 筛选/排序/搜索/翻页状态保持、稳定分页 |
| test_browse.py | 无限下滑、返回保留位置、灯箱手势、缓存头、模板结构 |
| test_favorite.py | 特别收藏星标（/api/fav、favorites 表、fav 筛选） |
| test_history_random.py | 随机路由、浏览历史 upsert/裁剪/展示 |
| test_health.py | 健康检查（目录/封面/重复；反斜杠与尾空格目录名；越界拦截） |
| test_repair.py | 坏条目重下修复脚本（暂存/落盘/入库字段） |
| test_fix_watermark.py | 带水印视频重下替换脚本（备份/替换/指纹） |
| test_wm_detect.py | 水印检测纯判据（顶/底条带、防大字幕误报、采样不越界） |
| test_retry.py / test_engine.py / test_queue_web.py | 下载引擎：队列、互斥锁、失败分类与重试 |
| test_gallery_check.py / test_gallery_integration.py / test_atomic.py | 图集完整性、只信绑定 imageList、原子发布 |
| test_author.py | 作者身份绑定（只信目标 nid 的 note） |
| test_shared.py / test_hidden.py | 共享文件、隐藏文件列表与删除保护 |
| test_xhsapi.py | 小红书签名接口清单协议 |
| test_compat.py | HEVC 兼容转码缓存与 /compat 路由 |
| test_core.py / test_db.py | 早期基础测试（未随本次整理统一环境） |

部分历史测试（test_engine / test_gallery_* / test_author / test_shared / test_hidden / test_xhsapi / test_compat / test_core / test_db）
依赖各自开发时的夹具文件或模块摘录，归档保留供参考，未纳入上面那条统一跑批命令。
