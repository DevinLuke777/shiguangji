# 🏛️ 拾光集（shiguangji）

自托管**内容收藏库**：把社交平台（小红书/抖音/微博/TikTok/X）的图文视频下载后自动归档，网页浏览/播放/搜索，支持作者筛选与双时间排序。

```
用户发链接 → worker 按平台解析并下载 → 媒体文件存 NAS + 元数据入库
→ 网页卡片流浏览 / 视频播放 / 图片灯箱 / 搜索筛选
```

## ✨ 功能

- 🎴 瀑布流卡片（缩略图 + 平台标签 + 作者 + 时间）
- 🔍 搜索（标题/作者/内容）、平台筛选、**作者点击筛选**
- 🕐 双时间（发布 + 采集）+ 排序切换
- 🎬 视频内联播放、图片网格 + **Lightbox 灯箱**
- 👤 作者头像本地代理（防外链打乱布局）
- 🖼️ 自动缩略图（视频抽帧/图片缩放）
- 📥 **网页粘贴链接自动入库**：点击首页右上角「＋」，粘贴抖音/小红书/微博/X/TikTok 链接 → 后台队列自动下载归档入库（详见 `download_worker.py`），零手动干预
- 🏠 **主页批量入库**：粘贴主页链接（如 `tiktok.com/@user`、`weibo.com/u/123`、`xiaohongshu.com/user/profile/xxx`）→ 自动展开最新 20 条 → 逐条下载归档，已收藏自动跳过

## 📦 快速部署（Docker）

```bash
git clone https://github.com/DevinLuke777/shiguangji.git
cd shiguangji

# 1. 准备媒体目录（可选，先建空目录也行）
mkdir -p /path/to/your/media   # 之后按 平台/日期/标题 结构放内容

# 2. 改 docker-compose.yml 里的媒体路径
vim docker-compose.yml   # /path/to/your/media → 你的实际路径

# 3. 启动
docker compose up -d --build

# 4. 打开
# http://你的IP:8090
```

## 🔧 手动部署（不用 Docker）

```bash
pip install -r requirements.txt
python3 init_db.py          # 建库（Docker 方式会自动建，可跳过）
MEDIA_ROOT=/path/to/media python3 app.py   # 启动 Web
```

### 生产部署（推荐 gunicorn）

```bash
pip install gunicorn
gunicorn -w 4 -b 0.0.0.0:8090 app:app --timeout 120
```

### 数据库备份（建议 cron）

```bash
# 每天凌晨备份 SQLite（用 .backup 命令保证一致性）
0 3 * * * sqlite3 /data/media_library.db ".backup '/backup/shiguangji_$(date +\%Y\%m\%d).db'"
```

## ✅ 部署前须知（两条路，选你要的）

**A. 只要「网页媒体库」**（最小部署，3 步搞定）
1. `docker compose up -d --build`
2. 把已有媒体按 `平台/日期/标题/文件` 放进媒体目录
3. `python3 ingest.py --scan`（在宿主机跑，Python 3 + 标准库即可）扫描补录进库

不部署下面那层，网页照样能浏览、搜索、播放，只是不能「粘链接自动下载」。

**B. 再加「粘链接自动采集」**（进阶，需要额外自建服务）

| 组件 | 作用 | 依赖 |
|---|---|---|
| `download_worker.py` | 队列工人：下载 → 归档 → 入库 | Python 3 |
| 哨兵（`while true` 循环跑 `--drain`）或 cron 每分钟跑一次 | 自动触发 | — |
| `douyin_parse.py`、`weibo_parse.py` | 抖音和微博作品直连 | 抖音需配置 Cookie，公开微博默认直连 |
| XHS-Downloader | 小红书图文/视频兜底下载 | **需自建** + 小红书 cookie |
| 公网入口（可选 Cloudflare Tunnel） | 手机在外面也能提交链接 | — |

worker 的环境变量（都能覆盖脚本里的默认值）：`MEDIA_ROOT`（媒体根目录）、`INGEST_DIR`（ingest.py 所在目录）、`WORKER_PYTHON`、`XHS_PYTHON`（XHS-Downloader 的 venv python）、`XHS_DIR`、`XHS_COOKIE_FILE`（cookie 文件）、`QUEUE_FILE`。细节见下面「网页粘贴自动入库」一节。

