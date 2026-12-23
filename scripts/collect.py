"""深圳两个公共资源采购平台招标公告全量采集器（可断点续传）"""
import argparse
import html
import json
import os
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(ROOT, 'raw')
CTX = ssl._create_unverified_context()
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
WRITE_LOCK = threading.Lock()

# ---------------- 通用 HTTP ----------------

def urlopen(req, timeout=90):
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, context=CTX, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(0.5 * (2 ** attempt) + random.random() * 0.3)
    raise last


def http_json(url, payload=None, headers=None, timeout=90):
    h = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*'}
    if headers:
        h.update(headers)
    if payload is None:
        req = urllib.request.Request(url, headers=h)
    else:
        h['Content-Type'] = 'application/json;charset=utf-8'
        req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=h)
    return json.loads(urlopen(req, timeout).decode('utf-8', 'replace'))


def append_jsonl(path, items):
    if not items:
        return
    with WRITE_LOCK:
        with open(path, 'a', encoding='utf-8') as f:
            for item in items:
                f.write(json.dumps(item, ensure_ascii=False) + '\n')


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def log(*a):
    print('[%s]' % time.strftime('%H:%M:%S'), *a, flush=True)


# ---------------- 政府采购网：全文检索接口 ----------------
SZ_SEARCH = 'https://zfcg.szggzy.com:8084/inteligentsearch/rest/esinteligentsearch/getFullTextDataNew'
SZ_HEADERS = {'Referer': 'https://zfcg.szggzy.com:8084/search/fullsearch.html?wd=%E5%85%AC%E5%91%8A'}
SZ_CONDITION = [{'fieldName': 'categorynum', 'equal': '002001002001', 'equalList': None,
                 'notEqual': None, 'notEqualList': None}]


def sz_search(pn, rn, sdt='', edt='', cl=200000):
    payload = {
        'token': '', 'pn': pn, 'rn': rn, 'sdt': sdt, 'edt': edt,
        'wd': urllib.parse.quote('公告'), 'inc_wd': '', 'exc_wd': '',
        'fields': 'title;content', 'cnum': '002', 'sort': '{"webdate":"0"}',
        'ssort': 'title', 'cl': cl, 'terminal': '', 'condition': SZ_CONDITION,
        'time': None, 'highlights': '', 'statistics': None, 'unionCondition': None,
        'accuracy': '', 'noParticiple': '0', 'searchRange': None,
    }
    d = http_json(SZ_SEARCH, payload, SZ_HEADERS, timeout=120)
    return d.get('result') or {}


def collect_szggzy():
    path = os.path.join(RAW, 'szggzy_search.jsonl')
    seen = set()
    for r in read_jsonl(path):
        seen.add(r.get('linkurl') or r.get('id'))
    log('政府采购网 已有', len(seen), '条')
    months = []
    for year in range(2023, 2027):
        for month in range(1, 13):
            if year == 2026 and month > 12:
                continue
            start = '%04d-%02d-01 00:00:00' % (year, month)
            end = '%04d-%02d-31 23:59:59' % (year, month)
            months.append((start, end))
    for sdt, edt in months:
        first = sz_search(0, 1, sdt, edt, cl=10)
        total = int(first.get('totalcount') or 0)
        if not total:
            continue
        pages = (total + 99) // 100
        log('政府采购网', sdt[:7], '共', total, '条', pages, '页')
        batch = []
        for p in range(pages):
            pn = p * 100
            try:
                res = sz_search(pn, 100, sdt, edt)
            except Exception as e:
                log('  分页失败', pn, e)
                continue
            records = res.get('records') or []
            new = [x for x in records if (x.get('linkurl') or x.get('id')) not in seen]
            for x in new:
                seen.add(x.get('linkurl') or x.get('id'))
            batch.extend(new)
            if p % 10 == 0 or p == pages - 1:
                log('  进度', p + 1, '/', pages, '新增', len(new))
            if len(batch) >= 500:
                append_jsonl(path, batch)
                batch = []
            time.sleep(0.12)
        append_jsonl(path, batch)
    log('政府采购网 完成，累计', len(seen))


# ---------------- 阳光采购平台 ----------------
YG_BASE = 'https://www.szygcgpt.com'
YG_LIST = YG_BASE + '/app/home/pageGGList.do'


