#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UGREEN Video Center Emby adapter.

Sits in front of the UGREEN Video Center Emby-compatible API (https, port 5443)
and fills in the Emby endpoints that Symedia / MoviePilot rely on but UGREEN
does not implement (upstream exposes only ~31 routes):

  GET  /emby/Users, /emby/Users/Query, /emby/Users/Me, /emby/Users/Public
  GET  /emby/Items?...                    -> /emby/Users/{uid}/Items?...
  GET  /emby/Items/{id}                   -> /emby/Users/{uid}/Items/{id}
  GET  /emby/Users/{uid}/Items/Latest     -> merged & sorted across libraries
  GET  /emby/Library/VirtualFolders, /emby/Library/VirtualFolders/Query
  GET  /emby/Library/SelectableMediaFolders
  GET  /emby/System/Info/Public           -> derived from /emby/System/Info
  GET/POST /emby/Users/{uid}/Items/{item}/UserData
                                          (Played -> PlayedItems, position ->
                                           Sessions/Playing/Progress)
  POST /emby/Library/Refresh, /emby/Items/media-lib-{N}/Refresh
                                          -> real scan via video_serv.sock
  everything else                         -> transparently proxied upstream

Built-in pages (LAN only, no auth):
  /setup    first-run wizard (active when config is missing / incomplete)
  /ui       dashboard: overview, libraries, scan buttons, recent logs
  /ugreen/scan, /ugreen/scan/status       direct scan helpers