> **最容易踩的坑**：Docker 部署时**不要把宿主空目录挂到 `/app`** —— 那会盖掉镜像里的 `app.py`，页面直接空白/404。数据库请挂 `/data`（见 `docker-compose.yml`）。

## 📥 内容入库

媒体目录结构为 `媒体根目录/平台/日期/标题/文件`

```bash
# 方式1：扫描目录自动补录（只有平台/标题/日期，无作者）
python3 ingest.py --scan

# 方式2：指定原链接入库（自动抓作者/标题/发布时间/原链接）
python3 ingest.py --platform 小红书 --url "https://xhslink.cn/xxx" --path "小红书/2026-08-08/标题"

# 生成缩略图（新内容入库后跑）
python3 gen_thumbs.py
```

## 🧠 元数据采集

| 平台 | 元数据源 | 媒体下载 | Live 图 |
|------|---------|---------|---------|
| 小红书 | 页面 JSON（title/nickName/avatar/time）| 视频=309 流无水印；图文=XHS-Downloader 无水印原图 | ✅ livePhoto 配对，转 iPhone Live Photo |
| 抖音 | 抖音作品详情 | 原生直连 | — |
| 微博 | m.weibo.cn 帖子详情 | 主视频或图集，按文件头保留 GIF | ✅ videoSrc 配对，转 iPhone Live Photo |
| TikTok | tikwm API | tikwm 无水印 play | — |
| X/推特 | fxtwitter API | fxtwitter + 代理下载 | — |

> 采集脚本是通用参考实现，各平台反爬策略变化快，可能需要按当时情况调整。

### 📱 iPhone Live Photo 支持

小红书/微博的 Live 图下载后会自动转成 **iPhone Live Photo 格式**：

1. **mp4 → mov** 转换（ffmpeg，H.264 copy 不重新编码）
2. **图片和视频同名**（如 `title_1.jpg` + `title_1.mov`）
3. **注入 Apple 元数据**（exiftool）：
   - JPG 写入 `MakerApple65` (MediaGroupUUID)
   - MOV 写入 `ContentIdentifier`（和 JPG 的 UUID 一致）
4. AirDrop 或 iCloud 导入 iPhone 后，相册自动识别为 Live Photo

**依赖**：`ffmpeg` + `exiftool`（Docker 镜像已含，手动部署需 `apt install exiftool`）。
exiftool 不可用时降级为只保证同名配对（可用 iOS 快捷指令手动配对）。

## ⚠️ 踩坑记录

1. 小红书 259 流带水印 → 必须抓 `_309.mp4` 流（**2026-09-14 实锤**：页面里流顺序是 `MINI_APP_259` 在前、`X265_MP4_WEB_309_h5` 在后，取「第一个 masterUrl」就会拿到水印版。判定法：本地文件字节数 == 259 流 `Content-Length` 即水印版）
2. 小红书图文 CDN 图带水印 → 用 XHS-Downloader（官方签名接口）取无水印原图
3. 图片条目必须生成 `_thumb.jpg`（否则卡片加载原图卡死）
4. 外链头像不能直接渲染（手机浏览器打碎布局）→ 走 `/avatar/<id>` 代理
5. 平台"X"标签显示为「推特」（避免误认关闭按钮）
6. Docker 内 `MEDIA_ROOT=/media`（挂载点），宿主机脚本用实际路径
7. `original_url` 不能存空串（UNIQUE 冲突）→ scan 用 `scan://路径` 占位
8. 微博解析、主视频和图片默认直连。需要代理时可设置 `WEIBO_PROXY_URL`。实况视频仍由 `weibo_live.py` 直连下载。
9. 图文条目的图片用 `glob("Download/**/*.png")` 一次即可（递归已含根目录），再拼一次 `Download/*.png` 会导致每张图存两份

## 📥 网页粘贴自动入库（download_worker.py）

点击首页右上角「＋」，粘贴链接 → 写 `_queue.json` → 宿主机 worker（哨兵 3 秒轮询 / cron 兜底）处理：

