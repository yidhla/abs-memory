#!/usr/bin/env python3
"""abs-memory 精简工具面 + 对话自动归档写入核心（复用 server.py 底层实现）"""
import re, hashlib, difflib, json, os, base64
from datetime import datetime
from mcp.server.fastmcp import FastMCP
import server as S

mcp = FastMCP("abs-memory")

PREFIX = {"profile": "偏好：", "history": "事件：", "knowledge": "事实："}
HIST_WORDS = ("事件", "排查", "踩坑", "决策", "教训", "复盘", "进度", "定案", "纠正", "设计", "选型")
PROF_WORDS = ("偏好", "喜好", "习惯", "口味", "审美", "忌讳", "风格")


def _plain(s):
    return re.sub(r"\s+", "", s or "")


def _msg_role(m):
    for k in ("role_raw", "roleName", "sender", "role"):
        v = m.get(k)
        if isinstance(v, str) and v:
            return v
    v = m.get("role")
    return "" if v is None else str(v)


def build_conv_body(messages):
    """原样拼装：不改一个字、不删一条、不并角色；段头只为溯源定位用。"""
    parts = []
    for i, m in enumerate(messages or []):
        if not isinstance(m, dict):
            m = {"content": m}
        txt = m.get("content")
        if txt is None:
            txt = ""
        parts.append("## [%d] %s\n%s" % (i, _msg_role(m), txt))
    return "\n\n".join(parts)


def _raw_save(md_path, messages):
    """把收到的消息数组原样落成 .json 原件（不经任何加工）。"""
    p = md_path.with_suffix(".json")
    p.write_text(json.dumps({"messages": messages}, ensure_ascii=False, indent=2),
                 encoding="utf-8")
    return p


def ingest_chat(chat_id, chat_title, messages, created_at="", updated_at=""):
    chat_id = (chat_id or "").strip()
    if not chat_id:
        raise ValueError("chat_id 为空")
    if not messages:
        raise ValueError("messages 为空")
    body = build_conv_body(messages)
    n = len(messages)
    _old = S.conv_find(chat_id)
    if _old:
        try:
            _om, _ob = S.parse_md(_old)
            try:
                _on = int(_om.get("message_count") or 0)
            except Exception:
                _on = 0
            if not _on:
                _on = len(re.findall(r"(?m)^##\s+\[\d+\]", _ob or ""))
        except Exception:
            _on = 0
        if _on > n:
            raise ValueError("归档已有 %d 段，本次只拿到 %d 段（疑似取不全），拒绝覆盖" % (_on, n))
    f, action, changed = S._conv_save(chat_id, chat_title or "(无标题)", body,
                                      created_at=created_at,
                                      updated_at=updated_at or created_at,
                                      message_count=n)
    rp = _raw_save(f, messages)
    return f, action, changed, body, n, str(rp.relative_to(S.DATA)), rp.name


def _raw_zstd_path(chat_id):
    """原始会话 zstd 归档位置：与对应 .md 同目录（<chat_id>.session.v4.jsonl.zstd）。"""
    f = S.conv_find(chat_id)
    if f:
        return f.with_suffix(".session.v4.jsonl.zstd")
    return S.conv_root() / datetime.now().strftime("%Y-%m") / (chat_id + ".session.v4.jsonl.zstd")


def save_raw_session(chat_id, raw_b64, records=None):
    """保存 dsh 原始会话文件字节（逐字节原样，不解析不加工）。
    返回 (相对路径, sha256)。records 给定时做“条数不得减少”保护。"""
    chat_id = (chat_id or "").strip()
    if not re.match(r"^[0-9A-Za-z._-]{1,80}$", chat_id):
        raise ValueError("chat_id 非法：" + str(chat_id))
    if not raw_b64:
        raise ValueError("raw_zstd_b64 为空")
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except Exception:
        raise ValueError("raw_zstd_b64 不是合法 base64")
    if not data:
        raise ValueError("原始会话字节为空")
    if not data.startswith(b"\x28\xb5\x2f\xfd"):
        raise ValueError("不是 dsh 原始会话文件（缺 zstd magic 28 b5 2f fd）")
    p = _raw_zstd_path(chat_id)
    mp = p.with_name(p.name + ".meta.json")
    old_records = None
    if mp.exists():
        try:
            old_records = int(json.loads(mp.read_text(encoding="utf-8")).get("records") or 0)
        except Exception:
            old_records = None
    if records is not None:
        try:
            records = int(records)
        except Exception:
            raise ValueError("records 必须是整数")
        if old_records and old_records > records:
            raise ValueError("原始会话归档已有 %d 条记录，本次只有 %d 条（疑似取不全），拒绝覆盖" % (old_records, records))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(p)
    sha = hashlib.sha256(data).hexdigest()
    meta = {"chat_id": chat_id, "file": p.name, "bytes": len(data), "records": records,
            "sha256": sha, "updated_at": S.now_iso() if hasattr(S, "now_iso") else datetime.now().isoformat(timespec="seconds")}
    mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(p.relative_to(S.DATA)), sha


def _seg_text(seg):
    return re.sub(r"^\d+\]\s*", "", re.sub(r"\s+", " ", seg)).strip()[:200]


def locate_round(body, quote=""):
    segs = re.split(r"(?m)^##\s+\[", body)[1:]
    if not segs:
        return None, ""
    q = _plain(quote)
    if q:
        for seg in segs:
            m = re.match(r"(\d+)\]", seg)
            if m and q in _plain(seg):
                return int(m.group(1)), _seg_text(seg)
        best = (0.0, None, "")
        for seg in segs:
            m = re.match(r"(\d+)\]", seg)
            if not m:
                continue
            r = difflib.SequenceMatcher(None, q[:300], _plain(seg)[:800]).ratio()
            if r > best[0]:
                best = (r, int(m.group(1)), _seg_text(seg))
        if best[0] >= 0.6:
            return best[1], best[2]
        return None, ""
    seg = segs[-1]
    m = re.match(r"(\d+)\]", seg)
    return (int(m.group(1)) if m else 0), _seg_text(seg)


def guess_layer(title):
    t = title or ""
    if any(w in t for w in PROF_WORDS):
        return "profile"
    if any(w in t for w in HIST_WORDS):
        return "history"
    return "knowledge"


def write_core(title, content, layer="", tags="", prov=None, folder="", type="", source_events=None, git_commit=True, agent="", source=""):
    t = S.norm_title(title)
    if not t:
        raise ValueError("title 为空")
    if not (content or "").strip():
        raise ValueError("content 为空")
    if S.SECRET_RE.search(content) or S.SECRET_RE.search(t):
        raise ValueError("疑似敏感信息（密码/密钥/token/手机号），凭据不入记忆库")
    _req_layer = (layer or "").strip()
    layer = _req_layer or "history"
    if layer not in S.LAYERS:
        raise ValueError("layer 只能是 profile/knowledge/history")
    if layer == "knowledge":
        _ty0 = S.type_norm(type) if (type or "").strip() else S.type_norm(re.split(r"[：:]", t, 1)[0])
        _fl0 = S.folder_norm(folder)
        if isinstance(source_events, str):
            _se0 = source_events.replace(chr(10), ",")
        else:
            _se0 = ",".join(str(x) for x in (source_events or []))
        _has_src = any(x.strip() for x in re.split(r"[,;]+", _se0 or ""))
        if not _has_src and _ty0 != "实体" and _fl0 not in ("设备", "环境事实"):
            layer = "history"
    if "：" not in t and ":" not in t:
        t = PREFIX.get(layer, "") + t
    c = S.con()
    dup = c.execute("SELECT id FROM notes WHERE title=?", (t,)).fetchone()
    if dup:
        c.close()
        return {"status": "dup", "id": dup[0], "path": ""}
    taglist = [x.strip() for x in re.split(r"[,\s]+", tags or "") if x.strip()]
    nid = "%s-%s" % (layer[:1], hashlib.md5((t + content).encode()).hexdigest()[:10])
    meta = {"id": nid, "layer": layer, "type": S.type_norm(type) if (type or "").strip() else S.type_norm(re.split(r"[：:]", t, 1)[0]), "title": t, "tags": taglist,
            "folder": S.folder_norm(folder), "source": (source or "local"),
            "agent": (agent or "unknown"), "status": "active",
            "observed_at": datetime.now().strftime("%Y-%m-%d"), "updated_at": S.now_iso(), "dream_times": 0}
    if prov:
        meta.update(prov)
    if isinstance(source_events, str):
        _ses = [x.strip() for x in re.split(r"[,;\n]+", source_events) if x.strip()]
    else:
        _ses = [str(x).strip() for x in (source_events or []) if str(x).strip()]
    if layer != "profile" and _ses:
        meta["source_events"] = _ses
    _f = S.folder_norm(folder)
    d = (S.DATA / "profile") if layer == "profile" else ((S.DATA / _f) if _f else (S.DATA / "_未分类"))
    d.mkdir(parents=True, exist_ok=True)
    f = d / ("%s-%s.md" % (datetime.now().strftime("%Y%m%d"), S.slugify(t)))
    f.write_text(S.dump_md(meta, content), encoding="utf-8")
    S.reindex_one(c, f)
    S.reindex_convs(c)
    c.commit()
    c.close()
    if git_commit:
        ok, err = S.commit_push("write " + nid)
    else:
        ok, err = True, ""
    return {"status": "ok" if ok else "ok-nogit", "id": nid,
            "path": str(f.relative_to(S.DATA)), "git": err or ""}


