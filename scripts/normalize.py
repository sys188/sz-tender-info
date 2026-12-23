"""把两站原始采集数据归一化为统一字段，并生成平台数据文件与汇总表"""
import csv
import hashlib
import html
import json
import math
import os
import re
import time
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(ROOT, 'raw')
DATA = os.path.join(ROOT, 'data')
DETAILS = os.path.join(DATA, 'details')
os.makedirs(DETAILS, exist_ok=True)

CST = timezone(timedelta(hours=8))
METHODS = {1: '公开招标', 2: '邀请招标', 4: '单一来源', 6: '询价', 7: '竞争性谈判（磋商）',
           8: '竞争性磋商', 10: '竞价', 11: '直接采购', 99: '其他'}
HEAD_RE = re.compile(r'(?m)^\s*[一二三四五六七八九十]+[、．.]')


def iter_jsonl(path):
    if not os.path.exists(path):
        return
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except Exception:
                    pass


def read_jsonl(path):
    return list(iter_jsonl(path))


def clean_html(s):
    if not s:
        return ''
    s = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>|</table>|</span>|</td>|</th>', '\n', str(s))
    s = re.sub(r'(?i)<[^>]+>', '', s)
    s = html.unescape(s)
    s = s.replace('\u3000', ' ').replace('\r', '')
    s = re.sub(r'[ \t\xa0]+', ' ', s)
    # 搜索接口返回的是去标签纯文本：补回章节换行，便于按段落提取
    s = re.sub(r'(?<=。)(?=[一二三四五六七八九十]+[、．.])', '\n', s)
    s = re.sub(r'(?<=：)(?=[一二三四五六七八九十]+[、．.])', '\n', s)
    s = re.sub(r'(?<=。)(?=\d+[.．])', '\n', s)
    s = re.sub(r'(?<=：)(?=\d+[.．])', '\n', s)
    s = re.sub(r'[ \u3000]+(?=[一二三四五六七八九十]+、)', '\n', s)
    s = re.sub(r'\n\s*\n+', '\n', s)
    return s.strip()


def parse_date(text):
    if not text:
        return ''
    text = str(text)
    m = re.search(r'(20\d{2})\s*[年\-/\.]\s*(\d{1,2})\s*[月\-/\.]\s*(\d{1,2})\s*日?\s*(\d{1,2})\s*[点时:：]\s*(\d{1,2})', text)
    if m:
        return '%s-%02d-%02d %02d:%02d' % (m.group(1), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))
    m = re.search(r'(20\d{2})\s*[年\-/\.]\s*(\d{1,2})\s*[月\-/\.]\s*(\d{1,2})\s*日?', text)
    if m:
        return '%s-%02d-%02d' % (m.group(1), int(m.group(2)), int(m.group(3)))
    return ''


def ts_to_str(v):
    try:
        v = int(v)
        if v > 1e12:
            v = v / 1000
        return datetime.fromtimestamp(v, CST).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def amount_from_text(text):
    if not text:
        return None, ''
    t = str(text)
    m = re.search(r'[¥￥]\s*([\d,]+(?:\.\d+)?)', t)
    if m:
        try:
            return float(m.group(1).replace(',', '')), m.group(0).strip()
        except Exception:
            pass
    m = re.search(r'([\d,]+(?:\.\d+)?)\s*(亿元|万元|元)', t)
    if m:
        try:
            v = float(m.group(1).replace(',', ''))
            unit = m.group(2)
            v = v * (1e8 if unit == '亿元' else 1e4 if unit == '万元' else 1)
            return v, m.group(0).strip()
        except Exception:
            pass
    m = re.search(r'([\d,]{4,}\.\d{1,2})', t)
    if m:
        try:
            return float(m.group(1).replace(',', '')), m.group(1)
        except Exception:
            pass
    return None, ''


def extract_amount(text):
    if not text:
        return None, ''
    lines = text.split('\n')
    keys = ('项目预算', '预算金额', '采购预算', '招标预算', '预算价', '最高限价', '招标控制价', '控制金额')
    for line in lines:
        if any(k in line for k in keys):
            v, raw = amount_from_text(line)
            if v:
                return v, raw
    v, raw = amount_from_text(text[:2000])
    return v, raw


def extract_deadline(text):
    if not text:
        return ''
    for pat in (r'投标截止时间[^\n]{0,200}', r'应答文件提交截止时间[^\n]{0,200}',
                r'递交投标文件截止时间[^\n]{0,200}', r'谈判文件递交截止时间[^\n]{0,200}',
                r'响应文件递交截止时间[^\n]{0,200}',
                r'提交投标文件截止时间[\s\S]{0,160}?时间[：:]\s*[^\n]{0,80}',
                r'并于[^\n]{0,150}?前[\u4e00-\u9fa5]{0,6}(?:递交|提交|响应|接受)'):
        m = re.search(pat, text)
        if m:
            d = parse_date(m.group(0))
            if d:
                return d
    return ''