- **抖音**使用 `douyin_parse.py` 获取作品详情，worker 直连下载并为同名目录添加 `_2`、`_3` 后缀。
- **微博**支持帖子链接和跳转到微博的 `t.cn` 短链。优先下载主视频，无主视频时按顺序保存图集和配套实况。`refetch_weibo_gif.py` 使用 `MEDIA_ROOT` 和 `DB_PATH`，旧图默认备份到媒体目录下的 `.weibo-jpg-backup`，可通过 `WEIBO_GIF_BACKUP` 指定备份目录。
- **小红书视频**：抓页面 → **优先 309 无水印流**（无 309 才退回 XHS-Downloader，最后才用 259）
- **小红书图文**：XHS-Downloader 取无水印原图（失败降级 sns-webpic 带水印图）

```bash
python3 download_worker.py --drain     # 手动跑一次队列
```

## 🗓️ 更新记录

**2026-12-30**（1.9.1）
- 首页搜索条常驻，点击右上角「＋」展开入库框，再次点击即可收起。

**2026-12-29**（1.9.0）
- 微博下载脱离轻解析：新增 `weibo_parse.py`（`m.weibo.cn/statuses/show` 取正文/作者/图片/主视频/实况，支持 `t.cn` 和视频页短链解析），`download_weibo`、`ingest.get_meta_weibo`、`refetch_weibo_gif.py` 全部改原生；清理 `LITE_PARSER_URL`、`wm_batch_fix.py` 默认 env、`_lite_leftovers_to_trash` 等残留——**拾光集不再依赖轻解析，可独立运行**
- `repair_missing.py` 不再硬查 `lite.parser` 属主（需要时可设 `DOUYIN_ARCHIVE_OWNER` / `DOUYIN_ARCHIVE_GROUP`）

**2026-12-29**（1.8.0）
- 抖音下载脱离轻解析：新增 `douyin_parse.py`（抖音网页详情接口 + 现有网页签名），`download_douyin`、`ingest.get_meta_douyin` 改原生（视频/图文/实况，实况取 `images[].video.play_addr`），去掉等待轻解析落盘的旧逻辑；Cookie 只读本地 `douyin_cookie.txt`

**2026-12-29**（1.7.1）
- 修复抖音下载目录错配（轻解析异步落盘时按标题匹配目录，配不上就等，超时才兜底）；搜索支持按条目 ID（`9616` / `#9616`）；关注检查间隔改 1 小时（全平台）

**2026-12-28**（1.7.0）
- 新增 `/douyin` 抖音页：① 扫码更新 Cookie（打开容器浏览器扫码 → 「我已扫码，更新 Cookie」→ 宿主机导出到 .douyin_cookie.txt）② 同步我的收藏 / 点赞（纯 HTTP 签名，收藏/喜欢列表 → 去重入队下载）；`douyin_sync.py`、`/api/douyin/status`、关注页顶部加「抖音」入口

**2026-12-28**（1.6.0）
- 抖音主页解析改走「纯 HTTP + 签名」（aweme/post + x-secsdk-web-signature），Playwright 只作兜底：解析从 ~30s 降到 <1s，一次拿 20 条

**2026-12-28**（1.5.5）
- 修复小红书关注的主页名/头像误取「登录用户自己」（parse_xhs_profile 改用 xhs_note_state 绑定笔记的 user；原来 parse_xhs_meta 取页面第一个 nickname 会拿到登录账号昵称）

**2026-12-28**（1.5.4）
- 关注页改版（参考 dysync 卡片布局）：卡片网格（头像+名字+平台标签+简介、右上 iOS 开关、底部模式下拉+删除）；顶部搜索 + 平台筛选 chips（带数量）+「立即检查」+「＋ 关注」折叠面板；follows 表加 bio（作者签名）列

**2026-12-28**（1.5.3）
- 关注页：列表显示作者头像（/follow-avatar/<id> 代理）+ 昵称；每条关注可单独改下载模式（行内下拉，改动会重置 initial_done 按新模式重查）；follows 表加 avatar 列（自动迁移）；解析主页时顺带抓作者昵称/头像（抖音从 aweme/post，小红书用首条笔记元数据兜底）

