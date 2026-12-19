#!/usr/bin/env python3
"""梦境整理 v2 —— 六阶段周期（只读，只产报告）

Pass0 显著性筛选 → Pass1 粗提炼 → Pass2 自我批判 → Pass3 修订 → Pass4 归纳 → Pass5 库内比对

用法：
  python3 /app/dream.py --budget-minutes 10 [--limit 12] [--folder X] [--batch 8]

原则：不改任何记忆文件；写回由主对话在人审批后执行；进度落 _dream/progress.json
"""
import argparse, difflib, datetime, json, os, re, sys, time, urllib.error, urllib.request
import subprocess
import notelog
import vec
from pathlib import Path

def _load_cfg():
    try:
        with open(os.environ.get('ABS_MEM_CONFIG', '/app/config.json'), encoding='utf-8') as fh:
            return json.load(fh) or {}
    except Exception:
        return {}

_CFG = _load_cfg()
DATA = Path(os.environ.get('ABS_MEM_DATA') or _CFG.get('data_dir') or '/data')
INDEX = Path(os.environ.get('ABS_MEM_INDEX') or _CFG.get('index_path') or '/index/index.sqlite')
PI_HOME = os.environ.get('PI_HOME', '/opt/pi-home')
PI_SCRIPT = os.environ.get('PI_SCRIPT', str(Path(PI_HOME) / 'dream.sh'))
OUT = DATA / '_dream'
PROG = OUT / 'progress.json'
def _ai_from_pi_models():
    """模型配置单一来源：pi 的 models.json → providers.gw（baseUrl + models[0].id）。"""
    p = Path(PI_HOME) / '.pi' / 'agent' / 'models.json'
    try:
        with open(p, encoding='utf-8') as fh:
            gw = ((json.load(fh) or {}).get('providers') or {}).get('gw') or {}
        url = str(gw.get('baseUrl') or '').rstrip('/')
        ms = gw.get('models') or []
        mid = str(ms[0].get('id') or '') if ms else ''
        return url, mid
    except Exception:
        return '', ''

GW, MODEL = _ai_from_pi_models()
KEY = os.environ.get('AI_API_KEY', '').strip()
SKIP_DIR = ('_作废', '_归档')
TOK = {'n': 0, 'calls': 0}


class Budget:
    def __init__(self, minutes):
        self.start = time.time()
        self.limit = max(1, minutes) * 60

    def left(self):
        return self.limit - (time.time() - self.start)

    def ok(self, need=30):
        return self.left() > need


B = None


def parse_md(p):
    t = p.read_text(encoding='utf-8', errors='ignore')
    m = re.match(r'^---\n(.*?)\n---\n', t, re.S)
    fm = m.group(1) if m else ''
    body = t[m.end():] if m else t

    def g(k):
        mm = re.search(r'^' + k + r':\s*(.*)$', fm, re.M)
        return (mm.group(1) if mm else '').strip().strip("'\"")
    return g, body


def get_dream_times(g):
    try:
        return int(str(g('dream_times') or 0).strip() or 0)
    except Exception:
        return 0


def set_dream_times(p, val):
    """只改 front-matter 的 dream_times，其余原样保留。"""
    try:
        t = Path(p).read_text(encoding='utf-8', errors='ignore')
    except Exception:
        return False
    m = re.match(r'^---\n(.*?)\n---\n', t, re.S)
    if not m:
        return False
    fm, rest = m.group(1), t[m.end():]
    line = 'dream_times: %d' % int(val)
    if re.search(r'^dream_times:.*$', fm, re.M):
        fm2 = re.sub(r'^dream_times:.*$', line, fm, count=1, flags=re.M)
    else:
        fm2 = fm + '\n' + line
    Path(p).write_text('---\n' + fm2 + '\n---\n' + rest, encoding='utf-8')
    return True


def load_prog():
    """分层进度：{history:{done,dormant,last_run}, knowledge:{...}}。老扁平结构自动归 history。"""
    try:
        d = json.loads(PROG.read_text(encoding='utf-8')) or {}
    except Exception:
        d = {}
    if 'done' in d or 'dormant' in d:
        d = {'history': {'done': list(d.get('done') or []),
                         'dormant': list(d.get('dormant') or [])}}
    out = {}
    for k in ('history', 'knowledge'):
        sub = d.get(k) or {}
        out[k] = {'done': list(sub.get('done') or []),
                  'dormant': list(sub.get('dormant') or []),
                  'last_run': str(sub.get('last_run') or '')}
    return out


def save_prog(prog):
    OUT.mkdir(parents=True, exist_ok=True)
    PROG.write_text(json.dumps(prog, ensure_ascii=False, indent=1), encoding='utf-8')


def _fresh_after(prog, ts):
    """该条在上次跑之后是否更新过——更新过就要重新整理，不能因 dream_times>0 永久跳过。"""
    try:
        sub = prog.get('history') if isinstance(prog.get('history'), dict) else prog
        last = str((sub or {}).get('last_run') or '')
    except Exception:
        last = ''
    return bool(last) and bool(ts) and str(ts) > last


def collect(limit, only_folder, prog):
    """候选事件：history 层 active，按时间从新到旧。

    时间取 frontmatter 的 updated_at，缺失时取 observed_at，再缺取文件名日期前缀。
    progress 里 done/dormant 的跳过；limit>0 时只取前 limit 条。
    """
    items = []
    skip_dormant = set(prog['dormant'])
    skip_done = set(prog['done'])
    for p in DATA.rglob('*.md'):
        if any(s in str(p) for s in SKIP_DIR):
            continue
        g, body = parse_md(p)
        if g('layer') != 'history' or g('status') not in ('active', ''):
            continue
        folder = g('folder') or '(无)'
        if only_folder and folder != only_folder:
            continue
        nid = g('id') or p.stem
        dt = get_dream_times(g)
        ts = str(g('updated_at') or g('observed_at') or '')
        if nid in skip_dormant:
            continue
        if nid in skip_done and dt > 0 and not _fresh_after(prog, ts):
            continue
        if not ts:
            _n = p.name[:8]
            ts = ('%s-%s-%s' % (_n[:4], _n[4:6], _n[6:8])) if _n.isdigit() else ''
        items.append({'id': nid, 'path': str(p), 'title': g('title'), 'type': g('type'),
                      'folder': folder, 'body': body, 'ts': ts,
                      'dt': get_dream_times(g)})
    # 主键：时间新→老；次键：做梦次数低→高（稳定排序，先排次键）
    items.sort(key=lambda x: x['dt'])
    items.sort(key=lambda x: x['ts'], reverse=True)
    if limit:
        items = items[:limit]
    return items


def collect_by_folder(prog, per_folder=12, only_folder=""):
    """簇归纳取料：按 folder 分组，每组取最近 per_folder 条（跳过已处理）。

    这样同组事件才可能成簇；按全局时间序取会散在各个 folder。
    """
    skip_dormant = set(prog["dormant"])
    skip_done = set(prog["done"])
    groups = {}
    for p in DATA.rglob("*.md"):
        if any(s in str(p) for s in SKIP_DIR):
            continue
        g, body = parse_md(p)
        if g("layer") != "history" or g("status") not in ("active", ""):
            continue
        folder = g("folder") or "(无)"
        if only_folder and folder != only_folder:
            continue
        nid = g("id") or p.stem
        dt = get_dream_times(g)
        ts = str(g("updated_at") or g("observed_at") or "")
        if nid in skip_dormant:
            continue
        if nid in skip_done and dt > 0 and not _fresh_after(prog, ts):
            continue
        if not ts:
            _n = p.name[:8]
            ts = ("%s-%s-%s" % (_n[:4], _n[4:6], _n[6:8])) if _n.isdigit() else ""
        groups.setdefault(folder, []).append({
            "id": nid, "path": str(p), "title": g("title"), "type": g("type"),
            "folder": folder, "body": body, "ts": ts, "dt": get_dream_times(g)})
    out = []
    for folder, arr in groups.items():
        arr.sort(key=lambda x: x["dt"])
        arr.sort(key=lambda x: x["ts"], reverse=True)
        arr = arr[:per_folder]
        if len(arr) >= 2:
            out.append((folder, arr))
    # 组间：按组内最新一条的时间新→老
    out.sort(key=lambda x: (x[1][0]["ts"] if x[1] else ""), reverse=True)
    return out


