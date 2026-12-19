#!/usr/bin/env python3
"""abs memory 写入与收件通道

POST /write          对话自动归档 + 写记忆
POST /intake         收佐证材料（<chat_id>.md）
POST /assets/upload  收对话附件（multipart，内容寻址落 data/assets/）
POST /conv/raw       收/补齐 dsh 原始会话文件 session.v4.jsonl.zstd（逐字节原样）
"""
import hashlib
import os
import re
from datetime import datetime
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

import memface

INBOX = Path(os.environ.get('ABS_MEM_INBOX', '/opt/mem-mcp/inbox'))
ASSETS = memface.S.DATA / 'assets'
TOKEN_FILE = Path(os.environ.get('ABS_MEM_TOKEN_FILE', '/opt/mem-mcp/intake_token'))
WRITE_PORT = int(os.environ.get('ABS_MEM_WRITE_PORT', '8772'))
MAX_BYTES = 32 * 1024 * 1024
NAME_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}\.md$')

# 附件限额：客户端也会按同样口径先筛一遍，这里做服务端兜底
MAX_ASSET_BYTES = 20 * 1024 * 1024
MAX_ASSET_TOTAL = 50 * 1024 * 1024
MAX_ASSET_COUNT = 20

MIME_EXT = {
    'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/png': '.png',
    'image/webp': '.webp', 'image/gif': '.gif', 'image/bmp': '.bmp',
    'image/heic': '.heic', 'application/pdf': '.pdf',
    'video/mp4': '.mp4', 'video/quicktime': '.mov', 'video/webm': '.webm',
    'audio/mpeg': '.mp3', 'audio/wav': '.wav', 'audio/ogg': '.ogg',
    'text/plain': '.txt', 'text/markdown': '.md',
    'application/json': '.json', 'application/zip': '.zip',
}
SAFE_EXT_RE = re.compile(r'^\.[A-Za-z0-9]{1,8}$')


def load_token():
    try:
        return TOKEN_FILE.read_text(encoding='utf-8').strip()
    except Exception:
        return ''


def authed(request):
    t = load_token()
    return bool(t) and request.headers.get('x-intake-token', '') == t


def _ext_of(name, ctype):
    """推断存盘后缀：优先 content-type 映射，其次原文件名后缀。"""
    ext = MIME_EXT.get((ctype or '').lower(), '')
    if not ext:
        suffix = Path(name or '').suffix
        if suffix and SAFE_EXT_RE.match(suffix):
            ext = suffix.lower()
    return ext or '.bin'


async def write(request):
    if not authed(request):
        return JSONResponse({'ok': False, 'err': 'bad token'}, status_code=403)
    try:
        payload = await request.json()
    except Exception as e:
        return JSONResponse({'ok': False, 'err': 'bad json: %s' % e}, status_code=400)
    try:
        res = memface.handle_write(payload)
    except Exception as e:
        return JSONResponse({'ok': False, 'err': str(e)}, status_code=400)
    return JSONResponse(res, status_code=200 if res.get('ok') else 409)


