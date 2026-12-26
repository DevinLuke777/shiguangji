#!/usr/bin/env python3
"""保守水印抽查：命中可疑，不命中不代表干净；新旧均轮转。"""
# 唯一 root 阶段的导入是 CPython frozen os；在引入任何用户可写代码前降权。
import os
if os.geteuid() == 0:
    os.setgroups([])
    os.setgid(1001)
    os.setuid(1000)
    os.environ['HOME'] = '/home/16675244747'
import sys
sys.dont_write_bytecode = True
import argparse, fcntl, json, tempfile, time, sqlite3

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
user_site = '/home/16675244747/.local/lib/python%d.%d/site-packages' % sys.version_info[:2]
if os.path.isdir(user_site) and user_site not in sys.path: sys.path.append(user_site)
try:
    from wm_detect import _frame as check_frame, _duration as video_duration, _found_badge, np, Image
except Exception:
    check_frame = video_duration = _found_badge = np = Image = None
DIRTY_TAGS = {'259', 'render', 'wm'}
STATE_DIR = os.environ.get('WM_STATE_DIR', '/home/16675244747/.hermes/shiguangji-wmscan')

def choose_daily(rows, seen, limit):
    """每轮一半选最新未检，另一半轮转最久未检的历史。"""
    limit = max(0, limit)
    newest = sorted(rows, key=lambda r: (seen.get(str(r['id']), 0), -r['id']))
    first = newest[:(limit + 1)//2]
    chosen = {r['id'] for r in first}
    historical = sorted((r for r in rows if r['id'] not in chosen),
                        key=lambda r: (seen.get(str(r['id']), 0), r['id']))
    return first + historical[:limit-len(first)]

def first_media(rel, media_type=''):
    root=os.path.realpath(os.environ.get('MEDIA_ROOT',''))
    if not root or not rel: return None
    d=os.path.realpath(os.path.join(root,rel))
    if os.path.commonpath((root,d)) != root or not os.path.isdir(d): return None
    names=sorted(n for n in os.listdir(d) if not n.startswith('.') and '_thumb' not in n.lower())
    for extensions, video in ((('.mp4','.mov','.m4v','.webm'),True), (('.jpg','.jpeg','.png','.webp'),False)):
        for n in names:
            p=os.path.join(d,n)
            if n.lower().endswith(extensions) and os.path.isfile(p): return p,video
    return None

def _owner(fd):
    if os.geteuid()==0:
        s=os.stat(STATE_DIR); os.fchown(fd,s.st_uid,s.st_gid)

def _save(path, data):
    fd,tmp=tempfile.mkstemp(prefix='.state-',dir=STATE_DIR)
    try:
        _owner(fd)
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(data,f,ensure_ascii=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def notify(summary):
    """独立扫描不是 Hermes cron 会话，不能伪装投递 inbox。"""
    print('扫描器不直接投递；收件箱汇报由独立例行任务负责，投递状态须另行核验',flush=True)


def save_report(record):
    """写入只创建一次的新文件，回读校验，不覆盖任何已有结果。"""
    fd,path=tempfile.mkstemp(prefix='report-',suffix='.json',dir=STATE_DIR)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(record,f,ensure_ascii=False,sort_keys=True)
            f.flush(); os.fsync(f.fileno())
        with open(path,encoding='utf-8') as f:
            if json.load(f) != record: raise RuntimeError('扫描结果回读不一致')
        return path
    except Exception:
        # 失败文件保留，不伪装成成功报告，也不删除既有内容。
        raise

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--limit',type=int,default=20)
    ap.add_argument('--recheck',action='store_true')
    ap.add_argument('--ocr',action='store_true',help='保留参数；当前未启用 OCR')
    ap.add_argument('--confirm-suspect', nargs='+', type=int, default=[])
    args=ap.parse_args()
    named_plan=list(dict.fromkeys(args.confirm_suspect))
    if args.limit < 1: ap.error('limit 必须大于 0')
    os.makedirs(STATE_DIR,mode=0o700,exist_ok=True)
    lock=os.open(os.path.join(STATE_DIR,'scan.lock'),os.O_CREAT|os.O_RDWR,0o600)
    _owner(lock)
    try:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('已有水印扫描运行，本次跳过',flush=True); return
        if check_frame is None or video_duration is None or _found_badge is None:
            raise RuntimeError('水印检测依赖不可用，本次未扫描')
        path=os.path.join(STATE_DIR,'state.json')
        if os.path.isfile(path):
            with open(path,encoding='utf-8') as f: seen=json.load(f)
            if not isinstance(seen,dict): raise ValueError('水印检测状态损坏')
        else: seen={}
        db_path=os.environ.get('DB_PATH',os.path.join(BASE,'media_library.db'))
        conn=sqlite3.connect(db_path,timeout=30)
        conn.row_factory=sqlite3.Row
        try:
            where=("wm_flag IN ('suspect','recheck')" if args.recheck
                   else "coalesce(wm_flag,'') NOT IN ('suspect','recheck')")
            rows=[dict(r) for r in conn.execute("SELECT id,platform,local_path,media_type,src_tag,wm_flag FROM items WHERE platform='小红书' AND "+where)]
            selected=choose_daily(rows,seen,min(args.limit,20)) if not named_plan else []
            if named_plan:
                byrow={r['id']:r for r in [dict(r) for r in conn.execute("SELECT id,platform,local_path,media_type,src_tag,wm_flag FROM items WHERE platform='小红书' AND coalesce(wm_flag,'') in ('suspect','recheck')")]}
                for ident in named_plan:
                    if ident in byrow:
                        selected.append(byrow[ident])
                    else:
                        errors+=1
                        error_items.append({'id':ident,'error':'不在待重下的小红书条目中'})
            suspect=unknown=errors=0
            suspect_items=[]
            error_items=[]
            redownload_errors=[]
            triggered=[]
            for r in selected:
                reason=''
                try:
                    tag=(r.get('src_tag') or '').strip()
                    media=first_media(r['local_path'],r.get('media_type') or '')
                    if not media: raise FileNotFoundError('媒体不存在或不可读')
                    dur=video_duration(media[0]) if media[1] else 0
                    if media[1] and dur <= 0: raise RuntimeError('视频时长读取失败')
                    positions=[dur*x for x in (0.15,0.40,0.65,0.90)] if media[1] else [0]
                    hits=0
                    for ss in positions:
                        if media[1]:
                            frame=check_frame(media[0],round(ss,2))
                        else:
                            with Image.open(media[0]) as image:
                                image=image.convert('RGB')
                                height=max(2,round(image.height*480/image.width))
                                frame=np.asarray(image.resize((480,height)),dtype=np.uint8)
                        if frame is None: raise RuntimeError('视频/图片解码失败')
                        hits+=bool(_found_badge(frame))
                    # 来源标签不等于画面验证；仅记录可疑。
                    if tag in DIRTY_TAGS: reason='可疑来源'
                    if hits >= (2 if media[1] else 1): reason='形状命中'
                    if reason:
                        conn.execute("UPDATE items SET wm_flag='suspect' WHERE id=?",(r['id'],)); conn.commit(); suspect+=1
                        suspect_items.append({'id':r['id'],'reason':reason,'src_tag':tag or 'unknown'})
                        if media[1] and (r['id'] not in triggered or args.confirm_suspect):
                            # 原视频仍不在这里改；先把待重下登记交给每天限速两稿的独立流程。
                            try:
                                from wm_recheck import enqueue
                                enqueue([r['id']], confirmed=bool(args.confirm_suspect))
                                triggered.append(r['id'])
                            except Exception as exc:
                                redownload_errors.append({'id': r['id'], 'error': type(exc).__name__})
                        print('[suspect] #%s %s' % (r['id'],reason),flush=True)
                    else: unknown+=1
                    seen[str(r['id'])]=time.time()
                    _save(path,seen)
                except Exception as exc:
                    conn.rollback(); errors+=1
                    error_items.append({'id':r['id'],'error':type(exc).__name__})
                    print('[error] #%s %s' % (r['id'],type(exc).__name__),flush=True)
                    # 记录尝试时间而非判为干净，防止损坏文件饿死历史轮转。
                    seen[str(r['id'])]=time.time()
                    _save(path,seen)
            summary='抽查 %s，可疑 %s，未确认 %s，错误 %s；未命中不等于无水印' % (len(selected),suspect,unknown,errors)
            record={'created_at':time.time(), 'status':'error' if (errors or redownload_errors) else 'complete',
                    'selected_ids':[r['id'] for r in selected], 'suspect':suspect_items,
                    'unknown_count':unknown, 'errors':error_items,
                    'notification':'external_inbox_job', 'summary':summary,
                    'recheck_triggered': triggered,
                    'recheck_errors': redownload_errors}
            report=save_report(record)
            print('结果文件：'+report,flush=True)
            if suspect or errors or redownload_errors: print('需关注：'+summary,flush=True)
            notify(summary)
            if errors: return 1
            return 0
        finally: conn.close()
    finally:
        os.close(lock)

if __name__=='__main__':
    try:
        sys.exit(main() or 0)
    except Exception as exc:
        print('水印扫描失败：'+type(exc).__name__,file=sys.stderr,flush=True)
        try:
            os.makedirs(STATE_DIR,mode=0o700,exist_ok=True)
            report=save_report({'created_at':time.time(),'status':'error',
                                'error':type(exc).__name__,'notification':'external_inbox_job'})
            print('失败结果文件：'+report,file=sys.stderr,flush=True)
        except Exception:
            print('扫描失败结果无法持久化',file=sys.stderr,flush=True)
        print('扫描器不直接投递；收件箱汇报由独立例行任务负责',file=sys.stderr,flush=True)
        sys.exit(1)