def extract_purchaser(text, title=''):
    if not text:
        return ''
    stop = r'(?:详细地址|地址|项目联系人|联系人|联系方式|联系电话|采购代理机构|2[.．])'
    m = re.search(r'采购人信息([\s\S]{0,400}?)名\s*称[：:]\s*([^\n]{2,80}?)(?=' + stop + r'|$)', text)
    if m and len(m.group(2).strip()) >= 2:
        return m.group(2).strip()
    m = re.search(r'(?:采购人|采购单位|招标单位|招标人)[：:]\s*([^\n]{2,60}?)(?=' + stop + r'|$)', text)
    if m and len(m.group(1).strip()) >= 2:
        return m.group(1).strip()
    return ''


def extract_requirement(text):
    if not text:
        return ''
    pats = [r'申请人的?资格要求', r'供应商资格要求', r'投标人的?资格要求', r'投标人资格要求',
            r'供应商资格条件', r'特定资格要求', r'资质要求', r'资格要求', r'资格条件']
    for pat in pats:
        matches = list(re.finditer(pat, text))
        if not matches:
            continue
        m = None
        for mm in matches:
            prefix = text[max(0, mm.start() - 8):mm.start()]
            if re.search(r'[二三四五六七八九十]+、\s*$', prefix) or mm.start() == 0 or text[mm.start() - 1] == '\n':
                m = mm
                break
        if m is None:
            m = matches[-1]
        start = m.start()
        line_start = text.rfind('\n', 0, start) + 1
        rest = text[line_start:]
        nxt = HEAD_RE.search(rest[2:])
        end = line_start + 2 + nxt.start() if nxt else min(len(text), line_start + 6000)
        seg = text[line_start:end].strip()
        if len(seg) < 15:
            continue
        return seg[:12000]
    return ''


def project_no(text):
    m = re.search(r'(?:项目编号|招标编号|采购项目编号)[：:]\s*([^\s；;，,]{3,40})', text)
    return m.group(1).strip() if m else ''


def normalize_sz():
    out = []
    seen = set()
    for r in iter_jsonl(os.path.join(RAW, 'szggzy_search.jsonl')):
        link = r.get('linkurl') or ''
        if link in seen:
            continue
        seen.add(link)
        text = clean_html(r.get('content'))
        title = html.unescape(re.sub(r'<[^>]+>', '', r.get('title') or '')).strip()
        amount, amount_raw = extract_amount(text)
        req = extract_requirement(text)
        purchaser = extract_purchaser(text, title)
        method = '公开招标' if '公开招标' in title else ('邀请招标' if '邀请招标' in title else '')
        out.append({
            'id': 'SZ-' + hashlib.md5((r.get('linkurl') or str(len(out))).encode('utf-8')).hexdigest(),
            'source': '深圳政府采购',
            'title': title,
            'publish': (r.get('infodate') or r.get('webdate') or '')[:16],
            'deadline': extract_deadline(text),
            'purchaser': purchaser,
            'requirement': req,
            'amount': amount,
            'amount_raw': amount_raw,
            'method': method,
            'project_no': project_no(text),
            'link': 'https://zfcg.szggzy.com:8084' + link if link.startswith('/') else link,
            'detail': req or text[:2000],
            'extra': {'region': '深圳', 'category': '招标公告'},
        })
    print('政府采购网 归一化', len(out))
    return out


def normalize_yg():
    details = {}
    for r in iter_jsonl(os.path.join(RAW, 'ygcg_detail.jsonl')):
        details[r.get('_key')] = r.get('data') or {}
    out = []
    seen = set()
    for r in iter_jsonl(os.path.join(RAW, 'ygcg_list.jsonl')):
        key = '%s|%s|%s' % (r.get('ggGuid'), r.get('bdGuid'), r.get('guid'))
        if key in seen:
            continue
        seen.add(key)
        d = details.get(key) or {}
        bd = d.get('bd') or {}
        gc = d.get('gc') or {}
        gg = d.get('ggDetail') or {}
        title = r.get('ggName') or gg.get('title') or bd.get('bdName') or ''
        req = str(bd.get('ziZhiYaoQiu') or '').strip()
        joint = str(bd.get('lianHeTiYaoQiu') or '').strip()
        if joint and joint not in ('无', 'null'):
            req = (req + '\n联合体要求：' + joint).strip()
        if not req:
            m = re.search(r'(?:资格要求|资质要求)([\s\S]{0,2000})', clean_html(gg.get('ggNeiRong')))
            req = m.group(1).strip() if m else ''
        amount = bd.get('bdHeTongGuJia')
        try:
            amount = float(amount) if amount not in (None, '') else None
        except Exception:
            amount = None
        amount_raw = ''
        if amount:
            amount_raw = '%.2f元' % amount
        else:
            amount, amount_raw = amount_from_text(bd.get('purchaseControlPriceExplain'))
        deadline = ts_to_str(bd.get('tbWJDiJiaoEndTime')) or ts_to_str(r.get('wjEndTime'))
        purchaser = gc.get('zbrName') or r.get('zbRName') or ''
        method = METHODS.get(int(r.get('zbFangShi') or 0), '')
        q = {'com': 'Purchase', 'guid': r.get('guid'), 'ggGuid': r.get('ggGuid'),
             'bdGuid': r.get('bdGuid'), 'ggLeiXing': r.get('ggLeiXing', 1),
             'dataSource': r.get('dataSource')}
        link = 'https://www.szygcgpt.com/ygcg/detailTop?' + '&'.join(
            k + '=' + str(v or '') for k, v in q.items())
        scope = clean_html(bd.get('zbFanWei'))[:4000]
        contact = ' / '.join(str(x) for x in (gc.get('lianXiRenName'), gc.get('lianXiRenPhone')) if x)
        out.append({
            'id': 'YG-' + hashlib.md5((str(r.get('ggGuid', '')) + '|' + str(r.get('bdGuid', ''))).encode('utf-8')).hexdigest(),
            'source': '深圳阳光采购平台',
            'title': title,
            'publish': ts_to_str(r.get('faBuTime')) or ts_to_str(gg.get('publishTime')),
            'deadline': deadline,
            'purchaser': purchaser,
            'requirement': req,
            'amount': amount,
            'amount_raw': amount_raw,
            'method': method,
            'project_no': r.get('bdBH') or bd.get('bdBH') or '',
            'link': link,
            'detail': (req + '\n\n采购范围：' + scope + '\n联系人：' + contact).strip(),
            'extra': {'region': gc.get('xmDiZhi') or '深圳', 'category': '招标公告',
                      'fund': gc.get('ziJinLaiYuanStr') or ''},
        })
    print('阳光采购 归一化', len(out))
    return out


