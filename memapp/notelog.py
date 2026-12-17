#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""notelog —— 可选记录簿客户端

优先走本机 Unix socket（零令牌、微秒级、源自动识别）；连不上时回退 HTTP。
铁律：绝不阻塞业务、绝不抛异常、失败静默。

命令：
  notelog "签发完成"
  notelog -l err "失败了"
  echo "管道" | notelog

库：
  from notelog import note
  note("签发完成")
  note("失败", level="err")
"""
import json, os, sys, re, socket, urllib.request

SOCK_F = os.environ.get('NOTE_SOCK', '/run/logs-note.sock')
DEFAULT_URL = os.environ.get('NOTE_URL', '')
TOKEN_FILE = os.environ.get('NOTE_TOKEN_FILE', '/opt/logs-note/token')
SERVICES = os.environ.get('NOTE_SERVICES', '/etc/mcp-gateway/services.json')
TIMEOUT = float(os.environ.get('NOTE_TIMEOUT', '0.8'))
_LEVELS = ('debug', 'info', 'notice', 'warn', 'err')


def load_token():
    t = os.environ.get('NOTE_TOKEN')
    if t:
        return t.strip()
    try:
        return open(TOKEN_FILE, encoding='utf-8').read().strip()
    except Exception:
        return ''


def _services():
    try:
        d = json.load(open(SERVICES, encoding='utf-8'))
        return d if isinstance(d, list) else d.get('services', [])
    except Exception:
        return []


def guess_src():
    """只认显式配置：NOTE_SRC 环境变量。不做进程推断。"""
    s = (os.environ.get('NOTE_SRC') or '').strip()
    return s or None


def _sock_call(body):
    try:
        sk = socket.socket(socket.AF_UNIX)
        sk.settimeout(TIMEOUT)
        sk.connect(SOCK_F)
        sk.sendall((json.dumps(body, ensure_ascii=False) + chr(10)).encode('utf-8'))
        sk.shutdown(socket.SHUT_WR)
        buf = b''
        while chr(10).encode() not in buf:
            b = sk.recv(4096)
            if not b:
                break
            buf += b
        sk.close()
        return json.loads(buf.decode('utf-8').split(chr(10))[0])
    except Exception as e:
        return {'ok': False, 'error': 'socket_failed', 'detail': str(e)}


def _http_send(body):
    if not DEFAULT_URL:
        return {'ok': False, 'error': 'missing_url'}
    try:
        req = urllib.request.Request(
            DEFAULT_URL,
            data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
            headers={'X-Note-Token': load_token(), 'Content-Type': 'application/json'},
            method='POST')
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception as e:
        return {'ok': False, 'error': 'http_failed', 'detail': str(e)}


def send(msg, level='info', src=None, ts=None, data=None):
    """报一条：时间、源、级别、内容（+ 可选服务特有结构 data）。返回回执。永不抛异常。"""
    try:
        body = {'src': src or guess_src(), 'msg': str(msg),
                'level': level if level in _LEVELS else 'info'}
        if ts:
            body['ts'] = int(ts)
        if data is not None:
            body['data'] = data
        if not body['src']:
            return {'ok': False, 'error': 'missing_src',
                    'hint': '传 src= 或设 NOTE_SRC 环境变量'}
        if os.path.exists(SOCK_F):
            r = _sock_call(body)
            if r.get('error') != 'socket_failed':
                return r
        return _http_send(body)
    except Exception as e:
        return {'ok': False, 'error': 'client_error', 'detail': str(e)}


def note(msg, level='info', src=None, ts=None, data=None):
    return send(msg, level=level, src=src, ts=ts, data=data)


USAGE = '''用法：
  notelog "消息"
  notelog -l err "消息"          # err/warn/notice/info/debug
  notelog -s bao "消息"          # 默认按 NOTE_SRC 或 systemd unit 自动识别
  echo "消息" | notelog
  notelog -v "消息"              # 显示发送结果
'''


def cli(argv):
    level, src, verbose, parts = 'info', None, False, []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ('-l', '--level') and i + 1 < len(argv):
            level = argv[i + 1]; i += 2; continue
        if a in ('-s', '--src') and i + 1 < len(argv):
            src = argv[i + 1]; i += 2; continue
        if a in ('-v', '--verbose'):
            verbose = True; i += 1; continue
        if a in ('-h', '--help'):
            print(USAGE); return 0
        parts.append(a); i += 1
    msg = ' '.join(parts).strip()
    if not msg and not sys.stdin.isatty():
        msg = sys.stdin.read().strip()
    if not msg:
        return 0
    r = send(msg, level=level, src=src)
    if verbose:
        print(json.dumps(r, ensure_ascii=False), file=sys.stderr)
    return 0 if r.get('ok') else 1


if __name__ == '__main__':
    sys.exit(cli(sys.argv[1:]))
