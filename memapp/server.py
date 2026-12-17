#!/usr/bin/env python3
# abs-memory M0 : 绝对唯一真实记忆
import json, os, re, sqlite3, subprocess, hashlib, unicodedata
from pathlib import Path
from datetime import datetime, timezone
import yaml
from mcp.server.fastmcp import FastMCP

CFG = json.load(open(os.environ.get("ABS_MEM_CONFIG", "/app/config.json"), encoding="utf-8"))
DATA = Path(CFG["data_dir"])
INDEX = Path(CFG["index_path"])
GIT_SSH = CFG.get("git_ssh_command", "")
LAYERS = ("profile", "knowledge", "history")
TYPE_STANDARD = ("事件","事实","记录","实体","纪律","决策","踩坑","方法","项目","偏好")
# 检索层权重：定稿层优先，过程层微降但不压死（匹配度更高时仍可翻盘）
LAYER_W = {"knowledge": 1.18, "profile": 1.25, "history": 0.92}

def type_norm(t):
    """把任意 type / 标题前缀归一到 TYPE_STANDARD。"""
    t = (t or "").strip()
    t = re.sub(r"^[★\s]+", "", t)
    t = re.sub(r"^[\[【]", "", t)
    t = re.sub(r"[\]】]$", "", t)
    tl = t.lower()
    if not t: return "记录"
    if t in TYPE_STANDARD: return t
    if "事件" in t or tl in ("event", "ops"): return "事件"
    if any(k in t for k in ("纪律","规则","规矩","铁律","红线","约束","原则","约定","硬规则")) or tl == "rule": return "纪律"
    if "偏好" in t or "习惯" in t: return "偏好"
    if any(k in t for k in ("踩坑","坑","教训","经验","复盘","排障","排故","故障","事故","pitfall","风险","现象","纠正","纠错")): return "踩坑"
    if "事实" in t or tl == "fact": return "事实"
    if any(k in t for k in ("方法","实操","做法","流程","手册","指南","howto","速查","配方")): return "方法"
    if any(k in t for k in ("决策","决定","方案","选型","策略","计划","需求","评估","构想","设计","转向","讨论","思路","放弃")): return "决策"
    if any(k in t for k in ("项目","里程碑","预研","研究","任务","调研")): return "项目"
    if any(k in t for k in ("设备","资产","实体","工具","档案","硬件","快照","基建")): return "实体"
    if any(k in t for k in ("环境","参数","规格","澄清","概念","结论","定论","口径","确认","取证","数据","现状","限制","出处","知识","实测")): return "事实"
    return "记录"
SECRET_RE = re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+|ghp_[A-Za-z0-9]{20,}")
DATE_RE = re.compile(r"[（(]?\s*20\d{2}[-/.]\d{1,2}([-/.]\d{1,2})?\s*[)）]?\s*$")
BRACKET_RE = re.compile(r"^\[[^\]]+\]\s*")
mcp = FastMCP("abs-memory")
CONV_DIR_NAME = "conversations"

def git(*args):
    env = dict(os.environ)
    if GIT_SSH: env["GIT_SSH_COMMAND"] = GIT_SSH
    return subprocess.run(("git",) + args, capture_output=True, text=True, env=env, cwd=str(DATA))

def norm_title(t):
    return DATE_RE.sub("", BRACKET_RE.sub("", (t or "").strip())).strip()

def slugify(t):
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", t)[:40].strip("-")
    return s or "note"

def now_iso():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")

def parse_md(p):
    txt = p.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", txt, re.S)
    if not m: return {}, txt
    try: meta = yaml.safe_load(m.group(1)) or {}
    except Exception: meta = {}
    return meta, m.group(2)

def dump_md(meta, body):
    return "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n\n" + body.rstrip() + "\n"

FOLDER_WL = ("身体", "项目", "技术", "知识", "目标", "档案", "偏好与纪律", "事件", "设备", "Operit", "环境事实", "凭据", "审批")

FOLDER_MAP = {
    "技术笔记": "技术", "技术实践": "技术", "工作方法": "技术", "运维": "技术", "技巧": "技术",
    "纪律": "偏好与纪律", "规则": "偏好与纪律", "红线": "偏好与纪律",
    "系统操作规则": "偏好与纪律", "偏好": "偏好与纪律",
    "设备档案": "设备", "资产": "设备",
    "决策依据": "档案", "参考": "档案", "归档": "档案",
    "通用": "档案", "排障与复盘": "档案", "坑": "档案", "未分类": "档案", "工具实体": "档案",
    "网络": "环境事实", "基建": "环境事实", "基础设施": "环境事实", "PVE": "环境事实",
    "记忆机制": "Operit", "技能库": "Operit",
    "Hermes迁移": "项目", "抖音本地库": "项目", "redroid": "项目",
}


def folder_norm(folder):
    """folder 一级只允许白名单；同义目录自动映射，未知一级归到档案。二级自由。"""
    f = (folder or "").strip().replace("\\", "/")
    parts = [x for x in f.split("/") if x and x not in (".", "..")]
    if not parts:
        return ""
    top = parts[0]
    if top not in FOLDER_WL:
        top = FOLDER_MAP.get(top, "档案")
    return "/".join([top] + parts[1:])


def _relocate(p, meta):
    """归位：superseded/deleted → <layer>/_作废，archived → <layer>/_归档，active → <layer>/<folder>。"""
    layer = str(meta.get("layer") or "")
    if layer not in ("profile", "knowledge", "history"):
        return p
    st = str(meta.get("status") or "active")
    if st in ("superseded", "deleted"):
        base = DATA / "_作废"
    elif st == "archived":
        base = DATA / "_归档"
    elif layer == "profile":
        base = DATA / "profile"
    else:
        f = folder_norm(meta.get("folder"))
        base = (DATA / f) if f else (DATA / "_未分类")
    base.mkdir(parents=True, exist_ok=True)
    dst = base / p.name
    if dst.resolve() == p.resolve():
        return p
    i = 1
    while dst.exists():
        dst = base / (p.stem + "-" + str(i) + p.suffix)
        i += 1
    p.rename(dst)
    _sc = p.with_name(p.stem + ".assets.json")
    if _sc.exists():
        _dsc = dst.with_name(dst.stem + ".assets.json")
        j = 1
        while _dsc.exists():
            _dsc = dst.with_name(dst.stem + "-" + str(j) + ".assets.json")
            j += 1
        _sc.rename(_dsc)
    return dst


def _taglist(v):
    """tags 归一：接受 list 或字符串（含 JSON 数组残留的方括号与引号）。"""
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        items = [str(x) for x in v]
    else:
        s = str(v).strip()
        if s.startswith('[') and s.endswith(']'):
            s = s[1:-1]
        s = s.replace('"', ' ').replace("'", ' ')
        items = re.split(r'[,;\u3001\s]+', s)
    out, seen = [], set()
    for x in items:
        x = str(x).strip().strip('"\u0027')
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _rename_by_title(p, meta, id_hint=''):
    """标题变了就把文件名同步过去（保留日期前缀与 id 后缀），侧车一起搬。"""
    t = str(meta.get('title') or '').strip()
    rid = str(meta.get('id') or id_hint or '')
    if not t:
        return p
    if slugify(t)[:48] in p.stem:
        return p
    m = re.match(r'^(\d{8})-', p.name)
    prefix = m.group(1) if m else datetime.now().strftime('%Y%m%d')
    stem = '%s-%s' % (prefix, slugify(t)[:48])
    if rid:
        stem += '-' + rid[:8]
    dst = p.with_name(stem + '.md')
    if dst == p:
        return p
    j = 1
    while dst.exists():
        dst = p.with_name('%s-%d.md' % (stem, j))
        j += 1
    p.rename(dst)
    sc = p.with_name(p.stem + '.assets.json')
    if sc.exists():
        sc.rename(dst.with_name(dst.stem + '.assets.json'))
    return dst