def yg_list_page(page, rows=500):
    payload = {'page': page, 'rows': rows, 'xmLeiXing': '', 'caiGouType': 0,
               'ggLeiXing': 1, 'isShiShuGuoQi': '', 'isZhanLueYingJiWuZi': '', 'keyWords': ''}
    return http_json(YG_LIST, payload, {'Origin': YG_BASE, 'Referer': YG_BASE + '/ygcg/purchaseInfoList'})


def yg_detail(item):
    params = {'ggGuid': item.get('ggGuid', ''), 'bdGuid': item.get('bdGuid', ''),
              'ggLeiXing': item.get('ggLeiXing', 1), 'guid': item.get('guid', '')}
    q = urllib.parse.urlencode(params)
    for path in (('/app/etl/detail', '/app/home/detail.do') if str(item.get('dataSource')) == '1'
                 else ('/app/home/detail.do', '/app/etl/detail')):
        try:
            d = http_json(YG_BASE + path + '?' + q, None, {'Referer': YG_BASE + '/ygcg/purchaseInfoList'}, timeout=45)
            if d.get('data'):
                return d['data']
        except Exception:
            continue
    return None


def collect_ygcg_list():
    path = os.path.join(RAW, 'ygcg_list.jsonl')
    seen = set()
    for r in read_jsonl(path):
        seen.add((r.get('ggGuid'), r.get('bdGuid'), r.get('guid')))
    log('阳光采购 列表已有', len(seen))
    first = yg_list_page(1)
    total_pages = int(((first.get('data') or {}).get('totalPages')) or 0)
    log('阳光采购 总页数', total_pages)
    batch = []
    for p in range(1, total_pages + 1):
        if p > 1:
            try:
                d = yg_list_page(p)
            except Exception as e:
                log('  列表失败', p, e)
                continue
        else:
            d = first
        items = (d.get('data') or {}).get('list') or []
        new = [x for x in items if (x.get('ggGuid'), x.get('bdGuid'), x.get('guid')) not in seen]
        for x in new:
            seen.add((x.get('ggGuid'), x.get('bdGuid'), x.get('guid')))
        batch.extend(new)
        if p % 20 == 0 or p == total_pages:
            log('  列表进度', p, '/', total_pages, '累计', len(seen))
        if len(batch) >= 1000:
            append_jsonl(path, batch)
            batch = []
        time.sleep(0.05)
    append_jsonl(path, batch)
    log('阳光采购 列表完成', len(seen))


def collect_ygcg_details(workers=20):
    list_path = os.path.join(RAW, 'ygcg_list.jsonl')
    out_path = os.path.join(RAW, 'ygcg_detail.jsonl')
    done = set()
    for r in read_jsonl(out_path):
        done.add(r.get('_key'))
    items = []
    for r in read_jsonl(list_path):
        key = '%s|%s|%s' % (r.get('ggGuid'), r.get('bdGuid'), r.get('guid'))
        if key not in done:
            items.append((key, r))
    log('阳光采购 待抓详情', len(items), '已有', len(done))
    batch, failed = [], []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(yg_detail, it): (key, it) for key, it in items}
        for i, fut in enumerate(as_completed(futures), 1):
            key, it = futures[fut]
            try:
                detail = fut.result()
            except Exception:
                detail = None
            if detail:
                batch.append({'_key': key, 'data': detail})
            else:
                failed.append(it)
            if len(batch) >= 200:
                append_jsonl(out_path, batch)
                batch = []
            if i % 1000 == 0:
                log('  详情进度', i, '/', len(items), '失败', len(failed))
    append_jsonl(out_path, batch)
    with open(os.path.join(RAW, 'ygcg_failed.jsonl'), 'w', encoding='utf-8') as f:
        for x in failed:
            f.write(json.dumps(x, ensure_ascii=False) + '\n')
    log('阳光采购 详情完成，失败', len(failed))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('stage', choices=['sz', 'yg_list', 'yg_detail'])
    ap.add_argument('--workers', type=int, default=20)
    args = ap.parse_args()
    os.makedirs(RAW, exist_ok=True)
    if args.stage == 'sz':
        collect_szggzy()
    elif args.stage == 'yg_list':
        collect_ygcg_list()
    else:
        collect_ygcg_details(args.workers)
