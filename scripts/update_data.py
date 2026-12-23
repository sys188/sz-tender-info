"""GitHub Pages 静态数据增量更新器（仅依赖标准库，可本地或 GitHub Actions 运行）。

抓取深圳政府采购网 / 深圳阳光采购平台最新公告 -> 按现有 ID 去重 -> 合并进
data/index.json.gz -> 有新数据时写回。抓取失败时保留旧文件，不破坏站点。
"""
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c
import normalize as n

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # gh_pages/
DATA_DIR = os.path.join(ROOT, 'data')
DATA = os.path.join(DATA_DIR, 'index.json.gz')
QUICK = os.path.join(DATA_DIR, 'quick.json.gz')
META = os.path.join(DATA_DIR, 'meta.json')
QUICK_N = 3000       # 首屏分片：默认排序（截止时间近→远）前 N 条，约 450KB
SZ_RECENT = 100      # 政府采购网每次取最新 N 条
YG_PAGES = 2         # 阳光采购最新 N 页（每页 500）


def log(*a):
    print('[%s]' % time.strftime('%Y-%m-%d %H:%M:%S'), *a, flush=True)


def load_data():
    with gzip.open(DATA, 'rt', encoding='utf-8') as f:
        return json.load(f)


def _write_gz(path, rows):
    tmp = path + '.tmp'
    with gzip.open(tmp, 'wt', encoding='utf-8', compresslevel=6) as f:
        json.dump(rows, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def build_quick_and_meta(rows):
    """生成首屏分片与元信息（不重写全量文件）。"""
    # 首屏分片：与前端默认排序一致（截止时间降序、空值排末尾）
    with_dl = sorted((r for r in rows if r[4]), key=lambda r: r[4], reverse=True)
    no_dl = [r for r in rows if not r[4]]
    quick = (with_dl + no_dl)[:QUICK_N]
    _write_gz(QUICK, quick)
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    t = time.strftime('%Y-%m-%d %H:%M')
    gov = sum(1 for r in rows if r[1] == 0)
    open_cnt = sum(1 for r in rows if r[4] and r[4] >= t)
    with_amt = sum(1 for r in rows if r[6] not in (None, '', 0, '0'))
    meta = {
        'updated': now,
        'total': len(rows),
        'gov': gov,
        'yg': len(rows) - gov,
        'open': open_cnt,
        'with_amt': with_amt,
        'quick_n': len(quick),
    }
    with open(META + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(META + '.tmp', META)
    log('已生成首屏分片 %d 条 + 元信息（更新于 %s）' % (len(quick), now))


def save_data(rows):
    """写全量 + 首屏分片 + 元信息，三者原子替换。"""
    _write_gz(DATA, rows)
    build_quick_and_meta(rows)


def sz_row(r):
    """把政府采购网单条原始记录转成 11 位数组（与现有格式一致）"""
    link = r.get('linkurl') or ''
    if not link:
        return None
    text = n.clean_html(r.get('content'))
    title = html.unescape(re.sub(r'<[^>]+>', '', r.get('title') or '')).strip()
    amount, _ = n.extract_amount(text)
    full_link = 'https://zfcg.szggzy.com:8084' + link if link.startswith('/') else link
    return [
        'SZ-' + hashlib.md5(link.encode('utf-8')).hexdigest(),
        0,
        title,
        (r.get('infodate') or r.get('webdate') or '')[:16],
        n.extract_deadline(text),
        n.extract_purchaser(text, title),
        amount,
        '',
        n.project_no(text),
        0,
        full_link,
    ]


def yg_row(r):
    """把阳光采购单条列表记录转成 11 位数组"""
    detail = c.yg_detail(r) or {}
    bd = detail.get('bd') or {}
    gc = detail.get('gc') or {}
    gg = detail.get('ggDetail') or {}
    title = r.get('ggName') or gg.get('title') or bd.get('bdName') or ''
    amount = bd.get('bdHeTongGuJia')
    try:
        amount = float(amount) if amount not in (None, '') else None
    except Exception:
        amount = None
    if not amount:
        amount, _ = n.amount_from_text(bd.get('purchaseControlPriceExplain'))
    deadline = n.ts_to_str(bd.get('tbWJDiJiaoEndTime')) or n.ts_to_str(r.get('wjEndTime'))
    purchaser = gc.get('zbrName') or r.get('zbRName') or ''
    q = {'com': 'Purchase', 'guid': r.get('guid'), 'ggGuid': r.get('ggGuid'),
         'bdGuid': r.get('bdGuid'), 'ggLeiXing': r.get('ggLeiXing', 1), 'dataSource': r.get('dataSource')}
    link = 'https://www.szygcgpt.com/ygcg/detailTop?' + '&'.join(
        k + '=' + str(v or '') for k, v in q.items())
    return [
        'YG-' + hashlib.md5((str(r.get('ggGuid', '')) + '|' + str(r.get('bdGuid', ''))).encode('utf-8')).hexdigest(),
        1,
        title,
        n.ts_to_str(r.get('faBuTime')) or n.ts_to_str(gg.get('publishTime')),
        deadline,
        purchaser,
        amount,
        '',
        r.get('bdBH') or bd.get('bdBH') or '',
        0,
        link,
    ]


def main():
    t0 = time.time()
    log('===== 静态数据更新开始 =====')
    rows = load_data()
    existing = {r[0] for r in rows}
    log('现有全量 %d 条' % len(rows))
    added = []

    try:
        res = c.sz_search(0, SZ_RECENT, cl=50000)
        records = res.get('records') or []
        cnt = 0
        for r in records:
            row = sz_row(r)
            if row and row[0] not in existing:
                existing.add(row[0])
                added.append(row)
                cnt += 1
        log('政府采购网：检测 %d 条，新增 %d 条' % (len(records), cnt))
    except Exception as e:
        log('政府采购网抓取失败（保留旧数据）:', e)

    try:
        seen_yg = 0
        cnt = 0
        for p in range(1, YG_PAGES + 1):
            d = c.yg_list_page(p, 500)
            items = (d.get('data') or {}).get('list') or []
            seen_yg += len(items)
            for r in items:
                key = 'YG-' + hashlib.md5(
                    (str(r.get('ggGuid', '')) + '|' + str(r.get('bdGuid', ''))).encode('utf-8')).hexdigest()
                if key in existing:
                    continue
                try:
                    row = yg_row(r)
                except Exception as e:
                    log('  阳光采购详情失败，跳过:', e)
                    continue
                if row and row[0] not in existing:
                    existing.add(row[0])
                    added.append(row)
                    cnt += 1
        log('阳光采购：检测 %d 条，新增 %d 条' % (seen_yg, cnt))
    except Exception as e:
        log('阳光采购抓取失败（保留旧数据）:', e)

    if added:
        save_data(added + rows)
        log('已写入 %d 条新公告，全量更新为 %d 条' % (len(added), len(rows) + len(added)))
    else:
        log('无新增公告，数据未变动')
    log('===== 完成，耗时 %.1fs =====' % (time.time() - t0))


if __name__ == '__main__':
    main()