def call_ai(prompt, max_tokens=1600):
    if not GW:
        raise SystemExit('缺少模型网关配置（models.json providers.gw.baseUrl）')
    if not KEY:
        raise SystemExit('缺少 AI_API_KEY（容器环境变量）')
    if not MODEL:
        raise SystemExit('缺少模型配置（models.json providers.gw.models）')
    body = json.dumps({'model': MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                       'max_tokens': max_tokens, 'temperature': 0.2}).encode()
    req = urllib.request.Request(GW + '/chat/completions', data=body, method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', 'dream/2.0')
    req.add_header('Authorization', 'Bearer ' + KEY)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            out = json.loads(r.read().decode('utf-8', 'ignore'))
    except urllib.error.HTTPError as e:
        return None, 'HTTP %s: %s' % (e.code, e.read().decode('utf-8', 'ignore')[:160])
    except Exception as e:
        return None, 'call error: %s' % str(e)[:160]
    TOK['calls'] += 1
    TOK['n'] += int((out.get('usage') or {}).get('total_tokens') or 0)
    ch = (out.get('choices') or [{}])[0]
    txt = ((ch.get('message') or {}).get('content') or '')
    if not txt.strip():
        fr = ch.get('finish_reason') or '?'
        rc = ((out.get('usage') or {}).get('completion_tokens_details') or {}).get('reasoning_tokens')
        return None, 'empty content (finish=%s, reasoning_tokens=%s)' % (fr, rc)
    txt = re.sub(r'^```(?:json)?|```$', '', txt.strip(), flags=re.M).strip()
    m = re.search(r'\{.*\}', txt, re.S)
    if not m:
        return None, 'no json: ' + txt[:120]
    try:
        return json.loads(m.group(0)), ''
    except Exception as e:
        return None, 'bad json: %s' % e


def brief(it, maxlen=700):
    return {'id': it['id'], 'title': it['title'], 'type': it['type'],
            'body': re.sub(r'\s+', ' ', it['body'])[:maxlen]}


P0 = '''判断下列记忆是否值得“升华”（提炼出可复用判据）。
评分：0=纯流水无可复用结论；1=有结论但只对本次有效；2=有可复用判据；3=含跨事件通用规律。
只输出 JSON：{"scores":[{"id":"...","score":0,"why":"一句理由"}]}
输入：\n'''

P1 = '''为下列每条事件提炼“升华”（可复用判据）。先按四步想再落笔：
M1 这次与预期哪里不同；M2 根因是什么；M3 写成“若X则Y”/“先A再B否则C”；M4 从正文原样摘一句支撑。
规则：必须能判真假、能触发动作；禁止“要注意/很重要”这类空话；evidence 必须是原文连续片段且≥12 个汉字；reusable 仅当能脱离本事件。
写不出的条目直接跳过，不要硬凑。
只输出 JSON：{"lifts":[{"id":"...","lift":"...","evidence":"...","reusable":true}]}
输入：\n'''

P2 = '''你是审稿人。输入是 JSON：{"rules": 当前架构判据, "items": [{id,title,body,draft,refs}]}，refs 是从记忆库检索到的相关条目。
逐条完成两件事：
一、判定升华质量：A=可用；B=偏泛（有动作缺条件）；C=不合格（空话/无依据/记叙过程而非判据）。
  特别地：描述“当时做了什么改动”的句子是记叙不是判据，一律判 C。
二、判定与库内已有内容的关系，relation 取其一：
  new=库里没有
  better=已有类似但本条更准
  dup=已有等价条目
  superseded=本条与更新后的现行做法相反（已被取代）
  conflict=与现行判据矛盾
参考当前判据（rules）判断，不得只看字面相似。不要吹辅。
只输出 JSON：{"reviews":[{"id":"...","grade":"A","relation":"new","issue":"...","advice":"..."}]}
输入：
'''

P3 = '''按审稿意见修订升华，形成合格判据：含条件与动作，可判真假；evidence 必须是原文连续片段且≥12 个汉字；不得引入外部知识。
只输出 JSON：{"lifts":[{"id":"...","lift":"...","evidence":"...","reusable":true}]}
输入：\n'''

P4 = '''下列是若干条已审升华。找出能跨事件通用的规律：
- 主体相同 + 动作相同 + 结论一致才可合并；
- 取最抽象表述，差异化为条件分支；
- 若结论相反，标 conflict=true，不得强行归并。
限制：最多 3 条；每条 statement ≤ 60 字；不要输出分析过程、不要解释，只给 JSON。
只输出 JSON：{"clusters":[{"topic":"...","statement":"...","supports":["id1","id2"],"conflict":false}]}
输入：
'''

P5 = '''你是记忆库对比员。给定一条待建的归纳知识（statement）与从库里检索到的相关条目（refs）。
判定它与库内最强那一条的关系，relation 取其一：
  new=库里没有同类
  better=已有类似但本条更准
  dup=已有等价条目
  superseded=本条描述的现行做法已推翻库里那条
  conflict=与库里那条结论相反
只看语义，不要求字面相似；refs 为空或都无关时给 new。
只输出 JSON：{"relation":"new","ref_id":"","why":"一句理由"}
输入：
'''

def _log(msg, level="info", data=None):
    """写可选记录簿（NOTE_URL，sub=dream）。永不抛异常。"""
    try:
        notelog.note(msg, level=level, data=data if data is not None else {"sub": "dream"})
    except Exception:
        pass


VAGUE = re.compile(r'(要注意|注意要|很重要|需要重视|应当重视|加强|提升意识|多注意)')
JUDGE = re.compile(r'(先|再|必须|不要|否则|一律|只在|才能|只能|若|则)')
norm = lambda s: re.sub(r'\s+', '', s or '')


def vet(it, lift):
    ev = (lift.get('evidence') or '').strip()
    lf = (lift.get('lift') or '').strip()
    if not lf:
        return 'C', 'empty', '升华内容为空'
    if len(re.findall(r'[\u4e00-\u9fff]', ev)) < 12:
        return 'C', 'no_evidence', 'evidence 不足 12 个汉字'
    if norm(ev) not in norm(it['body']):
        return 'C', 'hallucinated', 'evidence 不在原文中'
    if VAGUE.search(lf) or not JUDGE.search(lf):
        return 'C', 'vague', '不像判据（缺条件/动作）'
    return 'A', '', ''


def kb_search(text, exclude_id='', limit=5):
    """在本地索引里按关键字片段检索相关记忆，供模型判断是否重复/已被取代。"""
    import sqlite3
    db = INDEX
    if not db.exists():
        return []
    frags = [f.strip() for f in re.split(r'[，。；：、,.;：\s]+', text or '') if len(f.strip()) >= 4][:4]
    if not frags:
        return []
    try:
        c = sqlite3.connect(str(db))
    except Exception:
        return []
    seen = {}
    for f in frags:
        try:
            rows = c.execute(
                "SELECT id,title,layer,updated,substr(body,1,200) FROM notes "
                "WHERE (title LIKE ? OR body LIKE ?) AND status='active' AND id<>? LIMIT 15",
                ('%' + f + '%', '%' + f + '%', exclude_id)).fetchall()
        except Exception:
            rows = []
        for r in rows:
            cur = seen.get(r[0])
            seen[r[0]] = (1 if cur is None else cur[0] + 1, r)
    c.close()
    top = sorted(seen.values(), key=lambda x: -x[0])[:limit]
    return [{'id': r[1][0], 'title': r[1][1], 'layer': r[1][2], 'updated': str(r[1][3])[:10],
             'snip': re.sub(r'\s+', ' ', r[1][4])[:150]} for _, r in top]


def current_rules(maxlen=1800):
    for p in DATA.rglob('*架构*abs-memory*总图*.md'):
        g, body = parse_md(p)
        i = body.find('■ 十二条硬判据')
        if i < 0:
            i = body.find('■ 十一条')
        if i < 0:
            i = 0
        return re.sub(r'\n{2,}', chr(10), body[i:i + maxlen])
    return ''


def kb_titles():
    out = []
    for p in DATA.rglob('*.md'):
        if any(s in str(p) for s in SKIP_DIR):
            continue
        g, _ = parse_md(p)
        if g('status') not in ('active', ''):
            continue
        t = g('title')
        if t:
            out.append(t)
    return out


def near_dup_lines(limit=12, thr=0.75, max_lit=0.30):
    """向量发现的近重对（只读、只列不合并）。字面重合高的已被关键词法覆盖，这里只看它漏的。"""
    import sqlite3
    db = INDEX
    if not db.exists():
        return ['（索引库不可用）']
    try:
        vec.configure(str(db))
        c = sqlite3.connect(str(db))
        rows = vec.near_dups(c, thr=thr, max_lit=max_lit, limit=limit)
        c.close()
    except Exception as e:
        return ['（向量近重不可用：%s）' % str(e)[:60]]
    if not rows:
        return ['（无）']
    out = []
    for r in rows:
        same = (r['a']['folder'] == r['b']['folder'])
        out.append('- cos %.3f ／ 字面 %.2f ／ %s' % (r['cos'], r['lit'], '同目录' if same else '跨目录'))
        out.append('    A [%s] %s' % (r['a']['folder'] or '(无)', r['a']['title'][:60]))
        out.append('    B [%s] %s' % (r['b']['folder'] or '(无)', r['b']['title'][:60]))
    return out


# ============================================================ 两层梦境（LAYER2 v1）
NEAR = {}        # id -> [(邻居id, cos)]，一轮算一次
NEAR_META = {}   # id -> (folder, title)


def load_near(thr=0.75, topk=3):
    """全库近重邻接表，一轮算一次，供各簇投影。"""
    global NEAR, NEAR_META
    try:
        import sqlite3
        db = INDEX
        vec.configure(str(db))
        c = sqlite3.connect(str(db))
        NEAR = vec.near_map(c, thr=thr, topk=topk)
        NEAR_META = {r[0]: (r[1] or '', r[2] or '')
                     for r in c.execute("SELECT id,folder,title FROM notes WHERE status='active'")}
        c.close()
    except Exception as e:
        NEAR, NEAR_META = {}, {}
        print('[near] 邻接表不可用：%s' % str(e)[:80])


def near_hint(items, limit=8):
    """给 pi 的近重参考：本组互近 + 组外近邻（标明目录）。只提示，不改计数规则。"""
    if not NEAR:
        return ''
    ids = set(x['id'] for x in items)
    lines, seen = [], set()
    for it in items:
        for oid, cos in NEAR.get(it['id'], []):
            key = tuple(sorted((it['id'], oid)))
            if key in seen:
                continue
            seen.add(key)
            same = oid in ids
            f, t = NEAR_META.get(oid, ('', ''))
            tag = '本组' if same else ('组外·%s' % (f or '无目录'))
            lines.append('- [%s] %s %s ↔ %s %s（cos %.2f）' % (
                tag, it['id'], (it.get('title') or '')[:22], oid, (t or '')[:22], cos))
            if len(lines) >= limit:
                return ('\n近重参考（向量，只作判断参考）：\n' + '\n'.join(lines) + '\n')
    if not lines:
        return ''
    return '\n近重参考（向量，只作判断参考）：\n' + '\n'.join(lines) + '\n'


def kb_delta_text(maxlen=900):
    """上一轮 knowledge 整理的改动摘要，给 L1 当「库内近期变化」。"""
    try:
        rps = sorted(OUT.glob('dream-knowledge-*.md'))
        if not rps:
            return ''
        t = rps[-1].read_text(encoding='utf-8', errors='ignore')
        m = re.search(r'## D0\. 本轮改动摘要\n(.*?)(?:\n## |\Z)', t, re.S)
        s = (m.group(1) if m else '').strip()
        if not s or s == '（无）':
            return ''
        return '\n库内近期变化（上一轮 knowledge 整理）：\n' + s[:maxlen] + '\n'
    except Exception:
        return ''


def _vec_rank_doc(text, topn=8):
    """用 document 任务算相似度（实测比 query 任务分离度好：同题 0.70~0.80，无关多在 0.60 以下）。"""
    try:
        import sqlite3, numpy as _np
        db = INDEX
        if not db.is_file() or not (text or '').strip():
            return []
        vec.configure(str(db))
        c = sqlite3.connect(str(db))
        ids, M = vec.vec_matrix(c)
        c.close()
        if not ids:
            return []
        qv = vec.embed(text[:1200], 'document')
        if not qv:
            return []
        a = _np.array(qv, dtype=_np.float32)
        a /= (_np.linalg.norm(a) + 1e-9)
        sims = M @ a
        o = _np.argsort(sims)[::-1][:min(topn, len(ids))]
        return [(ids[int(i)], float(sims[int(i)])) for i in o]
    except Exception:
        return []


def _vec_refs(text, exclude=(), topn=3, thr=0.60):
    """向量检索库内相似条（只读）：返回 [{id,title,folder,cos}]。"""
    try:
        import sqlite3
        db = INDEX
        if not db.is_file() or not (text or '').strip():
            return []
        rows = _vec_rank_doc(text, topn=topn + len(exclude) + 3)
        if not rows:
            return []
        c = sqlite3.connect(str(db))
        ex = set(str(x) for x in exclude)
        out = []
        for rid, cos in rows:
            if rid in ex or cos < thr:
                continue
            m = c.execute("SELECT title,folder FROM notes WHERE id=? AND status='active' "
                         "AND layer IN ('knowledge','profile')", (rid,)).fetchone()
            if not m:
                continue
            out.append({"id": rid, "title": m[0] or "", "folder": m[1] or "", "cos": cos})
            if len(out) >= topn:
                break
        c.close()
        return out
    except Exception:
        return []


def _vec_hint(items, thr=0.60, topn=5):
    """给 pi 的「库内近似条」：拿簇文本做一次向量检索，附 cos 与 id 写进提示。"""
    try:
        ids = set(str(x.get("id") or "") for x in items)
        text = " ".join(((x.get("title") or "") + " " + (x.get("body") or "")[:160]) for x in items)[:1200]
        refs = _vec_refs(text, ids, topn)
        if not refs:
            return ""
        lines = ["- [cos %.2f] %s 《%s》（%s）" % (r["cos"], r["id"], (r["title"] or "")[:34], r["folder"] or "无目录")
                 for r in refs]
        return ("\n库内近似条（向量检索，用于判 relation）：\n" + "\n".join(lines) +
                "\n规矩：cos ≥ 0.75 的条目基本就是同一条，relation 必须给 dup 或 better 并填 ref_id；0.60~0.75 作参考，自己判。\n")
    except Exception:
        return ""


def _cited_ids():
    """全库已被引用的 id：uuid 全量抽；h- 只从 knowledge/profile 抽（避免 history 自我命中）。"""
    ids = set()
    pat_u = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    pat_h = re.compile(r"h-[0-9a-f]{6,}")
    for p in DATA.rglob("*.md"):
        sp = str(p)
        if any(x in sp for x in SKIP_DIR) or "/conversations/" in sp or "/_dream/" in sp:
            continue
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        ids.update(pat_u.findall(t))
        head = t[:800]
        if "layer: knowledge" in head or "layer: profile" in head:
            ids.update(pat_h.findall(t))
    return ids


def cover_stats(found, cites=None):
    """逐条算覆盖：支撑事件里有几条已被库内引用。返回 [(序号,len,hit)]。"""
    if cites is None:
        cites = _cited_ids()
    out = []
    for i, k in enumerate(found, 1):
        sup = [str(x) for x in (k.get("supports") or [])]
        hit = sum(1 for x in sup if x in cites)
        out.append((i, len(sup), hit))
    return out


PD = """你是知识库的结构维护者。下面是一组主题相近的知识条（id / 标题 / 目录 / 正文）。
任务：判断它们的关系，给出唯一处置。
处置只取：
  merge    同一件事的不同表述或不同版本 → 给保留条与合并后正文
  split    一条里装了多个互不相干的判据 → 给拆法
  retitle  标题与正文不符、或标题太泛 → 给新标题
  relocate 目录或标签错位 → 给 folder 与 tags
  link     互补但不同 → 说明互补关系，不动正文
  keep     确无问题

硬规矩：
1. 判 merge 必须能说明两条在讲同一件可判真假的事；只是「相关」不算。
2. 合并后正文必须逐条比对原文，所有具体数值、路径、命令、端口、参数、ID 原样保留；
   不许抽象成「注意配置」「参数正确」这类空话。丢掉具体值即视为这次合并失败。
3. 合并后 source_events 取各条并集，不要丢任何一条。
4. 先调 abs_memory_grep 查库内是否还有第三条同主题条目漏在输入之外；查到就写进 reason。
5. 没把握就输出 keep，并在 reason 里写疑点，不要硬判。

只输出 JSON：
{"verdict":"merge|split|retitle|relocate|link|keep","keep":"","merge":[],"title":"","body":"","folder":"","tags":[],"reason":"","checked":[]}
输入：
"""


def brief_know(it, maxlen=700):
    b = re.sub(r"\s+", " ", it.get("body") or "")
    se = " / ".join(re.findall(r"[hkp]-[0-9a-f]{8,}", it.get("source_events") or ""))[:120]
    return "[%s] %s\n目录：%s；类型：%s；source_events：%s\n%s" % (
        it["id"], (it.get("title") or "")[:60], it["folder"], it.get("type") or "",
        se or "（空）", b[:maxlen])


def collect_knowledge(prog, limit=40, only_folder="", cap=8):
    """知识层取料：不按 folder，按向量近邻聚合（可跨目录）。

    返回 (clusters, singles)。clusters 每项 {folder, items}，singles 是没邻居的单条。
    """
    sub = prog['knowledge']
    skip_dormant = set(sub['dormant'])
    skip_done = set(sub['done'])
    pool = {}
    for p in DATA.rglob('*.md'):
        if any(s in str(p) for s in SKIP_DIR):
            continue
        g, body = parse_md(p)
        if g('layer') != 'knowledge' or g('status') not in ('active', ''):
            continue
        folder = g('folder') or '(无)'
        if only_folder and folder != only_folder:
            continue
        nid = g('id') or p.stem
        dt = get_dream_times(g)
        ts = str(g('updated_at') or g('observed_at') or '')
        if nid in skip_dormant:
            continue
        if nid in skip_done and dt > 0 and not _fresh_after(sub, ts):
            continue
        pool[nid] = {'id': nid, 'path': str(p), 'title': g('title'), 'type': g('type'),
                     'folder': folder, 'body': body, 'ts': ts,
                     'source_events': g('source_events'), 'dt': get_dream_times(g)}
    order = sorted(pool.values(), key=lambda x: x['ts'], reverse=True)
    grouped, clusters = set(), []
    for seed in order:
        if len(clusters) >= limit:
            break
        if seed['id'] in grouped:
            continue
        members = [seed['id']]
        coss = []
        for oid, cos in NEAR.get(seed['id'], []):
            if len(members) >= cap:
                break
            if oid in grouped or oid not in pool or oid == seed['id']:
                continue
            members.append(oid)
            coss.append(float(cos))
        if len(members) < 2:
            continue
        items = [pool[m] for m in members]
        clusters.append({'folder': '／'.join(sorted({x['folder'] for x in items})), 'items': items,
                         'cos_max': (max(coss) if coss else 0.0), 'cos_min': (min(coss) if coss else 0.0)})
        grouped.update(members)
    singles = [x for x in order if x['id'] not in grouped]
    return clusters, singles


def pi_dedupe(c, timeout=500):
    fn = "/tmp/dd_%s.md" % str(abs(hash(c["folder"] + c["items"][0]["id"])))[:8]
    body = "\n\n".join(brief_know(x) for x in c["items"])
    txt = PD + "\n\n=== 输入 ===\n组：%s（%d 条）\n\n%s\n" % (c["folder"], len(c["items"]), body)
    _sec = 0.0
    tools, usage = [], {}
    try:
        with open(fn, "w") as f:
            f.write(txt)
        _t0 = time.time()
        final, tools, usage, err = pi_run(["@" + fn], timeout)
        _sec = time.time() - _t0
    finally:
        try:
            os.unlink(fn)
        except Exception:
            pass
    if err:
        return None, err, _sec, tools, usage
    PI_STATS["sec"] += _sec
    PI_STATS["n"] += 1
    PI_STATS["checks"] += len(tools)
    m = re.search(r"\{.*\}", final, re.S)
    if not m:
        return None, "no json: " + final[:120], _sec, tools, usage
    try:
        return json.loads(m.group(0)), "", _sec, tools, usage
    except Exception as e:
        return None, "bad json: %s" % str(e)[:60], _sec, tools, usage


def run_knowledge_mode(a, prog, t_start):
    """知识层整理：近邻成簇 → 判 merge/split/retitle/relocate/link/keep（只产报告）。"""
    load_near(0.70, topk=3)
    if not NEAR:
        print('向量邻接表不可用，知识层无法成簇')
        _log('知识层跳过：向量邻接表不可用', level='warn', data={'sub': 'dream', 'phase': 'kd_start'})
        return 1
    cls, singles = collect_knowledge(prog, limit=10**9, only_folder=a.folder)
    cand = sum(len(c['items']) for c in cls)
    # 分档：cos 全程 ≥0.90 的簇不跑 pi，直接进报告当「建议直接合并」；其余按相似度从高到低排队
    hi = [c for c in cls if c.get('cos_min', 0.0) >= 0.90]
    rest = [c for c in cls if c.get('cos_min', 0.0) < 0.90]
    rest.sort(key=lambda c: -c.get('cos_max', 0.0))
    if a.kmax:
        rest = rest[:a.kmax]
    cls = rest
    print('[KD] 成簇 %d 个（覆盖 %d 条）／未成簇 %d 条' % (len(cls), cand, len(singles)))
    _log('知识层开始 clusters=%d covered=%d singles=%d' % (len(cls), cand, len(singles)),
         data={'sub': 'dream', 'phase': 'kd_start', 'clusters': len(cls)})

    res, empty, processed = [], [], []
    for i, c in enumerate(cls, 1):
        if not B.ok(60):
            break
        r, err, sec, tools, usage = pi_dedupe(c)
        if not r:
            empty.append((c, '失败: ' + str(err)[:60]))
            _log('知识簇%d %s 失败 %s' % (i, c['folder'], str(err)[:70]), level='warn',
                 data={'sub': 'dream', 'phase': 'kd_cluster', 'err': str(err)[:120],
                       'tools': [_tool_label(x, y) for x, y in tools]})
            continue
        processed.append(c)
        v = (r.get('verdict') or 'keep').strip()
        res.append({'folder': c['folder'], 'verdict': v,
                    'keep': r.get('keep') or '', 'merge': r.get('merge') or [],
                    'title': r.get('title') or '', 'body': r.get('body') or '',
                    'folder_new': r.get('folder') or '', 'tags': r.get('tags') or [],
                    'reason': (r.get('reason') or '')[:200],
                    'checked': r.get('checked') or [], 'sec': round(sec, 1),
                    'items': [(x['id'], x['title']) for x in c['items']]})
        print('[KD %d/%d] %s %d条 %.1fs → %s' % (i, len(cls), c['folder'][:18], len(c['items']), sec, v))
        _log('知识簇%d/%d %s %d条 %.1fs → %s' % (i, len(cls), c['folder'][:20], len(c['items']), sec, v),
             data={'sub': 'dream', 'phase': 'kd_cluster', 'folder': c['folder'],
                   'size': len(c['items']), 'sec': round(sec, 1), 'verdict': v,
                   'tools': [_tool_label(x, y) for x, y in tools], 'tokens': usage})

    if not res and empty:
        print('[KD] 全部簇无结论/失败，不写空转报告')
        _log('知识层全簇失败，跳过报告', level='warn',
             data={'sub': 'dream', 'phase': 'kd_skip', 'clusters': len(cls)})
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    rp = OUT / ('dream-knowledge-%s.md' % now.strftime('%Y%m%d-%H%M'))
    act = [x for x in res if x['verdict'] != 'keep']
    try:
        with open(OUT / 'metrics.jsonl', 'a', encoding='utf-8') as _mf:
            _mf.write(json.dumps({'ts': now.strftime('%Y-%m-%d %H:%M'), 'layer': 'knowledge',
                'clusters': len(cls) + len(hi), 'hi': len(hi), 'handled': len(res),
                'act': len(act), 'failed': len(empty), 'unrun': len(cls) - len(processed),
                'pi_calls': PI_STATS['n'], 'pi_sec': round(PI_STATS['sec'], 1),
                'minutes': round((time.time() - t_start) / 60, 1)}, ensure_ascii=False) + chr(10))
    except Exception:
        pass
    L = ["# 梦境报告（knowledge · 去重与结构整理）" + now.strftime('%Y-%m-%d %H:%M'), ""]
    L += ["| 元信息 | 值 |", "|---|---|",
          "| 引擎 | pi（知识层整理） |",
          "| 成簇 / 覆盖 | %d 簇 / %d 条 |" % (len(cls), cand),
          "| 未成簇（无近邻） | %d 条 |" % len(singles),
          "| 有处置 | %d 簇 |" % len(act),
          "| 判为 keep | %d 簇 |" % (len(res) - len(act)),
          "| 无结论 / 失败 | %d 簇 |" % len(empty),
          "| 高置信近重（cos≥0.90，未跑 pi） | %d 组 |" % len(hi),
          "| 未跑（下轮继续） | %d 簇 |" % (len(cls) - len(processed)),
          "| pi 耗时 | %.1fs ／ 核查 %d 次 |" % (PI_STATS["sec"], PI_STATS["checks"]),
          "| pi token | 输入 %d ／ 输出 %d ／ 缓存读 %d |" % (
              PI_USAGE["input"], PI_USAGE["output"], PI_USAGE["cacheRead"]),
          "| 实用时间 | %.1f 分钟 |" % ((time.time() - t_start) / 60), ""]

    L.append("## D0a. 高置信近重复（cos ≥ 0.90，纯向量，未跑 pi）")
    if hi:
        L.append("以下每组内部相似度全程 ≥0.90，基本是同一件事的不同版本；建议保留信息最全的一条、其余 superseded。")
        L.append("")
        for i, c in enumerate(hi, 1):
            L.append("- 组%d cos %.2f~%.2f：" % (i, c.get("cos_min", 0), c.get("cos_max", 0)))
            for it in c["items"]:
                L.append("    - %s 《%s》（%s）" % (it["id"], (it.get("title") or "")[:50], it.get("folder") or "无目录"))
    else:
        L.append("（无）")
    L.append("")

    L.append("## D0. 本轮改动摘要")
    if act:
        for x in act:
            if x['verdict'] == 'merge':
                L.append('- %s → 并入 %s' % ('、'.join(x['merge']), x['keep']))
            elif x['verdict'] == 'retitle':
                L.append('- %s 改题 → %s' % (x['keep'], x['title']))
            elif x['verdict'] == 'relocate':
                L.append('- %s 搬迁 → %s' % (x['keep'], x['folder_new'] or '?'))
            elif x['verdict'] == 'split':
                L.append('- 拆分 %s' % '、'.join(x['merge'] or [x['keep']]))
            elif x['verdict'] == 'link':
                L.append('- %s 关联 %s' % (x['keep'], '、'.join(x['merge'])))
    else:
        L.append('（无）')
    L.append("")

    for sec_name, keys, title in (
            ("D1", ('merge',), "合并建议"),
            ("D2", ('split', 'retitle', 'relocate'), "拆分 / 改题 / 搬迁"),
            ("D3", ('link',), "互补关联")):
        L.append("## %s. %s" % (sec_name, title))
        hit = [x for x in res if x['verdict'] in keys]
        if not hit:
            L += ["（无）", ""]
            continue
        for i, x in enumerate(hit, 1):
            L.append("### [%s%d] %s" % (sec_name, i, x['folder']))
            L.append("- 输入 %d 条：%s" % (len(x['items']), "、".join(a for a, _t in x['items'])))
            if x['keep']:
                L.append("- 保留：%s" % x['keep'])
            if x['merge']:
                L.append("- 处理：%s" % "、".join(x['merge']))
            if x['verdict'] == 'retitle' and x['title']:
                L.append("- 新标题：%s" % x['title'])
            if x['verdict'] == 'relocate':
                L.append("- 新目录：%s；标签：%s" % (x['folder_new'] or '?', "、".join(x['tags'])))
            if x['verdict'] == 'split' and x['body']:
                L.append("- 拆法：%s" % x['body'][:400])
            if x['reason']:
                L.append("- 理由：%s" % x['reason'])
            if x['checked']:
                L.append("- 核查 %d 次：%s" % (len(x['checked']), " | ".join(str(y) for y in x['checked'])[:200]))
            if x['verdict'] == 'merge' and x['body']:
                L.append("- 合并后正文：")
                L.append("```")
                L.append(x['body'][:2500])
                L.append("```")
            L.append("")

    L.append("## 无结论 / 失败的簇")
    for c, why in empty:
        L.append("- %s（%d 条）：%s" % (c["folder"], len(c["items"]), why))
    if not empty:
        L.append("（无）")
    L += ["", "---", "本报告只读不写。审批后由主对话执行合并/改题/搬迁；做梦不改库。"]

    rp.write_text("\n".join(L), encoding="utf-8")

    sub = prog['knowledge']
    bumped = 0
    for c in (processed + hi):
        for it in c["items"]:
            sub["done"].append(it["id"])
            if set_dream_times(it["path"], (it.get("dt") or 0) + 1):
                bumped += 1
    sub['last_run'] = now.strftime('%Y-%m-%d %H:%M')
    save_prog(prog)
    print("报告：%s" % rp)
    _log("知识层报告 %s 处置 %d / 待跑 %d / 计数+1 %d 条 / pi %.0fs" % (
        rp.name, len(res), len(cls) - len(processed), bumped, PI_STATS["sec"]),
         level="notice",
         data={"sub": "dream", "phase": "kd_report", "report": str(rp),
               "handled": len(res), "tokens": dict(PI_USAGE)})
    return 0



PI_TPL = '''你是记忆库审稿人。目标事件 id=%s。
1. 用 abs_memory_get(id="%s") 读全文。
2. 提炼一条升华：必须是可判真假的判据，并附 evidence（原文连续片段，至少12个汉字）。
3. 用 abs_memory_grep 或 abs_memory_search 查库内是否有同类条目、或已被推翻的现行做法，至少查2组关键词。
4. 调 abs_memory_rules() 看当前架构判据，判断是否冲突。
relation 只能取 new / better / dup / superseded / conflict 之一。
只输出 JSON：{"id","lift","evidence","reusable","relation","ref_id","reason","checked":[]}
工具调用不超过10次。
'''
REL_OK = ("new", "better", "dup", "superseded", "conflict")
PI_STATS = {"sec": 0.0, "n": 0, "checks": 0}


STOP = set("事件 记录 事实 踩坑 决策 方法 规范 复盘 记录 一次 实测 排查 结果 问题 原因 处理 情况".split())


def _title_tokens(t):
    s = re.sub(r"^(事件|记录|事实|踩坑|决策|方法|规范|复盘|设计)[：:]", "", t or "")
    toks = set()
    for w in re.findall(r"[\u4e00-\u9fff]{2,4}|[A-Za-z][A-Za-z0-9_.-]{2,}", s):
        if w not in STOP:
            toks.add(w.lower())
    return toks


def _jacc(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def cluster_items(items, cap=12, min_size=2, thr=None):
    """同一 folder 内按时间顺序切块（folder 本身即主题分组）。

    不按标题相似度切——中文标题描述各不相同，n-gram 相似会把同主题的事件拆散；
    而跨主题的规律交给模型在簇内判断（它会返回空）。
    """
    out = []
    if not items:
        return out
    folder = items[0].get("folder") or "(无)"
    for k in range(0, len(items), cap):
        chunk = items[k:k + cap]
        if len(chunk) >= min_size:
            out.append({"folder": folder, "items": chunk, "tokens": set()})
    return out


PC = '''你是记忆库的归纳者。下面是同一分组下的若干条事件（id / 标题 / 正文摘要）。
任务：只找【跨事件重复出现的规律】——同类根因、同一套判据、重复踩的同一个坑。
硬规矩：
1. 只有 ≥2 条事件都指向同一规律时才能出结论；单条独有的结论一律不出。
2. statement 必须是可判真假的判据（若X则Y / 先A再B否则C / 出现A即判定B），≤ 60 字，不许是“要注意/很重要”。
3. supports 列出支撑该结论的事件 id（至少 2 个，必须来自输入）。
4. 用 abs_memory_grep 或 abs_memory_search 查库内是否已有等价知识，relation 取 new / better / dup / superseded / conflict 之一，ref_id 填命中的条目。
5. 找不到规律就输出空数组，不要硬凑。
6. 输入末尾可能附「近重参考」：那表示两条很可能是同一件事的不同版本或不同切面。
   判为同一件事时 supports 里按 1 条计，不要把两个版本当两份独立证据；
   若确为同一规律的不同实例，仍按多条计，并在 why 里写明区别。
只输出 JSON：{"clusters":[{"statement":"","supports":[],"relation":"new","ref_id":"","why":"","checked":[]}]}
输入：
'''


PC_TPL = '''分组：%s（%d 条）
%s
'''


def brief_for_cluster(it, maxlen=320):
    body = re.sub(r"\s+", " ", it.get("body") or "")
    return "[%s] %s\n%s" % (it["id"], (it.get("title") or "")[:50], body[:maxlen])


TOOL_RE = re.compile(r"tools\.mcp__[A-Za-z0-9_]+__([A-Za-z0-9_]+)\s*\(")


def _js_obj(s):
    """解析 JS 对象字面量（键无引号、可单引号）成 dict，失败则退回 _raw。"""
    s = (s or "").strip()
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        pass
    t = re.sub(r"([{,])\s*([A-Za-z_$][\w$]*)\s*:", r'\1"\2":', s)
    t = re.sub(r"'([^'\\]*)'", r'"\1"', t)
    try:
        return json.loads(t)
    except Exception:
        return {"_raw": re.sub(r"\s+", " ", s)[:80]}


def _parse_tools(code):
    """从 codemode 的 JS 里按括号配平提取 (工具名, 参数字典)。"""
    out = []
    for m in TOOL_RE.finditer(code):
        i = m.end() - 1
        depth, j, q = 0, i, None
        while j < len(code):
            ch = code[j]
            if q:
                if ch == "\\":
                    j += 2
                    continue
                if ch == q:
                    q = None
            elif ch in "\"'`":
                q = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        out.append((m.group(1), _js_obj(code[i + 1:j])))
    return out
PI_USAGE = {"input": 0, "output": 0, "cacheRead": 0}


def _tool_label(name, args, maxlen=60):
    s = ""
    if isinstance(args, dict):
        for k in ("about", "id", "query", "pattern", "q", "title"):
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                s = v.strip()
                break
        if not s:
            s = json.dumps(args, ensure_ascii=False)
    elif isinstance(args, str):
        s = args
    s = re.sub(r"\s+", " ", str(s))[:maxlen]
    return "%s(%s)" % (str(name).replace("abs_memory_", ""), s)


def pi_run(args, timeout=500):
    """跑一次 pi（JSON 事件流）。返回 (final_text, tools, usage, err)。

    tools: [(工具名, 参数dict)]；usage: {input,output,cacheRead}
    """
    tools = []
    usage = {"input": 0, "output": 0, "cacheRead": 0}
    chunks = []
    try:
        pr = subprocess.run([PI_SCRIPT] + list(args), cwd=PI_HOME,
                            capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return "", tools, usage, "run: %s" % str(e)[:120]
    for line in (pr.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("type") != "message_end":
            continue
        m = ev.get("message") or {}
        if m.get("role") != "assistant":
            continue
        u = m.get("usage") or {}
        for k in ("input", "output", "cacheRead"):
            try:
                usage[k] += int(u.get(k) or 0)
            except Exception:
                pass
        txt = ""
        for c in (m.get("content") or []):
            if c.get("type") == "text":
                txt += c.get("text") or ""
            elif c.get("type") == "toolCall":
                code = ((c.get("arguments") or {}).get("code") or "")
                tools.extend(_parse_tools(code))
        if txt.strip():
            chunks.append(txt)
    for k in PI_USAGE:
        PI_USAGE[k] += usage[k]
    err = ""
    if pr.returncode != 0:
        err = re.sub(r"\s+", " ", (pr.stderr or "")).strip()[-200:] or ("exit %d" % pr.returncode)
    final = chunks[-1] if chunks else ""
    if not final and not err:
        err = "empty output"
    return final, tools, usage, err


def pi_judge(it, timeout=400):
    fn = "/tmp/tk_%s.md" % it["id"]
    try:
        with open(fn, "w") as f:
            f.write(PI_TPL % (it["id"], it["id"]) + chr(10) + chr(10) + brief(it))
        _t0 = time.time()
        final, tools, usage, err = pi_run(["@" + fn], timeout)
        sec = time.time() - _t0
    finally:
        try:
            os.unlink(fn)
        except Exception:
            pass
    if err:
        return None, err, sec, tools, usage
    m = re.search(r"\{.*\}", final, re.S)
    if not m:
        return None, "no json: " + final[:120], sec, tools, usage
    try:
        j = json.loads(m.group(0))
    except Exception as e:
        return None, "bad json: %s" % str(e)[:60], sec, tools, usage
    ok, code, why = vet(it, j)
    if ok != "A":
        return None, "vet %s: %s" % (code, why), sec, tools, usage
    if (j.get("relation") or "").strip() not in REL_OK:
        j["relation"] = "new"
    return j, "", sec, tools, usage


def pi_pass(items, B):
    judged, errs = {}, []
    for it in items:
        if not B.ok(45):
            break
        j, err, sec, tools, usage = pi_judge(it)
        if j:
            judged[it["id"]] = j
            set_dream_times(it["path"], (it.get("dt") or 0) + 1)
            PI_STATS["sec"] += sec
            PI_STATS["n"] += 1
            PI_STATS["checks"] += len(tools)
            _log("%s %s %.1fs relation=%s 工具%d" % (
                it["id"], (it["title"] or "")[:26], sec,
                j.get("relation") or "?", len(tools)),
                data={"sub": "dream", "id": it["id"], "sec": round(sec, 1),
                      "relation": j.get("relation"), "done": PI_STATS["n"],
                      "tools": [_tool_label(n, a) for n, a in tools],
                      "tokens": usage})
        else:
            errs.append((it, err))
            _log("%s 失败 %s" % (it["id"], str(err)[:80]), level="warn",
                 data={"sub": "dream", "id": it["id"], "err": str(err)[:120],
                       "tools": [_tool_label(n, a) for n, a in tools]})
    print("[PI] 审稿 %d · 失败 %d · %.1fs · 工具 %d 次" % (
        len(judged), len(errs), PI_STATS["sec"], PI_STATS["checks"]))
    return judged, errs


def pi_cluster(c, timeout=500):
    fn = "/tmp/ck_%s.md" % str(abs(hash(c["folder"] + c["items"][0]["id"])))[:8]
    body = "\n\n".join(brief_for_cluster(x) for x in c["items"])
    txt = (PC + PC_TPL % (c["folder"], len(c["items"]), body) + near_hint(c["items"])
           + _vec_hint(c["items"]) + kb_delta_text())
    try:
        with open(fn, "w") as f:
            f.write(txt)
        _t0 = time.time()
        final, tools, usage, err = pi_run(["@" + fn], timeout)
        _sec = time.time() - _t0
    finally:
        try:
            os.unlink(fn)
        except Exception:
            pass
    if err:
        return None, err, _sec, tools, usage
    PI_STATS["sec"] += _sec
    PI_STATS["n"] += 1
    PI_STATS["checks"] += len(tools)
    m = re.search(r"\{.*\}", final, re.S)
    if not m:
        return None, "no json: " + final[:120], _sec, tools, usage
    try:
        return json.loads(m.group(0)), "", _sec, tools, usage
    except Exception as e:
        return None, "bad json: %s" % str(e)[:60], _sec, tools, usage


def run_cluster_mode(a, groups, prog, t_start):
    """簇归纳模式：同组事件找跨事件规律，只产知识条建议。"""
    load_near(0.75, topk=3)
    sub = prog['history']
    items = [it for _f, arr in groups for it in arr]
    cls = []
    for _f, arr in groups:
        cls.extend(cluster_items(arr, cap=a.max_cluster, min_size=a.min_cluster))
    covered = sum(len(c["items"]) for c in cls)
    print("[Clu] 候选 %d → %d 簇（覆盖 %d 条）" % (len(items), len(cls), covered))
    _log("簇归纳开始 candidates=%d clusters=%d covered=%d" % (len(items), len(cls), covered),
         data={"sub": "dream", "phase": "cluster_start", "clusters": len(cls)})

    found = []
    empty = []
    processed = []
    for i, c in enumerate(cls, 1):
        if not B.ok(60):
            break
        r, err, sec, tools, usage = pi_cluster(c)
        if not r:
            empty.append((c, "失败: " + str(err)[:60]))
            _log("簇%d %s 失败 %s" % (i, c["folder"], str(err)[:70]), level="warn",
                 data={"sub": "dream", "phase": "cluster", "folder": c["folder"],
                       "err": str(err)[:120], "tools": [_tool_label(x, y) for x, y in tools]})
            continue
        processed.append(c)
        got = 0
        for k in (r.get("clusters") or []):
            st = (k.get("statement") or "").strip()
            sup = [str(x).strip() for x in (k.get("supports") or []) if str(x).strip()]
            if len(sup) < 2 or not st:
                continue
            rel = str(k.get("relation") or "new").strip().lower()
            ref_id = str(k.get("ref_id") or "").strip()
            why = (k.get("why") or "")[:140]
            refs = _vec_refs(st, sup, topn=3, thr=0.60)
            if refs and rel == "new":
                top = refs[0]
                _gap = top["cos"] - (refs[1]["cos"] if len(refs) > 1 else 0.0)
                if top["cos"] >= 0.75 and _gap >= 0.10:
                    rel = "dup"
                    ref_id = top["id"]
                    why = ("向量近似 %.2f（次近 %.2f）强制按已有处理；" % (top["cos"], _gap and (top["cos"] - _gap))) + why
                elif top["cos"] >= 0.70:
                    why = ("[近似 %.2f %s] " % (top["cos"], top["id"])) + why
            found.append({"folder": c["folder"], "statement": st, "supports": sup,
                          "relation": rel, "ref_id": ref_id, "why": why,
                          "approx": refs, "checked": k.get("checked") or [], "sec": round(sec, 1)})
            got += 1
        if not got:
            empty.append((c, "无跨事件规律"))
        print("[Clu %d/%d] %s %d条 %.1fs → %d" % (i, len(cls), c["folder"][:18], len(c["items"]), sec, got))
        _log("簇%d/%d %s %d条 %.1fs → %d 条结论" % (i, len(cls), c["folder"][:20], len(c["items"]), sec, got),
             data={"sub": "dream", "phase": "cluster", "folder": c["folder"], "size": len(c["items"]),
                   "sec": round(sec, 1), "found": got,
                   "tools": [_tool_label(x, y) for x, y in tools], "tokens": usage})

    if not found and cls and len(empty) == len(cls):
        print('[Clu] 全部簇无产出/失败，不写空转报告')
        _log('簇归纳全簇失败或无产出，跳过报告', level='warn',
             data={'sub': 'dream', 'phase': 'cluster_skip', 'clusters': len(cls)})
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    rp = OUT / ("dream-history-%s.md" % now.strftime("%Y%m%d-%H%M"))
    L = ["# 梦境报告（history · 簇归纳）" + now.strftime("%Y-%m-%d %H:%M"), ""]
    L += ["| 元信息 | 值 |", "|---|---|",
          "| 引擎 | pi（簇归纳） |",
          "| 候选 / 簇 / 覆盖 | %d / %d / %d 条 |" % (len(items), len(cls), covered),
          "| 产出知识条建议 | %d 条 |" % len(found),
          "| 无结论的簇 | %d 个 |" % len(empty),
          "| 未跑（下轮继续） | %d 个 |" % (len(cls) - len(processed)),
          "| pi 耗时 | %.1fs ／ 核查 %d 次 |" % (PI_STATS["sec"], PI_STATS["checks"]),
          "| pi token | 输入 %d ／ 输出 %d ／ 缓存读 %d |" % (
              PI_USAGE["input"], PI_USAGE["output"], PI_USAGE["cacheRead"]),
          "| 实用时间 | %.1f 分钟 |" % ((time.time() - t_start) / 60), ""]
    if found:
        _cites = _cited_ids()
        _raw = cover_stats(found, _cites)
        _order = sorted(range(len(found)), key=lambda i: (0 if _raw[i][2] < _raw[i][1] else 1, i))
        found = [found[i] for i in _order]
    else:
        _cites = set()
    cov = cover_stats(found, _cites) if found else []
    try:
        _dn = sum(1 for _i, n, h in cov if n and h == n)
        _pt = sum(1 for _i, n, h in cov if h and h < n)
        _nn = sum(1 for _i, n, h in cov if n and not h)
        with open(OUT / 'metrics.jsonl', 'a', encoding='utf-8') as _mf:
            _mf.write(json.dumps({'ts': now.strftime('%Y-%m-%d %H:%M'), 'layer': 'history',
                'candidates': len(items), 'clusters': len(cls), 'suggest': len(found),
                'landed': _dn, 'partial': _pt, 'none': _nn,
                'pi_calls': PI_STATS['n'], 'pi_sec': round(PI_STATS['sec'], 1),
                'minutes': round((time.time() - t_start) / 60, 1)}, ensure_ascii=False) + chr(10))
    except Exception:
        pass
    if cov:
        _dn = sum(1 for _i, n, h in cov if n and h == n)
        _pt = sum(1 for _i, n, h in cov if h and h < n)
        _nn = sum(1 for _i, n, h in cov if n and not h)
        L.insert(len(L) - 1, "| 覆盖核验 | 已落地 %d ／ 部分 %d ／ 全未落地 %d 条 |" % (_dn, _pt, _nn))
        landed = ["K%d" % i for i, n, h in cov if n and h == n]
        rest = [(i, n, h) for i, n, h in cov if not (n and h == n)]
        L.append("## C. 覆盖核验（自动算，先看这段再看 K 段）")
        L.append("口径：支撑事件只要已被任一 knowledge/profile 条引用，这条建议就算已落地；未落地也可能是库里有同题条但没引用这些出典，需再搜一次同题确认。")
        L.append("")
        L.append("- 可直接驳回（已落地）：%s" % ("、".join(landed) if landed else "无"))
        L.append("- 需要审批：%s" % ("；".join("K%d（%d/%d）" % (i, h, n) for i, n, h in rest) if rest else "无"))
        L.append("")
    L.append("## K. 建议新增知识条（≥2 条事件支撑）")
    if found:
        for i, k in enumerate(found, 1):
            L.append("### [K%d] %s" % (i, k["statement"]))
            L.append("- 分组：%s；支撑 %d 条：%s" % (k["folder"], len(k["supports"]), "、".join(k["supports"])))
            L.append("- 库内关系：%s%s" % (k["relation"], ("（ref=%s）" % k["ref_id"]) if k["ref_id"] else ""))
            if i - 1 < len(cov):
                _cn, _ch = cov[i - 1][1], cov[i - 1][2]
                L.append("- 覆盖：%d/%d 支撑事件已被引用%s" % (
                    _ch, _cn, "（已落地，可直接驳回）" if _cn and _ch == _cn else ""))
            if k.get("approx"):
                L.append("- 近似已有：%s" % "、".join("cos %.2f %s《%s》" % (
                    r["cos"], r["id"], (r["title"] or "")[:26]) for r in k["approx"][:2]))
            if k["why"]:
                L.append("- 理由：%s" % k["why"])
            if k["checked"]:
                L.append("- 核查 %d 次：%s" % (len(k["checked"]), " | ".join(str(x) for x in k["checked"])[:200]))
            L.append("")
    else:
        L += ["（无）", ""]
    L.append("## L. 近重发现（向量，只列不合并）")
    L += near_dup_lines(12)
    L.append("")
    L.append("## 无结论的簇")
    for c, why in empty:
        L.append("- %s（%d 条）：%s" % (c["folder"], len(c["items"]), why))
    if not empty:
        L.append("（无）")
    L += ["", "---", "本报告只读不写。审批后由主对话（非本服务）新建 knowledge 条并填 source_events。"]
    rp.write_text("\n".join(L), encoding="utf-8")

    bumped = 0
    for c in processed:
        for it in c["items"]:
            sub["done"].append(it["id"])
            if set_dream_times(it["path"], (it.get("dt") or 0) + 1):
                bumped += 1
    save_prog(prog)
    print("报告：%s" % rp)
    _log("簇归纳报告 %s 产出 %d 条 / 无结论簇 %d / 未跑 %d / 计数+1 %d 条 / pi %.0fs" % (
        rp.name, len(found), len(empty), len(cls) - len(processed), bumped, PI_STATS["sec"]),
         level="notice",
         data={"sub": "dream", "phase": "report", "report": str(rp), "K": len(found),
               "tokens": dict(PI_USAGE)})
    return 0


def main():
    global B
    ap = argparse.ArgumentParser()
    ap.add_argument('--budget-minutes', type=int, default=10)
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--folder', default='')
    ap.add_argument('--batch', type=int, default=8)
    ap.add_argument('--engine', default='pi', choices=['pi', 'llm'])
    ap.add_argument('--mode', default='cluster', choices=['cluster', 'single'])
    ap.add_argument('--min-cluster', type=int, default=2)
    ap.add_argument('--max-cluster', type=int, default=12)
    ap.add_argument('--per-folder', type=int, default=12)
    ap.add_argument('--layer', default='history', choices=['history', 'knowledge'])
    ap.add_argument('--kmax', type=int, default=0)
    a = ap.parse_args()
    B = Budget(a.budget_minutes)
    prog = load_prog()
    t_start = time.time()
    if a.layer == 'knowledge':
        return run_knowledge_mode(a, prog, t_start)
    if a.mode == 'cluster':
        groups = collect_by_folder(prog['history'], a.per_folder, a.folder)
        if not groups:
            print('没有可整理的分组（均已处理）')
            _log('簇归纳无候选', level='notice', data={'sub': 'dream', 'phase': 'start', 'mode': 'cluster'})
            return 0
        _log('簇归纳开始 groups=%d per_folder=%d 预算=%d分' % (len(groups), a.per_folder, a.budget_minutes),
             data={'sub': 'dream', 'phase': 'start', 'mode': 'cluster', 'groups': len(groups)})
        return run_cluster_mode(a, groups, prog, t_start)
    items = collect(a.limit, a.folder, prog)
    if not items:
        print('没有可整理的事件（均已完成或 dormant）')
        _log('无候选，本轮结束', level='notice', data={'sub': 'dream', 'phase': 'start'})
        return 0
    _log('批次开始 engine=%s limit=%d candidates=%d 预算=%d分 首条=%s' % (
        a.engine, a.limit, len(items), a.budget_minutes, (items[0]['title'] or '')[:24]),
        data={'sub': 'dream', 'phase': 'start', 'engine': a.engine,
              'candidates': len(items), 'first_ts': items[0].get('ts', '')})
    stats = {'dormant': [], 'final': [], 'dropped': [], 'clusters': [], 'dup': []}

    # Pass0 显著性
    scores = {}
    for i in range(0, len(items), a.batch):
        if not B.ok(60):
            break
        chunk = items[i:i + a.batch]
        r, err = call_ai(P0 + json.dumps([brief(x, 500) for x in chunk], ensure_ascii=False), 600)
        if not r:
            print('[Pass0] 失败:', err)
            break
        for s in (r.get('scores') or []):
            scores[str(s.get('id') or '').strip()] = (int(s.get('score') or 0), str(s.get('why') or '')[:80])
    if not scores:
        print('Pass0 未拿到任何评分，中止本次（不写进度）')
        return 1
    picked = []
    for it in items:
        sc, why = scores.get(it['id'], (1, '未评分'))
        if sc <= 1:
            stats['dormant'].append((it, sc, why))
            prog['dormant'].append(it['id'])
        else:
            picked.append(it)
    print('[Pass0] 候选 %d · 入选 %d · dormant %d' % (len(items), len(picked), len(stats['dormant'])))
    _log('Pass0 候选 %d 入选 %d dormant %d' % (len(items), len(picked), len(stats['dormant'])),
         data={'sub': 'dream', 'phase': 'pass0', 'picked': len(picked),
               'dormant': len(stats['dormant'])})

    if a.engine == 'pi':
        judged, errs = pi_pass(picked, B)
        byid = {x['id']: x for x in picked}
        for _it, _err in errs:
            stats['dropped'].append((_it, 'pi_fail', _err))
        for nid, j in judged.items():
            it = byid.get(nid)
            if not it:
                continue
            lf = {'lift': (j.get('lift') or '').strip(),
                  'evidence': (j.get('evidence') or '').strip(),
                  'reusable': bool(j.get('reusable'))}
            rel = str(j.get('relation') or 'new').strip().lower()
            if rel not in REL_OK:
                rel = 'new'
            rv = {'grade': 'A', 'relation': rel,
                  'issue': (j.get('reason') or '')[:220],
                  'ref_id': j.get('ref_id') or '',
                  'checked': j.get('checked') or []}
            g, code, detail = vet(it, lf)
            if g != 'A':
                stats['dropped'].append((it, code, detail))
            elif rel in ('superseded', 'conflict', 'dup'):
                stats['dropped'].append((it, 'relation:' + rel, rv['issue'][:140]))
            else:
                stats['final'].append((it, lf, rv))
        print('[PI] 采纳 %d · 丢弃 %d' % (len(stats['final']), len(stats['dropped'])))
    else:
        # Pass1 粗提炼
        raw = {}
        for i in range(0, len(picked), a.batch):
            if not B.ok(60):
                break
            chunk = picked[i:i + a.batch]
            r, err = call_ai(P1 + json.dumps([brief(x) for x in chunk], ensure_ascii=False), 2200)
            if not r:
                print('[Pass1] 失败:', err)
                break
            for lf in (r.get('lifts') or []):
                raw[str(lf.get('id') or '').strip()] = lf
        print('[Pass1] 初稿 %d 条' % len(raw))

        # Pass2 批判
        reviews = {}
        done = [x for x in picked if x['id'] in raw]
        rules = current_rules()
        refs_map = {}
        for x in done:
            try:
                refs_map[x['id']] = kb_search((x['title'] or '') + ' ' + (raw[x['id']].get('lift') or ''), x['id'], 4)
            except Exception:
                refs_map[x['id']] = []
        print('[Pass2] 规则 %d 字 · 参考 %d 条' % (len(rules), sum(len(v) for v in refs_map.values())))
        for i in range(0, len(done), a.batch):
            if not B.ok(60):
                break
            chunk = done[i:i + a.batch]
            items = [dict(brief(x, 600), draft=raw[x['id']], refs=refs_map.get(x['id']) or []) for x in chunk]
            r, err = call_ai(P2 + json.dumps({'rules': rules, 'items': items}, ensure_ascii=False), 1600)
            if not r:
                print('[Pass2] 失败:', err)
                break
            for rv in (r.get('reviews') or []):
                reviews[str(rv.get('id') or '').strip()] = rv
        print('[Pass2] 审稿 %d 条' % len(reviews))

        # Pass3 修订
        final = {}
        need = [x for x in done if x['id'] in reviews and reviews[x['id']].get('grade') in ('B', 'C')]
        keep = [x for x in done if x['id'] in reviews and reviews[x['id']].get('grade') == 'A']
        for x in keep:
            final[x['id']] = raw[x['id']]
        for i in range(0, len(need), a.batch):
            if not B.ok(60):
                break
            chunk = need[i:i + a.batch]
            payload = [dict(brief(x, 600), draft=raw[x['id']], review=reviews[x['id']], refs=refs_map.get(x['id']) or []) for x in chunk]
            r, err = call_ai(P3 + json.dumps(payload, ensure_ascii=False), 2200)
            if not r:
                print('[Pass3] 失败:', err)
                break
            for lf in (r.get('lifts') or []):
                final[str(lf.get('id') or '').strip()] = lf
        print('[Pass3] 定稿 %d 条' % len(final))

        # 本地硬门槛
        byid = {x['id']: x for x in picked}
        for nid, lf in final.items():
            it = byid.get(nid)
            if not it:
                continue
            g, code, detail = vet(it, lf)
            if g == 'A':
                stats['final'].append((it, lf, reviews.get(nid, {})))
            else:
                stats['dropped'].append((it, code, detail))

    # Pass4 归纳
    if stats['final'] and B.ok(60):
        payload = [{'id': it['id'], 'title': it['title'], 'lift': lf['lift']} for it, lf, _ in stats['final']]
        r, err = call_ai(P4 + json.dumps(payload, ensure_ascii=False), 1200)
        if r:
            for c in (r.get('clusters') or []):
                sup = [str(x) for x in (c.get('supports') or []) if str(x).strip()]
                if len(sup) >= 2 and not c.get('conflict'):
                    stats['clusters'].append({'topic': c.get('topic') or '',
                                              'statement': c.get('statement') or '',
                                              'supports': sup})
        else:
            print('[Pass4] 失败:', err)
    print('[Pass4] 归纳 %d 条' % len(stats['clusters']))

    # Pass5 库内比对（语义：先检索，再让模型判关系）
    if stats['clusters']:
        for c in stats['clusters']:
            if not B.ok(20):
                break
            refs = kb_search(c['statement'], '', 6)
            if not refs:
                continue
            r, err = call_ai(P5 + json.dumps({'statement': c['statement'], 'refs': refs}, ensure_ascii=False), 500)
            if not r:
                print('[Pass5] 判定失败:', err)
                continue
            rel = str(r.get('relation') or 'new').strip()
            if rel in ('dup', 'superseded', 'conflict'):
                c['dup'] = (str(r.get('ref_id') or ''), rel, str(r.get('why') or '')[:80])
    print('[Pass5] 疑似重复 %d 条' % sum(1 for c in stats['clusters'] if c.get('dup')))

    # 报告
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    rp = OUT / ('dream-%s.md' % now.strftime('%Y%m%d-%H%M'))
    L = ['# 梦境报告 ' + now.strftime('%Y-%m-%d %H:%M'), '']
    L.append('| 元信息 | 值 |')
    L.append('|---|---|')
    L.append('| 模型 | %s |' % MODEL)
    L.append('| 预算/实用 | %d 分钟 / %.1f 分钟 |' % (a.budget_minutes, (time.time() - t_start) / 60))
    L.append('| 输入候选 | %d 条 |' % len(items))
    L.append('| Pass0 入选 | %d 条 |' % len(picked))
    L.append('| 建议新增知识条 | %d 条 |' % len(stats['final']))
    L.append('| 建议归纳 | %d 条 |' % len(stats['clusters']))
    L.append('| 丢弃/dormant | %d 条 |' % (len(stats['dropped']) + len(stats['dormant'])))
    L.append('| 模型调用 / token | %d 次 / %d |' % (TOK['calls'], TOK['n']))
    if a.engine == 'pi' and PI_STATS['n']:
        L.append('| pi 引擎 | %d 条 / 总 %.1fs / 平均 %.1fs / 核查 %d 次 |' % (
            PI_STATS['n'], PI_STATS['sec'], PI_STATS['sec'] / PI_STATS['n'], PI_STATS['checks']))
        L.append('| pi token | 输入 %d ／ 输出 %d ／ 缓存读 %d |' % (
            PI_USAGE['input'], PI_USAGE['output'], PI_USAGE['cacheRead']))
    L.append('')
    L.append('## A. 建议新增知识条（逐条审批）')
    if stats['final']:
        for i, (it, lf, rv) in enumerate(stats['final'], 1):
            L.append('### [A%d] %s 《%s》' % (i, it['id'], (it['title'] or '')[:42]))
            _jt = (lf['lift'] or '').strip()
            for _pre in ('判据：', '判据:', '升华：', '升华:'):
                if _jt.startswith(_pre):
                    _jt = _jt[len(_pre):].lstrip()
                    break
            L.append('- 判据：%s' % _jt)
            L.append('- 依据：「%s」 ✅' % lf['evidence'])
            L.append('- reusable：%s；审稿：%s；库内关系：%s' % ('是' if lf.get('reusable') else '否', rv.get('grade', 'A'), rv.get('relation', 'new')))
            if rv.get('relation') in ('superseded', 'conflict', 'dup'):
                L.append('- ⚠ 关系提示 %s：%s' % (rv.get('relation'), (rv.get('issue') or '')[:100]))
            _cked = rv.get('checked') or []
            if _cked:
                L.append('- 核查 %d 次：%s' % (len(_cked), ' | '.join(str(x) for x in _cked)[:200]))
            L.append('')
    else:
        L.append('（无）')
        L.append('')
    L.append('## B. 建议归纳（跨事件，需 ≥2 条支撑）')
    if stats['clusters']:
        for i, c in enumerate(stats['clusters'], 1):
            L.append('### [K%d] %s' % (i, c['topic'] or '(无主题)'))
            L.append('- 判据：%s' % c['statement'])
            L.append('- 支撑 %d 条：%s' % (len(c['supports']), '、'.join(c['supports'])))
            if c.get('dup'):
                _rid, _rel, _why = c['dup']
                L.append('- ⚠ 与库内已有内容：%s（ref=%s）%s' % (_rel, _rid, _why))
            L.append('- 建议：新建 knowledge，source_events 填上面支撑 id')
            L.append('')
    else:
        L.append('（无）')
        L.append('')
    L.append('## C. 丢弃 / 休眠')
    for it, sc, why in stats['dormant']:
        L.append('- [%s] dormant（显著性 %d）：%s' % (it['id'], sc, why))
    for it, code, detail in stats['dropped']:
        L.append('- [%s] %s：%s' % (it['id'], code, detail))
    if not stats['dormant'] and not stats['dropped']:
        L.append('（无）')
    L.append('')
    L.append('---')
    L.append('本报告只读不写。审批后回复形如：「A1 A3 通过，K1 通过，A2 不要」；')
    L.append('审批通过后由主对话（非本服务）执行：A 段逐条 → 新建 knowledge 条并在 source_events 填入该事件 id；K 段 → 合并建条。本服务不参与写库。')
    rp.write_text('\n'.join(L), encoding='utf-8')
    for it, lf, _ in stats['final']:
        prog['done'].append(it['id'])
    for it, _code, _detail in stats['dropped']:
        prog['done'].append(it['id'])
    prog['done'] = list(dict.fromkeys(prog['done']))
    save_prog(prog)
    print('报告：%s' % rp)
    _log('报告 %s A=%d K=%d 丢弃=%d 调用=%d token=%d pi=%d条/%.0fs' % (
        rp.name, len(stats['final']), len(stats['clusters']), len(stats['dropped']),
        TOK['calls'], TOK['n'], PI_STATS['n'], PI_STATS['sec']),
        level='notice',
        data={'sub': 'dream', 'phase': 'report', 'report': str(rp),
              'A': len(stats['final']), 'K': len(stats['clusters']),
              'dropped': len(stats['dropped']), 'tokens': TOK['n'],
              'pi_tokens': dict(PI_USAGE)})
    print('A=%d K=%d 丢弃=%d dormant=%d 调用=%d token=%d' % (
        len(stats['final']), len(stats['clusters']), len(stats['dropped']),
        len(stats['dormant']), TOK['calls'], TOK['n']))
    return 0


if __name__ == '__main__':
    sys.exit(main())

# LAYER2 v1