async def conv_raw(request):
    """保存 dsh 原始会话文件字节（body: {chat_id, raw_zstd_b64, records?}）。"""
    if not authed(request):
        return JSONResponse({'ok': False, 'err': 'bad token'}, status_code=403)
    try:
        body = await request.json()
    except Exception as e:
        return JSONResponse({'ok': False, 'err': 'parse: %s' % e}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({'ok': False, 'err': 'expect json object'}, status_code=400)
    try:
        rel, sha = memface.save_raw_session(
            body.get('chat_id'), body.get('raw_zstd_b64'), body.get('records'))
    except Exception as e:
        return JSONResponse({'ok': False, 'err': str(e)}, status_code=400)
    return JSONResponse({'ok': True, 'chat_id': body.get('chat_id'),
                         'raw_zstd': rel, 'sha256': sha})


async def intake(request):
    if request.method != 'POST':
        return JSONResponse({'ok': False, 'err': 'method not allowed'}, status_code=405)
    if not authed(request):
        return JSONResponse({'ok': False, 'err': 'bad token'}, status_code=403)
    ctype = (request.headers.get('content-type') or '').lower()
    name = ''
    data = b''
    try:
        if ctype.startswith('multipart/form-data'):
            form = await request.form()
            upload = None
            for key in ('file', 'probe', 'data'):
                if key in form and hasattr(form[key], 'read'):
                    upload = form[key]
                    break
            if upload is None:
                return JSONResponse({'ok': False, 'err': 'no file field'}, status_code=400)
            name = getattr(upload, 'filename', '') or ''
            data = await upload.read()
        else:
            name = request.headers.get('x-filename', '')
            data = await request.body()
    except Exception as e:
        return JSONResponse({'ok': False, 'err': 'parse: %s' % e}, status_code=400)
    name = (name or '').strip()
    if not NAME_RE.match(name):
        return JSONResponse({'ok': False, 'err': 'bad filename (expect <chat_id>.md)'}, status_code=400)
    if not data:
        return JSONResponse({'ok': False, 'err': 'empty body'}, status_code=400)
    if len(data) > MAX_BYTES:
        return JSONResponse({'ok': False, 'err': 'too large'}, status_code=413)
    INBOX.mkdir(parents=True, exist_ok=True)
    target = INBOX / name
    tmp = INBOX / ('.' + name + '.part')
    tmp.write_bytes(data)
    tmp.replace(target)
    return JSONResponse({'ok': True, 'name': name, 'bytes': len(data)})


async def assets_upload(request):
    """收对话附件：按 sha256 内容寻址存盘，天然去重。git 提交由后续 /write 一并带上。"""
    if not authed(request):
        return JSONResponse({'ok': False, 'err': 'bad token'}, status_code=403)
    ctype = (request.headers.get('content-type') or '').lower()
    if not ctype.startswith('multipart/form-data'):
        return JSONResponse({'ok': False, 'err': 'expect multipart/form-data'}, status_code=400)
    try:
        form = await request.form()
    except Exception as e:
        return JSONResponse({'ok': False, 'err': 'parse: %s' % e}, status_code=400)

    chat_id = str(form.get('chat_id') or '')
    uploads = [v for _, v in form.multi_items() if hasattr(v, 'read')]
    if not uploads:
        return JSONResponse({'ok': False, 'err': 'no file field'}, status_code=400)
    if len(uploads) > MAX_ASSET_COUNT:
        return JSONResponse({'ok': False, 'err': 'too many files (max %d)' % MAX_ASSET_COUNT},
                            status_code=413)

    ASSETS.mkdir(parents=True, exist_ok=True)
    total = 0
    files = []
    for up in uploads:
        name = (getattr(up, 'filename', '') or 'blob').strip()
        mime = (getattr(up, 'content_type', '') or '').strip()
        data = await up.read()
        if not data:
            files.append({'name': name, 'skipped': 'empty'})
            continue
        if len(data) > MAX_ASSET_BYTES:
            files.append({'name': name, 'size': len(data), 'skipped': 'too_large'})
            continue
        total += len(data)
        if total > MAX_ASSET_TOTAL:
            files.append({'name': name, 'size': len(data), 'skipped': 'total_exceeded'})
            continue
        sha = hashlib.sha256(data).hexdigest()
        d = ASSETS / sha[:2]
        d.mkdir(parents=True, exist_ok=True)
        target = d / (sha + _ext_of(name, mime))
        existed = target.exists()
        if not existed:
            tmp = d / (sha + '.part')
            tmp.write_bytes(data)
            tmp.replace(target)
        files.append({
            'name': name, 'sha': sha, 'size': len(data), 'mime': mime,
            'path': str(target.relative_to(memface.S.DATA)), 'existing': existed,
        })

    # 索引留痕（人工排查用，不参与检索）
    idx = ASSETS / 'index.jsonl'
    ts = datetime.now().isoformat(timespec='seconds')
    try:
        with idx.open('a', encoding='utf-8') as fh:
            for it in files:
                if it.get('sha'):
                    fh.write(json_line({
                        'ts': ts, 'chat_id': chat_id, 'name': it['name'],
                        'sha': it['sha'], 'size': it['size'], 'mime': it.get('mime', ''),
                        'path': it['path'], 'existing': it['existing'],
                    }))
    except Exception:
        pass

    stored = sum(1 for f in files if f.get('sha') and not f.get('existing'))
    return JSONResponse({
        'ok': True, 'chat_id': chat_id, 'files': files,
        'stored': stored, 'existing': sum(1 for f in files if f.get('existing')),
        'skipped': sum(1 for f in files if f.get('skipped')),
        'total_bytes': total,
    })


async def assets_register(request):
    """把已入库的实体挂到指定记忆上（等价 MCP 面的 abs_memory_asset(action=register)）。

    body: {memory_id: 记忆id或标题, assets: [{sha, name, note}], 或单条 {sha, name}}
    """
    if not authed(request):
        return JSONResponse({'ok': False, 'err': 'bad token'}, status_code=403)
    try:
        body = await request.json()
    except Exception as e:
        return JSONResponse({'ok': False, 'err': 'parse: %s' % e}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({'ok': False, 'err': 'expect json object'}, status_code=400)
    memory_id = str(body.get('memory_id') or '').strip()
    if not memory_id:
        return JSONResponse({'ok': False, 'err': '需要 memory_id（记忆标题或 id）'}, status_code=400)
    items = body.get('assets')
    if not isinstance(items, list) or not items:
        if body.get('sha'):
            items = [body]
        else:
            return JSONResponse({'ok': False, 'err': '需要 assets[] 或 sha'}, status_code=400)
    results = []
    for it in items:
        if not isinstance(it, dict):
            results.append({'sha': '', 'ok': False, 'msg': 'bad item'}); continue
        sha = str(it.get('sha') or '').strip().lower()
        if not sha:
            results.append({'sha': '', 'ok': False, 'msg': 'missing sha'}); continue
        try:
            msg = memface.abs_memory_asset(action='register', memory_id=memory_id, sha=sha,
                                           name=str(it.get('name') or ''),
                                           note=str(it.get('note') or ''))
            ok = ('已挂载' in msg) or ('现有' in msg)
            results.append({'sha': sha, 'name': it.get('name') or '', 'ok': bool(ok), 'msg': msg})
        except Exception as e:
            results.append({'sha': sha, 'name': it.get('name') or '', 'ok': False, 'msg': str(e)})
    return JSONResponse({'ok': True, 'memory_id': memory_id, 'results': results,
                         'registered': sum(1 for r in results if r.get('ok'))})


def json_line(obj):
    import json
    return json.dumps(obj, ensure_ascii=False) + '\n'


app = Starlette(routes=[Route('/write', write, methods=['POST']),
                        Route('/conv/raw', conv_raw, methods=['POST']),
                        Route('/intake', intake, methods=['POST']),
                        Route('/assets/upload', assets_upload, methods=['POST']),
                        Route('/assets/register', assets_register, methods=['POST'])])

if __name__ == '__main__':
    try:
        import notelog
        notelog.note("mem-write 启动 port=%d" % WRITE_PORT, level="notice",
                     data={"sub": "start", "pid": os.getpid()})
    except Exception:
        pass
    uvicorn.run(app, host='0.0.0.0', port=WRITE_PORT, log_level='warning')