def handle_write(payload):
    payload = payload or {}
    chat_id = (payload.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("chat_id 为空（本地包应自动带上当前对话 id）")
    msgs = payload.get("messages") or []
    raw_sha = hashlib.sha256(json.dumps(msgs, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    f, action, changed, body, nmsg, raw_rel, raw_name = ingest_chat(
        chat_id, payload.get("chat_title"), msgs,
        payload.get("created_at", ""), payload.get("updated_at", ""))

    # 原始会话文件字节（dsh session.v4.jsonl.zstd 逐字节原样归档）
    raw_zstd_rel = ""
    raw_zstd_sha = ""
    if payload.get("raw_zstd_b64"):
        raw_zstd_rel, raw_zstd_sha = save_raw_session(
            chat_id, payload.get("raw_zstd_b64"), payload.get("raw_zstd_records"))

    # 附件侧车：本轮上传的附件映射落成同名 .assets.json（md 原文一字不改）
    _atts = payload.get("assets") or []
    if isinstance(_atts, list) and _atts:
        try:
            f.with_suffix(".assets.json").write_text(
                json.dumps({"chat_id": chat_id, "assets": _atts}, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:
            pass
    idx, _ = locate_round(body, payload.get("quote", ""))
    if idx is None:
        return {"ok": False, "conv": action,
                "err": "quote 无法在本对话归档中定位；去掉 quote 即自动锚定最新一轮"}
    doc_sha = hashlib.sha256(_plain(body).encode()).hexdigest()[:16]
    prov = {"source_chat": {"id": chat_id, "title": payload.get("chat_title") or "",
                           "date": (payload.get("created_at") or "")[:10],
                           "msg_index": idx, "doc_sha256": doc_sha,
                           "messages_sha256": raw_sha, "raw": raw_rel,
                           "raw_zstd": raw_zstd_rel, "raw_zstd_sha256": raw_zstd_sha}}
    res = write_core(payload.get("title"), payload.get("content"),
                     payload.get("layer", ""), payload.get("tags", ""), prov,
                     payload.get("folder", ""), payload.get("type", ""),
                     payload.get("source_events"), payload.get("git_commit", True),
                     agent=str(payload.get("agent") or ""), source=str(payload.get("source") or ""))
    out = {"ok": res["status"] != "dup", "status": res["status"], "id": res["id"],
           "path": res["path"], "git": res.get("git", ""),
           "conv": action, "messages": nmsg, "round": idx,
           "doc_sha": doc_sha,
           "raw": raw_rel,
           "raw_zstd": raw_zstd_rel, "raw_zstd_sha": raw_zstd_sha}
    if res["status"] == "dup":
        out["err"] = "已存在同标题记忆 id=%s，请用 abs_memory_edit(action=update) 更新" % res["id"]
    return out


@mcp.tool()
def abs_memory_search(query: str = "", layer: str = "", type: str = "", folder: str = "",
                      tag: str = "", status: str = "", limit: int = 20, mode: str = "auto",
                      since: str = "", until: str = "", tag_mode: str = "any") -> str:
    """检索记忆。四种模式，先看下面哪种像你的情况（不知道就留默认 auto）：
    · auto（默认）——先跑关键词，命中太弱才自动加一路向量召回（RRF 融合）；够强就不碰 NPU。不用自己判断用哪个模式。
    · keyword——只走字面精确匹配（能说出专名/型号/术语时最准也最快）。
    · scene ——说不出来，只记得性质/涉及谁/大概什么时候：按 layer/type/tag/时间 圈范围（tag 可逗号多选，tag_mode=any|all，any 含宽松扩展并会标注）。
    · hybrid  ——口语化、说不出库内术语时：先用向量模糊召回（NPU），再与关键词排序 RRF 融合，返回候选清单给你读；强制双路。
    没头绪先 abs_memory_admin(action="facets") 看维度清单；一条没搜到别换词硬撞。"""
    return S.abs_memory_search(query, layer, type, folder, tag, status, limit, mode, since, until, tag_mode)


@mcp.tool()
def abs_memory_archive_search(query: str = "", limit: int = 20) -> str:
    """在 agent 档案库（Hermes 等历代 agent 封存的记忆/成果）按需检索。档案庞大不自动扫，需显式调用。"""
    return S.abs_memory_archive_search(query, limit)


@mcp.tool()
def abs_memory_get(id: str = "", title: str = "", want: str = "body") -> str:
    """取一条记忆。want=body 全文 / links 双链 / prov 溯源 / all 三样一起。
    该记忆若挂载了资源（安装包/脚本/图纸等），用 abs_memory_asset(action="path", memory_id=…) 取实体绝对路径——一条可能挂多个。"""
    w = (want or "body").strip().lower()
    if w == "links":
        return S.abs_memory_links(id, title, 1)
    if w == "prov":
        return S.abs_memory_provenance(id, title)
    if w == "all":
        return "\n\n".join([S.abs_memory_get(id, title), S.abs_memory_links(id, title, 1),
                            S.abs_memory_provenance(id, title)])
    return S.abs_memory_get(id, title)


@mcp.tool()
def abs_memory_edit(action: str = "", id: str = "", title: str = "", content: str = "",
                    tags: str = "", folder: str = "", reason: str = "", hard: bool = False, superseded_by: str = "", status: str = "", type: str = "", new_title: str = "", source_events: str = "") -> str:
    """改一条记忆。action 可省略：带 content/tags/folder/type 就当 update，只带 reason 就当 supersede。
    显式 action：update 改正文 · 标签 · 目录 · type / supersede 作废 / archive 归档 / delete 删除（默认软删）。
    type 只改正文头（front-matter）里的分类字段，不动正文；标准取值见 TYPE_STANDARD。
    new_title 改标题：title 用来定位旧条，new_title 才是改成的新标题；文件名会同步重命名，撞名会拒改。
    注意：delete(hard=true) 只删 md、不删资源侧车，删完请跑 abs_memory_asset(action="gc") 收尾。"""
    a = (action or "").strip().lower()
    if not a:
        if content or tags or folder or type or new_title or source_events:
            a = "update"
        elif status:
            a = "calibrate"
        elif reason:
            a = "supersede"
        else:
            raise ValueError("缺少 action：改正文用 abs_memory_edit(id=..., content=新正文)；改标题用 abs_memory_edit(id=..., new_title=新标题)；作废用 abs_memory_edit(title=..., reason=原因)；归档或删除用 action=archive / action=delete")
    if a == "update":
        return S.abs_memory_update(id, title, content, tags, folder, type, new_title, source_events)
    if a == "calibrate":
        return S.abs_memory_calibrate(id, title, status, tags, folder, type, new_title)
    if a == "supersede":
        return S.abs_memory_supersede(title or id, reason, superseded_by=superseded_by)
    if a == "archive":
        return S.abs_memory_archive(id, title)
    if a == "delete":
        return S.abs_memory_delete(id, title, hard)
    raise ValueError("action 只能是 update / calibrate / supersede / archive / delete（你传的是：%s）" % a)


@mcp.tool()
def abs_memory_boot(section: str = "all", part: int = 0, chunk: int = 4000, recent_layer: str = "history") -> str:
    """开场上下文：profile 层全部 + 最近 10 条历史类记忆（默认 history 层，按更新时间倒序）。
    section: all/profile/recent；recent_layer: history=历史层(默认) / all=所有非 profile 层；part: 0=不切片，N>0=第N段"""
    return S.abs_memory_boot(section, part, chunk, recent_layer)

@mcp.tool()
def abs_memory_grep(pattern: str, limit: int = 10, conv: bool = False, full: bool = False) -> str:
    """非首选检索入口——先用 abs_memory_search（默认 auto）；只有「关键词卡在词边界中间 / 要布尔确定性 / search 的结果都不理想」才用本工具兜底。
全库正则，按命中的记忆条目聚合（默认跳过作废/归档/报告与 conversations 对话归档）。
    limit=条目数；conv=True 连对话归档一起搜；full=True 逐行模式（limit 数行）。"""
    return S.abs_memory_grep(pattern, limit, conv, full)


@mcp.tool()
def abs_memory_rules(max_chars: int = 2000) -> str:
    """读当前架构判据（架构总图的硬判据段），用作判断结论是否已被推翻的基准。"""
    return S.abs_memory_rules(max_chars)


@mcp.tool()
def abs_memory_admin(action: str, arg: str = "", arg2: str = "", limit: int = 30) -> str:
    """维护动作：stats 统计 / facets 维度清单（arg=status, limit=标签数）/ lint 体检 / reindex 重建索引 / sync 拉取同步 / inbox 收件入库 / backfill 补溯源(arg=id) / conv_get 取归档(arg=chat_id) / conv_search 搜归档 / conv_list 列表。"""
    a = (action or "").strip().lower()
    if a == "stats":
        return S.abs_memory_stats()
    if a in ("facets", "facet", "dims"):
        return S.abs_memory_stats(detail=True, status=(arg or "active"), top_tags=(limit or 40))
    if a == "lint":
        return S.abs_memory_lint()
    if a == "reindex":
        return S.abs_memory_reindex()
    if a == "sync":
        return S.abs_memory_sync()
    if a == "inbox":
        return S.abs_memory_inbox(True)
    if a == "backfill":
        return S.abs_memory_backfill(arg, arg2, "", -1, "", True)
    if a == "conv_get":
        return S.conv_get(arg)
    if a == "conv_raw":
        return S.conv_raw(arg)
    if a == "conv_search":
        return S.conv_search(arg, limit)
    if a == "conv_list":
        return S.conv_list(limit)
    raise ValueError("action 支持 stats / lint / reindex / sync / inbox / backfill / conv_get / conv_search / conv_list")






# ================== 资源库（assets）==================
# 沿用附件侧车模式：元数据写在与记忆 md 同名的 <stem>.assets.json，md 原文一字不改。
# 实体走 data/assets 内容寻址（sha256），同一实体可被多条记忆共用，删除必算引用计数。
ASSETS_DIR = S.DATA / "assets"
# 内部/外部分界：二进制已压缩格式在 git 里 1:1 存储且每版留一份，超此值转外部
HARD_LIMIT_MB = 3       # 超过则拒绝内部入库，必须走 external（大文件不进仓库）
_SC_SUFFIX = ".assets.json"
NL = chr(10)

# ── 资源取用与上传地址（内部实体位于服务端宿主机上的位置）──
# MCP 面所在机器与实体所在宿主机可能不是同一台，默认 "mcp" + 容器内路径对调用方无用，
# 这里给出宿主可达的 target 与宿主路径前缀，可直接交给文件传输工具使用。
ASSET_SRC_TARGET = os.environ.get("MEM_ASSET_SRC_TARGET", "local")
ASSET_SRC_PREFIX = os.environ.get("MEM_ASSET_SRC_PREFIX", str(S.DATA))
ASSET_UPLOAD_URL = os.environ.get("MEM_ASSET_UPLOAD_URL", "http://127.0.0.1:8772/assets/upload")
ASSET_TOKEN_FILE = os.environ.get("MEM_ASSET_TOKEN_FILE", "/opt/mem-mcp/intake_token")


def _sha_file(p):
    """算本机文件的 sha256，失败返回空串。"""
    import hashlib
    try:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.hexdigest()
    except OSError:
        return ""


def _scan_assets():
    out = {}
    if not ASSETS_DIR.is_dir():
        return out
    for d in sorted(ASSETS_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        for f in d.iterdir():
            if not f.is_file() or f.suffix == ".part":
                continue
            sha = f.name.split(".")[0]
            if len(sha) == 64 and re.fullmatch(r"[0-9a-f]{64}", sha):
                try:
                    st = f.stat()
                except OSError:
                    continue
                out[sha] = {"path": f, "size": st.st_size}
    return out


def _sidecar_paths():
    return sorted(S.DATA.rglob("*" + _SC_SUFFIX))


def _read_sc(sc):
    try:
        d = json.loads(sc.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_sc(sc, data):
    data["updated_at"] = S.now_iso()
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _md_of(sc):
    return sc.parent / (sc.name[: -len(_SC_SUFFIX)] + ".md")


def _sc_of_md(md):
    stem = md.name[:-3] if md.name.endswith(".md") else md.name
    return md.parent / (stem + _SC_SUFFIX)


def _find_md(c, key):
    r = c.execute("SELECT path, title FROM notes WHERE id=? OR title=?", (key, key)).fetchone()
    if not r or not r[0]:
        return None, None
    return S.DATA / r[0], r[1]


def _ref_count(include_history=False):
    """引用计数。include_history=True 时把侧车 history 里的 sha 也算作有人要，
    供 gc/stat 使用 —— 否则 replace/unlink 留下的历史条目回滚时会指向已被回收的实体。"""
    cnt = {}
    for sc in _sidecar_paths():
        d = _read_sc(sc)
        for x in (d.get("assets") or []):
            s = str(x.get("sha", "")).lower()
            if len(s) == 64:
                cnt[s] = cnt.get(s, 0) + 1
        if include_history:
            for x in (d.get("history") or []):
                s = str(x.get("sha", "")).lower()
                if len(s) == 64:
                    cnt[s] = cnt.get(s, 0) + 1
    return cnt


def _indexed_shas():
    out = set()
    idx = ASSETS_DIR / "index.jsonl"
    if not idx.is_file():
        return out
    for line in idx.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        s = str(rec.get("sha") or "").lower()
        if len(s) == 64:
            out.add(s)
    return out


@mcp.tool()
def abs_memory_asset(action: str = "list", memory_id: str = "", sha: str = "",
                     old_sha: str = "", new_sha: str = "", name: str = "",
                     note: str = "", reason: str = "", query: str = "",
                     external_path: str = "", external_host: str = "", external_size: int = 0,
                     dry_run: bool = True, limit: int = 30,
                     actual_sha: str = "", actual_size: int = 0) -> str:
    """给记忆挂载/管理附件资源（安装包、补丁、脚本、图纸、截图等交付物）。

    存储：内部实体进内容寻址库 data/assets/<sha前2位>/<sha>.<ext>（同内容天然去重，git 跟踪）；
    外部实体不进库，只登记 host+path+size+sha，文件留在 ext/ 等位置（git 忽略）。
    元数据挂在记忆 md 的同名侧车 <stem>.assets.json 上，md 原文一字不改。
    一条记忆可挂 N 个资源；同一实体可被多条记忆共用，所以删实体要算引用计数。

    对外只有一套动作：挂(register) / 取(path) / 验(verify) / 换(replace) / 删(unlink)。
    内外部只是同一套动作下的两个标记（≤3MB 进内部，>3MB 走外部），取用都靠 src_target+src_path。

    典型链路（让文件跟着记忆走）：
      ① 文件先入库拿 sha（write_api /assets/upload 返回 sha）
      ② register(memory_id=记忆标题或id, sha=…, name=…, note=…) 挂到那条记忆
      ③ 之后只凭记忆就能取文件：path(memory_id=标题) 拿到 src_target + src_path，
         参数原样交给文件传输工具即可发往任意机器

    第①步的写入面（默认同机 abs-memory 容器）
      地址  http://<host>:8772/assets/upload（默认 MEM_ASSET_UPLOAD_URL，容器内可 127.0.0.1:8772）
      形态  POST multipart/form-data，字段名任意，可带 chat_id
      认证  请求头 x-intake-token，值见服务端 /opt/mem-mcp/intake_token
      限额  单文件 20MB / 合计 50MB / 最多 20 个
      返回  {ok:true, files:[{name,sha,size,mime,path,existing}]}
    地址或认证不确定时，调 action=hint 让它自己报当前配置。

    删除语义（重要）：
      unlink 只解除引用、不删实体，并写 history 留痕（可查可恢复）；
      实体物理回收是 gc 的事，且只回收无引用 + 无 index 留痕的，默认 dry_run。
      不把两者合并，是因为一个实体可能被多条记忆共用，unlink 一条就删文件会炸掉其他引用。
      外部实体 gc 永远不碰：unlink 会直接给出可执行的 rm 命令。

    action=register  挂载到记忆。同一个 sha 再次调用：更新 name/note/path/host/size，
                     并可切换内外部（给 external_path 转外部；不给且实体在内部库则转内部）。
                     体积硬线：≤3MB 才可进内部；>3MB 一律拒绝，改用 external_path 登记外部。
                     外部统一落点：记忆仓库目录下的 ext/（与 knowledge/ assets/ 同级，已被 .gitignore 忽略）。
                     跳机登记必须给 external_size；本机会自动 getsize 并核对 sha（不符直接拒）。
    action=unlink    解挂（不删实体；写 history；回报还被几条记忆引用；外部资源给出实体位置与 rm 命令）
    action=replace   换版本：memory_id + old_sha + new_sha（新实体可在内部库，也可给 external_path 用外部）；
                     旧条目进 history 可回滚
    action=list      按记忆分组列出挂载（sha / 大小 / [内部] 或 [外部·主机·核验状态] / 备注）
    action=path      取用信息（sha 或 memory_id，支持只给记忆标题）。内外统一输出
                     src_target / src_path / 大小 / 标记，可直接交给文件传输工具
    action=verify    核验是否还在、内容对不对：本机自动算 sha 比对并记录 verified/verified_at；
                     跳机返回需要执行的核验命令，结果用 actual_sha/actual_size 回写
    action=stat      一致性体检：真孤儿 / 悬空引用 / 悬空侧车 / 外部核验状态
    action=gc        回收无引用实体与悬空侧车；dry_run=True 默认只报告。
                     侧车 history 里的 sha 也算有人要，所以回滚不会死链"""
    a = (action or "list").strip().lower()
    c = S.con()
    try:
        files = _scan_assets()

        # ---------- register ----------
        if a == "register":
            target = (sha or "").strip().lower()
            ext = (external_path or "").strip()
            if not target:
                return "需要 sha"
            if not ext and target not in files:
                return "实体不存在：%s（大文件可传 external_path 登记外部路径）" % target
            if not memory_id:
                return "需要 memory_id 或记忆标题"
            md, title = _find_md(c, memory_id)
            if md is None:
                return "找不到记忆：%s" % memory_id
            sc = _sc_of_md(md)
            data = _read_sc(sc) if sc.exists() else {}
            lst = data.get("assets") or []
            for x in lst:
                if str(x.get("sha", "")).lower() == target:
                    chg = []
                    if name and x.get("name") != name:
                        x["name"] = name; chg.append("name")
                    if note and x.get("note") != note:
                        x["note"] = note; chg.append("note")
                    _old_ext, _new_ext = bool(x.get("external")), bool(ext)
                    if _old_ext != _new_ext:
                        import os as _os4
                        if _new_ext:
                            if not _os4.path.isabs(ext):
                                return "external_path 需要绝对路径"
                            _h4 = (external_host or "").strip()
                            if _h4 and _h4 not in ("mcp", "local"):
                                _sz4 = int(external_size or 0)
                                if _sz4 <= 0:
                                    return "跳机外部资源需要 external_size（字节数）"
                            else:
                                try:
                                    _sz4 = _os4.path.getsize(ext)
                                except OSError:
                                    return "外部路径不存在：%s" % ext
                                _act4 = _sha_file(ext)
                                if _act4 and _act4 != target:
                                    return "外部文件 sha256 与登记值不符（实测 %s...）" % _act4[:16]
                            x.update({"external": True, "path": ext, "size": _sz4})
                            if _h4: x["host"] = _h4
                            else: x.pop("host", None)
                            for _k in ("verified", "verified_at"):
                                x.pop(_k, None)
                            chg.append("内部→外部")
                        else:
                            if target not in files:
                                return "实体不在内部库，无法转为内部：%s" % target[:16]
                            for _k in ("external", "path", "host", "verified", "verified_at"):
                                x.pop(_k, None)
                            x["size"] = files[target]["size"]
                            chg.append("外部→内部")
                    elif _new_ext:
                        import os as _os7
                        _h7 = (external_host or "").strip()
                        if _h7 and _h7 not in ("mcp", "local"):
                            _sz7 = int(external_size or 0)
                        else:
                            try:
                                _sz7 = _os7.path.getsize(ext)
                            except OSError:
                                return "外部路径不存在：%s" % ext
                            _act7 = _sha_file(ext)
                            if _act7 and _act7 != target:
                                return "外部文件 sha256 与登记值不符（实测 %s...）" % _act7[:16]
                        if str(x.get("path") or "") != ext:
                            x["path"] = ext; chg.append("path")
                        if (_h7 or None) != (x.get("host") or None):
                            if _h7:
                                x["host"] = _h7
                            else:
                                x.pop("host", None)
                            chg.append("host")
                        if _sz7 and x.get("size") != _sz7:
                            x["size"] = _sz7; chg.append("size")
                        if chg:
                            for _k7 in ("verified", "verified_at"):
                                x.pop(_k7, None)
                    if chg:
                        _save_sc(sc, data)
                        ok, err = S.commit_push("asset meta " + target[:8])
                        return "已更新（%s），现有 %d 个资源%s" % (",".join(chg), len(lst), "" if ok else "（git push 失败）")
                    return "该记忆已挂载此实体，元数据无变化：%s" % target[:16]
            if ext:
                import os as _os
                _host = (external_host or "").strip()
                if not _os.path.isabs(ext):
                    return "external_path 需要绝对路径"
                if _host and _host not in ("mcp", "local"):
                    _sz = int(external_size or 0)
                    if _sz <= 0:
                        return "跳机外部资源需要 external_size（字节数）"
                else:
                    try:
                        _sz = _os.path.getsize(ext)
                    except OSError:
                        return "外部路径不存在：%s" % ext
                    _act2 = _sha_file(ext)
                    if _act2 and _act2 != target:
                        return ("外部文件 sha256 与登记值不符（实测 %s...，登记 %s...）。"
                                "请核对路径，或改用实测值作为 sha。") % (_act2[:16], target[:16])
                _e = {"sha": target, "name": name or _os.path.basename(ext), "size": _sz,
                      "note": note, "external": True, "path": ext,
                      "current": True, "added_at": S.now_iso()}
                if _host:
                    _e["host"] = _host
                lst.append(_e)
            else:
                v = files[target]
                _mb = v["size"] / 1048576.0
                if _mb > HARD_LIMIT_MB:
                    return ("拒绝：该实体 %.1f MB，超过内部入库上限 %d MB。内部只收 ≤%d MB 的小交付物"
                            "（补丁、脚本、说明、小图）；更大的请用 external_path 登记外部路径——"
                            "实体留在原处，记忆只记位置与校验值。") % (_mb, HARD_LIMIT_MB, HARD_LIMIT_MB)
                lst.append({"sha": target, "name": name or v["path"].name, "size": v["size"],
                            "note": note, "current": True, "added_at": S.now_iso()})
            data["assets"] = lst
            _save_sc(sc, data)
            ok, err = S.commit_push("asset link " + target[:8])
            return "已挂载到《%s》，现有 %d 个资源%s" % (title, len(lst), "" if ok else "（git push 失败）")

        # ---------- unlink ----------
        if a == "unlink":
            target = (sha or "").strip().lower()
            if not target:
                return "需要 sha"
            if not memory_id:
                return "需要 memory_id 或记忆标题"
            md, title = _find_md(c, memory_id)
            if md is None:
                return "找不到记忆：%s" % memory_id
            sc = _sc_of_md(md)
            if not sc.exists():
                return "该记忆没有挂载资源"
            data = _read_sc(sc)
            lst = data.get("assets") or []
            gone = [x for x in lst if str(x.get("sha", "")).lower() == target]
            keep = [x for x in lst if str(x.get("sha", "")).lower() != target]
            if len(keep) == len(lst):
                return "该记忆未挂载此实体"
            hist = data.get("history") or []
            for x in gone:
                hist.append({"sha": target, "name": x.get("name"), "note": x.get("note"),
                             "unlinked_at": S.now_iso(), "reason": reason or "unlink",
                             "external": bool(x.get("external")), "path": x.get("path"),
                             "host": x.get("host")})
            data["history"] = hist
            data["assets"] = keep
            _save_sc(sc, data)
            ok, err = S.commit_push("asset unlink " + target[:8])
            used = _ref_count().get(target, 0)
            msg = "已解挂，剩 %d 个资源；该实体仍被 %d 条记忆引用，文件保留（已在 history 留痕，可查可恢复）%s" % (
                len(keep), used, "" if ok else "（git push 失败）")
            for x in gone:
                if not x.get("external"):
                    continue
                _sz = x.get("size") or 0
                if _sz >= 1048576:
                    _szt = "%.1f MB" % (_sz / 1048576.0)
                else:
                    _szt = "%.0f KB" % (_sz / 1024.0)
                _loc = ((str(x.get("host") or "") + ":") if x.get("host") else "本机") + str(x.get("path") or "")
                _host = str(x.get("host") or "mcp")
                _rm = "rm -f -- '%s'" % str(x.get("path") or "")
                msg += (NL + "注意：这是外部资源，实体仍在 %s（%s），没有删除。" % (_loc, _szt)
                        + NL + "  真要物理删除（不可恢复、不进 git），在 %s 上执行：" % _host
                        + NL + "    " + _rm
                        + NL + "  或在能远程执行的客户端：target=%s script=%s" % (_host, chr(34) + _rm + chr(34)))
            return msg

        # ---------- replace ----------
        if a == "replace":
            o = (old_sha or "").strip().lower()
            n = (new_sha or "").strip().lower()
            if not (o and n):
                return "需要 old_sha 与 new_sha"
            if not memory_id:
                return "需要 memory_id 或记忆标题"
            md, title = _find_md(c, memory_id)
            if md is None:
                return "找不到记忆：%s" % memory_id
            sc = _sc_of_md(md)
            if not sc.exists():
                return "该记忆没有挂载资源"
            data = _read_sc(sc)
            lst = data.get("assets") or []
            idx = -1
            for i, x in enumerate(lst):
                if str(x.get("sha", "")).lower() == o:
                    idx = i
                    break
            if idx < 0:
                return "该记忆未挂载旧实体：%s" % o[:16]
            old = lst[idx]
            hist = data.get("history") or []
            hist.append({"sha": o, "name": old.get("name"), "note": old.get("note"),
                         "replaced_at": S.now_iso(), "reason": reason or "replace",
                         "external": bool(old.get("external")), "path": old.get("path"),
                         "host": old.get("host")})
            data["history"] = hist
            _extn = (external_path or "").strip()
            if n in files:
                _newent = {"sha": n, "name": name or files[n]["path"].name, "size": files[n]["size"]}
            elif _extn:
                import os as _os5
                if not _os5.path.isabs(_extn):
                    return "external_path 需要绝对路径"
                _h5 = (external_host or "").strip()
                if _h5 and _h5 not in ("mcp", "local"):
                    _sz5 = int(external_size or 0)
                    if _sz5 <= 0:
                        return "跳机外部资源需要 external_size（字节数）"
                else:
                    try:
                        _sz5 = _os5.path.getsize(_extn)
                    except OSError:
                        return "外部路径不存在：%s" % _extn
                    _act5 = _sha_file(_extn)
                    if _act5 and _act5 != n:
                        return "外部文件 sha256 与 new_sha 不符（实测 %s...）" % _act5[:16]
                _newent = {"sha": n, "name": name or _os5.path.basename(_extn), "size": _sz5,
                           "external": True, "path": _extn}
                if _h5:
                    _newent["host"] = _h5
            else:
                return "新实体不存在：%s（外部资源请同时给 external_path）" % n
            _newent.update({"note": note or old.get("note"), "current": True,
                            "added_at": S.now_iso(), "replaced_from": o})
            lst[idx] = _newent
            data["assets"] = lst
            _save_sc(sc, data)
            ok, err = S.commit_push("asset replace " + o[:8] + "->" + n[:8])
            return "已换版本：%s -> %s，《%s》现有 %d 个资源，历史 %d 条%s" % (
                o[:16], n[:16], title, len(lst), len(hist), "" if ok else "（git push 失败）")

        # ---------- hint ----------
        if a == "hint":
            _tok = os.path.exists(ASSET_TOKEN_FILE)
            return NL.join([
                "写入面（客户端上传附件，拿 sha）",
                "  地址   " + ASSET_UPLOAD_URL,
                "  形态   POST multipart/form-data，字段名任意（可多个），可选 chat_id",
                "  认证   请求头 x-intake-token，值取服务端文件 " + ASSET_TOKEN_FILE + ("（存在）" if _tok else "（不存在）"),
                "  限额   单文件 20MB / 合计 50MB / 最多 20 个",
                "  返回   {ok, files:[{name,sha,size,mime,path,existing}]}",
                "三步链路",
                "  1) 上传文件 → 拿 files[].sha",
                "  2) abs_memory_asset(action=register, memory_id=…, sha=…, name=…, note=…)",
                "  3) abs_memory_asset(action=path, memory_id=…) 取 src_target/src_path，交给文件传输工具",
                "内部实体取用",
                "  src_target=" + ASSET_SRC_TARGET,
                "  src_path=" + ASSET_SRC_PREFIX.rstrip("/") + "/assets/<sha前2>/<sha>.<ext>",
                "注意   上传方向是客户端→服务端，MCP 工具收不了二进制，别用 register 传文件内容。",
            ])

        # ---------- path ----------
        if a == "path":
            import os as _os2

            def _line(x):
                s_ = str(x.get("sha", "")).lower()
                nm = x.get("name") or ""
                v = files.get(s_)
                if v:
                    sz = v["size"]
                    src = ASSET_SRC_TARGET
                    _p = str(v["path"])
                    if _p.startswith(str(S.DATA)):
                        _p = _p[len(str(S.DATA)):].lstrip("/")
                    pth = ASSET_SRC_PREFIX.rstrip("/") + "/" + _p
                    head = "[内部]"
                elif x.get("external"):
                    sz = x.get("size") or 0
                    _h = str(x.get("host") or "")
                    src = _h if (_h and _h not in ("mcp", "local")) else "mcp"
                    pth = str(x.get("path") or "")
                    _vf = x.get("verified")
                    head = "[外部·%s·%s]" % (_h or "本机", "已核验" if _vf else ("核验不符" if _vf is False else "未核验"))
                else:
                    return "  %s  %s  实体缺失" % (s_[:16], nm)
                if sz >= 1048576:
                    szt = "%.1f MB" % (sz / 1048576.0)
                elif sz >= 1024:
                    szt = "%.1f KB" % (sz / 1024.0)
                else:
                    szt = "%d B" % sz
                return ("  %s  %s  %s  %s" + NL + "    src_target=%s" + NL + "    src_path=%s") % (
                    s_[:16], szt, head, nm, src, pth)

            key = (sha or "").strip().lower()
            if key:
                if key in files:
                    return _line({"sha": key, "name": files[key]["path"].name})
                for _sc in _sidecar_paths():
                    for _x in (_read_sc(_sc).get("assets") or []):
                        if str(_x.get("sha", "")).lower() == key:
                            return _line(_x)
                return "实体不存在：%s" % key
            if not memory_id:
                return "需要 sha 或 memory_id"
            md, title = _find_md(c, memory_id)
            if md is None:
                return "找不到记忆：%s" % memory_id
            sc = _sc_of_md(md)
            if not sc.exists():
                return "该记忆没有挂载资源"
            lst = _read_sc(sc).get("assets") or []
            if not lst:
                return "该记忆没有挂载资源"
            out = ["《%s》挂载 %d 个：" % (title, len(lst))]
            for x in lst:
                out.append(_line(x))
            return NL.join(out)

        # ---------- verify ----------
        if a == "verify":
            import os as _os6
            key = (sha or "").strip().lower()
            targets = []
            if key:
                for _sc in _sidecar_paths():
                    _dd = _read_sc(_sc)
                    for _x in (_dd.get("assets") or []):
                        if str(_x.get("sha", "")).lower() == key:
                            targets.append((_sc, _dd, _x))
            elif memory_id:
                md, title = _find_md(c, memory_id)
                if md is None:
                    return "找不到记忆：%s" % memory_id
                _sc = _sc_of_md(md)
                if not _sc.exists():
                    return "该记忆没有挂载资源"
                _dd = _read_sc(_sc)
                for _x in (_dd.get("assets") or []):
                    targets.append((_sc, _dd, _x))
            else:
                return "需要 sha 或 memory_id"
            if not targets:
                return "没有找到对应的资源条目"
            out, changed = [], False
            for _sc, _dd, x in targets:
                s_ = str(x.get("sha", "")).lower()
                if not x.get("external"):
                    out.append("  %s  [内部] %s" % (s_[:16], "实体在，sha 即地址（天然一致）" if s_ in files else "实体缺失"))
                    continue
                _p = str(x.get("path") or "")
                _h = str(x.get("host") or "")
                remote = bool(_h and _h not in ("mcp", "local"))
                if actual_sha or actual_size:
                    _ok = (actual_sha.strip().lower() == s_) if actual_sha else True
                    x["verified"] = bool(_ok)
                    x["verified_at"] = S.now_iso()
                    if actual_size:
                        x["size"] = int(actual_size)
                    changed = True
                    out.append("  %s  [外部·%s] 回写：%s" % (s_[:16], _h or "本机", "一致" if _ok else "不一致"))
                    continue
                if remote:
                    out.append("  %s  [外部·%s] 需跨机核验，请在 %s 上执行：" % (s_[:16], _h, _h))
                    out.append("    sha256sum %s ; stat -c %%s %s" % (_p, _p))
                    out.append("    回写：action=verify sha=%s actual_sha=<实测> actual_size=<实测>" % s_)
                    continue
                if not _p or not _os6.path.exists(_p):
                    x["verified"] = False; x["verified_at"] = S.now_iso(); changed = True
                    out.append("  %s  [外部·本机] 路径不存在：%s" % (s_[:16], _p))
                    continue
                _real = _sha_file(_p)
                _sz = _os6.path.getsize(_p)
                _ok = (_real == s_)
                x["verified"] = _ok; x["verified_at"] = S.now_iso(); x["size"] = _sz
                changed = True
                out.append("  %s  [外部·本机] %s（实测 %s，%d 字节）" % (s_[:16], "一致" if _ok else "不一致", _real[:16] if _real else "算不出", _sz))
            if changed:
                done = []
                for _sc, _dd, x in targets:
                    if _sc not in done:
                        _save_sc(_sc, _dd); done.append(_sc)
                ok, err = S.commit_push("asset verify")
                out.append("已记录核验结果" + ("" if ok else "（git push 失败）"))
            return NL.join(out)

        # ---------- stat ----------
        if a == "stat":
            total = sum(v["size"] for v in files.values())
            referenced, dangling, nsc, stale = set(), [], 0, []
            for sc in _sidecar_paths():
                if not _md_of(sc).exists():
                    stale.append(sc)
                _ds = _read_sc(sc)
                lst = _ds.get("assets") or []
                for _hx in (_ds.get("history") or []):
                    _hsha = str(_hx.get("sha", "")).lower()
                    if len(_hsha) == 64:
                        referenced.add(_hsha)
                nsc += 1
                for x in lst:
                    s = str(x.get("sha", "")).lower()
                    if len(s) == 64:
                        referenced.add(s)
                        if x.get("external"):
                            import os as _os3
                            _h3 = str(x.get("host") or "")
                            if not (_h3 and _h3 not in ("mcp", "local")) and not _os3.path.exists(str(x.get("path") or "")):
                                dangling.append((s, sc.name + " [外部路径不可达]"))
                        elif s not in files:
                            dangling.append((s, sc.name))
            indexed = _indexed_shas()
            orphans = [s for s in files if s not in referenced and s not in indexed]
            _exts = []
            for _sc in _sidecar_paths():
                for _x in (_read_sc(_sc).get("assets") or []):
                    if _x.get("external"):
                        _exts.append(_x)
            out = ["实体：%d 个，%.1f MB" % (len(files), total / 1048576.0)]
            if _exts:
                _nv = sum(1 for _x in _exts if _x.get("verified"))
                _nb = sum(1 for _x in _exts if _x.get("verified") is False)
                out.append("外部资源：%d 个（实体不在 git），已核验 %d、核验不符 %d、未核验 %d"
                           % (len(_exts), _nv, _nb, len(_exts) - _nv - _nb))
            out.append("带资源的记忆：%d 条，引用实体 %d 个" % (nsc, len(referenced)))
            if dangling:
                out.append("悬空引用（引了但实体缺失）：%d" % len(dangling))
                for s, n in dangling[:8]:
                    out.append("  %s  %s" % (s[:16], n))
            if stale:
                out.append("悬空侧车（md 已不存在）：%d" % len(stale))
                for sc in stale[:8]:
                    out.append("  " + sc.name)
            if orphans:
                out.append("可回收实体（无引用且无留痕）：%d" % len(orphans))
                for s in orphans[:8]:
                    out.append("  %s  %s" % (s[:16], files[s]["path"].name))
            if not dangling and not stale and not orphans:
                out.append("一致性：OK")
            return "\n".join(out)

        # ---------- gc ----------
        if a == "gc":
            referenced = _ref_count(include_history=True)
            indexed = _indexed_shas()
            orphans = [s for s in files if s not in referenced and s not in indexed]
            stale = [sc for sc in _sidecar_paths() if not _md_of(sc).exists()]
            _n_ext = 0
            for _sco in _sidecar_paths():
                for _xo in (_read_sc(_sco).get("assets") or []):
                    if _xo.get("external"):
                        _n_ext += 1
            _ext_note = (NL + "外部资源 %d 个不参与回收（实体不在本机，需到对应机器自行清理）" % _n_ext) if _n_ext else ""
            out = []
            if not orphans and not stale:
                return "无需回收：实体全部有引用或留痕，侧车全部有对应记忆" + _ext_note
            out.append("可回收实体 %d 个%s" % (len(orphans), "，悬空侧车 %d 个" % len(stale) if stale else ""))
            if dry_run:
                for s in orphans[:10]:
                    out.append("  [dry] 实体 %s  %s" % (s[:16], files[s]["path"].name))
                for sc in stale[:10]:
                    out.append("  [dry] 侧车 %s" % sc.name)
                out.append("（dry_run=True，未实际删除；确认后传 dry_run=false）")
                return "\n".join(out)
            gone = 0
            for s in orphans:
                try:
                    files[s]["path"].unlink()
                    gone += 1
                except OSError:
                    pass
            sc_gone = 0
            for sc in stale:
                try:
                    sc.unlink()
                    sc_gone += 1
                except OSError:
                    pass
            ok, err = S.commit_push("gc assets: %d files, %d stale sidecars" % (gone, sc_gone))
            out.append("已回收实体 %d 个、悬空侧车 %d 个%s" % (gone, sc_gone, "" if ok else "（git push 失败）"))
            if _ext_note:
                out.append(_ext_note.strip())
            return "\n".join(out)

        # ---------- list ----------
        if a == "list":
            rows = []
            for sc in _sidecar_paths():
                if not _md_of(sc).exists():
                    continue
                lst = _read_sc(sc).get("assets") or []
                if not lst:
                    continue
                md = _md_of(sc)
                try:
                    rel = str(md.relative_to(S.DATA))
                except ValueError:
                    rel = md.name
                r = c.execute("SELECT title FROM notes WHERE path=?", (rel,)).fetchone()
                title = (r[0] if r else "") or md.stem
                if query and query.strip() not in title:
                    continue
                rows.append((title, lst))
            if not rows:
                return "还没有挂载资源。用 action=register 把实体挂到记忆上。"
            out = []
            for i, (title, lst) in enumerate(rows[:max(1, int(limit))], 1):
                out.append("%d. %s（%d 个资源）" % (i, title, len(lst)))
                for x in lst:
                    s = str(x.get("sha", "")).lower()
                    v = files.get(s)
                    if v:
                        _b = v["size"]
                        size = ("%.1f MB" % (_b / 1048576.0)) if _b >= 1048576 else ("%.1f KB" % (_b / 1024.0))
                        tag = "内部"
                    elif x.get("external"):
                        _b = x.get("size") or 0
                        size = ("%.1f MB" % (_b / 1048576.0)) if _b >= 1048576 else ("%.0f KB" % (_b / 1024.0))
                        _h = str(x.get("host") or "本机")
                        _vf = x.get("verified")
                        tag = "外部·%s·%s" % (_h, "已核验" if _vf else ("核验不符" if _vf is False else "未核验"))
                    else:
                        size = "—"; tag = "缺失"
                    nm = x.get("name") or ""
                    nt = ("  — " + str(x["note"])) if x.get("note") else ""
                    out.append("   %s  %-8s [%s]  %s%s" % (s[:16], size, tag, nm, nt))
            extra = len(rows) - max(1, int(limit))
            if extra > 0:
                out.append("...还有 %d 条" % extra)
            return "\n".join(out)

        return "未知 action：%s（可用 register/unlink/replace/verify/list/path/stat/gc）" % a
    finally:
        c.close()

# ============ 梦境工具（2026-12-14 新增，只读） ============
DREAM_DIR = S.DATA / "_dream"

def _dream_parse(p):
    try:
        txt = p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    mt = re.match(r"dream-(history|knowledge)-(\d{8})-(\d{4})\.md$", p.name)
    if mt:
        lay, date, tm = mt.group(1), mt.group(2), mt.group(3)
    else:
        mt = re.match(r"dream-(\d{8})-(\d{4})\.md$", p.name)
        if not mt: return None
        lay, date, tm = "legacy", mt.group(1), mt.group(2)
    def grab(label):
        m = re.search(r"\|\s*" + re.escape(label) + r"\s*\|\s*([^|]*?)\s*\|", txt)
        return m.group(1).strip() if m else ""
    k = len(re.findall(r"^### \[K\d+\]", txt, re.M))
    d = len(re.findall(r"^### \[D\d+\]", txt, re.M))
    pi = grab("pi 耗时")
    fails = len(re.findall(r"失败:", txt))
    empty = (k == 0 and d == 0) or (pi.startswith("0.0s") and fails > 0)
    try: size = p.stat().st_size
    except Exception: size = len(txt)
    return {"file": p.name, "layer": lay, "date": date, "time": tm, "size": size,
            "k": k, "d": d, "pi": pi, "fails": fails, "empty": empty, "txt": txt}

def _dream_reports():
    if not DREAM_DIR.is_dir(): return []
    out = [r for r in (_dream_parse(p) for p in DREAM_DIR.glob("dream-*.md")) if r]
    out.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
    return out

def _dream_ledger_txt():
    p = DREAM_DIR / "审批台账.md"
    if not p.is_file(): return ""
    try: return p.read_text(encoding="utf-8", errors="replace")
    except Exception: return ""

def _dream_approved(rep, ledger):
    if not ledger: return False
    ds = rep["date"]
    dash = ds[:4] + "-" + ds[4:6] + "-" + ds[6:]
    return (rep["file"] in ledger) or (dash in ledger)

def _dream_event_ids(rep):
    out, cur = {}, None
    for line in rep["txt"].splitlines():
        m = re.match(r"^### \[(K\d+|D\d+)\]", line)
        if m:
            cur = m.group(1); out[cur] = []; continue
        m2 = re.search(r"(?:支撑|输入) \d+ 条：(.+)$", line)
        if m2 and cur:
            out[cur] = re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|h-[0-9a-f]{6,}", m2.group(1))
    return out

def _dream_id_index():
    """扫全库得「已被引用的事件 id」集合：uuid 从全部条目抽，h- 开头的只从 knowledge/profile 层抽（避免 history 条自我命中）。"""
    ids = set()
    pat_u = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    pat_h = re.compile(r"h-[0-9a-f]{6,}")
    for dp, dn, fn in os.walk(str(S.DATA)):
        if any(x in dp for x in ("/_dream", "/conversations", "/_archives", "/.git", "/_作废")):
            continue
        for f in fn:
            if not f.endswith(".md"): continue
            try: t = open(os.path.join(dp, f), encoding="utf-8", errors="replace").read()
            except Exception: continue
            ids.update(pat_u.findall(t))
            head = t[:800]
            if "layer: knowledge" in head or "layer: profile" in head:
                ids.update(pat_h.findall(t))
    return ids

def _dream_coverage(rep, idset):
    per = _dream_event_ids(rep)
    tot = hit = 0
    det = []
    for k, ids in per.items():
        h = sum(1 for i in ids if i in idset)
        tot += len(ids); hit += h
        det.append((k, len(ids), h))
    return tot, hit, det

def _dream_id_status():
    """扫全库得 id -> status 映射（只读各条前置元数据），供 D 段判定合并/改题是否已处置。"""
    m = {}
    for dp, dn, fn in os.walk(str(S.DATA)):
        if any(x in dp for x in ("/_dream", "/conversations", "/_archives", "/.git", "/_作废")):
            continue
        for f in fn:
            if not f.endswith(".md"): continue
            try:
                with open(os.path.join(dp, f), encoding="utf-8", errors="replace") as fh:
                    head = fh.read(1500)
            except Exception:
                continue
            mi = re.search(r"(?m)^id:\s*(\S+)\s*$", head)
            if not mi: continue
            ms = re.search(r"(?m)^status:\s*(\S+)\s*$", head)
            m[mi.group(1).strip()] = ms.group(1).strip() if ms else ""
    return m

def _dream_d_clusters(rep):
    """抽 D 簇的 输入/保留/处理 三条信息。"""
    out, cur = [], None
    for line in rep["txt"].splitlines():
        m = re.match(r"^### \[(D\d+)\]", line)
        if m:
            cur = {"k": m.group(1), "in": [], "keep": "", "proc": ""}
            out.append(cur); continue
        if cur is None: continue
        m2 = re.search(r"输入 \d+ 条：(.+)$", line)
        if m2:
            cur["in"] = re.findall(r"k-[0-9a-f]{6,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", m2.group(1))
        m3 = re.search(r"保留：(.+)$", line)
        if m3: cur["keep"] = m3.group(1).strip().split()[0]
        m4 = re.search(r"处理：(.+)$", line)
        if m4: cur["proc"] = m4.group(1).strip().split()[0]
    return out

def _dream_d_report(r):
    st = _dream_id_status()
    cls = _dream_d_clusters(r)
    head = "%s  %s  %s" % (r["date"], r["layer"], r["file"])
    if not cls:
        return head + (chr(10)) + "覆盖：不适用（这份报告既没有可核验的事件 id，也没有 D 簇）"
    out = [head,
           "覆盖：不适用事件覆盖率——D 段的支撑是「输入 N 条」里的条 id（k-…），不是事件 id；改按「处理条是否仍 active」判定是否已处置。", ""]
    pend = 0
    for c in cls:
        keep, proc = c["keep"], c["proc"]
        if proc:
            ps = st.get(proc, None)
            if ps is None:
                tag = "已处置（处理条已不在库）"
            elif ps == "active":
                tag = "未处置（处理条仍 active）"; pend += 1
            else:
                tag = "已处置（处理条 status=%s）" % (ps or "?")
        else:
            tag = "无处理条（保留/拆分/关联类，另看 D0/D2/D3）"
        out.append("%-5s 输入%-2d 保留%-14s 处理%-14s %s" % (c["k"], len(c["in"]), keep or "-", proc or "-", tag))
    out += ["", "合计：%d 簇，其中未处置 %d 簇。" % (len(cls), pend)]
    return (chr(10)).join(out)

def _dream_row(key):
    """按 id 或标题取 (path, meta, body)；找不到返回 None。"""
    key = (key or "").strip()
    if not key:
        return None
    c = S.con()
    try:
        row = c.execute("SELECT path FROM notes WHERE id=? OR title=?", (key, key)).fetchone()
    finally:
        c.close()
    if not row:
        return None
    p = S.DATA / row[0]
    if not p.is_file():
        return None
    meta, body = S.parse_md(p)
    return p, meta, body


def _dream_norm_ids(text):
    return [x.strip() for x in re.split(r"[,，、;；" + chr(10) + r"\s]+", text or "") if x.strip()]


def _dream_apply(verdict, keep, merge, body, note, dry=True):
    """按审批结论写回：merge（保留 + 作废来源 + 正文并入）/ link（关联段写回）/ supersede（只作废）。
    幂等：目标已非 active 就跳过；保留条已含该 id 就不重复写。dry=True 只预览。"""
    v = (verdict or "").strip().lower()
    if v not in ("merge", "link", "supersede"):
        raise ValueError("apply 的 verdict 只能是 merge / link / supersede（你传的是：%s）" % (verdict or ""))
    keep = (keep or "").strip()
    ids = _dream_norm_ids(merge)
    if v == "supersede" and not ids and keep:
        ids, keep = [keep], ""
    if not ids:
        raise ValueError("apply 需要 merge=目标条（逗号或换行分隔的 id / 标题）")
    krec = _dream_row(keep) if keep else None
    if v in ("merge", "link"):
        if not keep:
            raise ValueError("merge / link 需要 keep=保留条")
        if not krec:
            raise ValueError("保留条没找到：%s" % keep)
    kp, kmeta, kbody = krec if krec else (None, {}, "")
    kid = str(kmeta.get("id") or keep) if krec else ""
    today = datetime.now().strftime("%Y-%m-%d")
    lines, do, skip = [], [], []
    for x in ids:
        rec = _dream_row(x)
        if not rec:
            skip.append("%s（没找到）" % x)
            continue
        tp, tmeta, tbody = rec
        tid = str(tmeta.get("id") or x)
        if tid == kid:
            skip.append("%s（就是保留条自己）" % tid)
            continue
        st = str(tmeta.get("status") or "")
        if st not in ("", "active"):
            skip.append("%s（已 %s，幂等跳过）" % (tid, st))
            continue
        if v == "link":
            if tid in (kbody or ""):
                skip.append("%s（保留条已有关联，幂等跳过）" % tid)
                continue
            do.append((tid, tp, tmeta))
        else:
            do.append((tid, tp, tmeta))

    # 保留条要写的内容
    add = ""
    if v == "merge" and do:
        add = (chr(10) * 2 + "■ 合并补充（%s，来源 %s）" % (today, "、".join(t[0] for t in do))
               + chr(10) * 2 + ((body or "").strip() or "（无新增内容，正文以本条为准）"))
    if v == "link" and do:
        add = "".join((chr(10) + "> 关联 [[%s]]：%s" % (t[0], (note or "互补").strip())) for t in do)

    if dry:
        out = ["dry-run（未写入）：apply %s" % v, ""]
        if krec:
            out.append("保留条：%s 《%s》" % (kid, (kmeta.get("title") or "")[:50]))
        if add:
            out.append("将追加到保留条正文：" + chr(10) + add)
        out.append("将处理：%s" % ("、".join(t[0] for t in do) or "无"))
        out += ["跳过：%s" % ("；".join(skip) or "无")]
        return chr(10).join(out)

    done = []
    if add and krec:
        kbody2 = (kbody or "").rstrip() + add
        if v == "merge" and body:
            pass
        try:
            kmeta["updated_at"] = S.now_iso()
            if v == "merge":
                se = []
                for _x in (kmeta.get("source_events") or []):
                    if str(_x).strip():
                        se.append(str(_x).strip())
                for tid, tp, tmeta in do:
                    vv = tmeta.get("source_events")
                    for _x in ([vv] if isinstance(vv, str) else (vv or [])):
                        for _y in re.split(r"[,;|" + chr(10) + "]+", str(_x)):
                            if _y.strip() and _y.strip() not in se:
                                se.append(_y.strip())
                if se:
                    kmeta["source_events"] = se
            kp.write_text(S.dump_md(kmeta, kbody2), encoding="utf-8")
            c = S.con(); S.reindex_one(c, kp); c.commit(); c.close()
            done.append("保留条正文已追加（%s）" % kid)
        except Exception as e:
            raise ValueError("写保留条失败：%s" % str(e)[:120])
    for tid, tp, tmeta in do:
        if v == "link":
            continue
        try:
            S.abs_memory_supersede(tid, (note or ("并入 %s" % kid) if v == "merge" else "人工作废"), superseded_by=(kid if v == "merge" else ""))
            done.append("作废 %s" % tid)
        except Exception as e:
            done.append("作废 %s 失败：%s" % (tid, str(e)[:80]))
    try:
        if not DREAM_DIR.is_dir():
            DREAM_DIR.mkdir(parents=True, exist_ok=True)
        with open(DREAM_DIR / "apply_log.md", "a", encoding="utf-8") as f:
            f.write(chr(10) + "## %s apply %s keep=%s" % (datetime.now().strftime("%Y-%m-%d %H:%M"), v, kid or "-") + chr(10))
            for d in done:
                f.write("- " + d + chr(10))
            if skip:
                f.write("- 跳过：" + "；".join(skip) + chr(10))
    except Exception:
        pass
    try:
        ok, err = S.commit_push("dream apply %s %s" % (v, kid or "-"))
    except Exception as e:
        ok, err = False, str(e)[:80]
    out = ["apply %s 完成%s" % (v, "" if ok else "（git 未推：%s）" % (err or "?"))]
    if krec:
        out.append("保留条：%s 《%s》" % (kid, (kmeta.get("title") or "")[:50]))
    out += ["- " + d for d in done] or ["- （没有可执行的条目）"]
    if skip:
        out.append("跳过：" + "；".join(skip))
    return chr(10).join(out)


@mcp.tool()
def abs_memory_dream(action: str = "pending", date: str = "", layer: str = "",
                     section: str = "", batches: int = 2, limit: int = 30,
                     verdict: str = "", lines: str = "", keep: str = "", merge: str = "",
                     body: str = "", note: str = "", dry: bool = True) -> str:
    """梦境工具（只读）：看梦境报告、审批台账、梦境进度。审梦境前先调这个，不用再翻目录。
    action：
      pending —— 列全部报告：日期/层/条目数/大小/空转/是否已审（默认）
      read —— 读一份报告；date=YYYYMMDD、layer=history|knowledge；section 取 K/L/D0/D1/D2/D3 只回该段，缺省只回条目索引，section=all 回全文
      ledger —— 审批台账最近 batches 批（默认 2）
      progress —— progress.json 分层进度摘要
      status —— 两层最近一次运行概览（含未审清单）
      coverage —— 覆盖核验：该报告每条建议的支撑事件 id 扫全库，看是否已被引用（已引用=早落地）；带逐条明细
      mark —— 往审批台账追加一个批次块（只追加不改历史；dry=True 默认只预览）
      apply —— 按审批结论写回（唯一改库动作）：verdict=merge|link|supersede；keep=保留条；
               merge=目标条（逗号/换行分隔 id 或标题）；body=合并后正文（可选）；note=理由。
               merge=保留条追加「合并补充」+ 并集 source_events + 目标条 superseded；
               link=保留条追加关联段；supersede=只作废。幂等（已非 active / 已含该 id 就跳过）。
    除 mark 外均只读；写记忆库仍由主对话在人工审批后执行。
    """
    act = (action or "pending").strip().lower()
    reps = _dream_reports()
    if act == "pending":
        if not reps: return "梦境目录 %s 下没有报告" % DREAM_DIR
        led = _dream_ledger_txt()
        out = ["梦境报告：共 %d 份（%s）" % (len(reps), DREAM_DIR), ""]
        for r in reps[:limit]:
            cnt = ("%d条K" % r["k"]) if (r["k"] or not r["d"]) else ("%d簇D" % r["d"])
            if r["k"] and r["d"]: cnt = "%dK/%dD" % (r["k"], r["d"])
            out.append("%s %-9s %-8s %7.1fKB  %s  %s  %s" % (r["date"], r["layer"], cnt,
                       r["size"] / 1024.0, ("空转" if r["empty"] else "正常"),
                       ("已审" if _dream_approved(r, led) else "未审"), r["file"]))
        if len(reps) > limit: out.append("…还有 %d 份（limit=%d）" % (len(reps) - limit, limit))
        out += ["", "提示：只审「未审 + 正常」的；read 加 section 可只取一段。"]
        return "\n".join(out)
    if act == "read":
        if not reps: return "没有报告"
        cand = reps
        if date: cand = [r for r in cand if r["date"] == date.strip()]
        if layer: cand = [r for r in cand if r["layer"] == layer.strip()]
        if not cand:
            got = "、".join("%s/%s" % (r["date"], r["layer"]) for r in reps[:8])
            raise ValueError("没找到匹配报告（date=%s layer=%s）。现有：%s" % (date, layer, got))
        r = cand[0]
        sec = (section or "").strip().upper()
        if not sec:
            idx = []
            for line in r["txt"].splitlines():
                m = re.match(r"^### \[(K\d+|D\d+)\]\s*(.+)$", line)
                if m: idx.append("[%s] %s" % (m.group(1), m.group(2)[:90]))
            return "\n".join(["%s  %s  %s" % (r["date"], r["layer"], r["file"]),
                              "条目 %d 个（K %d / D %d），共 %.1fKB" % (r["k"] + r["d"], r["k"], r["d"], r["size"] / 1024.0), ""] + idx +
                             ["", "要正文：section=K / L / D0 / D1 / D2 / D3，或 section=all 取全文"])
        if sec == "ALL": return r["txt"]
        pat = {"K": r"^## K\.", "L": r"^## L\.", "D0": r"^## D0\.", "D1": r"^## D1\.",
               "D2": r"^## D2\.", "D3": r"^## D3\."}.get(sec)
        if not pat: raise ValueError("section 只支持 K / L / D0 / D1 / D2 / D3 / all")
        out, on = [], False
        for line in r["txt"].splitlines():
            if re.match(pat, line): on = True; out.append(line); continue
            if on and re.match(r"^## ", line): break
            if on: out.append(line)
        if not out: raise ValueError("这份报告没有 %s 段" % sec)
        return "\n".join(out)
    if act == "ledger":
        led = _dream_ledger_txt()
        if not led: return "没有台账文件（%s/审批台账.md）" % DREAM_DIR
        parts = re.split(r"(?m)^## ", led)
        blocks = ["## " + b for b in parts[1:] if b.strip()]
        n = max(1, min(int(batches or 2), 20))
        out = ["审批台账：共 %d 个批次段" % len(blocks)]
        for b in blocks[-n:]: out += ["", b.strip()]
        return "\n".join(out)
    if act == "progress":
        p = DREAM_DIR / "progress.json"
        if not p.is_file(): return "没有 progress.json"
        d = json.load(open(p, encoding="utf-8"))
        def brief(v):
            if isinstance(v, dict):
                ks = list(v.keys())
                return "%d 键：%s" % (len(ks), ", ".join(ks[:6]) + (" …" if len(ks) > 6 else ""))
            if isinstance(v, list): return "%d 项" % len(v)
            return str(v)[:80]
        out = ["progress.json（%.1fKB）" % (p.stat().st_size / 1024.0)]
        for k, v in d.items():
            if isinstance(v, dict) and any(isinstance(x, (list, dict)) for x in v.values()):
                out.append("- %s：" % k)
                for k2, v2 in v.items(): out.append("    %s = %s" % (k2, brief(v2)))
            else: out.append("- %s = %s" % (k, brief(v)))
        return "\n".join(out)
    if act == "status":
        if not reps: return "没有报告"
        led = _dream_ledger_txt()
        out = ["梦境运行概览", ""]
        for lay in ("history", "knowledge"):
            rs = [r for r in reps if r["layer"] == lay]
            if not rs: out.append("%s：无报告" % lay); continue
            r = rs[0]
            out.append("%s：最近 %s %s｜%s｜%dK/%dD｜%s｜%s" % (lay, r["date"], r["time"],
                       ("空转" if r["empty"] else "正常"), r["k"], r["d"], (r["pi"] or "?"),
                       ("已审" if _dream_approved(r, led) else "未审")))
            pend = [x for x in rs if not _dream_approved(x, led) and not x["empty"]]
            out.append("    未审且非空转：%d 份%s" % (len(pend), ("（" + "、".join(x["date"] for x in pend[:5]) + "）") if pend else ""))
        out += ["", "报告总数 %d 份，空转 %d 份。" % (len(reps), sum(1 for r in reps if r["empty"])), "目录：%s" % DREAM_DIR]
        return "\n".join(out)
    if act == "coverage":
        if not reps: return "没有报告"
        cand = reps
        if date: cand = [r for r in cand if r["date"] == date.strip()]
        if layer: cand = [r for r in cand if r["layer"] == layer.strip()]
        if not cand:
            got = "、".join("%s/%s" % (r["date"], r["layer"]) for r in reps[:8])
            raise ValueError("没找到匹配报告（date=%s layer=%s）。现有：%s" % (date, layer, got))
        r = cand[0]
        idset = _dream_id_index()
        tot, hit, det = _dream_coverage(r, idset)
        if tot == 0 and r["d"]:
            return _dream_d_report(r)
        pct = (100 * hit // tot) if tot else 0
        out = ["%s  %s  %s" % (r["date"], r["layer"], r["file"]),
               "覆盖 %d%%（%d/%d 个支撑事件已被库内引用）" % (pct, hit, tot), ""]
        for k, n, h in det:
            if not n: continue
            tag = "已落地" if h == n else ("部分" if h else "未落地")
            out.append("%-5s 支撑%-2d 已引用%-2d  %s" % (k, n, h, tag))
        out += ["", "口径：支撑事件已被某条记忆引用即视为该条建议已落地。但「未落地」≠库里没有——可能存在同题条而没引用这些出典，这类需再搜一次同题再定。"]
        return (chr(10)).join(out)

    if act == "apply":
        return _dream_apply(verdict, keep, merge, body, note, dry)

    if act == "mark":
        if not date or not layer:
            raise ValueError("mark 需要 date=YYYYMMDD 与 layer=history|knowledge（可再给 verdict 与 lines）")
        led = _dream_ledger_txt()
        nums = [int(x) for x in re.findall(r"(?m)^## 批次 (\d+)", led)] or [0]
        n = max(nums) + 1
        ds = date.strip()
        dash = ds[:4] + "-" + ds[4:6] + "-" + ds[6:] if len(ds) == 8 else ds
        txt = (lines or "").strip() or "（未附明细）"
        block = (chr(10) * 2) + "## 批次 %d（%s %s 报告 · %s）" % (n, dash, layer, (verdict or "已审")) + (chr(10) * 2) + txt + chr(10)
        if dry:
            return "dry-run（未写入）。将追加到 %s/审批台账.md：" % DREAM_DIR + chr(10) + block
        with open(DREAM_DIR / "审批台账.md", "a", encoding="utf-8") as f:
            f.write(block)
        return "已追加批次 %d（%s %s · %s）" % (n, dash, layer, (verdict or "已审"))

    raise ValueError("action 只支持 pending / read / ledger / progress / status / coverage / mark / apply")