The adapter keeps its own Emby AccessToken (obtained via AuthenticateByName
using the credentials in the config file) and re-logins on HTTP 401. Clients
can put any non-empty api_key; user_id is auto-detected from login response.
"""

import datetime
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG_PATH = os.environ.get(
    "UGREEN_EMBY_ADAPTER_CONFIG",
    "/volume1/docker/ugreen-emby-adapter/ugreen-emby-adapter.json",
)
LOG_PATH = os.environ.get(
    "UGREEN_EMBY_ADAPTER_LOG",
    "/volume1/docker/ugreen-emby-adapter/logs/ugreen-emby-adapter.log",
)
try:
    os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
except OSError:
    pass

def _load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


CFG = _load_cfg()
# 缺账号/密码时进入首次部署引导模式（/setup），由页面填写并生成配置文件。
NEED_SETUP = not (CFG.get("username") and CFG.get("password"))

_UP = urllib.parse.urlsplit(CFG.get("upstream", "https://127.0.0.1:5443"))
UP_HOST = _UP.hostname
UP_PORT = _UP.port or 443
USERNAME = CFG.get("username") or ""
PASSWORD = CFG.get("password") or ""
USER_ID = str(CFG.get("user_id") or "")   # 可留空：登录时从响应 User.Id 自动获取
LISTEN_PORT = int(CFG.get("listen", 8097))
LISTEN_HOST = CFG.get("listen_host", "0.0.0.0")
VERBOSE = bool(CFG.get("verbose", False))
VS_SOCK = CFG.get("vs_sock", "/var/ugreen/video_serv.sock")
GW_UID = str(CFG.get("gateway_uid", "1000"))
GW_USER = CFG.get("gateway_username", "admin")
GW_ROLE = CFG.get("gateway_role", "admin")

CTX = ssl._create_unverified_context()
STATE = {"token": None, "server_id": "", "lock": threading.Lock()}
# 固定北京时间（UTC+8，中国无夏令时）。不依赖 tzdata / /etc/localtime，
# 容器里无需挂载时区文件，日志时间恒为北京时间。
CST = datetime.timezone(datetime.timedelta(hours=8))


def now_str():
    return datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


STARTED_AT = now_str()
_LOG_LOCK = threading.Lock()


def log(line):
    with _LOG_LOCK:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(now_str() + " " + line + "\n")
        except OSError:
            pass


class Upstream:
    @staticmethod
    def raw(method, path_query, headers=None, body=None, timeout=40):
        conn = http.client.HTTPSConnection(UP_HOST, UP_PORT, context=CTX, timeout=timeout)
        try:
            conn.putrequest(method, path_query, skip_accept_encoding=True)
            for k, v in (headers or {}).items():
                conn.putheader(k, v)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            if body is not None:
                conn.send(body)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp.getheaders(), data
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @classmethod
    def login(cls):
        global USER_ID
        body = json.dumps({"Username": USERNAME, "Pw": PASSWORD}).encode("utf-8")
        headers = {
            "X-Emby-Authorization": (
                'MediaBrowser Client="Symedia-UGREEN-Adapter", Device="adapter", '
                'DeviceId="symedia-ugreen-adapter", Version="1.0.0"'
            ),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        status, _, data = cls.raw("POST", "/emby/Users/AuthenticateByName", headers, body)
        if status != 200:
            raise RuntimeError("login failed: HTTP %s %s" % (status, data[:200]))
        j = json.loads(data.decode("utf-8"))
        token = j.get("AccessToken")
        if not token:
            raise RuntimeError("login response has no AccessToken")
        STATE["token"] = token
        uid = (j.get("User") or {}).get("Id")
        if uid not in (None, ""):
            USER_ID = str(uid)
        STATE["server_id"] = j.get("ServerId") or (j.get("User") or {}).get("ServerId") or ""
        log("upstream login ok server_id=%s user_id=%s" % (STATE["server_id"], USER_ID or "?"))
        return token

    @classmethod
    def ensure_token(cls):
        with STATE["lock"]:
            if not STATE["token"]:
                cls.login()
            return STATE["token"]

    @classmethod
    def refresh_token(cls, old):
        with STATE["lock"]:
            if STATE["token"] and STATE["token"] != old:
                return STATE["token"]
            return cls.login()

    @classmethod
    def call(cls, method, path, query=None, headers=None, body=None):
        """Call upstream with the adapter token, re-login once on 401."""
        q = list(query or [])
        def build(extra_token):
            parts = [(k, v) for k, v in q if k.lower() not in ("api_key", "x-emby-token")]
            parts.append(("api_key", extra_token))
            return urllib.parse.urlencode(parts, doseq=True)

        tok = cls.ensure_token()
        sep = "&" if "?" in path else "?"
        url = path + (sep + build(tok) if build(tok) else "")
        hdrs = dict(headers or {})
        hdrs["X-Emby-Token"] = tok
        status, rh, data = cls.raw(method, url, hdrs, body)
        if status == 401:
            new_tok = cls.refresh_token(tok)
            hdrs["X-Emby-Token"] = new_tok
            url = path + (sep + build(new_tok) if build(new_tok) else "")
            status, rh, data = cls.raw(method, url, hdrs, body)
        return status, rh, data


def get_json(method, path, query=None, body=None):
    status, _, data = Upstream.call(method, path, query=query, body=body)
    if status != 200:
        return status, None
    try:
        return status, json.loads(data.decode("utf-8"))
    except ValueError:
        return status, None


def vs_socket_call(method, path, params=None, timeout=30):
    """Call UGREEN video_serv over its local unix socket with gateway headers.

    Only works when the adapter runs as root (the socket is root-only).
    """
    if params:
        path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
    hdrs = [
        "X-Ugreen-Gateway-Verified: 1",
        "X-Ugreen-Gateway-Uid: " + GW_UID,
        "X-Ugreen-Gateway-Username: " + GW_USER,
        "X-Ugreen-Gateway-Role-Type: " + GW_ROLE,
        "X-Ugreen-Gateway-Client-Id: symedia-adapter",
        "X-Ugreen-Gateway-Language: zh-CN",
    ]
    data = b""
    req = "%s %s HTTP/1.1\r\nHost: 127.0.0.1:9999\r\nPort: 9999\r\nX-Real-IP: 127.0.0.1\r\n" % (method, path)
    req += "\r\n".join(hdrs + [
        "X-Forwarded-For: 127.0.0.1", "X-Real-Port: 9999", "X-Forwarded-Proto: https",
        "Content-Type: application/json", "Content-Length: 0", "Connection: close",
    ])
    req = req.encode("utf-8") + b"\r\n\r\n" + data
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(VS_SOCK)
    s.sendall(req)
    buf = b""
    while True:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    s.close()
    head, _, payload = buf.partition(b"\r\n\r\n")
    if b"chunked" in head.lower():
        out, rest = b"", payload
        while True:
            line, _, rest = rest.partition(b"\r\n")
            try:
                n = int(line.split(b";")[0].strip(), 16)
            except ValueError:
                break
            if n == 0:
                break
            out += rest[:n]
            rest = rest[n + 2:]
        payload = out
    status_line = head.split(b"\r\n")[0].decode("latin1", "replace")
    return status_line, payload


def vs_scan(lib_id=None, scan_type=1):
    """Trigger a UGREEN Video Center library scan.

    lib_id: integer media_lib_set_id to scan one library, or None to scan all.
    scan_type: 1=Add (incremental), 2=Additional, 3=Override (full rescan).
    Returns (ok, detail).
    """
    try:
        scan_type = int(scan_type)
    except (TypeError, ValueError):
        scan_type = 1
    if scan_type not in (1, 2, 3):
        scan_type = 1
    if lib_id:
        params = {"op_type": 2, "media_lib_set_id": lib_id, "media_lib_scan_type": scan_type}
    else:
        params = {"op_type": 1, "media_lib_scan_type": scan_type}
    try:
        status_line, payload = vs_socket_call("GET", "/ugreen/v1/video/media_lib/scan", params)
    except Exception as e:
        return False, "socket error: %r" % (e,)
    code = None
    try:
        j = json.loads(payload.decode("utf-8", "replace"))
        code = j.get("code")
        msg = j.get("msg")
    except ValueError:
        msg = payload[:120].decode("utf-8", "replace")
    ok = ("200" in status_line) and code == 200
    log("VS-SCAN lib=%s type=%s -> %s code=%s msg=%s" % (lib_id or "all", scan_type, status_line, code, msg))
    return ok, "http=%s code=%s msg=%s" % (status_line, code, msg)


def vs_scan_status(full=False):
    try:
        params = {} if full else {"only_brief": "true"}
        _, payload = vs_socket_call("GET", "/ugreen/v1/video/media_lib/scan/status", params or None)
        return json.loads(payload.decode("utf-8", "replace"))
    except Exception as e:
        return {"code": -1, "msg": str(e)}


SCAN_STATUS_LABELS = {
    4: "空闲", 0: "已完成", -1: "扫描中", 3: "扫描中", 5: "优化结果", 1: "等待", 2: "等待",
}

UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>绿联影视中心 · Symedia 适配器</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 26px 18px 40px; background: #eef1f5; color: #1f2937;
         font: 14px/1.55 "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif; }
  .wrap { max-width: 1040px; margin: 0 auto; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
  h1 { font-size: 21px; margin: 0; color: #0f172a; letter-spacing: .3px; }
  h1 .dim { color: #94a3b8; font-weight: 400; margin: 0 4px; }
  .sub { color: #64748b; font-size: 12px; margin-top: 4px; }
  .pill { display: inline-flex; align-items: center; gap: 7px; padding: 6px 14px; border-radius: 999px;
          background: #e2e8f0; color: #334155; font-size: 13px; font-weight: 600; white-space: nowrap; }
  .pill .dot { width: 8px; height: 8px; border-radius: 50%; background: #64748b; }
  .pill.ok { background: #ccfbf1; color: #0f766e; }
  .pill.ok .dot { background: #0f766e; }
  .pill.bad { background: #fee2e2; color: #b91c1c; }
  .pill.bad .dot { background: #dc2626; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 16px; }
  @media (max-width: 820px) { .cards { grid-template-columns: repeat(2, 1fr); } }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px 14px; }
  .card .k { font-size: 12px; color: #64748b; }
  .card .v { font-size: 19px; font-weight: 700; color: #0f172a; margin: 3px 0 2px; }
  .card .m { font-size: 12px; color: #64748b; }
  .panel { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px 16px; margin-bottom: 16px; }
  .ph { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; gap: 10px; flex-wrap: wrap; }
  .ph h2 { font-size: 14.5px; margin: 0; color: #0f766e; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; }
  .btn { border: 1px solid #0f766e; background: #0f766e; color: #fff; border-radius: 7px;
         padding: 6px 12px; font-size: 12.5px; cursor: pointer; transition: .15s; }
  .btn:hover { background: #0d5f59; }
  .btn.ghost { background: #fff; color: #0f766e; }
  .btn.ghost:hover { background: #f0fdfa; }
  .btn.sm { padding: 3px 9px; font-size: 12px; }
  .btn:disabled { opacity: .5; cursor: not-allowed; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 8px; border-bottom: 1px solid #eef2f7; }
  th { color: #64748b; font-weight: 600; font-size: 12px; background: #f8fafc; }
  td.empty { text-align: center; color: #94a3b8; padding: 18px 0; }
  .badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .badge.idle { background: #f1f5f9; color: #475569; }
  .badge.done { background: #dbeafe; color: #1d4ed8; }
  .badge.busy { background: #ffedd5; color: #c2410c; }
  .badge.err { background: #fee2e2; color: #b91c1c; }
  .bar { height: 6px; background: #e2e8f0; border-radius: 3px; overflow: hidden; margin-top: 4px; min-width: 90px; }
  .bar i { display: block; height: 100%; background: #0f766e; border-radius: 3px; transition: width .3s; }
  .muted { color: #94a3b8; font-size: 12px; }
  pre#logs { margin: 0; max-height: 250px; overflow: auto; background: #0f172a; color: #cbd5e1;
             border-radius: 8px; padding: 10px 12px; font: 12px/1.55 Consolas, "Courier New", monospace; white-space: pre-wrap; word-break: break-all; }
  .toast { position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%) translateY(20px);
           background: #0f172a; color: #fff; padding: 9px 16px; border-radius: 8px; font-size: 13px;
           opacity: 0; pointer-events: none; transition: .25s; max-width: 90vw; }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .toast.bad { background: #b91c1c; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>绿联影视中心 <span class="dim">×</span> Symedia 适配器</h1>
      <div class="sub" id="sub">加载中…</div>
    </div>
    <div class="pill" id="pill"><span class="dot"></span><span id="pill-text">连接中</span></div>
  </header>

  <section class="cards">
    <div class="card"><div class="k">上游 · 影视中心</div><div class="v" id="c-up">—</div><div class="m" id="c-up-m">—</div></div>
    <div class="card"><div class="k">登录 Token</div><div class="v" id="c-tok">—</div><div class="m" id="c-tok-m">—</div></div>
    <div class="card"><div class="k">扫描通道 · socket</div><div class="v" id="c-sock">—</div><div class="m" id="c-sock-m">—</div></div>
    <div class="card"><div class="k">媒体总数</div><div class="v" id="c-cnt">—</div><div class="m" id="c-cnt-m">—</div></div>
  </section>

  <section class="panel">
    <div class="ph">
      <h2>媒体库</h2>
      <div class="actions">
        <button class="btn" onclick="scanAll(1)">全库增量扫描</button>
        <button class="btn ghost" onclick="scanAll(3)">全库重扫</button>
        <button class="btn ghost" onclick="loadAll(true)">刷新</button>
      </div>
    </div>
    <table>
      <thead><tr><th style="width:52px">ID</th><th>媒体库</th><th style="width:96px">状态</th><th style="width:170px">文件进度</th><th style="width:130px">影片 / 已刮削</th><th style="width:170px">操作</th></tr></thead>
      <tbody id="libs"><tr><td colspan="6" class="empty">加载中…</td></tr></tbody>
    </table>
  </section>

  <section class="panel">
    <div class="ph"><h2>最近日志</h2><span class="muted" id="logtime"></span></div>
    <pre id="logs">加载中…</pre>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
const $ = (id) => document.getElementById(id);
const ST = { "-1": "扫描中", "3": "扫描中", "5": "优化结果", "0": "已完成", "4": "空闲", "1": "等待", "2": "等待" };
let toastTimer = null;

function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }

function toast(msg, ok = true) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (ok ? "" : " bad");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast"; }, 2600);
}

async function jget(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}
async function jpost(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}

async function loadOverview() {
  const d = await jget("/ui/api/overview");
  const healthy = d.token.present && d.socket.ok && d.upstream.reachable;
  $("pill").className = "pill " + (healthy ? "ok" : "bad");
  $("pill-text").textContent = healthy ? "运行正常" : "异常";
  $("sub").textContent = "监听 " + d.adapter.listen + " · 账号 " + d.adapter.user + " (uid " + d.adapter.uid + ") · PID " + d.adapter.pid + " · 启动于 " + d.adapter.started;
  $("c-up").textContent = d.upstream.reachable ? (d.upstream.product || "影视中心") : "不可达";
  $("c-up-m").textContent = d.upstream.reachable ? ((d.upstream.server_name || "-") + " · " + (d.upstream.version || "-")) : "连接失败";
  $("c-tok").textContent = d.token.present ? "已持有" : "缺失";
  $("c-tok-m").textContent = d.token.present ? ("ServerId " + (d.token.server_id || "-")) : "等待重新登录";
  $("c-sock").textContent = d.socket.ok ? "可用" : "不可用";
  $("c-sock-m").textContent = d.socket.ok ? "video_serv.sock 通道正常" : "无法连接内部 socket";
  $("c-cnt").textContent = (d.counts && d.counts.ItemCount != null) ? d.counts.ItemCount : "—";
  $("c-cnt-m").textContent = "电影 " + (d.counts.MovieCount ?? "—") + " · 剧集 " + (d.counts.SeriesCount ?? "—") + " · 集 " + (d.counts.EpisodeCount ?? "—");
}

function badgeFor(s) {
  const text = ST[String(s)] || ("状态 " + s);
  let cls = "idle";
  if (s === -1 || s === 3 || s === 5) cls = "busy";
  else if (s === 0) cls = "done";
  else if (s === undefined || s === null || s < -1) cls = "err";
  return '<span class="badge ' + cls + '">' + text + "</span>";
}

async function loadLibs() {
  const d = await jget("/ui/api/libraries");
  const tb = $("libs");
  if (!d.ok) { tb.innerHTML = '<tr><td colspan="6" class="empty">扫描通道不可用：' + esc(d.msg || "") + "</td></tr>"; return; }
  if (!d.libraries.length) { tb.innerHTML = '<tr><td colspan="6" class="empty">暂无媒体库</td></tr>'; return; }
  window.__libNames = {}; d.libraries.forEach(l => { window.__libNames[l.id] = l.name; });
  tb.innerHTML = d.libraries.map(l => {
    const pct = l.total_files ? Math.round(l.scanned_files * 100 / l.total_files) : 0;
    const ops = `<button class="btn sm" onclick="scanLib(${l.id},1)">增量扫描</button> ` +
                `<button class="btn sm ghost" onclick="scanLib(${l.id},3)">重扫</button>`;
    return "<tr><td>" + l.id + "</td><td><b>" + esc(l.name) + "</b></td><td>" + badgeFor(l.scan_status) + "</td>" +
      "<td>" + l.scanned_files + " / " + l.total_files + '<div class="bar"><i style="width:' + pct + '%"></i></div></td>' +
      "<td>" + (l.video_count || 0) + " / " + (l.video_scraped_count || 0) + "</td>" +
      "<td>" + ops + "</td></tr>";
  }).join("");
}

async function loadLogs() {
  const d = await jget("/ui/api/logs?lines=40");
  $("logs").textContent = (d.lines || []).slice().reverse().join("\n") || "（暂无日志）";
  $("logtime").textContent = "更新于 " + new Date().toLocaleTimeString();
}

async function loadAll(manual) {
  try {
    await Promise.all([loadOverview(), loadLibs(), loadLogs()]);
    if (manual) toast("已刷新");
  } catch (e) {
    $("pill").className = "pill bad";
    $("pill-text").textContent = "离线";
    if (manual) toast("刷新失败：" + e.message, false);
  }
}

async function doScan(body, label) {
  try {
    const d = await jpost("/ui/api/scan", body);
    if (d.ok) toast(label + "：" + d.detail);
    else toast(label + " 失败：" + d.detail, false);
  } catch (e) { toast(label + " 失败：" + e.message, false); }
  setTimeout(() => loadAll(), 1200);
}

function scanAll(type) {
  if (type === 3 && !confirm("确认对全部媒体库执行全量重扫（Override）？可能耗时较长。")) return;
  doScan({ lib: null, scan_type: type }, type === 1 ? "全库增量扫描" : "全库重扫");
}
function scanLib(id, type) {
  const name = (window.__libNames && window.__libNames[id]) || ("库 " + id);
  if (type === 3 && !confirm("确认对「" + name + "」执行全量重扫（Override）？可能耗时较长。")) return;
  doScan({ lib: id, scan_type: type }, "扫描「" + name + "」");
}

loadAll();
setInterval(() => { if (!document.hidden) loadAll(); }, 5000);
</script>
</body>
</html>
"""