def write_outputs(records):
    import gzip
    src_code = {'深圳政府采购': 0, '深圳阳光采购平台': 1}
    index = []
    for i, r in enumerate(records):
        idx = i // 1000
        rec = [r['id'], src_code.get(r.get('source'), 0), r.get('title') or '',
               r.get('publish') or '', r.get('deadline') or '', r.get('purchaser') or '',
               r.get('amount') or 0, r.get('method') or '', r.get('project_no') or '',
               idx, r.get('link') or '']
        index.append(rec)
    with gzip.open(os.path.join(DATA, 'index.json.gz'), 'wt', encoding='utf-8', compresslevel=6) as f:
        json.dump(index, f, ensure_ascii=False, separators=(',', ':'))
    # 详情分块供旧版平台兼容，新的线上平台直接跳转原文，不再加载分块
    details = []
    for i, r in enumerate(records):
        idx = i // 1000
        if len(details) <= idx:
            details.extend([[] for _ in range(idx + 1 - len(details))])
        details[idx].append([r['id'], r.get('requirement') or '', r.get('link') or '', r.get('extra') or {}])
    for i, chunk in enumerate(details):
        with gzip.open(os.path.join(DETAILS, 'chunk_%03d.json.gz' % i), 'wt', encoding='utf-8', compresslevel=6) as f:
            json.dump(chunk, f, ensure_ascii=False, separators=(',', ':'))
    # 汇总表：金额列为项目预算，去掉「方式」与「单位要求」
    csv_path = os.path.join(ROOT, '招标信息汇总表.csv')
    with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['id', 'source', 'title', 'publish', 'deadline', 'purchaser',
                    '项目预算（元）', '项目预算原文', 'project_no', 'link'])
        for r in records:
            w.writerow([r.get('id'), r.get('source'), r.get('title'), r.get('publish'), r.get('deadline'),
                        r.get('purchaser'), r.get('amount'), r.get('amount_raw'),
                        r.get('project_no'), r.get('link')])
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = Workbook()
        ws = wb.active
        ws.title = '招标信息汇总'
        headers = ['序号', '来源平台', '公告标题', '发布日期', '招标截止时间', '招标单位',
                   '项目预算（元）', '项目预算原文', '项目编号', '公告链接']
        ws.append(headers)
        for c in range(1, len(headers) + 1):
            cell = ws.cell(1, c)
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='1F4E79')
            cell.alignment = Alignment(vertical='center')
        for i, r in enumerate(records, 1):
            ws.append([i, r.get('source'), r.get('title'), r.get('publish'), r.get('deadline'),
                       r.get('purchaser'), r.get('amount'), r.get('amount_raw'),
                       r.get('project_no'), r.get('link')])
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = 'A1:J%d' % (len(records) + 1)
        widths = [8, 20, 55, 18, 18, 32, 18, 20, 24, 50]
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[chr(64 + i) if i <= 26 else 'A'].width = w
        wb.save(os.path.join(ROOT, '招标信息汇总表.xlsx'))
        print('Excel 已生成')
    except Exception as e:
        print('Excel 生成失败', e)
    print('记录数', len(records), '分块数', len(details))


if __name__ == '__main__':
    sz = normalize_sz()
    yg = normalize_yg()
    records = sz + yg
    # 按截止时间倒序（无截止时间的放后面）
    records.sort(key=lambda r: (r.get('deadline') or ''), reverse=True)
    write_outputs(records)