**2026-12-28**（1.5.2）
- 防重复下载：worker 处理单条链接时先按平台原生 ID（content_key）查库，已收藏直接跳过、不再白下载；`_already_ingested` 也改成同时匹配 `original_url` 和 `content_key`（修复短链入库作品判重失败）

**2026-12-28**（1.5.1）
- 首页瀑布流列数按宽度响应式（手机 1 列 / ≥640 2 列 / ≥768 3 列 / ≥1100 4 列 / ≥1400 5 列 / ≥1800 6 列）；去掉 920px 宽度上限，顶栏/统计条/瀑布流统一 1800px 铺满平板和宽屏

**2026-12-28**（1.5.0）
- 新增「关注」页：粘贴作者主页链接 → 关注列表；添加时可选「最近 20 条 + 以后 / 只下以后的新作品 / 历史全部 + 以后的新作品」
- 宿主机 systemd timer 每 5 分钟跑一次 `follows.py --check`（按平台节流：抖音/微博/TikTok/X 2 小时、小红书 4 小时，只在 7:00–23:00），发现新作品自动加入下载队列
- 网页「立即检查」写触发文件，由宿主机下一轮检查强制跑（容器里没有 playwright，检查必须在宿主机执行）
- 修复 `parse_douyin_profile`：优先用 aweme/post 接口拿作者本人作品，不再把 DOM 里的推荐/广告视频混进结果

**2026-12-27**（1.4.1）
- 给 favicon/apple-touch-icon/logo.svg 链接加 `?v=2` 强制浏览器刷新（旧图标缓存）

**2026-12-27**（1.4.0）
- 换新 Logo「拾光盒子」：蓝底（#007aff）白框收藏盒 + 金色光束 + 四角星；同步重生成 favicon(ico/svg/16/32/48)、apple-touch-icon、PWA icon-192/512/maskable 与站内 logo.png

**2026-12-27**（1.3.8）
- 底部导航动画按 Apple HIG motion 改：只动 transform/opacity，展开为 iOS 式从底部上滑（0.36s, cubic-bezier(.32,.72,0,1)）+ 圆钮缩小淡出；收起按钮挪进胶囊右端；尊重 prefers-reduced-motion

**2026-12-27**（1.3.7）
- 底部导航加过渡动画（胶囊/圆钮淡入淡出+位移缩放）；下滑页面时圆钮自动淡出隐藏、上滑出现；打开导航后滑动/touchmove 自动收起

**2026-12-27**（1.3.6）
- 底部导航平时折叠为底部居中圆形按钮（☰），点开为 5 项胶囊导航条；点空白/Esc/滚动/跳转后自动收起
- 全站按钮、筛选 chip、排序分段、输入框/入库框统一成 999px 胶囊圆角（卡片/容器保持不变）

**2026-12-27**（1.3.5）
- 封面两个角标（视频标记/沉浸入口）去掉黑底方框，改成白色线性图标 + 轻投影，不再挡画面

**2026-12-27**（1.3.4）
- 首页卡片新增「⋯」二级菜单（白色信息区右下角）：特别收藏/取消、从这里沉浸浏览、按作者筛选、复制原链接、删除这条（confirm + POST /delete）
- 封面角标更透明：沉浸入口与视频类型标记背景从 rgba(12,18,21,.75) 降到 .38，不挡画面

**2026-12-27**（1.3.3）
- 修详情页「← 返回」与「沉浸」不同高：inline-flex 基线对齐 + SVG 导致沉浸整块上移 5px，加 vertical-align:middle 对齐

**2026-12-27**（1.3.2）
- 全站按钮/入口一致性：统一三层规范（主按钮 44 蓝底 / 次按钮 40 白底描边 / 文字入口蓝字），详情页收藏/换一条/视频工具同高同款，404「回首页」改蓝字链接，删除与队列清除用危险次级样式，顶栏图标 40×40、筛选 44 宽 40 高，沉浸与灯箱热区补到 40，管理复选框热区 40×40

**2026-12-27**（1.3.1）
- 详情页底部改版：原链接改为「打开原链接 ↗」短文案、删除按钮降为灰色次要文字按钮（去掉大红块与分隔线）；详情页隐藏底部悬浮导航，不再压住视频控制条