def ui_overview():
    tok = STATE.get("token")
    out = {
        "ok": True,
        "adapter": {
            "listen": "%s:%s" % (LISTEN_HOST, LISTEN_PORT),
            "user": USERNAME,
            "uid": USER_ID,
            "pid": os.getpid(),
            "started": STARTED_AT,
        },
        "token": {"present": bool(tok), "server_id": STATE.get("server_id") or ""},
        "upstream": {"reachable": False},
        "socket": {"ok": False},
        "counts": {},
        "scan_running": False,
    }
    st, info = get_json("GET", "/emby/System/Info")
    if st == 200 and isinstance(info, dict):
        out["upstream"] = {
            "reachable": True,
            "server_name": info.get("ServerName") or "",
            "version": info.get("Version") or "",
            "product": info.get("ProductName") or "",
        }
    st, counts = get_json("GET", "/emby/Items/Counts")
    if st == 200 and isinstance(counts, dict):
        out["counts"] = {
            "MovieCount": counts.get("MovieCount"),
            "SeriesCount": counts.get("SeriesCount"),
            "EpisodeCount": counts.get("EpisodeCount"),
            "ItemCount": counts.get("ItemCount"),
        }
    s = vs_scan_status()
    arr = (((s or {}).get("data") or {}).get("media_lib_scan_status_arr") or [])
    out["socket"] = {"ok": (s or {}).get("code") == 200}
    out["scan_running"] = any(x.get("scan_status") in (-1, 3, 5) for x in arr)
    return out