def con():
    c = sqlite3.connect(str(INDEX))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY, path TEXT, layer TEXT, type TEXT, title TEXT, folder TEXT, tags TEXT, status TEXT, updated TEXT, created TEXT, body TEXT)")
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(id UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2')")
    c.execute("CREATE TABLE IF NOT EXISTS convs(chat_id TEXT PRIMARY KEY, path TEXT, title TEXT, created TEXT, updated TEXT, msg_count INTEGER, exported TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS prov(rid TEXT PRIMARY KEY, src_ids TEXT, chat_id TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS note_tags(rid TEXT NOT NULL, tag_raw TEXT, tag_norm TEXT NOT NULL, PRIMARY KEY(rid, tag_norm))")
    c.execute("CREATE INDEX IF NOT EXISTS idx_nt_tag ON note_tags(tag_norm)")
    c.execute("CREATE TABLE IF NOT EXISTS note_vecs(id TEXT PRIMARY KEY, h TEXT, v BLOB)")
    for _col in ("lift", "source_events"):
        try:
            c.execute("ALTER TABLE notes ADD COLUMN %s TEXT" % _col)
        except Exception:
            pass
    return c

def _lift_mark(lift, srcs):
    n = len([x for x in str(srcs or "").split("|") if x.strip()])
    return (" · ←出典%d" % n) if n else ""


# ---- 向量召回（hybrid / auto）：实现见 vec.py，检索与梦境共用一份 ----
import vec as _vec
_vec.configure(str(INDEX))
VEC_ON = _vec.VEC_ON
_embed = _vec.embed
_vec_text = _vec.vec_text
_vec_put = _vec.vec_put
_vec_matrix = _vec.vec_matrix
_vec_rank = _vec.vec_rank


def _need_vec(scored, toks, ws):
    """auto 模式的升挡判据：关键词够强就不碰 NPU。"""
    if not scored:
        return True
    if len(toks or []) <= 1:
        return True
    try:
        cover = float(scored[0][1]) / float(max(1, len(toks)))
    except Exception:
        cover = 0.0
    if cover < 0.5:
        return True
    try:
        if max(ws or [0.0]) < 1.0:
            return True
    except Exception:
        pass
    return False


def _vec_note(why):
    if why == "npu":
        return "（向量未启用：NPU 离线或超时，本次为纯关键词结果）"
    if why == "nodata":
        return "（向量未启用：向量表为空，本次为纯关键词结果）"
    return ""


def _hybrid_render(q, scored, limit, toks, ws):
    """返回 (文本, 失败原因)。失败原因：'' 正常 / 'npu' / 'nodata'。"""
    c = con()
    try:
        vr = _vec_rank(c, q, 30)
        if vr is None:
            return "", "npu"
        if not vr:
            return "", "nodata"
        kw = {}
        for i, (s, hit, r, body) in enumerate(scored):
            kw[r[0]] = (i, s, hit, r, body)
        vp = {rid: (j, cos) for j, (rid, cos) in enumerate(vr)}
        allids = set(kw) | set(vp)
        def _rrf(rid):
            a = 1.0 / (60 + kw[rid][0] + 1) if rid in kw else 0.0
            b = 1.0 / (60 + vp[rid][0] + 1) if rid in vp else 0.0
            return a + b
        mix = sorted(allids, key=_rrf, reverse=True)[:limit]
        need = [rid for rid in mix if rid not in kw]
        extra = {}
        if need:
            marks = ",".join("?" * len(need))
            for row in c.execute("SELECT n.id,n.layer,n.title,n.type,n.folder,n.status,n.body,n.updated,n.created,n.lift,n.source_events FROM notes n WHERE n.id IN (" + marks + ")", need):
                extra[row[0]] = row
        out = ["混合检索（关键词 %d 条 + 向量 %d 条 → RRF 前 %d）" % (len(kw), len(vp), len(mix))]
        for rid in mix:
            if rid in kw:
                _i, s, hit, r, body = kw[rid]
            else:
                r = extra.get(rid)
                if not r:
                    continue
                s, hit, body = 0.0, 0, r[6] or ""
            cos = vp.get(rid)
            if rid in kw and cos:
                src = "字面+语义"
            elif rid in kw:
                src = "字面"
            else:
                src = "语义"
            tail = "· 词%d/%d · %s" % (hit, len(toks), src)
            if cos:
                tail += " · 向%.2f" % cos[1]
            if rid in kw:
                tail += " · 分%.2f" % s
            out.append("- [%s] %s · %s · %s %s%s" % (
                r[1], r[2], r[3] or "-", r[4] or "-", tail,
                _lift_mark(r[9] if len(r) > 9 else "", r[10] if len(r) > 10 else "")))
            snip = re.sub(r"\s+", " ", str(body or "")[:130]).strip()
            if snip:
                out.append("    " + snip)
        return "\n".join(out), ""
    finally:
        try:
            c.close()
        except Exception:
            pass


def _fts_text(s):
    return ' '.join(_seg('' if s is None else str(s)))

def _norm_tag(t):
    return unicodedata.normalize('NFKC', str(t or '')).strip().lower()

def _fts_candidates(c, toks):
    parts = []
    for t in toks:
        t = ''.join(ch for ch in str(t or '') if ch.isalnum() or ch == '_')
        if t and t.upper() not in ('AND', 'OR', 'NOT', 'NEAR'):
            parts.append(t)
    if not parts:
        return set()
    try:
        return {r[0] for r in c.execute('SELECT id FROM notes_fts WHERE notes_fts MATCH ?', (' OR '.join(parts),))}
    except Exception:
        return set()

def _time_decay(updated):
    # 时间衰减：updated 距今 30 天内 1.0，30~90 天线性降到 0.5，之后恒 0.5
    try:
        d = datetime.strptime((updated or "")[:10], "%Y-%m-%d")
        days = (datetime.now() - d).days
    except Exception:
        return 1.0
    if days <= 30:
        return 1.0
    return max(0.5, 1.0 - (days - 30) * 0.5 / 60.0)


def _load_rows(c, toks, where, args):
    cols = 'SELECT n.id,n.layer,n.title,n.type,n.folder,n.status,n.body,n.updated,n.created,n.lift,n.source_events FROM notes n'
    ids = _fts_candidates(c, toks)
    if len(ids) >= 5:
        marks = ','.join(['?'] * len(ids))
        return c.execute(cols + ' WHERE n.id IN (' + marks + ')' + where, list(ids) + list(args)).fetchall()
    ors = ' OR '.join(['n.title LIKE ? OR n.body LIKE ?'] * len(toks))
    params = []
    for t in toks:
        params += ['%' + t + '%', '%' + t + '%']
    return c.execute(cols + ' WHERE (' + ors + ')' + where, params + list(args)).fetchall()

def _lint_extra():
    c = con()
    out = []
    try:
        n_notes = c.execute('SELECT COUNT(*) FROM notes').fetchone()[0]
        n_tags = c.execute('SELECT COUNT(DISTINCT rid) FROM note_tags').fetchone()[0]
        fl = c.execute('PRAGMA freelist_count').fetchone()[0]
        pc = c.execute('PRAGMA page_count').fetchone()[0]
        md = [p for p in DATA.rglob('*.md') if CONV_DIR_NAME not in p.parts and '_archives' not in p.parts]
        seen = {}
        dup = 0
        for p in md:
            meta, _b = parse_md(p)
            if not meta:
                continue
            k = str(meta.get('id') or p.stem)
            if k in seen:
                dup += 1
            else:
                seen[k] = p
        n_md = len(seen)
        n_need = c.execute('SELECT COUNT(*) FROM notes WHERE length(tags)>0').fetchone()[0]
        out.append('体检：notes %d 条 / 磁盘 md %d 个 / note_tags 覆盖 %d 条' % (n_notes, n_md, n_tags))
        if n_md != n_notes:
            out.append('  [!] 索引与文件不一致：差 %d 条，建议 admin(reindex)' % (n_md - n_notes))
        if dup:
            out.append('  [!] 盘上有 %d 个重复 id 的 md（同一记忆多份文件）' % dup)
        if n_tags < n_need:
            out.append('  [!] note_tags 缺 %d 条（有标签但未建索引）' % (n_need - n_tags))
        if pc and fl * 100 / pc > 20:
            out.append('  [!] 库空洞 %d%%（%d/%d 页），建议 admin(vacuum)' % (fl * 100 // pc, fl, pc))
    except Exception as e:
        out.append('体检异常：%s' % e)
    c.close()
    return out
def reindex_one(c, p):
    meta, body = parse_md(p)
    if not meta: return 0
    rid = str(meta.get("id") or p.stem)
    _fd = ""
    _m = re.match(r"^(\d{8})-", p.name)
    if _m:
        _d = _m.group(1)
        _fd = "%s-%s-%s" % (_d[:4], _d[4:6], _d[6:8])
    _created = meta.get("observed_at","") or meta.get("created_at","") or _fd
    _updated = meta.get("updated_at","") or _fd
    c.execute("INSERT OR REPLACE INTO notes(id,path,layer,type,title,folder,tags,status,updated,body,created,lift,source_events) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rid, str(p.relative_to(DATA)), meta.get("layer",""), meta.get("type",""), meta.get("title",""),
         meta.get("folder",""), ",".join(str(x) for x in (meta.get("tags") or [])), meta.get("status","active"), _updated, body,
         _created, "", ("|".join(str(x) for x in meta.get("source_events")) if isinstance(meta.get("source_events"), list) else str(meta.get("source_events") or ""))))
    c.execute("DELETE FROM notes_fts WHERE id=?", (rid,))
    c.execute("INSERT INTO notes_fts VALUES(?,?,?)", (rid, _fts_text(meta.get("title","")), _fts_text(body)))
    c.execute("DELETE FROM note_tags WHERE rid=?", (rid,))
    for _tg in (meta.get("tags") or []):
        _tn = _norm_tag(_tg)
        if _tn:
            c.execute("INSERT OR IGNORE INTO note_tags(rid, tag_raw, tag_norm) VALUES(?,?,?)", (rid, str(_tg), _tn))
    _vec_put(c, rid, meta.get("title", ""), body)
    _src = meta.get("source_memory_ids") or []
    if isinstance(_src, str): _src = [x for x in re.split(r"[,\s]+", _src) if x]
    _sc = meta.get("source_chat") or {}
    _cid = str(_sc.get("id") or "") if isinstance(_sc, dict) else ""
    c.execute("INSERT OR REPLACE INTO prov VALUES(?,?,?)", (rid, ",".join(str(x) for x in _src), _cid))
    return 1

def reindex_all():
    c = con(); c.execute("DELETE FROM notes"); c.execute("DELETE FROM notes_fts"); c.execute("DELETE FROM prov")
    c.execute("DELETE FROM note_tags")
    n = 0
    for p in DATA.rglob("*.md"):
        if ".git" in p.parts: continue
        rel = p.relative_to(DATA)
        if rel.parts and rel.parts[0] == CONV_DIR_NAME: continue
        if rel.parts and rel.parts[0] == '_archives': continue
        n += reindex_one(c, p)
    c.commit(); c.close(); return n

@mcp.tool()
def abs_memory_write(layer: str, type: str, title: str, content: str, folder: str = "", tags: str = "", source: str = "",
                     source_memory_ids: str = "", source_chat_id: str = "", source_chat_title: str = "",
                     source_chat_date: str = "", source_msg_index: int = -1,
                     conv_content: str = "", conv_title: str = "", conv_created: str = "",
                     conv_message_count: int = 0, source_events: str = "", git_commit: bool = True) -> str:
    """写入一条记忆。守门：分层校验 / 标题归一 / 查重 / 敏感信息拦截。"""
    layer = (layer or "").strip()
    if layer not in LAYERS:
        raise ValueError("拒绝：layer 必须是 profile/knowledge/history")
    t = norm_title(title)
    if not t:
        raise ValueError("拒绝：title 为空")
    if "：" not in t:
        raise ValueError("拒绝：title 需形如「类型：主题——要点」")
    m = SECRET_RE.search(content) or SECRET_RE.search(t)
    if m:
        raise ValueError("拒绝：疑似敏感信息，凭据不入记忆库")
    c = con()
    sm_ids = []
    if (source_memory_ids or "").strip():
        raw = source_memory_ids.strip()
        try:
            arr = json.loads(raw)
            if isinstance(arr, str): arr = [arr]
            if not isinstance(arr, list): arr = [str(arr)]
        except Exception:
            arr = [x for x in re.split(r"[,\s]+", raw) if x]
        missing = []
        for x in arr:
            x = str(x).strip()
            if not x: continue
            r0 = c.execute("SELECT id FROM notes WHERE id=? OR title=?", (x, x)).fetchone()
            if not r0: missing.append(x)
            else: sm_ids.append(r0[0])
        if missing:
            c.close()
            raise ValueError("拒绝：source_memory_ids 引用了不存在的记忆：" + "、".join(missing[:5]))
    chat_id_clean = (source_chat_id or "").strip()
    if not chat_id_clean:
        c.close()
        raise ValueError("拒绝：必须带 source_chat_id（记忆必须联动来源对话）；批量导入旧数据请走 import_bulk")
    if not conv_find(chat_id_clean) and not (conv_content or "").strip():
        c.close()
        raise ValueError("拒绝：source_chat_id 尚未归档且未提供 conv_content：" + chat_id_clean)
    conv_note = ""
    if (conv_content or "").strip():
        _cf, _cact, _cchg = _conv_save(chat_id_clean, conv_title or source_chat_title, conv_content,
                                       created_at=(conv_created or source_chat_date),
                                       message_count=conv_message_count)
        conv_note = "；对话" + _cact
    _cf2 = conv_find(chat_id_clean)
    if not _cf2:
        c.close()
        raise ValueError("拒绝：找不到对话归档：" + chat_id_clean)
    _cm, _cb = parse_md(_cf2)
    _rounds = [int(x) for x in re.findall(r"(?m)^##\s+\[(\d+)\]", _cb or "")]
    _maxi = max(_rounds) if _rounds else -1
    if _maxi < 0:
        c.close()
        raise ValueError("拒绝：归档正文无法解析出轮次（应形如 ## [n] 用户/助手），无法校验来源")
    _mi = int(source_msg_index)
    if _mi < 0 or _mi > _maxi:
        c.close()
        raise ValueError("拒绝：source_msg_index=%d 超出归档轮次范围 0..%d（归档可能不是最新，先把对话更新到最新）" % (_mi, _maxi))
    doc_sha = hashlib.sha256((_cb or "").strip().encode("utf-8")).hexdigest()[:16]
    dup = c.execute("SELECT id FROM notes WHERE title=?", (t,)).fetchone()
    if dup:
        c.close()
        return "已存在同标题记忆(id=%s)，请改用修改或作废" % dup[0]
    taglist = [x.strip() for x in re.split(r"[,\s]+", tags) if x.strip()]
    nid = "%s-%s" % (layer[:1], hashlib.md5((t + content).encode()).hexdigest()[:10])
    prov = {}
    if sm_ids: prov["source_memory_ids"] = sm_ids
    prov["source_chat"] = {"id": chat_id_clean,
                           "title": source_chat_title or str(_cm.get("title") or ""),
                           "date": source_chat_date or str(_cm.get("created_at") or "")[:10],
                           "msg_index": _mi,
                           "doc_sha256": doc_sha}
    meta = {"id": nid, "layer": layer, "type": type_norm(type or re.split(r"[：:]", t, 1)[0]), "title": t, "tags": taglist,
            "folder": folder, "source": source, "status": "active",
            "observed_at": datetime.now().strftime("%Y-%m-%d"), "updated_at": now_iso(), "dream_times": 0, **prov}
    _ses = [x.strip() for x in re.split(r"[,;\n]+", str(source_events or "")) if x.strip()]
    if _ses and layer != "profile":
        meta["source_events"] = _ses
    d = (DATA / "profile") if layer == "profile" else ((DATA / folder) if folder else (DATA / "_未分类"))
    d.mkdir(parents=True, exist_ok=True)
    f = d / ("%s-%s.md" % (datetime.now().strftime("%Y%m%d"), slugify(t)))
    f.write_text(dump_md(meta, content), encoding="utf-8")
    reindex_one(c, f)
    if chat_id_clean: reindex_convs(c)
    c.commit(); c.close()
    if git_commit:
        ok, err = commit_push("write " + nid + ("+conv" if chat_id_clean else ""))
    else:
        ok, err = True, ""
    return "已写入 %s%s%s" % (str(f.relative_to(DATA)), conv_note, "" if ok else "（git push 失败：%s）" % err)

@mcp.tool()
def serve(m, port, host=None):
    """统一的 MCP 启动配置（唯一实现，各入口共用）。

    host 缺省取 CFG["host"]（对外服务）；只给本机用时显式传 "127.0.0.1"。
    """
    import logging
    from mcp.server.transport_security import TransportSecuritySettings
    m.settings.host = host or CFG.get("host", "127.0.0.1")
    m.settings.port = int(port)
    m.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    m.settings.stateless_http = True
    logging.getLogger("mcp").setLevel(logging.WARNING)
    m.run(transport="streamable-http")


def abs_memory_get(id: str = "", title: str = "") -> str:
    """按 id 或标题取一条记忆全文。"""
    c = con()
    row = None
    if id:
        row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title:
        row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    c.close()
    if not row:
        raise ValueError("未找到")
    return (DATA / row[0]).read_text(encoding="utf-8")

_JIEBA = None
_USERDICT = Path(__file__).resolve().parent / "userdict.txt"

def _seg(text):
    """中文切词（jieba + 专名词典）；不可用或无中文时退回原串。"""
    global _JIEBA
    if _JIEBA is None:
        try:
            import jieba
            if _USERDICT.exists():
                jieba.load_userdict(str(_USERDICT))
            jieba.initialize()
            _JIEBA = jieba
        except Exception:
            _JIEBA = False
    text = (text or "").strip()
    if not text:
        return []
    if _JIEBA is False or len(text) < 2:
        return [text]
    out = []
    for w in _JIEBA.cut_for_search(text):
        w = w.strip()
        if not w:
            continue
        if len(w) == 1 and "\u4e00" <= w <= "\u9fff":
            continue
        out.append(w)
    return out or [text]

try:
    _seg("预热")
except Exception:
    pass


_DF_CACHE = {}

def _df_key():
    try:
        return int(INDEX.stat().st_mtime_ns)
    except Exception:
        return 0

def _df(c, tok):
    """含该词的记忆条数；索引文件变动即失效。"""
    k = _df_key()
    if _DF_CACHE.get("__k__") != k:
        _DF_CACHE.clear()
        _DF_CACHE["__k__"] = k
    v = _DF_CACHE.get(tok)
    if v is None:
        p = "%" + tok + "%"
        try:
            v = c.execute("SELECT COUNT(*) FROM notes WHERE title LIKE ? OR body LIKE ?", (p, p)).fetchone()[0]
        except Exception:
            v = 0
        _DF_CACHE[tok] = v
    return v

def _idf_weights(c, toks):
    """相对 IDF：常见词权重低、罕见词高，夹在 0.4~3.0。"""
    import math
    try:
        n = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0] or 1
    except Exception:
        n = 1
    raw = []
    for t in toks:
        df = _df(c, t)
        raw.append(math.log(1.0 + float(n) / (1.0 + float(df))))
    if not raw:
        return []
    avg = sum(raw) / float(len(raw))
    if avg <= 0:
        return [1.0] * len(toks)
    return [min(3.0, max(0.4, r / avg)) for r in raw]


def _fallback_candidates(query: str, layer: str, type: str, folder: str, tag: str, limit: int) -> str:
    """现行(active)无命中时的兜底：补查 superseded/archived 候选。"""
    c = con()
    cond = ["n.status IN ('superseded','archived')"]
    args = []
    if layer: cond.append("n.layer=?"); args.append(layer)
    if type: cond.append("n.type=?"); args.append(type)
    if folder: cond.append("n.folder LIKE ?"); args.append(folder + "%")
    if tag: cond.append("n.tags LIKE ?"); args.append("%" + tag + "%")
    where = " AND ".join(cond)
    q = (query or "").strip()
    cols = "SELECT n.id,n.layer,n.title,n.status,substr(n.body,1,100) FROM notes n"
    if q:
        toks = [t for t in re.split(r"[\s,，、;；。:：|/]+", q) if t][:8]
        if not toks:
            c.close(); return ""
        ors = " OR ".join(["n.title LIKE ? OR n.body LIKE ?"] * len(toks))
        p2 = []
        for t in toks: p2 += ["%" + t + "%", "%" + t + "%"]
        try:
            rows = c.execute(cols + " WHERE (" + ors + ") AND " + where + " ORDER BY n.updated DESC LIMIT ?", p2 + args + [limit]).fetchall()
        except Exception:
            rows = []
    else:
        rows = c.execute(cols + " WHERE " + where + " ORDER BY n.updated DESC LIMIT ?", args + [limit]).fetchall()
    c.close()
    if not rows: return ""
    out = ["", "⚠ 现行(active)记忆无命中。以下为已作废/历史条目，若确认是你要找的，用 mem__abs_memory_edit(action=\"calibrate\", id=..., status=\"active\") 复活："]
    for r in rows:
        snip = re.sub(r"\s+", " ", (r[4] or "")).strip()
        out.append("- [%s] %s · %s · %s" % (r[1], r[2], r[3], snip[:100]))
    return "\n".join(out)


def _archive_hint() -> str:
    """有 agent 档案库时返回提示语（只提示，不自动扫描）。"""
    root = DATA / "_archives"
    if not root.exists(): return ""
    agents = [d.name for d in sorted(root.iterdir()) if d.is_dir() and (d / "unpacked").exists()]
    if not agents: return ""
    return "\n\n💡 另有 agent 档案库（%s）未纳入检索。如需深入查证，请显式调用 abs_memory_archive_search(query=...) 检索档案。" % "、".join(agents)


def abs_memory_archive_search(query: str = "", limit: int = 20) -> str:
    """在 agent 档案库（_archives/<agent>/unpacked/）按需检索。档案庞大不自动扫，需显式调用。"""
    q = (query or "").strip()
    if not q:
        return "请提供 query（档案检索不做空查询列举）"
    root = DATA / "_archives"
    if not root.exists():
        return "无档案库"
    toks = [t for t in re.split(r"[\s,，、;；。:：|/]+", q) if t][:6] or [q]
    try:
        limit = max(1, min(int(limit or 20), 60))
    except Exception:
        limit = 20
    hits = []
    for agent_dir in sorted(root.iterdir()):
        if not agent_dir.is_dir(): continue
        base = agent_dir / "unpacked"
        if not base.exists(): continue
        for fp in base.rglob("*"):
            if not fp.is_file(): continue
            try:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            low = txt.lower()
            n = sum(low.count(t.lower()) for t in toks)
            if n == 0: continue
            pos = -1
            for t in toks:
                p = low.find(t.lower())
                if p != -1 and (pos == -1 or p < pos): pos = p
            snip = re.sub(r"\s+", " ", txt[max(0, pos - 50):pos + 130]).strip() if pos >= 0 else ""
            hits.append((n, agent_dir.name, str(fp.relative_to(base)), snip))
    if not hits:
        return "档案库无「%s」命中" % q
    hits.sort(key=lambda x: -x[0])
    out = ["档案命中 %d 个文件（显示前 %d，来自 agent 档案库；切词：%s）" % (len(hits), min(len(hits), limit), "/".join(toks))]
    for n, agent, rel, snip in hits[:limit]:
        out.append("- [%s] %s（命中%d次）" % (agent, rel, n))
        if snip: out.append("    " + snip[:150])
    return "\n".join(out)


def abs_memory_calibrate(id: str = "", title: str = "", status: str = "", tags: str = "", folder: str = "", type: str = "", new_title: str = "") -> str:
    """校准一条记忆的标签：改 status/tags/folder（不动正文）。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    c.close()
    if not row: raise ValueError("未找到记忆")
    p = DATA / row[0]
    meta, body = parse_md(p)
    chg = []
    if status: meta["status"] = status; chg.append("status=" + status)
    _tl = _taglist(tags)
    if _tl: meta["tags"] = _tl; chg.append("tags=" + ",".join(_tl))
    _tt = (new_title or "").strip()
    if _tt and _tt != str(meta.get("title") or ""):
        _c2 = con()
        _dup = _c2.execute("SELECT id FROM notes WHERE title=? AND id<>?", (_tt, str(meta.get("id") or ""))).fetchone()
        _c2.close()
        if _dup:
            raise ValueError("已存在同标题记忆 id=%s，拒绝改名" % _dup[0])
        meta["title"] = _tt; chg.append("title=" + _tt)
    if folder: meta["folder"] = folder; chg.append("folder=" + folder)
    _tp = (type or "").strip()
    if _tp and _tp != str(meta.get("type") or ""):
        meta["type"] = _tp
        chg.append("type=" + _tp + ("" if _tp in TYPE_STANDARD else "（非标准值）"))
    if not chg: raise ValueError("没有要改的标签：请给 status/tags/folder/type/new_title 至少一项")
    meta["updated_at"] = now_iso()
    meta["dream_times"] = 0   # 记忆被改过，做梦次数归零，重新排队
    p.write_text(dump_md(meta, body), encoding="utf-8")
    p = _relocate(p, meta)
    p = _rename_by_title(p, meta)
    c = con(); reindex_one(c, p); c.commit(); c.close()
    ok, err = commit_push("calibrate " + str(meta.get("id")))
    return "已校准 %s：%s%s" % (meta.get("id"), "，".join(chg), "" if ok else "（%s）" % err)


def _facet(status="active", top_tags=40):
    """列出记忆库的场景维度（layer / type / folder / 常用标签 / 时间跨度），
    用于选择 mode=scene 的筛选项。想不起确切用词时先调这个。"""
    import collections
    c = con()
    if status is None or status == "":
        status = "active"
    if status in ("all", "*"):
        status = ""
    w, a = ("", []) if not status else (" WHERE status=?", [status])
    tot = c.execute("SELECT COUNT(*) FROM notes" + w, a).fetchone()[0]
    out = ["记忆库菜单（status=%s，共 %d 条）" % (status or "all", tot), ""]

    out.append("■ layer —— 先按这层分（可逗号多选）")
    for k, v in c.execute("SELECT layer, COUNT(*) FROM notes" + w + " GROUP BY layer ORDER BY 2 DESC", a):
        out.append("    %-12s %d" % (k or "(空)", v))

    out.append("")
    out.append("■ type —— 这条是什么性质（可逗号多选）")
    for k, v in c.execute("SELECT type, COUNT(*) FROM notes" + w + " GROUP BY type ORDER BY 2 DESC LIMIT 20", a):
        out.append("    %-16s %d" % (k or "(空)", v))

    out.append("")
    out.append("■ folder 一级目录（folder= 按前缀匹配）")
    fc = collections.Counter()
    for (f,) in c.execute("SELECT folder FROM notes" + w, a):
        fc[(f.split("/")[0] if f else "(空)")] += 1
    for k, v in fc.most_common(12):
        out.append("    %-20s %d" % (k, v))

    out.append("")
    out.append("■ 常用标签 top %d（tag= 可逗号多选，tag_mode=any|all）" % top_tags)
    sql = "SELECT t.tag_norm, COUNT(*) FROM note_tags t JOIN notes n ON n.id=t.rid"
    if status:
        sql += " WHERE n.status=?"
    sql += " GROUP BY t.tag_norm ORDER BY 2 DESC LIMIT ?"
    for k, v in c.execute(sql, a + [top_tags]):
        out.append("    %-24s %d" % (k, v))

    mn, mx = c.execute("SELECT MIN(NULLIF(updated,'')), MAX(updated) FROM notes" + w, a).fetchone()
    out.append("")
    out.append("■ 时间跨度：%s ~ %s（since= / until= 格式 YYYY-MM 或 YYYY-MM-DD）" % (mn or "无", mx or "无"))
    c.close()
    return "\n".join(out)


def _scene_search(layer="", type="", folder="", tag="", status="active",
                  since="", until="", limit=20, tag_mode="any", query=""):
    """按场景维度检索（mode=scene）：layer/type/tag 可逗号多选，query 可留空。
    tag 以精确匹配为准；宽松扩展（LIKE）仅在 tag_mode=any 时启用，且会在输出里明确标注。
    排序：现行优先 -> 精确标签命中数降序 -> 更新时间倒序。"""
    import re as _re, unicodedata as _ud
    c = con()
    try:
        limit = max(1, min(int(limit or 20), 100))
    except Exception:
        limit = 20
    if status is None or status == "":
        status = "active"
    if status in ("all", "*"):
        status = ""

    def _split(s):
        return [x.strip() for x in _re.split(r"[,，;；|/]+", s or "") if x.strip()]

    def _loose_ok(long_tag, short_tag):
        """宽松扩展只承认词边界：中文直接接可，ASCII 字母/数字/_/- 接不算。
        如 pve → pve-host ✓、pve宿主机 ✓；pvemcp_plus ✗、pve_facts ✗、pve-ops ✗"""
        n = len(short_tag)
        if long_tag.startswith(short_tag):
            rest = long_tag[n:]
            if rest and not _re.match(r"^[A-Za-z0-9_\-]", rest):
                return True
        if long_tag.endswith(short_tag):
            head = long_tag[:-n]
            if head and not _re.search(r"[A-Za-z0-9_\-]$", head):
                return True
        return False

    layers, types, tags = _split(layer), _split(type), _split(tag)
    cond, args = [], []
    if status:
        cond.append("n.status=?"); args.append(status)
    if layers:
        cond.append("n.layer IN (%s)" % ",".join(["?"] * len(layers))); args += layers
    if types:
        cond.append("n.type IN (%s)" % ",".join(["?"] * len(types))); args += types
    if folder:
        cond.append("n.folder LIKE ?"); args.append(folder + "%")
    if since:
        cond.append("n.updated >= ?"); args.append(since)
    if until:
        cond.append("n.updated <= ?"); args.append(until + "\uffff")
    q = (query or "").strip()
    if q:
        cond.append("(n.title LIKE ? OR n.body LIKE ?)"); args += ["%" + q + "%", "%" + q + "%"]
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    try:
        rows = c.execute("SELECT n.id,n.layer,n.title,n.type,n.folder,n.status,n.updated,n.created,n.body"
                         " FROM notes n" + where, args).fetchall()
    except Exception as e:
        c.close(); return "scene 查询失败: %s" % e

    norms = [_ud.normalize("NFKC", t).strip().lower() for t in tags]
    all_mode = (tag_mode or "any").strip().lower() == "all"
    exact, loose, loose_map = {}, {}, {}
    if norms:
        for tn in norms:
            matched = set()
            for (rid,) in c.execute("SELECT rid FROM note_tags WHERE tag_norm=?", (tn,)):
                exact[rid] = exact.get(rid, 0) + 1
                matched.add(rid)
            for (t2,) in c.execute("SELECT DISTINCT tag_norm FROM note_tags WHERE tag_norm LIKE ? OR tag_norm LIKE ?",
                                   (tn + "%", "%" + tn)):
                if t2 != tn and _loose_ok(t2, tn):
                    loose_map.setdefault(tn, set()).add(t2)
            if not all_mode:
                for (rid, t2) in c.execute("SELECT DISTINCT rid, tag_norm FROM note_tags WHERE tag_norm LIKE ? OR tag_norm LIKE ?",
                                           (tn + "%", "%" + tn)):
                    if t2 != tn and _loose_ok(t2, tn) and rid not in matched:
                        loose.setdefault(rid, set()).add(tn)
    c.close()

    out_rows = []
    for r in rows:
        rid, lay, title, typ, fld, st, upd, crt, body = r
        ne = exact.get(rid, 0)
        if norms:
            if all_mode:
                if ne < len(norms):
                    continue
            elif ne == 0 and rid not in loose:
                continue
        out_rows.append((0 if st == "active" else 1, -ne, upd or "", crt or "", rid, lay, title, typ, fld, st,
                         (body or "").count("[["), body, (rid in loose and ne == 0)))

    out_rows.sort(key=lambda x: x[2], reverse=True)
    out_rows.sort(key=lambda x: (x[0], x[1]))

    total = len(out_rows)
    out = ["共 %d 条命中（mode=scene · layer=%s · type=%s · tag=%s%s%s）" % (
        total, "/".join(layers) or "-", "/".join(types) or "-", "/".join(tags) or "-",
        (" · " + since + "起") if since else "", (" · " + until + "止") if until else "")]
    if norms:
        out.append("  标签匹配：%s · 归一后 %s" % (
            "全部精确满足" if all_mode else "任一满足（宽松扩展按词边界）", "/".join(norms)))
        if not all_mode:
            for tn in norms:
                others = loose_map.get(tn)
                if others:
                    out.append("  ⚠ 宽松扩展：「%s」还匹配到 %s，这些也一起算了" % (tn, "、".join(sorted(others)[:6])))
    for (_, nh, upd, crt, rid, lay, title, typ, fld, st, nlink, body, is_loose) in out_rows[:limit]:
        snip = _re.sub(r"\s+", " ", (body or "")).strip()
        out.append("- [%s] %s · %s · %s · %s · 记%s%s" % (
            lay or "-", title or "(无标题)", typ or "-", fld or "-", upd or "无日期", (crt or "-")[:10],
            "" if st == "active" else " · " + str(st)))
        out.append("    精确标签 %d/%d · 线 %d 根%s" % (
            -nh, len(norms) or 0, nlink, " · 仅宽松扩展命中" if is_loose else ""))
        if snip:
            out.append("    " + snip[:110])
    if not total:
        out.append("  没有符合条件的记忆（可放宽 type/tag，或 status=all 查历史）")
    return "\n".join(out)


@mcp.tool()
def abs_memory_grep(pattern: str, limit: int = 10, conv: bool = False, full: bool = False) -> str:
    """全库正则搜索，按「命中的记忆条目」聚合返回（默认跳过作废/归档/报告，且跳过 conversations 对话归档）。
    limit 数的是记忆条目数；conv=True 连对话归档一起搜；full=True 回到逐行模式（limit 数行）。
    条目内先报标题/标签命中，再报正文命中；摘要为命中行开头 200 字。"""
    try:
        rx = re.compile(pattern)
    except Exception as e:
        return "正则错误：" + str(e)
    if full:
        out = []
        for p in DATA.rglob("*.md"):
            sp = str(p.relative_to(DATA))
            if sp.startswith("_") or "/_" in sp or sp.startswith("."):
                continue
            if not conv and sp.startswith("conversations/"):
                continue
            try:
                for i, ln in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(ln):
                        out.append("%s:%d: %s" % (sp, i, ln.strip()[:200]))
                        if len(out) >= limit:
                            return "\n".join(out)
            except Exception:
                pass
        return "\n".join(out) or "（无命中）"
    hits = []
    for p in DATA.rglob("*.md"):
        sp = str(p.relative_to(DATA))
        if sp.startswith("_") or "/_" in sp or sp.startswith("."):
            continue
        if not conv and sp.startswith("conversations/"):
            continue
        try:
            meta, body = parse_md(p)
        except Exception:
            continue
        if not isinstance(meta, dict):
            meta = {}
        title = str(meta.get("title") or "").strip()
        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = [tags]
        tags = [str(t) for t in tags if str(t).strip()]
        folder = str(meta.get("folder") or "").strip()
        typ = str(meta.get("type") or meta.get("layer") or "").strip()
        nt = 1 if (title and rx.search(title)) else 0
        ng = sum(1 for t in tags if rx.search(t))
        nf = 1 if (folder and rx.search(folder)) else 0
        nb = 0
        first = ""
        for ln in body.splitlines():
            if rx.search(ln):
                nb += 1
                if not first:
                    first = ln.strip()
        if not (nt or ng or nf or nb):
            continue
        rank = 0 if nt else (1 if (ng or nf) else 2)
        if not first:
            first = title or ", ".join(tags) or sp
        hits.append((rank, sp, title or sp, typ, nt, ng + nf, nb, first[:200]))
    if not hits:
        return ("（无命中）\n可再试：\n"
                "1) 对话归档里找：abs_memory_admin(action=\"conv_search\", arg=\"<词>\")\n"
                "2) 换词或按范围圈：abs_memory_search(mode=\"scene\")（可配 layer/type/tag/since）\n"
                "3) 看现有维度：abs_memory_admin(action=\"facets\")\n"
                "4) 确认归档里确有关键词：本工具加 conv=True")
    hits.sort(key=lambda x: (x[0], x[1]))
    n_show = max(1, int(limit or 10))
    out = []
    for rank, sp, title, typ, nt, ngf, nb, first in hits[:n_show]:
        cnt = []
        if nt:
            cnt.append("标题×%d" % nt)
        if ngf:
            cnt.append("标签/目录×%d" % ngf)
        if nb:
            cnt.append("正文×%d" % nb)
        out.append("[%s] %s\n  路径: %s   命中: %s\n  摘要: %s" % (typ or "-", title, sp, " ".join(cnt), first))
    more = len(hits) - len(out)
    if more > 0:
        out.append("…还有 %d 条命中（提高 limit，或缩小 pattern）" % more)
    return "\n".join(out)


def abs_memory_rules(max_chars: int = 2000) -> str:
    """读架构总图的硬判据段（现行基准）。"""
    for p in DATA.rglob("*架构*abs-memory*总图*.md"):
        t = p.read_text(encoding="utf-8", errors="ignore")
        i = t.find("■ 十二条硬判据")
        if i < 0:
            i = t.find("■ 十一条")
        if i < 0:
            i = 0
        return t[i:i + max_chars]
    return "（未找到架构总图）"


def abs_memory_search(query: str = "", layer: str = "", type: str = "", folder: str = "", tag: str = "", status: str = "active", limit: int = 20, mode: str = "auto", since: str = "", until: str = "", tag_mode: str = "any") -> str:
    """检索记忆。四种模式，按「能不能说出记忆里大概会出现的那个词」来选：
    · mode=auto（默认）——先跑关键词，命中太弱（0 命中 / 词覆盖<50% / 有效词≤1 / 全是高频词）才自动升挡到向量 + RRF；够强就不碰 NPU。
    · mode=keyword——只用关键词（专名/型号/术语最准也最省）。
    · mode=hybrid ——强制双路：向量召回 top30 + 关键词 RRF。
    · mode=scene  ——说不出来，只记得性质 / 涉及谁 / 大概什么时候：按 layer/type/tag/时间 圈范围，query 可留空；tag 可逗号多选，tag_mode=any|all（any 含宽松扩展并会标注，all 只认精确）。
    完全没头绪时，先 abs_memory_admin(action="facets") 看有哪些维度可选；一条没搜到别换词硬撞，回头看 facets。
    默认 status=active（只检现行）；查历史传 status=all 或 superseded/archived/deleted。"""
    if (mode or "keyword").strip().lower() == "scene":
        return _scene_search(layer=layer, type=type, folder=folder, tag=tag,
                             status=status, since=since, until=until,
                             limit=limit, tag_mode=tag_mode, query=query)
    import math
    c = con()
    try:
        limit = max(1, min(int(limit or 20), 100))
    except Exception:
        limit = 20
    if status is None or status == "":
        status = "active"
    elif status in ("all", "*"):
        status = ""
    cond, args = [], []
    if status: cond.append("n.status=?"); args.append(status)
    if layer: cond.append("n.layer=?"); args.append(layer)
    if type: cond.append("n.type=?"); args.append(type)
    if folder: cond.append("n.folder LIKE ?"); args.append(folder + "%")
    if tag: cond.append("n.tags LIKE ?"); args.append("%" + tag + "%")
    where = (" AND " + " AND ".join(cond)) if cond else ""
    q = (query or "").strip()
    if not q:
        sql = ("SELECT n.id,n.layer,n.title,n.type,n.folder,n.status,substr(n.body,1,110),n.updated,n.created"
               " FROM notes n WHERE 1=1" + where +
               " ORDER BY CASE WHEN n.status='active' THEN 0 ELSE 1 END, n.updated DESC LIMIT ?")
        rows = c.execute(sql, args + [limit]).fetchall()
        c.close()
        if not rows:
            fb = _fallback_candidates("", layer, type, folder, tag, min(5, limit)) if status == "active" else ""
            hint = _archive_hint() if status == "active" else ""
            made = (fb + hint) if fb else (hint or "")
            return made.lstrip("\n") or "无结果"
        out = ["最近 %d 条（按更新时间）" % len(rows)]
        for r in rows:
            snip = re.sub(r"\s+", " ", (r[6] or "")).strip()
            st = "" if r[5] == "active" else " · " + str(r[5])
            out.append("- [%s] %s · %s · %s · 记%s · 更%s%s" % (r[1], r[2], r[3] or "-", r[4] or "-", (r[8] or "-")[:10], (r[7] or "-")[:10], st))
            if snip: out.append("    " + snip[:110])
        return "\n".join(out)
    raw = [t.replace("%", "") for t in re.split(r"[\s,，、;；。:：|/]+", q)]
    raw = [t for t in raw if t][:6]
    pool = []
    for t in raw:
        pool.append(t)
        if "_" in t:
            pool.append(t.replace("_", ""))
        pool.extend(_seg(t) if len(t) > 2 else [t])
    toks = []
    for t in pool:
        if t and t not in toks:
            toks.append(t)
    def _tok_ok(s):
        s = (s or "").strip()
        if len(s) < 2:
            return False
        if not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in s):
            return False
        if s.isascii() and len(s) < 3:
            return False
        return True
    toks = [t for t in toks if _tok_ok(t)][:12]
    if not toks:
        toks = raw[:12] or [q]
    phrase = q if 2 <= len(q) <= 40 else ""
    try:
        rows = _load_rows(c, toks, where, args)
    except Exception as e:
        c.close(); return "查询失败: %s" % e
    ws = _idf_weights(c, toks)
    c.close()
    scored = []
    for r in rows:
        title = (r[2] or "").lower(); body = (r[6] or "")
        bl = body.lower()
        s = 0.0; hit = 0
        for t, w in zip(toks, ws):
            tl = t.lower()
            ct = title.count(tl); cb = bl.count(tl)
            if ct: s += (6.0 + 2.0 * min(ct, 3)) * w
            if cb: s += 2.0 * math.log1p(min(cb, 50)) * w
            if ct or cb: hit += 1
        if not hit: continue
        s *= 0.7 + 0.3 * (hit / float(len(toks)))
        if phrase and phrase in body: s += 8.0
        elif phrase and phrase in (r[2] or ""): s += 10.0
        if r[5] == "active": s *= 1.2
        s *= LAYER_W.get(r[1] or "", 1.0)
        s *= _time_decay(r[7])
        scored.append((s, hit, r, body))
    _md = (mode or "auto").strip().lower()
    _vnote = ""
    if _md not in ("hybrid", "auto", "keyword"):
        _vnote = "⚠ 未知 mode=%r，已按 auto 处理（可选 auto/keyword/hybrid/scene）" % mode
        _md = "auto"
    scored.sort(key=lambda x: (0 if x[2][5] == "active" else 1, -x[0]))
    if _md == "hybrid" or (_md == "auto" and _need_vec(scored, toks, ws)):
        _h, _why = _hybrid_render(q, scored, limit, toks, ws)
        if _h:
            return (_vnote + "\n" + _h) if _vnote else _h
        _vnote = (_vnote + "\n" + _vec_note(_why)) if _vnote else _vec_note(_why)
    if not scored:
        fb = _fallback_candidates(q, layer, type, folder, tag, min(5, limit)) if status == "active" else ""
        hint = _archive_hint() if status == "active" else ""
        made = (fb + hint) if fb else (hint or "")
        body_txt = made.lstrip("\n") or "无结果"
        return (_vnote + "\n" + body_txt) if _vnote else body_txt
    try:
        _top = max(x[0] for x in scored)
    except ValueError:
        _top = 0.0
    strong = [x for x in scored if x[0] >= _top * 0.15] or scored[:1]
    total = len(scored)
    out = ["相关 %d 条 / 弱相关 %d 条（显示前 %d 条，按相关度；切词：%s）" % (len(strong), total - len(strong), min(len(strong), limit), "/".join(toks)),
           "  权重：" + " ".join("%s×%.1f" % (t, w) for t, w in zip(toks, ws))]
    for s, hit, r, body in strong[:limit]:
        bl = body.lower()
        pos = -1
        for t in toks:
            p = bl.find(t.lower())
            if p != -1 and (pos == -1 or p < pos): pos = p
        snip = re.sub(r"\s+", " ", body[max(0, pos - 40):pos + 130]).strip() if pos >= 0 else ""
        st = "" if r[5] == "active" else " · " + str(r[5])
        out.append("- [%s] %s · %s · %s · 记%s · 更%s%s · 分%.2f · 词%d/%d%s" % (r[1], r[2], r[3] or "-", r[4] or "-", (r[8] or "-")[:10], (r[7] or "-")[:10], st, s, hit, len(toks), _lift_mark(r[9] if len(r) > 9 else "", r[10] if len(r) > 10 else "")))
        if snip: out.append("    " + snip)
    if _vnote:
        out.insert(0, _vnote)
    return "\n".join(out)


@mcp.tool()
def abs_memory_boot(section: str = "all", part: int = 0, chunk: int = 4000, recent_layer: str = "history") -> str:
    """开场上下文：profile 层全部 + 最近 10 条历史类记忆（默认 layer=history，按更新时间倒序）。
    section: all=两段(默认) / profile=仅画像 / recent=仅最近
    recent_layer: history=只看历史层(默认，能看出最近在做什么) / all 或空=所有非 profile 层
    part: 0=不切片(默认)；N>0=只返回第N段，配合 chunk 用于绕过客户端结果长度上限"""
    c = con()
    prof = c.execute("SELECT title,path FROM notes WHERE layer='profile' AND status='active' ORDER BY path").fetchall()
    lay = (recent_layer or "").strip().lower()
    if lay in ("", "all", "*"):
        rec = c.execute("SELECT layer,title,updated FROM notes WHERE status='active' AND layer!='profile' ORDER BY updated DESC LIMIT 10").fetchall()
        rlabel = "全部层级"
    else:
        rec = c.execute("SELECT layer,title,updated FROM notes WHERE status='active' AND layer=? ORDER BY updated DESC LIMIT 10", (lay,)).fetchall()
        rlabel = lay
    c.close()
    sec = (section or "all").strip().lower()
    if sec not in ("all", "profile", "recent"):
        sec = "all"
    parts = []
    if sec in ("all", "profile"):
        o = ["# profile"]
        for t, pth in prof:
            o.append("## " + t)
            o.append(parse_md(DATA / pth)[1].strip())
        parts.append("\n".join(o))
    if sec in ("all", "recent"):
        o2 = ["# 最近（%s · 按更新时间倒序 %d 条）" % (rlabel, len(rec))]
        for la, t, u in rec:
            tag = ("[%s] " % la) if rlabel == "全部层级" else ""
            o2.append("- %s · %s%s" % ((u or "")[:16], tag, t))
        if not rec:
            o2.append("（无记录）")
        parts.append("\n".join(o2))
    text = "\n\n".join(parts)
    if part and part > 0:
        size = chunk if chunk and chunk > 0 else 4000
        return text[(part - 1) * size: part * size]
    return text

@mcp.tool()
def abs_memory_reindex() -> str:
    """从文件重建检索索引（你直接改过数据文件后调用）。"""
    return "索引重建完成：%d 条" % reindex_all()

@mcp.tool()
def abs_memory_sync() -> str:
    """与远端 git 仓库同步：先 pull，再重建记忆与对话索引。"""
    p = git("pull", "--no-edit", "-q")
    n = reindex_all()
    nv = reindex_convs()
    return "pull rc=%d，记忆 %d 条，对话 %d 个" % (p.returncode, n, nv)

if __name__ == "__main__":
    serve(mcp, CFG.get("port", 8771))

def commit_push(msg):
    git("add", "-A")
    st = git("status", "--porcelain")
    if not (st.stdout or "").strip():
        return (True, "无改动")
    r = git("commit", "-q", "-m", msg)
    if r.returncode != 0:
        return (False, ("commit " + (r.stderr or r.stdout or "").strip())[:200])
    p = git("push", "-q", "origin", "HEAD")
    if p.returncode != 0:
        return (False, ("push " + (p.stderr or "").strip())[:200])
    return (True, "")


@mcp.tool()
def abs_memory_update(id: str = "", title: str = "", new_content: str = "", tags: str = "", folder: str = "", type: str = "", new_title: str = "", source_events: str = "") -> str:
    """改一条记忆的正文/标签/目录（不动标题与分层）。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    c.close()
    if not row: raise ValueError("未找到")
    p = DATA / row[0]
    meta, body = parse_md(p)
    if new_content: body = new_content
    _tl = _taglist(tags)
    if _tl: meta["tags"] = _tl
    if folder: meta["folder"] = folder
    _tt = (new_title or "").strip()
    if _tt and _tt != str(meta.get("title") or ""):
        _c2 = con()
        _dup = _c2.execute("SELECT id FROM notes WHERE title=? AND id<>?", (_tt, str(meta.get("id") or ""))).fetchone()
        _c2.close()
        if _dup:
            raise ValueError("已存在同标题记忆 id=%s，拒绝改名" % _dup[0])
        meta["title"] = _tt
    _tp_chg = ""
    _tp = (type or "").strip()
    if _tp and _tp != str(meta.get("type") or ""):
        meta["type"] = _tp
        _tp_chg = "，type=%s%s" % (_tp, "" if _tp in TYPE_STANDARD else "（非标准值）")
    _se = [x.strip() for x in re.split(r"[,;\n]+", str(source_events or "")) if x.strip()]
    if _se:
        meta["source_events"] = _se
    meta["updated_at"] = now_iso()
    meta["dream_times"] = 0   # 记忆被改过，做梦次数归零、重新排队
    p.write_text(dump_md(meta, body), encoding="utf-8")
    p = _relocate(p, meta)
    p = _rename_by_title(p, meta)
    c = con(); reindex_one(c, p); c.commit(); c.close()
    ok, err = commit_push("update " + str(meta.get("id")))
    return "已更新 %s%s%s" % (p.relative_to(DATA), _tp_chg, "" if ok else "（%s）" % err)


@mcp.tool()
def abs_memory_supersede(title: str = "", reason: str = "", superseded_by: str = "") -> str:
    """作废一条：旧条标 superseded 并留痕。superseded_by 可选——填新条标题，自动双向建链。"""
    c = con()
    row = c.execute("SELECT path FROM notes WHERE title=? OR id=?", (title, title)).fetchone()
    c.close()
    if not row: raise ValueError("未找到旧条: " + title)
    p = DATA / row[0]
    meta, body = parse_md(p)
    old_id = str(meta.get("id"))
    old_title = meta.get("title", "")
    meta["status"] = "superseded"; meta["reason"] = reason; meta["updated_at"] = now_iso()
    # Auto-link: add "被 [[superseded_by]] 取代" to old body
    if superseded_by:
        link_line = "\n> 本条已被 [[%s]] 取代。" % superseded_by
        if "[[" not in (body or "") or superseded_by not in (body or ""):
            body = (body or "").rstrip() + link_line
    p.write_text(dump_md(meta, body), encoding="utf-8")
    p = _relocate(p, meta)
    c = con(); reindex_one(c, p); c.commit(); c.close()
    # Auto-link back: add "取代 [[old_title]]" to new note
    if superseded_by:
        c = con()
        row2 = c.execute("SELECT path FROM notes WHERE title=? OR id=?", (superseded_by, superseded_by)).fetchone()
        c2 = con()
        if row2:
            p2 = DATA / row2[0]
            meta2, body2 = parse_md(p2)
            link2 = "\n> 取代 [[%s]]。" % old_title
            if "[[" not in (body2 or "") or old_title not in (body2 or ""):
                body2 = (body2 or "").rstrip() + link2
            p2.write_text(dump_md(meta2, body2), encoding="utf-8")
            c2 = con(); reindex_one(c2, p2); c2.commit(); c2.close(); c.close()
        else:
            c.close()
    ok, err = commit_push("supersede " + old_id)
    return "旧条已作废(id=%s)%s" % (old_id, "" if ok else "（%s）" % err)

@mcp.tool()
def abs_memory_archive(id: str = "", title: str = "") -> str:
    """归档一条（status=archived，默认检索不再返回）。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    c.close()
    if not row: raise ValueError("未找到")
    p = DATA / row[0]
    meta, body = parse_md(p)
    meta["status"] = "archived"; meta["updated_at"] = now_iso()
    p.write_text(dump_md(meta, body), encoding="utf-8")
    p = _relocate(p, meta)
    c = con(); reindex_one(c, p); c.commit(); c.close()
    ok, err = commit_push("archive " + str(meta.get("id")))
    return "已归档 %s%s" % (meta.get("id"), "" if ok else "（%s）" % err)

@mcp.tool()
def abs_memory_delete(id: str = "", title: str = "", hard: bool = False) -> str:
    """删除。默认软删（status=deleted）；hard=True 才真删文件。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    c.close()
    if not row: raise ValueError("未找到")
    p = DATA / row[0]
    meta, body = parse_md(p)
    rid = str(meta.get("id"))
    if hard:
        p.unlink()
        c = con(); c.execute("DELETE FROM notes WHERE id=?", (rid,)); c.commit(); c.close()
    else:
        meta["status"] = "deleted"; meta["updated_at"] = now_iso()
        p.write_text(dump_md(meta, body), encoding="utf-8")
        c = con(); reindex_one(c, p); c.commit(); c.close()
    ok, err = commit_push("delete " + rid)
    return ("已硬删 " if hard else "已软删 ") + rid + ("" if ok else "（%s）" % err)

@mcp.tool()
def abs_memory_stats(detail: bool = False, status: str = "active", top_tags: int = 40) -> str:
    """统计记忆库。默认只看各层/各状态条数；detail=True 时额外输出可选维度清单（type / folder 一级目录 / 常用标签 / 时间跨度），用于挑选 mode=scene 的筛选项。"""
    if detail:
        return _facet(status=status, top_tags=top_tags)
    c = con()
    tot = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    rows = c.execute("SELECT layer,status,COUNT(*) FROM notes GROUP BY layer,status").fetchall()
    ncv = c.execute("SELECT COUNT(*) FROM convs").fetchone()[0]
    c.close()
    out = ["共 %d 条记忆 / %d 个对话" % (tot, ncv)]
    out += ["- %s / %s : %d" % (a, b, n) for a, b, n in rows]
    return "\n".join(out)

@mcp.tool()
def abs_memory_lint() -> str:
    """体检：标题格式 / 非法 layer / profile 常驻量。"""
    c = con()
    rows = c.execute("SELECT id,layer,type,title,status FROM notes").fetchall()
    c.close()
    bad = []
    for i, l, t, ti, st in rows:
        if "：" not in (ti or ""): bad.append("%s 标题缺类型前缀：%s" % (i, ti))
        if l not in LAYERS: bad.append("%s layer 非法：%s" % (i, l))
    nprof = sum(1 for r in rows if r[1] == "profile" and r[4] == "active")
    out = ["共 %d 条；profile 常驻 %d 条" % (len(rows), nprof)]
    out += bad[:30] if bad else ["无格式问题"]
    out += _lint_extra()
    return "\n".join(out)

def _out_links(body):
    return [x.strip() for x in re.findall(r"\[\[([^\]]+)\]\]", body or "")]

@mcp.tool()
def abs_memory_links(id: str = "", title: str = "", depth: int = 1) -> str:
    """查一条记忆的双链：出链（正文里的 [[id或标题]]）与入链（谁引用了我）。depth 控制出链层数。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    if not row:
        c.close(); raise ValueError("未找到")
    meta, body = parse_md(DATA / row[0])
    rid = str(meta.get("id")); rtitle = meta.get("title", "")
    seen = {rid}
    frontier = [(rid, body, 0)]
    out = ["# %s (%s)" % (rtitle, rid), "## 出链"]
    hit = False
    while frontier:
        cur = frontier.pop(0)
        if cur[2] >= depth: continue
        for t in _out_links(cur[1]):
            hit = True
            r2 = c.execute("SELECT id,title,layer,path FROM notes WHERE id=? OR title=?", (t, t)).fetchone()
            if not r2:
                out.append("  " * (cur[2] + 1) + "- [[%s]]（未找到）" % t)
                continue
            out.append("  " * (cur[2] + 1) + "- %s [%s]" % (r2[1], r2[2]))
            if r2[0] not in seen:
                seen.add(r2[0])
                m2, b2 = parse_md(DATA / r2[3])
                frontier.append((r2[0], b2, cur[2] + 1))
    if not hit: out.append("（无）")
    out.append("## 入链")
    back = c.execute("SELECT id,title,layer FROM notes WHERE id!=? AND (body LIKE ? OR body LIKE ?)", (rid, "%[[" + rid + "]]%", "%[[" + rtitle + "]]%")).fetchall()
    c.close()
    out += ["- %s [%s]" % (b[1], b[2]) for b in back] if back else ["（无）"]
    return "\n".join(out)

@mcp.tool()
def abs_memory_import_bulk(records_json: str, commit: bool = True) -> str:
    """批量导入记忆：records_json=[{title,content,layer,type,folder,tags,source,status,id}]，整批一次提交。"""
    try:
        recs = json.loads(records_json)
    except Exception as e:
        return "JSON 解析失败: %s" % e
    c = con()
    n = 0
    errs = []
    for r in recs:
        try:
            layer = (r.get("layer") or "knowledge").strip()
            if layer not in LAYERS: layer = "knowledge"
            t = norm_title(r.get("title") or "")
            if not t:
                errs.append("空标题"); continue
            if "：" not in t:
                t = (r.get("type") or "记录") + "：" + t
            folder = (r.get("folder") or "").strip().strip("/")
            rid = str(r.get("id") or ("%s-%s" % (layer[:1], hashlib.md5((t + (r.get("content") or "")).encode()).hexdigest()[:10])))
            meta = {"id": rid, "layer": layer, "type": r.get("type") or "", "title": t,
                    "tags": r.get("tags") or [], "folder": folder, "source": r.get("source") or "import",
                    "status": r.get("status") or "active",
                    "observed_at": datetime.now().strftime("%Y-%m-%d"), "updated_at": now_iso()}
            d = (DATA / "profile") if layer == "profile" else ((DATA / folder) if folder else (DATA / "_未分类"))
            d.mkdir(parents=True, exist_ok=True)
            f = d / ("%s-%s-%s.md" % (datetime.now().strftime("%Y%m%d"), slugify(t)[:36], rid[:8]))
            f.write_text(dump_md(meta, r.get("content") or ""), encoding="utf-8")
            reindex_one(c, f); n += 1
        except Exception as e:
            errs.append(str(e)[:80])
    c.commit(); c.close()
    msg = "导入 %d 条" % n
    if errs: msg += "，失败 %d 例" % len(errs)
    if commit:
        ok, err = commit_push("import bulk %d" % n)
        if not ok: msg += "（提交异常：%s）" % err
    return msg


# ===== v2: 对话归档层 + 溯源查询 =====
def conv_root():
    return DATA / CONV_DIR_NAME

def conv_find(chat_id):
    d = conv_root()
    if not chat_id or not d.exists(): return None
    for p in d.rglob("*.md"):
        if p.stem == chat_id: return p
    return None

def conv_iter():
    d = conv_root()
    if not d.exists(): return []
    out = []
    for p in sorted(d.rglob("*.md")):
        meta, body = parse_md(p)
        out.append((p, meta, body))
    return out

def reindex_convs(c=None):
    own = c is None
    if own: c = con()
    c.execute("DELETE FROM convs")
    n = 0
    for p, meta, _body in conv_iter():
        c.execute("INSERT OR REPLACE INTO convs VALUES(?,?,?,?,?,?,?)",
                  (p.stem, str(p.relative_to(DATA)), str(meta.get("title") or ""),
                   str(meta.get("created_at") or ""), str(meta.get("updated_at") or ""),
                   int(meta.get("message_count") or 0), str(meta.get("exported_at") or "")))
        n += 1
    if own: c.commit(); c.close()
    return n

def _conv_section(body, idx):
    try: idx = int(idx)
    except Exception: return ""
    if idx < 0: return ""
    for seg in re.split(r"(?m)^##\s+\[", body)[1:]:
        m = re.match(r"(\d+)\]", seg)
        if m and int(m.group(1)) == idx:
            return ("[" + seg).strip()[:800]
    return ""

def _conv_save(chat_id, title, content, created_at="", updated_at="", message_count=0,
               character="", model="", exported_at=""):
    """落一份对话归档到磁盘（不提交 git）；正文哈希相同则跳过。返回 (path, action, changed)。"""
    chat_id = (chat_id or "").strip()
    if not chat_id: raise ValueError("拒绝：chat_id 为空")
    if not (content or "").strip(): raise ValueError("拒绝：content 为空")
    created_at = (created_at or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M")
    ym = re.sub(r"[^0-9-]", "", created_at)[:7] or datetime.now().strftime("%Y-%m")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    f = conv_find(chat_id)
    if f:
        om, _ob = parse_md(f)
        if str(om.get("content_sha256") or "") == digest:
            return f, "无变化", False
    action = "更新" if f else "新建"
    if not f:
        d = conv_root() / ym
        d.mkdir(parents=True, exist_ok=True)
        f = d / (chat_id + ".md")
    meta = {"chat_id": chat_id, "title": title or "(无标题)", "created_at": created_at,
            "updated_at": (updated_at or "").strip() or created_at,
            "message_count": int(message_count or 0), "character": character or "", "model": model or "",
            "exported_at": exported_at or now_iso(), "content_sha256": digest}
    f.write_text(dump_md(meta, content), encoding="utf-8")
    return f, action, True

@mcp.tool()
def conv_import(chat_id: str, title: str, content: str, created_at: str = "", updated_at: str = "",
                message_count: int = 0, character: str = "", model: str = "", exported_at: str = "") -> str:
    """归档一次对话：正文应已剥除 think 块与工具输出。同一 chat_id 重复导入即覆盖（正文未变则跳过）。"""
    f, action, changed = _conv_save(chat_id, title, content, created_at, updated_at,
                                    message_count, character, model, exported_at)
    if not changed:
        return "对话无变化 %s（哈希相同，未重写）" % str(f.relative_to(DATA))
    c = con(); reindex_convs(c); c.commit(); c.close()
    ok, err = commit_push("conv " + (chat_id or "").strip())
    return "对话%s %s（%d 轮）%s" % (action, str(f.relative_to(DATA)), int(message_count or 0), "" if ok else "（git：%s）" % err)

@mcp.tool()
def conv_get(chat_id: str = "") -> str:
    """按 chat_id 取对话归档全文。"""
    f = conv_find((chat_id or "").strip())
    if not f: raise ValueError("未找到对话归档：" + str(chat_id))
    return f.read_text(encoding="utf-8")

def conv_raw(chat_id: str = "") -> str:
    """按 chat_id 取原始消息 JSON 原件（未经任何加工）。"""
    f = conv_find((chat_id or "").strip())
    if not f: raise ValueError("未找到对话归档：" + str(chat_id))
    p = f.with_suffix(".json")
    if not p.exists(): raise ValueError("该对话无原始 JSON 原件（旧归档未生成）：" + str(chat_id))
    return p.read_text(encoding="utf-8")

@mcp.tool()
def conv_search(query: str = "", limit: int = 10) -> str:
    """在对话归档里搜（独立于记忆检索）。"""
    q = (query or "").strip()
    if not q: raise ValueError("query 为空")
    toks = [x for x in re.split(r"\s+", q) if x]
    hits = []
    for p, meta, body in conv_iter():
        s = 0
        for t in toks: s += body.count(t)
        if s <= 0: continue
        hits.append((s, p, meta, body))
    if not hits: return "无结果"
    hits.sort(key=lambda x: -x[0])
    out = ["共 %d 个对话命中（显示前 %d）" % (len(hits), min(len(hits), limit))]
    for s, p, meta, body in hits[:limit]:
        pos = body.lower().find(toks[0].lower())
        snip = re.sub(r"\s+", " ", body[max(0, pos - 60):pos + 160]).strip() if pos >= 0 else ""
        out.append("- [%s] %s · %s · 命中%d" % (p.stem, meta.get("title") or "-", str(meta.get("created_at") or "")[:10], int(s)))
        if snip: out.append("    " + snip)
    return "\n".join(out)

@mcp.tool()
def conv_list(limit: int = 30) -> str:
    """列出已归档对话（最近导入在前）。"""
    c = con()
    rows = c.execute("SELECT chat_id,title,created,msg_count,exported FROM convs ORDER BY exported DESC LIMIT ?", (int(limit),)).fetchall()
    c.close()
    if not rows: return "（暂无对话归档）"
    return "\n".join("- %s · %s · %s · %d 轮" % (r[0], r[1] or "-", (r[2] or "")[:10], r[3]) for r in rows)

@mcp.tool()
def abs_memory_provenance(id: str = "", title: str = "") -> str:
    """查一条记忆的来源：源记忆 + 源对话（含该轮原文片段）+ 谁把我当来源。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path,id,title,layer FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path,id,title,layer FROM notes WHERE title=?", (title,)).fetchone()
    if not row:
        c.close(); raise ValueError("未找到")
    rel, rid, rtitle, rlayer = row
    meta, _body = parse_md(DATA / rel)
    srcs = meta.get("source_memory_ids") or []
    if isinstance(srcs, str): srcs = [srcs]
    sc = meta.get("source_chat") or {}
    down = c.execute("SELECT rid FROM prov WHERE ','||src_ids||',' LIKE ?", ("%," + rid + ",%",)).fetchall()
    out = ["# %s (%s · %s)" % (rtitle, rlayer, rid), "## 来源记忆"]
    if srcs:
        for x in srcs:
            r = c.execute("SELECT id,title,layer FROM notes WHERE id=? OR title=?", (str(x), str(x))).fetchone()
            out.append("- %s [%s] (%s)" % (r[1], r[2], r[0]) if r else "- %s（未找到）" % x)
    else:
        out.append("（旧记忆未记来源）")
    out.append("## 来源对话")
    if isinstance(sc, dict) and sc.get("id"):
        f = conv_find(str(sc.get("id")))
        out.append("- chat_id: %s · %s · %s · 第 %s 条" % (sc.get("id"), sc.get("title") or "-", sc.get("date") or "-", sc.get("msg_index")))
        if sc.get("excerpt"):
            out.append("  写入时摘录（服务端抽取）：" + str(sc.get("excerpt")).replace("\n", " ")[:200])
        if f:
            _m, cb = parse_md(f)
            _cur = hashlib.sha256((cb or "").strip().encode("utf-8")).hexdigest()[:16]
            _rec = str(sc.get("doc_sha256") or "")
            if _rec and _rec != _cur:
                out.append("  [!] 归档已更新：记忆记录 sha=%s，当前归档 sha=%s" % (_rec, _cur))
            seg = _conv_section(cb, sc.get("msg_index"))
            if seg: out.append("  " + seg.replace("\n", "\n  ")[:900])
        else:
            out.append("  （归档文件已不存在）")
    else:
        out.append("（旧记忆未记来源对话）")
    c.close()
    out.append("## 被引用为来源")
    out += ["- %s" % x[0] for x in down] if down else ["（无）"]
    return "\n".join(out)


# ===== 佐证材料接收通道（intake 服务落盘 -> 此处入库） =====
INBOX_DIR = Path(__file__).resolve().parent / "inbox"

@mcp.tool()
def abs_memory_inbox(clean: bool = True) -> str:
    """把 inbox/ 收到的佐证材料（已带头部的对话归档文件）校验后入库。"""
    if not INBOX_DIR.exists():
        return "inbox 目录不存在：%s" % INBOX_DIR
    files = sorted(p for p in INBOX_DIR.glob("*.md") if not p.name.startswith("."))
    if not files:
        return "inbox 为空"
    c = con()
    done, skipped = [], []
    for p in files:
        try:
            meta, body = parse_md(p)
            cid = str(meta.get("chat_id") or p.stem).strip()
            if not cid or not body.strip():
                skipped.append("%s（空或缺 chat_id）" % p.name)
                continue
            f, action, changed = _conv_save(
                cid, str(meta.get("title") or "(无标题)"), body,
                created_at=str(meta.get("created_at") or ""),
                message_count=int(meta.get("message_count") or 0),
                character=str(meta.get("character") or ""),
                model=str(meta.get("model") or ""),
                exported_at=str(meta.get("exported_at") or ""))
            done.append("%s %s（%s）" % (cid, action, "已更新" if changed else "未变化"))
            if clean: p.unlink()
        except Exception as e:
            skipped.append("%s: %s" % (p.name, str(e)[:100]))
    reindex_convs(c); c.commit(); c.close()
    ok, err = commit_push("inbox %d" % len(done))
    out = ["入库 %d 个" % len(done)] + ["- " + x for x in done]
    if skipped:
        out.append("跳过 %d 个" % len(skipped)); out += ["- " + x for x in skipped]
    if not ok: out.append("（git：%s）" % err)
    return "\n".join(out)


@mcp.tool()
def abs_memory_backfill(id: str = "", title: str = "", source_chat_id: str = "",
                        source_msg_index: int = -1, source_memory_ids: str = "",
                        dry_run: bool = False) -> str:
    """给已有记忆补写来源：对话与轮次必须真实存在，摘录与指纹由服务端生成。"""
    c = con()
    row = None
    if id: row = c.execute("SELECT path FROM notes WHERE id=?", (id,)).fetchone()
    if not row and title: row = c.execute("SELECT path FROM notes WHERE title=?", (title,)).fetchone()
    if not row:
        c.close(); raise ValueError("未找到目标记忆")
    p = DATA / row[0]
    chat_id_clean = (source_chat_id or "").strip()
    if not chat_id_clean:
        c.close(); raise ValueError("拒绝：必须给 source_chat_id")
    f = conv_find(chat_id_clean)
    if not f:
        c.close(); raise ValueError("拒绝：对话未归档：" + chat_id_clean)
    cm, cb = parse_md(f)
    rounds = [int(x) for x in re.findall(r"(?m)^##\s+\[(\d+)\]", cb or "")]
    maxi = max(rounds) if rounds else -1
    if maxi < 0:
        c.close(); raise ValueError("拒绝：归档正文无法解析出轮次")
    mi = int(source_msg_index)
    if mi < 0 or mi > maxi:
        c.close(); raise ValueError("拒绝：轮次 %d 超出归档范围 0..%d" % (mi, maxi))
    sm_ids = []
    if (source_memory_ids or "").strip():
        for x in [t.strip() for t in re.split(r"[,\s]+", source_memory_ids) if t.strip()]:
            r0 = c.execute("SELECT id FROM notes WHERE id=? OR title=?", (x, x)).fetchone()
            if not r0:
                c.close(); raise ValueError("拒绝：来源记忆不存在：" + x)
            sm_ids.append(r0[0])
    meta, body = parse_md(p)
    meta["source_chat"] = {"id": chat_id_clean,
                           "title": str(cm.get("title") or ""),
                           "date": str(cm.get("created_at") or "")[:10],
                           "msg_index": mi,
                           "doc_sha256": hashlib.sha256((cb or "").strip().encode("utf-8")).hexdigest()[:16]}
    if sm_ids: meta["source_memory_ids"] = sm_ids
    meta["backfilled_at"] = now_iso()
    if dry_run:
        c.close()
        return "dry-run（未写入）：\n" + dump_md(meta, body)[:800]
    p.write_text(dump_md(meta, body), encoding="utf-8")
    reindex_one(c, p); c.commit(); c.close()
    ok, err = commit_push("backfill " + str(meta.get("id")))
    return "已补写来源 %s（第 %d 轮）%s" % (meta.get("id"), mi, "" if ok else "（git：%s）" % err)
