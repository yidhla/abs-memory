#!/usr/bin/env python3
"""向量工具（检索与梦境共用一套实现）。

索引库表 note_vecs(id TEXT PRIMARY KEY, h TEXT, v BLOB)，v 为 float32。
配置：
  config.json 的 embed 段（url = OpenAI 兼容 /v1/embeddings 完整地址、model = 模型名）；不设则关闭向量
环境变量：
  ABS_MEM_VEC=0        关闭向量（写入跳过、检索退回关键词）
  ABS_MEM_VEC_TIMEOUT  单次调用超时秒，默认 3
"""
import hashlib
import json
import os

def _load_embed_cfg():
    """嵌入模型配置在 config.json 的 embed 段（url/model）。"""
    try:
        p = os.environ.get("ABS_MEM_CONFIG", "/app/config.json")
        with open(p, encoding="utf-8") as fh:
            e = (json.load(fh) or {}).get("embed") or {}
        return str(e.get("url") or "").strip(), str(e.get("model") or "").strip()
    except Exception:
        return "", ""

VEC_URL, VEC_MODEL = _load_embed_cfg()
VEC_ON = bool(VEC_URL and VEC_MODEL) and os.environ.get("ABS_MEM_VEC", "1").strip().lower() not in ("0", "false", "off", "no")
try:
    VEC_TIMEOUT = float(os.environ.get("ABS_MEM_VEC_TIMEOUT", "3") or 3)
except Exception:
    VEC_TIMEOUT = 3.0

_INDEX = None
_CACHE = {"key": None, "ids": None, "M": None}


def configure(index_path):
    global _INDEX
    _INDEX = str(index_path) if index_path else None


def vec_text(title, body):
    return (str(title or "") + "\n" + str(body or "")[:400]).strip()


def embed(text, task):
    if not VEC_ON:
        return None
    import urllib.request
    payload = json.dumps({"model": VEC_MODEL, "input": {"text": text, "task": task}}).encode("utf-8")
    req = urllib.request.Request(VEC_URL, payload, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=VEC_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))["data"][0]["embedding"]
    except Exception:
        return None


def vec_put(c, rid, title, body):
    """写一条向量；同文本哈希不重算，NPU 不可达时静默跳过。"""
    import array
    text = vec_text(title, body)
    if not text:
        return
    h = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    try:
        old = c.execute("SELECT h FROM note_vecs WHERE id=?", (rid,)).fetchone()
        if old and old[0] == h:
            return
    except Exception:
        pass
    v = embed(text, "document")
    if not v:
        return
    try:
        c.execute("INSERT OR REPLACE INTO note_vecs(id, h, v) VALUES(?,?,?)",
                  (rid, h, array.array("f", v).tobytes()))
    except Exception:
        pass


def vec_matrix(c):
    if not VEC_ON:
        return None, None
    try:
        import numpy as _np
    except Exception:
        return None, None
    key = None
    if _INDEX:
        try:
            key = os.stat(_INDEX).st_mtime_ns
        except Exception:
            key = None
    if _CACHE["key"] == key and _CACHE["M"] is not None:
        return _CACHE["ids"], _CACHE["M"]
    ids, rows = [], []
    try:
        for rid, b in c.execute("SELECT id, v FROM note_vecs"):
            if not b:
                continue
            rows.append(_np.frombuffer(b, dtype=_np.float32))
            ids.append(rid)
    except Exception:
        return None, None
    if not ids:
        return None, None
    try:
        M = _np.vstack(rows)
        M /= (_np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
    except Exception:
        return None, None
    _CACHE.update({"key": key, "ids": ids, "M": M})
    return ids, M


def vec_rank(c, query, topn=30):
    """None = 通路不可用；[] = 可用但向量表空。"""
    ids, M = vec_matrix(c)
    if not ids:
        return None
    qv = embed(query, "query")
    if not qv:
        return None
    try:
        import numpy as _np
        a = _np.array(qv, dtype=_np.float32)
        a /= (_np.linalg.norm(a) + 1e-9)
        sims = M @ a
        order = _np.argsort(sims)[::-1][:min(topn, len(ids))]
        return [(ids[int(i)], float(sims[int(i)])) for i in order]
    except Exception:
        return None


def _bigrams(t):
    t = " ".join(str(t or "").split())
    return set(t[i:i + 2] for i in range(len(t) - 1))


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def near_dups(c, thr=0.92, max_lit=1.0, limit=40):
    """全库近重对（分块算，避免一次性 3618² 矩阵）。

    max_lit=0.30 时只返回「字面重合低」的那批（关键词法看不到的）。
    返回 [{cos, lit, a:{id,title,folder,path}, b:{...}}]，按 cos 降序。
    """
    ids, M = vec_matrix(c)
    if not ids:
        return []
    try:
        import numpy as _np
    except Exception:
        return []
    n = len(ids)
    pairs = []
    block = 256
    for s0 in range(0, n, block):
        chunk = M[s0:s0 + block] @ M.T
        for r in range(chunk.shape[0]):
            i = s0 + r
            if i + 1 >= n:
                continue
            row = chunk[r][i + 1:]
            hit = _np.where(row >= thr)[0]
            for off in hit:
                pairs.append((float(row[int(off)]), i, i + 1 + int(off)))
    if not pairs:
        return []
    pairs.sort(reverse=True)
    meta = {}
    need = sorted({ids[p[1]] for p in pairs} | {ids[p[2]] for p in pairs})
    for k in range(0, len(need), 500):
        part = need[k:k + 500]
        marks = ",".join("?" * len(part))
        try:
            for rid, title, folder, path in c.execute(
                    "SELECT id,title,folder,path FROM notes WHERE id IN (" + marks + ")", part):
                meta[rid] = {"id": rid, "title": title or "", "folder": folder or "", "path": path or ""}
        except Exception:
            pass
    bg = {}
    for rid, m in meta.items():
        bg[rid] = _bigrams(m["title"])
    out = []
    for cos, i, j in pairs:
        a, b = ids[i], ids[j]
        if a not in meta or b not in meta:
            continue
        lit = _jaccard(bg.get(a, set()), bg.get(b, set()))
        if lit > max_lit:
            continue
        out.append({"cos": cos, "lit": lit, "a": meta[a], "b": meta[b]})
        if len(out) >= limit:
            break
    return out


def near_map(c, thr=0.70, topk=3):
    """全库近重邻接表：{id: [(other_id, cos), ...]}，每个 id 保留 topk 个邻居。

    与 near_dups 的区别：不截断全局 limit、不做字面过滤、可按 id 查。
    给梦境当「参考」用（簇内投影），不参与检索。
    """
    ids, M = vec_matrix(c)
    if not ids:
        return {}
    try:
        import numpy as _np
    except Exception:
        return {}
    n = len(ids)
    edges = []
    block = 256
    for s0 in range(0, n, block):
        chunk = M[s0:s0 + block] @ M.T
        for r in range(chunk.shape[0]):
            i = s0 + r
            hit = _np.where(chunk[r] >= thr)[0]
            for j in hit:
                j = int(j)
                if j > i:
                    edges.append((float(chunk[r][j]), ids[i], ids[j]))
    nb = {}
    for cos, a, b in edges:
        nb.setdefault(a, []).append((b, cos))
        nb.setdefault(b, []).append((a, cos))
    for k in list(nb):
        nb[k].sort(key=lambda x: -x[1])
        nb[k] = nb[k][:topk]
    return nb