def ui_libraries():
    s = vs_scan_status(full=True)
    arr = (((s or {}).get("data") or {}).get("media_lib_scan_status_arr") or [])
    libs = []
    for x in arr:
        st = x.get("scan_status")
        libs.append({
            "id": x.get("media_lib_set_id"),
            "name": x.get("media_name") or "",
            "scan_status": st,
            "status_text": SCAN_STATUS_LABELS.get(st, "状态 %s" % st),
            "total_files": x.get("total_files") or 0,
            "scanned_files": x.get("scanned_files") or 0,
            "success_files": x.get("success_files") or 0,
            "video_count": x.get("video_count") or 0,
            "video_scraped_count": x.get("video_scraped_count") or 0,
        })
    return {"ok": (s or {}).get("code") == 200, "libraries": libs, "msg": (s or {}).get("msg") or ""}


def ui_scan(body):
    d = {}
    try:
        if body:
            d = json.loads(body.decode("utf-8"))
    except Exception:
        d = {}
    lib = None
    if d.get("lib") not in (None, "", "all"):
        try:
            lib = int(d.get("lib"))
        except (TypeError, ValueError):
            lib = None
    try:
        scan_type = int(d.get("scan_type", 1))
    except (TypeError, ValueError):
        scan_type = 1
    if scan_type not in (1, 2, 3):
        scan_type = 1
    ok, detail = vs_scan(lib, scan_type)
    return {"ok": ok, "detail": detail, "lib": lib, "scan_type": scan_type}


def tail_log(n):
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return [l.rstrip("\n") for l in lines[-n:]]
    except OSError:
        return []


def views_list():
    status, data = get_json("GET", "/emby/Users/%s/Views" % USER_ID)
    if status != 200 or not isinstance(data, dict):
        return []
    return [v for v in data.get("Items", []) if isinstance(v, dict)]


def guess_collection_type(view):
    ct = view.get("CollectionType")
    if ct:
        return ct
    name = str(view.get("Name") or "")
    if "电影" in name:
        return "movies"
    if "剧" in name or "电视" in name:
        return "tvshows"
    return None


_LIB_META_CACHE = {"at": 0.0, "paths": {}}


def _lib_id_num(vid):
    try:
        return int(str(vid).split("-")[-1])
    except (TypeError, ValueError):
        return None