**2026-12-27**（1.3.0）
- 🎞️ 沉浸式浏览 `/immersive`（上下滑、自动播放、三处入口）+ `/api/immersive/items`；返回列表保留滚动位置（Safari/Chrome 修）
- 💾 存储统计页 `/storage`（总占用/平台/按月/最大条目/缓存，缓存 10 分钟）
- ⏱️ 作品发布时间修正：抖音按作品 ID 反推、X 用 fxtwitter created_at、TikTok 用 yt-dlp timestamp（历史不补）
- 🎨 按 anti-ai-ui 18 条去 AI 味：emoji→SVG、去阴影渐变、圆角收小、卡片加 `.entry` 层、chip 改 button、队列中文状态+`data-status` 刷新、管理栏不再与导航重叠；**保留 Apple 系统色**（`#007aff`/`#f2f2f7`…）与全部功能契约
- 🐛 修复：抖音同名目录撞车自动 `_2`、疑似水印自动换原片（换不了静默标记）、TikTok yt-dlp、CSS 加 `?v=<mtime>` 强制刷新缓存

**2026-12-27**（1.2.0）
- 🎨 v2.0 界面改版：按 Apple HIG（apple-design skill）统一视觉——灰底白卡、Apple 蓝、圆角 20、毛玻璃顶栏/底栏、iOS 分段控件；首页桌面 2 列 / 手机 1 列；详情/队列/统计/历史/健康检查页同步
- ✨ 特别收藏（星标）、随机播放、浏览历史
- ✨ 收藏健康检查页（`/health`）：目录/封面/重复/指纹体检；修掉带反斜杠/尾空格目录名误报
- ✨ 首页无限下滑加载 + 返回保留位置；灯箱触摸手势（滑动切换/捏合/双击/滚轮缩放/平移）
- ✨ 小红书无水印原片优先（originVideoKey）、水印检测器改版（顶部+底部条带、防字幕误报）、带水印视频重下替换工具
- 🐛 下载引擎 v1.1.x：单 worker + 互斥锁、失败分类与有限重试、图集完整性校验、作者身份绑定、签名接口适配
- 🧹 孤立目录清理工具；新增 `tests/` 回归测试集

- 🧩 **开源可部署性打磨**：compose 服务名统一 shiguangji、新增「部署前须知」（最小部署 vs 进阶采集两条路 + 挂载坑）、worker 关键路径全部支持环境变量覆盖（默认值不变）
**2026-09-14**
- 🐛 **修复小红书视频水印 bug**：worker 原来取页面第一个 `masterUrl`（= 259 水印流），改为优先 309/258 无水印流；页面只给 259 时退回 XHS-Downloader 签名接口；页面抓取增加 cookie 兜底
- 🐛 **修复图文图片每张存两份**：图片 glob 递归 + 根目录写了两遍，已去重
- 🐛 **修复 502 Bad Gateway**：`fetch()` 走本机 8086 轻解析时被 http 代理劫持，改为直连（`ProxyHandler({})`）
- 🐛 app.py：`local_path` 为空时列表页不再抛异常
- 🧹 存量治理：全库小红书视频按 259/309 流字节数核对，水印版批量换 309；64 条图文条目重复图 md5 去重 + 重新编号

**2026-08-23**
- 队列页失败条目「🔄 重试」按钮（`/queue-retry`）；首屏缩略图提速（媒体文件 10 分钟缓存 + 前 12 张高优先级）

## 📁 项目结构

```
app.py             # Web 应用（列表/详情/搜索/头像代理/自动建库/队列页）
ingest.py          # 入库脚本（抓元数据 / 扫描目录）
gen_thumbs.py      # 缩略图生成
init_db.py         # 手动建库
download_worker.py # 队列 worker（抖音/小红书自动下载归档入库）
Dockerfile         # 镜像（python:3.11-slim + flask）
docker-compose.yml
```

## 🔒 隐私说明

- 数据库、头像、媒体文件都在 `.gitignore` 中，**不会提交到仓库**
- 本仓库只含代码，不含任何收藏数据

## 📄 License

MIT

## 版本

当前版本写在根目录 `VERSION` 文件（语义化 `x.y.z`），页面底部和 `/api/version` 会显示；每次发版在 GitHub 打对应 tag（如 `v1.0.0`）。