def vs_library_paths(ttl=120):
    """Library mount paths from UGREEN's internal media_lib/get_all (mnt_show_path_map).

    The Emby-compatible layer never exposes Path/Locations, so we pull them from the
    video_serv socket. Returns {media_lib_set_id: [path, ...]}; empty dict on failure.
    """
    now = time.time()
    if now - _LIB_META_CACHE["at"] < ttl and _LIB_META_CACHE["paths"]:
        return _LIB_META_CACHE["paths"]
    out = {}
    try:
        _, payload = vs_socket_call(
            "GET", "/ugreen/v1/video/media_lib/get_all",
            {"mediaLib_get_all_req_type": "2", "language": "zh-CN"})
        d = json.loads(payload.decode("utf-8", "replace"))
        for lib in (((d or {}).get("data") or {}).get("media_lib_set_arr") or []):
            try:
                lid = int(lib.get("media_lib_set_id"))
            except (TypeError, ValueError):
                continue
            paths = []
            pm = lib.get("mnt_show_path_map")
            if isinstance(pm, str):
                try:
                    pm = json.loads(pm) if pm.strip() else {}
                except ValueError:
                    pm = {}
            if isinstance(pm, dict):
                for k, v in pm.items():
                    p = v if isinstance(v, str) and v else k
                    if isinstance(p, str) and p and p not in paths:
                        paths.append(p)
            if paths:
                out[lid] = paths
    except Exception as e:
        log("vs_library_paths failed: %r" % (e,))
    if out:
        _LIB_META_CACHE["at"] = now
        _LIB_META_CACHE["paths"] = out
        log("vs_library_paths loaded: %s" % {k: len(v) for k, v in out.items()})
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "UGREEN-Emby-Adapter/1.0"

    def log_message(self, fmt, *args):
        if VERBOSE:
            log("base: " + (fmt % args))

    # ---------- helpers ----------
    def _send(self, status, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        if body or status not in (204, 304):
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _forward_headers(self):
        drop = {"host", "connection", "accept-encoding", "content-length", "x-emby-token"}
        out = {}
        for k, v in self.headers.items():
            if k.lower() in drop:
                continue
            out[k] = v
        return out

    def _record(self, note, status, extra=""):
        line = "%s %s -> %d %s%s" % (self.command, self.path, status, note, (" | " + extra) if extra else "")
        log(line[:600])

    # ---------- route handlers ----------
    def _synthetic_users(self, mode="list"):
        server_id = STATE.get("server_id") or ""
        if not server_id:
            _, info = get_json("GET", "/emby/System/Info")
            if isinstance(info, dict):
                server_id = info.get("Id") or ""
                STATE["server_id"] = server_id
        user = {
            "Id": USER_ID,
            "Name": USERNAME,
            "ServerId": server_id,
            "HasPassword": True,
            "Policy": {"IsAdministrator": True, "IsHidden": False},
        }
        if mode == "query":
            self._send(200, {"Items": [user], "TotalRecordCount": 1})
            self._record("synthetic Users/Query", 200)
        elif mode == "me":
            self._send(200, user)
            self._record("synthetic Users/Me", 200)
        elif mode == "public":
            self._send(200, [dict(user, HasPassword=False)])
            self._record("synthetic Users/Public", 200)
        else:
            self._send(200, [user])
            self._record("synthetic users", 200)

    def _synthetic_selectable(self):
        views = views_list()
        folders = []
        for v in views:
            vid = str(v.get("Id") or "")
            name = str(v.get("Name") or "")
            if not vid:
                continue
            folders.append({
                "Name": name,
                "Id": vid,
                "CollectionType": guess_collection_type(v),
                "SubFolders": [{
                    "Name": name,
                    "Id": vid,
                    "Path": "",
                    "IsUserAccessConfigurable": False,
                }],
            })
        self._send(200, folders)
        self._record("synthetic SelectableMediaFolders", 200, "n=%d" % len(folders))

    def _synthetic_virtualfolders(self, wrapped=False):
        views = views_list()
        paths_map = vs_library_paths()
        out = []
        for v in views:
            vid = str(v.get("Id") or "")
            if not vid:
                continue
            ct = guess_collection_type(v)
            paths = paths_map.get(_lib_id_num(vid)) or []
            out.append({
                "Name": str(v.get("Name") or ""),
                "Locations": list(paths),
                "CollectionType": ct,
                "LibraryOptions": {
                    "PathInfos": [{"Path": p} for p in paths],
                    "ContentType": ct,
                    "Name": str(v.get("Name") or ""),
                },
                "ItemId": vid,
                "Id": vid,
            })
        if wrapped:
            self._send(200, {"Items": out, "TotalRecordCount": len(out)})
            self._record("synthetic VirtualFolders/Query", 200, "n=%d paths=%d" % (len(out), sum(1 for x in out if x["Locations"])))
        else:
            self._send(200, out)
            self._record("synthetic VirtualFolders", 200, "n=%d" % len(out))

    def _synthetic_public_info(self):
        status, info = get_json("GET", "/emby/System/Info")
        if status != 200 or not isinstance(info, dict):
            status, info = 200, {}
        public = {
            "Id": info.get("Id", ""),
            "ServerName": info.get("ServerName", ""),
            "Version": info.get("Version", ""),
            "ProductName": info.get("ProductName", ""),
            "OperatingSystem": info.get("OperatingSystem", ""),
            "StartupWizardCompleted": True,
        }
        self._send(200, public)
        self._record("synthetic System/Info/Public", 200)

    def _merged_latest(self, query):
        """GET /emby/Users/{uid}/Items/Latest without ParentId -> merge all libraries.

        UGREEN returns 400 when ParentId is missing and ignores SortBy, so we ask each
        library for its latest list and merge by DateCreated (falling back to view order).
        """
        params = {}
        for k, v in query:
            params[k] = v
        try:
            limit = max(1, min(200, int(params.get("Limit", "20"))))
        except (TypeError, ValueError):
            limit = 20
        fields = params.get("Fields") or "DateCreated,ProductionYear,PremiereDate,ImageTags,BackdropImageTags"
        if "DateCreated" not in fields:
            fields = fields + ",DateCreated"
        media_types = params.get("MediaTypes", "Video")
        views = views_list()
        merged, seen = [], set()
        for order, v in enumerate(views):
            vid = str(v.get("Id") or "")
            if not vid:
                continue
            q = [("ParentId", vid), ("Limit", str(limit)), ("Fields", fields)]
            if media_types:
                q.append(("MediaTypes", media_types))
            status, data = get_json("GET", "/emby/Users/%s/Items/Latest" % USER_ID, query=q)
            if status != 200 or not isinstance(data, list):
                continue
            for idx, it in enumerate(data):
                if not isinstance(it, dict):
                    continue
                iid = it.get("Id")
                if not iid or iid in seen:
                    continue
                seen.add(iid)
                key = str(it.get("DateCreated") or it.get("PremiereDate") or "")
                merged.append((key, -order, -idx, it))
        merged.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        items = [x[3] for x in merged[:limit]]
        self._send(200, items)
        self._record("synthetic Items/Latest merged", 200, "libs=%d n=%d" % (len(views), len(items)))

    def _userdata(self, item_id, body=None):
        """GET/POST /emby/Users/{uid}/Items/{item}/UserData (MP reads & writes here)."""
        if self.command == "GET":
            status, item = get_json("GET", "/emby/Users/%s/Items/%s" % (USER_ID, item_id))
            ud = item.get("UserData") if isinstance(item, dict) else None
            if status == 200 and isinstance(ud, dict):
                self._send(200, ud)
                self._record("synthetic UserData GET", 200)
            else:
                self._send(404, {"Message": "Not Found"})
                self._record("synthetic UserData GET (item not found)", 404)
            return
        d = {}
        if body:
            try:
                d = json.loads(body.decode("utf-8"))
            except ValueError:
                d = {}
        if not isinstance(d, dict):
            d = {}
        if "Played" in d:
            if d.get("Played"):
                status, rh, data = Upstream.call("POST", "/emby/Users/%s/PlayedItems/%s" % (USER_ID, item_id))
            else:
                status, rh, data = Upstream.call("DELETE", "/emby/Users/%s/PlayedItems/%s" % (USER_ID, item_id))
            self._relay(status, rh, data, "UserData Played -> PlayedItems")
            return
        if "PlaybackPositionTicks" in d:
            try:
                ticks = int(d.get("PlaybackPositionTicks") or 0)
            except (TypeError, ValueError):
                ticks = 0
            payload = {
                "ItemId": str(item_id), "MediaSourceId": str(item_id),
                "PlaySessionId": "adapter-userdata-%s" % item_id,
                "PositionTicks": max(0, ticks), "PlayMethod": "DirectPlay",
                "EventName": "TimeUpdate", "IsPaused": False, "CanSeek": True,
            }
            status, _, _ = Upstream.call(
                "POST", "/emby/Sessions/Playing/Progress",
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            ok = status in (200, 204)
            if ok:
                self._send(204, b"")
            else:
                self._send(502, {"error": "progress write failed", "upstream": status})
            self._record("UserData ticks -> Sessions/Playing/Progress", 204 if ok else 502,
                         "ticks=%d upstream=%s" % (ticks, status))
            return
        self._send(204, b"")
        self._record("UserData POST (empty body ignored)", 204)

    def _handle_refresh(self, body=None):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        segs = [s for s in path.split("/") if s]
        lib_id = None
        # /emby/Items/media-lib-21/Refresh -> scan only library 21
        if (len(segs) == 4 and segs[1] == "Items" and segs[3] == "Refresh"
                and segs[2].startswith("media-lib-")):
            try:
                lib_id = int(segs[2].split("media-lib-")[1])
            except ValueError:
                lib_id = None
        snippet = (body or b"")[:200].decode("utf-8", "replace")
        log("REFRESH-REQUEST %s %s body=%s -> lib=%s" % (self.command, self.path, snippet, lib_id or "all"))
        ok, detail = vs_scan(lib_id)
        if ok:
            self._send(204, b"")
            self._record("refresh -> ugreen scan triggered", 204, detail)
        else:
            self._send(502, {"error": "ugreen scan trigger failed", "detail": detail})
            self._record("refresh -> scan trigger FAILED", 502, detail)

    def _dispatch(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        method = self.command.upper()

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        # ---- built-in management UI (LAN, no auth) ----
        if method == "GET" and path in ("/", "/ui"):
            return self._send(200, UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/setup" or path.startswith("/setup/"):
            # 已配置（正常模式）：/setup 一律跳管理页；state 被旧引导页调用时如实返回 false
            if method == "GET" and path == "/setup/api/state":
                return self._send(200, {"need_setup": False, "config_path": CFG_PATH})
            return self._redirect("/ui")
        if method == "GET" and path == "/ui/api/overview":
            return self._send(200, ui_overview())
        if method == "GET" and path == "/ui/api/libraries":
            return self._send(200, ui_libraries())
        if method == "POST" and path == "/ui/api/scan":
            return self._send(200, ui_scan(body))
        if method == "GET" and path == "/ui/api/logs":
            n = 40
            try:
                n = int(dict(query).get("lines", "40"))
            except (TypeError, ValueError):
                pass
            n = max(5, min(200, n))
            return self._send(200, {"lines": tail_log(n)})

        # helper endpoints for local tooling / tests
        if path == "/ugreen/scan" and method in ("POST", "GET"):
            lib = None
            scan_type = 1
            if body:
                try:
                    bj = json.loads(body.decode("utf-8"))
                    lib = bj.get("lib")
                    scan_type = bj.get("scan_type", 1)
                except Exception:
                    lib = None
            if lib in (None, ""):
                qd = dict(query)
                lib = qd.get("lib")
                scan_type = qd.get("scan_type", scan_type)
            if lib in (None, "", "all"):
                lib = None
            else:
                try:
                    lib = int(lib)
                except (TypeError, ValueError):
                    lib = None
            ok, detail = vs_scan(lib, scan_type)
            return self._send(200 if ok else 502, {"ok": ok, "detail": detail})
        if path == "/ugreen/scan/status" and method == "GET":
            return self._send(200, vs_scan_status())

        # --- synthetic / rewritten endpoints ---
        segs = [s for s in path.split("/") if s]
        if method == "GET" and path == "/emby/Users":
            return self._synthetic_users("list")
        if method == "GET" and path == "/emby/Users/Query":
            return self._synthetic_users("query")
        if method == "GET" and path == "/emby/Users/Me":
            return self._synthetic_users("me")
        if method == "GET" and path == "/emby/Users/Public":
            return self._synthetic_users("public")
        if method == "GET" and path == "/emby/Library/SelectableMediaFolders":
            return self._synthetic_selectable()
        if method == "GET" and path == "/emby/Library/VirtualFolders":
            return self._synthetic_virtualfolders(False)
        if method == "GET" and path == "/emby/Library/VirtualFolders/Query":
            return self._synthetic_virtualfolders(True)
        if method == "GET" and path == "/emby/System/Info/Public":
            return self._synthetic_public_info()
        if method == "HEAD" and path == "/emby/System/Info/Public":
            return self._synthetic_public_info()

        # MoviePilot: GET/POST /emby/Users/{uid}/Items/{item}/UserData
        if (len(segs) == 6 and segs[0] == "emby" and segs[1] == "Users" and segs[3] == "Items"
                and segs[5] == "UserData" and method in ("GET", "POST")):
            return self._userdata(segs[4], body)

        # MoviePilot: GET /emby/Users/{uid}/Items/Latest without ParentId -> merge libraries
        if (method == "GET" and len(segs) == 5 and segs[0] == "emby" and segs[1] == "Users"
                and segs[3] == "Items" and segs[4] == "Latest" and not dict(query).get("ParentId")):
            return self._merged_latest(query)

        if method == "GET" and path == "/emby/Items":
            status, rh, data = Upstream.call("GET", "/emby/Users/%s/Items" % USER_ID, query=query, headers=self._forward_headers())
            return self._relay(status, rh, data, "rewrite -> Users/Items")

        segs = [s for s in path.split("/") if s]
        # /emby/Items/{id}  (but NOT /emby/Items/Counts, /emby/Items/{id}/Images/... or /Refresh etc.)
        if len(segs) == 3 and segs[0] == "emby" and segs[1] == "Items" and segs[2] != "Counts" and method in ("GET", "HEAD"):
            status, rh, data = Upstream.call(method, "/emby/Users/%s/Items/%s" % (USER_ID, segs[2]), query=query, headers=self._forward_headers())
            return self._relay(status, rh, data, "rewrite -> Users/Items/{id}")

        # refresh style endpoints that UGREEN does not implement
        if method == "POST" and (
            path == "/emby/Library/Refresh"
            or path == "/emby/Library/Media/Updated"
            or path == "/emby/Library/RefreshAll"
            or (len(segs) == 4 and segs[0] == "emby" and segs[1] == "Items" and segs[3] == "Refresh")
            or (len(segs) == 5 and segs[0] == "emby" and segs[1] == "Items" and segs[3] == "PlayedItems")
        ):
            if path == "/emby/Library/Refresh" or path.endswith("/Refresh") or path == "/emby/Library/Media/Updated":
                return self._handle_refresh(body)

        # --- transparent passthrough ---
        status, rh, data = Upstream.call(method, path, query=query, headers=self._forward_headers(), body=body)
        self._relay(status, rh, data, "proxy")

    def _relay(self, status, rh, data, note):
        out = {}
        for k, v in rh:
            lk = k.lower()
            if lk in ("transfer-encoding", "connection", "content-length"):
                continue
            out[k] = v
        self.send_response(status)
        ctype = None
        for k, v in out.items():
            if k.lower() == "content-type":
                ctype = v
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data and self.command != "HEAD":
            try:
                self.wfile.write(data)
            except Exception:
                pass
        self._record(note, status, "bytes=%d" % len(data))

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _dispatch

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True


SETUP_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>首次部署引导 · 绿联影视中心适配器</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 36px 16px 50px; background: #eef1f5; color: #1f2937;
         font: 14px/1.6 "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif; }
  .wrap { max-width: 640px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 4px; color: #0f172a; }
  .sub { color: #64748b; font-size: 13px; margin-bottom: 18px; }
  .panel { background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 18px 20px; margin-bottom: 14px; }
  .step { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
  .step .n { width: 24px; height: 24px; border-radius: 50%; background: #0f766e; color: #fff; font-weight: 700;
             display: flex; align-items: center; justify-content: center; font-size: 13px; flex: none; }
  .step .t { font-size: 15px; font-weight: 700; color: #0f172a; }
  .row { display: flex; align-items: center; gap: 8px; margin: 6px 0; font-size: 13px; color: #334155; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: #94a3b8; flex: none; }
  .dot.ok { background: #0f766e; }
  .dot.bad { background: #dc2626; }
  label { display: block; font-size: 12px; color: #64748b; margin: 12px 0 4px; }
  input { width: 100%; padding: 9px 10px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 14px; }
  input:focus { outline: 2px solid #99f6e4; border-color: #0f766e; }
  .btn { padding: 9px 18px; border: 0; border-radius: 8px; font-size: 14px; font-weight: 600; cursor: pointer; }
  .btn.primary { background: #0f766e; color: #fff; }
  .btn.ghost { background: #e2e8f0; color: #334155; }
  .btn:disabled { opacity: .5; cursor: default; }
  .actions { display: flex; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
  .msg { margin-top: 12px; font-size: 13px; border-radius: 8px; padding: 9px 12px; display: none; }
  .msg.ok { display: block; background: #ccfbf1; color: #0f766e; }
  .msg.bad { display: block; background: #fee2e2; color: #b91c1c; }
  .msg.info { display: block; background: #e0f2fe; color: #075985; }
  details { margin-top: 12px; }
  summary { cursor: pointer; color: #64748b; font-size: 13px; }
  .hint { color: #94a3b8; font-size: 12px; margin-bottom: 2px; }
  .foot { color: #94a3b8; font-size: 12px; margin-top: 14px; text-align: center; }
  code { background: #e2e8f0; border-radius: 4px; padding: 1px 5px; color: #475569; }
</style>
</head>
<body>
<div class="wrap">
  <h1>首次部署引导</h1>
  <div class="sub">绿联影视中心 Emby 适配器 · 只需要填影视中心的媒体服务器账号，其余自动完成</div>

  <section class="panel">
    <div class="step"><span class="n">1</span><span class="t">环境检测</span></div>
    <div class="row"><span class="dot" id="d-up"></span><span id="t-up">影视中心连通性检测中…</span></div>
    <div class="row"><span class="dot" id="d-sock"></span><span id="t-sock">扫描通道检测中…</span></div>
  </section>

  <section class="panel">
    <div class="step"><span class="n">2</span><span class="t">填写影视中心账号</span></div>
    <div class="hint">这是「影视中心 → 用户」里的媒体服务器账号，不是 UGOS 系统登录账号。</div>
    <label for="u">账号</label>
    <input id="u" autocomplete="off" placeholder="你的影视中心账号">
    <label for="p">密码</label>
    <input id="p" type="password" autocomplete="off" placeholder="影视中心登录密码">
    <details>
      <summary>高级选项（一般不用改）</summary>
      <label for="port">监听端口（默认 8097）</label>
      <input id="port" type="number" min="1" max="65535" placeholder="8097">
      <label for="gw">UGOS 管理员用户名（触发扫描用，可留空）</label>
      <input id="gw" autocomplete="off" placeholder="可留空">
    </details>
    <div class="actions">
      <button class="btn ghost" id="btn-test" onclick="testLogin()">测试登录</button>
      <button class="btn primary" id="btn-save" onclick="saveConfig()" disabled>保存并启动</button>
    </div>
    <div class="msg" id="msg"></div>
  </section>

  <div class="foot">保存后适配器会自动重启并跳转到管理页 <code>/ui</code>；配置写入 <code id="cfg"></code>（权限 600）。</div>
</div>
<script>
function $(id) { return document.getElementById(id); }
function msg(text, cls) { var m = $('msg'); m.className = 'msg ' + cls; m.textContent = text; }
function setOk(id, ok) { $(id).className = 'dot ' + (ok ? 'ok' : 'bad'); }
async function api(path, body) {
  var opt = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
                 : { cache: 'no-store' };
  var r = await fetch(path, opt);
  return await r.json();
}
async function loadEnv() {
  try {
    var d = await api('/setup/api/state');
    var up = d.upstream || {};
    setOk('d-up', !!up.reachable);
    $('t-up').textContent = '影视中心 https://' + up.host + ':' + up.port + ' → ' +
      (up.reachable ? '可达（' + up.detail + '）' : '不可达（' + (up.detail || '连接失败') + '）');
    var sk = d.socket || {};
    setOk('d-sock', !!sk.exists);
    $('t-sock').textContent = '扫描通道 ' + sk.path + ' → ' +
      (sk.exists ? '存在' : '未找到（触发扫描不可用，其它功能不受影响）');
    if (d.config_path) $('cfg').textContent = d.config_path;
  } catch (e) {
    $('t-up').textContent = '环境检测请求失败：' + e;
  }
}
function invalidate() { $('btn-save').disabled = true; }
async function testLogin() {
  var u = $('u').value.trim(), p = $('p').value;
  if (!u || !p) { msg('请先填写账号和密码', 'bad'); return; }
  var b = $('btn-test'); b.disabled = true; msg('正在测试登录…', 'info');
  try {
    var d = await api('/setup/api/test', { username: u, password: p });
    if (d.ok) {
      $('btn-save').disabled = false;
      msg('登录成功 · User.Id=' + d.user_id + ' · 昵称 ' + d.name + ' · 服务器 ' + d.server_id +
          '。user_id 会自动保存，无需填写。', 'ok');
    } else {
      msg('登录失败：' + (d.error || '未知错误'), 'bad');
    }
  } catch (e) { msg('请求失败：' + e, 'bad'); }
  b.disabled = false;
}
async function saveConfig() {
  var u = $('u').value.trim(), p = $('p').value;
  if (!u || !p) { msg('请先填写账号和密码', 'bad'); return; }
  var body = { username: u, password: p };
  var port = parseInt($('port').value, 10);
  if (port) body.listen = port;
  var gw = $('gw').value.trim();
  if (gw) body.gateway_username = gw;
  var b = $('btn-save'); b.disabled = true; msg('正在验证并保存配置…', 'info');
  try {
    var d = await api('/setup/api/save', body);
    if (!d.ok) { msg('保存失败：' + (d.error || '未知错误'), 'bad'); b.disabled = false; return; }
    msg('配置已保存，适配器正在自动重启…', 'ok');
    var n = 0;
    var timer = setInterval(async function () {
      n++;
      try {
        // 重启窗口内旧进程仍在（引导模式）：/ui/api/overview 会 302 到 /setup。
        // 必须 redirect: 'manual' 且只认真正的 JSON（含 adapter 字段），
        // 否则跟随 302 拿到 setup 网页的 200 会误判为"已重启"，把页面又带回 setup。
        var r = await fetch('/ui/api/overview', { cache: 'no-store', redirect: 'manual' });
        if (r.type !== 'opaqueredirect' && r.ok) {
          var d = await r.json();
          if (d && d.ok && d.adapter) { clearInterval(timer); location.href = '/ui'; return; }
        }
      } catch (e) {}
      if (n > 40) { clearInterval(timer); msg('自动跳转超时：请手动刷新页面或打开 /ui', 'bad'); }
    }, 800);
  } catch (e) { msg('请求失败：' + e, 'bad'); b.disabled = false; }
}
$('u').addEventListener('input', invalidate);
$('p').addEventListener('input', invalidate);
loadEnv();
</script>
</body>
</html>
"""


def _setup_env():
    up_ok, up_detail = False, ""
    try:
        st, _, _ = Upstream.raw("GET", "/emby/System/Info", timeout=5)
        up_ok = True
        up_detail = "HTTP %s" % st
    except Exception as e:
        up_detail = e.__class__.__name__ + (": %s" % e if str(e) else "")
    return {
        "need_setup": NEED_SETUP,
        "upstream": {"host": UP_HOST, "port": UP_PORT, "reachable": up_ok, "detail": up_detail},
        "socket": {"path": VS_SOCK, "exists": os.path.exists(VS_SOCK)},
        "listen": "%s:%s" % (LISTEN_HOST, LISTEN_PORT),
        "config_path": CFG_PATH,
    }


def _setup_auth(username, password):
    if not username or not password:
        return {"ok": False, "error": "账号和密码不能为空"}
    body = json.dumps({"Username": username, "Pw": password}).encode("utf-8")
    headers = {
        "X-Emby-Authorization": (
            'MediaBrowser Client="UGREEN-Adapter-Setup", Device="setup", '
            'DeviceId="ugreen-adapter-setup", Version="1.0.0"'
        ),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        status, _, data = Upstream.raw("POST", "/emby/Users/AuthenticateByName", headers, body, timeout=15)
    except Exception as e:
        return {"ok": False, "error": "连接影视中心失败：%s" % (e,)}
    if status != 200:
        return {"ok": False, "error": "登录失败（HTTP %s）：%s" % (status, data[:160].decode("utf-8", "replace"))}
    try:
        j = json.loads(data.decode("utf-8"))
    except ValueError:
        return {"ok": False, "error": "登录响应不是合法 JSON"}
    if not j.get("AccessToken"):
        return {"ok": False, "error": "登录响应里没有 AccessToken"}
    u = j.get("User") or {}
    return {
        "ok": True,
        "user_id": str(u.get("Id") or ""),
        "name": str(u.get("Name") or username),
        "server_id": str(j.get("ServerId") or u.get("ServerId") or ""),
    }


def _setup_restart():
    time.sleep(1.2)
    log("setup complete, restarting process via execv")
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception as e:
        log("execv restart failed: %r" % (e,))


def _setup_save(bj):
    uname = str(bj.get("username") or "").strip()
    pwd = str(bj.get("password") or "")
    if not uname or not pwd:
        return {"ok": False, "error": "账号和密码不能为空"}
    auth = _setup_auth(uname, pwd)
    if not auth.get("ok"):
        return auth
    cfg = dict(CFG or {})
    cfg.setdefault("upstream", "https://127.0.0.1:5443")
    cfg["username"] = uname
    cfg["password"] = pwd
    cfg["listen"] = LISTEN_PORT
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg.setdefault("verbose", False)
    cfg.setdefault("vs_sock", "/var/ugreen/video_serv.sock")
    cfg.setdefault("gateway_uid", "1000")
    cfg.setdefault("gateway_role", "admin")
    try:
        port = int(bj.get("listen") or 0)
    except (TypeError, ValueError):
        port = 0
    if 0 < port < 65536:
        cfg["listen"] = port
    gw = str(bj.get("gateway_username") or "").strip()
    if gw:
        cfg["gateway_username"] = gw
    elif not cfg.get("gateway_username"):
        cfg["gateway_username"] = "admin"
    try:
        os.makedirs(os.path.dirname(CFG_PATH) or ".", exist_ok=True)
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        if hasattr(os, "chown"):
            try:
                st = os.stat(os.path.dirname(CFG_PATH) or ".")
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
        os.replace(tmp, CFG_PATH)
    except OSError as e:
        return {"ok": False, "error": "写配置文件失败：%s" % (e,)}
    log("setup saved config=%s user=%s uid=%s listen=%s" % (CFG_PATH, uname, auth.get("user_id") or "?", cfg.get("listen")))
    threading.Thread(target=_setup_restart, daemon=True).start()
    return {"ok": True, "restarting": True, "user_id": auth.get("user_id") or "", "listen": cfg.get("listen")}


class SetupHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "UGREEN-Emby-Adapter/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body=b"", ctype="application/json", extra_headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        if body or status not in (204, 304):
            self.send_header("Content-Type", ctype)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            d = json.loads(raw.decode("utf-8")) if raw else {}
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _handle(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if method == "GET" and path in ("/", "/setup", "/index.html"):
            return self._send(200, SETUP_HTML, "text/html; charset=utf-8")
        if method == "GET" and path == "/setup/api/state":
            return self._send(200, _setup_env())
        if method == "POST" and path == "/setup/api/test":
            bj = self._json_body()
            return self._send(200, _setup_auth(str(bj.get("username") or "").strip(), str(bj.get("password") or "")))
        if method == "POST" and path == "/setup/api/save":
            return self._send(200, _setup_save(self._json_body()))
        if method == "GET" and path in ("/ui", "/ui/api/overview"):
            return self._send(302, b"", extra_headers={"Location": "/setup"})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_HEAD(self):
        self._handle("GET")


def run_setup_server():
    host = LISTEN_HOST or "0.0.0.0"
    port = int(LISTEN_PORT)
    srv = ThreadingHTTPServer((host, port), SetupHandler)
    msg = "setup mode: config missing/incomplete (%s) -> open http://<nas-ip>:%d/setup" % (CFG_PATH, port)
    log(msg)
    print(msg, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    if NEED_SETUP:
        return run_setup_server()
    Upstream.ensure_token()
    if not USER_ID:
        raise RuntimeError("user_id is empty and login response carried no User.Id")
    log("adapter starting on %s:%d upstream=%s:%d user=%s uid=%s" % (LISTEN_HOST, LISTEN_PORT, UP_HOST, UP_PORT, USERNAME, USER_ID))
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
