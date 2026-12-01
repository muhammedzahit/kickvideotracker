#!/usr/bin/env python3
"""Kick İndirici — tarayıcıda açılan yerel arayüz.

Çalıştır:  python3 kick_gui.py            (tarayıcı kendiliğinden açılır)
           python3 kick_gui.py --port 9000 --no-browser

kick_dl.py ile aynı klasörde durmalı. Sunucu yalnızca 127.0.0.1'i dinler.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid as uuidlib
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kick_dl as k  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
MAX_PARALLEL = 2


# --------------------------------------------------------------------------- #
# Ayarlar
# --------------------------------------------------------------------------- #
def default_outdir() -> str:
    base = None
    if shutil.which("xdg-user-dir"):
        try:
            base = subprocess.run(["xdg-user-dir", "VIDEOS"], capture_output=True,
                                  text=True, timeout=3).stdout.strip()
        except Exception:
            base = None
    if not base or base == os.path.expanduser("~"):
        base = os.path.expanduser("~/Videos")
    return os.path.join(base, "Kick")


def open_path(path: str) -> None:
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------- #
# İndirme işleri
# --------------------------------------------------------------------------- #
class Job:
    def __init__(self, media: k.Media, opts: dict):
        self.id = uuidlib.uuid4().hex[:10]
        self.media = media
        self.opts = opts
        self.status = "queued"       # queued|downloading|recording|done|error|cancelled
        self.done = 0.0
        self.total = media.duration
        self.speed = ""
        self.path = ""
        self.quality = opts.get("quality", "best")
        self.error = ""
        self.size = 0
        self.created = time.time()
        self.cancel = threading.Event()

    def to_dict(self) -> dict:
        m = self.media
        return {
            "id": self.id, "kind": m.kind, "channel": m.channel, "title": m.title,
            "thumbnail": m.thumbnail, "status": self.status, "done": self.done,
            "total": self.total, "speed": self.speed, "path": self.path,
            "file": os.path.basename(self.path), "quality": self.quality,
            "error": self.error, "size": self.size, "created": self.created,
            "audio_only": bool(self.opts.get("audio_only")),
        }


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
SLOTS = threading.Semaphore(MAX_PARALLEL)


def run_job(job: Job) -> None:
    live = job.media.kind == "live"
    if not live:
        SLOTS.acquire()
    try:
        if job.cancel.is_set():
            job.status = "cancelled"
            return
        job.status = "recording" if live else "downloading"

        def on_start(path: str, vname: str) -> None:
            job.path, job.quality = path, vname

        def on_progress(done: float, total: float, speed: str, size: int = 0) -> None:
            job.done, job.total, job.size = done, total, size
            job.speed = speed

        o = job.opts
        path = k.download(job.media, o.get("quality") or "best", o["outdir"] + os.sep,
                          k.parse_time(o.get("start")), k.parse_time(o.get("end")),
                          bool(o.get("overwrite")), bool(o.get("audio_only")),
                          on_progress=on_progress, cancel=job.cancel, on_start=on_start)
        job.path = path
        job.size = os.path.getsize(path) if os.path.exists(path) else 0
        job.status = "done"
    except SystemExit as e:
        if job.cancel.is_set():
            job.status = "cancelled"
        else:
            job.status, job.error = "error", str(e)
    except Exception as e:  # beklenmeyen hata arayüzde görünsün
        job.status, job.error = "error", f"{type(e).__name__}: {e}"
    finally:
        if not live:
            SLOTS.release()


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
def media_dict(m: k.Media) -> dict:
    return {"kind": m.kind, "channel": m.channel, "title": m.title, "date": m.date,
            "duration": m.duration, "thumbnail": m.thumbnail, "category": m.category,
            "ident": m.ident}


def api_info(body: dict) -> dict:
    m = k.resolve(body.get("url", ""))
    vs = k.variants(m.m3u8)
    return {"media": media_dict(m),
            "variants": [{"name": v.name, "height": v.height, "fps": v.fps,
                          "mbps": round(v.bandwidth / 1e6, 2)} for v in vs]}


def api_channel(body: dict) -> dict:
    name = (body.get("channel") or "").strip().strip("/").split("/")[-1]
    if not name:
        raise SystemExit("Kanal adı girin.")
    ch = k.api(f"/v2/channels/{name}")
    slug = ch.get("slug") or name
    user = ch.get("user") or {}
    vods = []
    for v in k.api(f"/v2/channels/{slug}/videos") or []:
        vid = v.get("video") or {}
        if not vid.get("uuid"):
            continue
        vods.append({
            "url": f"https://kick.com/{slug}/videos/{vid['uuid']}",
            "title": v.get("session_title") or "",
            "date": (v.get("start_time") or "")[:16],
            "duration": (v.get("duration") or 0) / 1000,
            "category": k._category(v.get("categories")),
            "live": bool(v.get("is_live")),
            "views": v.get("views") or 0,
        })
    clips = []
    cd = k.api(f"/v2/channels/{slug}/clips?sort=view&time=all")
    for c in cd.get("clips") or []:
        clips.append({
            "url": f"https://kick.com/{slug}/clips/{c['id']}",
            "title": c.get("title") or "",
            "thumbnail": c.get("thumbnail_url") or "",
            "duration": c.get("duration") or 0,
            "views": c.get("views") or 0,
            "date": (c.get("created_at") or "")[:10],
        })
    ls = ch.get("livestream") or {}
    return {"channel": {"slug": slug, "name": user.get("username") or slug,
                        "avatar": user.get("profile_pic") or "",
                        "followers": ch.get("followers_count") or 0,
                        "live": bool(ls.get("is_live")),
                        "live_title": ls.get("session_title") or ""},
            "vods": vods, "clips": clips}


def api_download(body: dict) -> dict:
    outdir = os.path.expanduser((body.get("outdir") or "").strip()) or default_outdir()
    if not os.path.isabs(outdir):
        ex = r"C:\Users\kullanici\Videos\Kick" if k.IS_WIN else "/home/kullanici/Videos/Kick"
        raise SystemExit(f"Kayıt klasörü tam yol olmalı (ör. {ex}).")
    start, end = k.parse_time(body.get("start")), k.parse_time(body.get("end"))
    if start is not None and end is not None and end <= start:
        raise SystemExit("Bitiş zamanı başlangıçtan büyük olmalı.")
    m = k.resolve(body.get("url", ""))
    opts = {"quality": body.get("quality") or "best", "outdir": outdir,
            "start": body.get("start") or None, "end": body.get("end") or None,
            "audio_only": bool(body.get("audio_only")),
            "overwrite": bool(body.get("overwrite"))}
    if m.kind != "vod":
        opts["start"] = opts["end"] = None
    job = Job(m, opts)
    with JOBS_LOCK:
        JOBS[job.id] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return {"job": job.to_dict()}


def api_jobs(_: dict) -> dict:
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)
    return {"jobs": [j.to_dict() for j in jobs]}


def _job(body: dict) -> Job:
    job = JOBS.get(body.get("id", ""))
    if not job:
        raise SystemExit("İş bulunamadı.")
    return job


def api_cancel(body: dict) -> dict:
    job = _job(body)
    job.cancel.set()
    if job.status == "queued":
        job.status = "cancelled"
    return {"ok": True}


def api_remove(body: dict) -> dict:
    job = _job(body)
    if job.status in ("queued", "downloading", "recording"):
        raise SystemExit("Önce durdurun.")
    with JOBS_LOCK:
        JOBS.pop(job.id, None)
    return {"ok": True}


def api_open(body: dict) -> dict:
    if body.get("id"):
        job = _job(body)
        target = job.path if body.get("file") and os.path.exists(job.path) \
            else os.path.dirname(job.path)
    else:
        target = os.path.expanduser(body.get("outdir") or "") or default_outdir()
        if not os.path.isabs(target):
            raise SystemExit("Kayıt klasörü tam yol olmalı.")
        os.makedirs(target, exist_ok=True)
        if not os.path.isdir(target):
            raise SystemExit("Bu bir klasör değil.")
    if not target or not os.path.exists(target):
        raise SystemExit("Klasör bulunamadı.")
    open_path(target)
    return {"ok": True}


def api_config(_: dict) -> dict:
    return {"outdir": default_outdir(), "ffmpeg": bool(shutil.which("ffmpeg")),
            "ffmpeg_hint": k.ffmpeg_hint()}


ROUTES = {
    "/api/info": api_info, "/api/channel": api_channel, "/api/download": api_download,
    "/api/jobs": api_jobs, "/api/cancel": api_cancel, "/api/remove": api_remove,
    "/api/open": api_open, "/api/config": api_config,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "KickIndirici/1.0"

    def log_message(self, fmt, *args):  # sessiz
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        if self.path in ("/", "/index.html"):
            html = PAGE.replace("__TOKEN__", TOKEN).replace("__VERSION__", k.__version__).encode()
            return self._send(200, html, "text/html; charset=utf-8")
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._send(403, b'{"error":"forbidden"}', "application/json")
        fn = ROUTES.get(self.path)
        if not fn:
            return self._send(404, b'{"error":"not found"}', "application/json")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            res, code = fn(body), 200
        except SystemExit as e:
            res, code = {"error": str(e)}, 400
        except Exception as e:
            res, code = {"error": f"{type(e).__name__}: {e}"}, 500
        self._send(code, json.dumps(res, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")


# --------------------------------------------------------------------------- #
# Sayfa
# --------------------------------------------------------------------------- #
PAGE = r"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Kick İndirici</title>
<style>
:root{
  --bg:#0e1013; --panel:#16191e; --panel2:#1c2027; --line:#262b33;
  --text:#e8ebef; --muted:#8b939e; --accent:#53fc18; --accent-ink:#0b1a03;
  --danger:#ff5d5d; --warn:#f5b942; --live:#ff3b3b; --radius:10px;
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);
  font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif}
button,input,select{font:inherit;color:inherit}
a{color:inherit}
.app{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:20px;
  max-width:1280px;margin:0 auto;padding:20px}
@media (max-width:960px){.app{grid-template-columns:1fr}}
header{grid-column:1/-1;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:18px;margin-right:auto}
.ver{color:var(--muted);font-size:12px;font-weight:500}
.logo{width:30px;height:30px;border-radius:8px;background:var(--accent);color:var(--accent-ink);
  display:grid;place-items:center;font-weight:900}
.settings{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.settings label{color:var(--muted);font-size:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius)}
.tabs{display:flex;gap:4px;padding:6px;border-bottom:1px solid var(--line)}
.tab{background:none;border:0;padding:8px 14px;border-radius:7px;cursor:pointer;color:var(--muted);font-weight:600}
.tab[aria-selected=true]{background:var(--panel2);color:var(--text)}
.pane{padding:18px}
.row{display:flex;gap:8px}
.row>input{flex:1;min-width:0}
input[type=text],select{background:var(--bg);border:1px solid var(--line);border-radius:8px;
  padding:9px 11px;outline:none}
input[type=text]:focus,select:focus{border-color:var(--accent)}
.btn{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:9px 14px;
  cursor:pointer;font-weight:600;white-space:nowrap}
.btn:hover{border-color:#3a414c}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{color:var(--danger)}
.btn.sm{padding:5px 10px;font-size:12px}
.btn:disabled{opacity:.5;cursor:default}
.hint{color:var(--muted);font-size:12px;margin-top:8px}
.err{color:var(--danger);margin-top:10px;white-space:pre-wrap}
.empty{color:var(--muted);text-align:center;padding:28px 10px}

.info{display:grid;grid-template-columns:260px minmax(0,1fr);gap:18px;margin-top:18px}
@media (max-width:640px){.info{grid-template-columns:1fr}}
.thumb{width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;background:var(--panel2);display:block}
.badge{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.04em;padding:2px 7px;
  border-radius:5px;background:var(--panel2);color:var(--muted);vertical-align:middle}
.badge.live{background:var(--live);color:#fff}
.badge.clip{background:#2b3b6b;color:#cbd7ff}
.badge.vod{background:#1f3d14;color:var(--accent)}
.title{font-size:16px;font-weight:650;margin:6px 0 4px;word-break:break-word}
.meta{color:var(--muted);font-size:13px}
.opts{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;margin:16px 0}
.field label{display:block;color:var(--muted);font-size:12px;margin-bottom:4px}
.field input,.field select{width:100%}
.check{display:flex;align-items:center;gap:8px;cursor:pointer;user-select:none}

.chhead{display:flex;align-items:center;gap:12px;margin:18px 0 12px}
.avatar{width:44px;height:44px;border-radius:50%;object-fit:cover;background:var(--panel2)}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:20px 0 8px}
.list{display:flex;flex-direction:column;gap:6px}
.item{display:flex;align-items:center;gap:12px;padding:10px 12px;background:var(--panel2);
  border-radius:8px;border:1px solid transparent}
.item:hover{border-color:var(--line)}
.item .main{flex:1;min-width:0}
.item .t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:550}
.item .acts{display:flex;gap:6px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px}
.clip{background:var(--panel2);border-radius:8px;overflow:hidden;display:flex;flex-direction:column}
.clip .b{padding:8px 10px;display:flex;flex-direction:column;gap:6px;flex:1}
.clip .t{font-weight:550;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.clip .acts{display:flex;gap:6px;margin-top:auto}
.clip .thumb{border-radius:0}

aside .head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px;
  border-bottom:1px solid var(--line)}
aside .head b{font-size:15px}
.jobs{padding:12px;display:flex;flex-direction:column;gap:10px;max-height:calc(100vh - 150px);overflow:auto}
.job{background:var(--panel2);border-radius:8px;padding:10px 12px}
.job .top{display:flex;gap:8px;align-items:flex-start}
.job .t{flex:1;min-width:0;font-weight:550;font-size:13px;overflow:hidden;display:-webkit-box;
  -webkit-line-clamp:2;-webkit-box-orient:vertical;word-break:break-word}
.bar{height:6px;background:var(--bg);border-radius:4px;overflow:hidden;margin:8px 0 6px}
.bar>i{display:block;height:100%;background:var(--accent);width:0;transition:width .4s}
.bar.indet>i{width:30%;animation:slide 1.2s infinite ease-in-out}
.bar.rec>i{background:var(--live)}
@keyframes slide{0%{margin-left:-30%}100%{margin-left:100%}}
.job .st{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;gap:8px}
.job .acts{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
.s-done{color:var(--accent)} .s-error{color:var(--danger)} .s-cancelled{color:var(--warn)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--live);
  margin-right:5px;animation:blink 1s infinite}
@keyframes blink{50%{opacity:.3}}
.spinner{display:inline-block;width:14px;height:14px;border:2px solid currentColor;border-right-color:transparent;
  border-radius:50%;animation:spin .7s linear infinite;vertical-align:-2px}
@keyframes spin{to{transform:rotate(360deg)}}
.banner{grid-column:1/-1;background:#3a1717;border:1px solid #6b2a2a;color:#ffd0d0;padding:10px 14px;border-radius:8px}
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand"><div class="logo">K</div>Kick İndirici <span class="ver">v__VERSION__</span></div>
    <div class="settings">
      <label for="outdir">Kayıt klasörü</label>
      <input type="text" id="outdir" size="34" spellcheck="false">
      <button class="btn" id="openOut" title="Klasörü aç">📂</button>
      <label for="defq">Varsayılan kalite</label>
      <select id="defq">
        <option value="best">En iyi</option><option value="1080">1080p</option>
        <option value="720">720p</option><option value="480">480p</option>
        <option value="360">360p</option><option value="worst">En düşük</option>
      </select>
    </div>
  </header>
  <div id="ffbanner" class="banner" hidden>ffmpeg bulunamadı — indirme yapılamaz. Kurmak için: <code id="ffhint">sudo dnf install ffmpeg</code></div>

  <main class="card">
    <div class="tabs" role="tablist">
      <button class="tab" role="tab" aria-selected="true" data-tab="link">Bağlantı</button>
      <button class="tab" role="tab" aria-selected="false" data-tab="channel">Kanal</button>
    </div>

    <section class="pane" id="tab-link">
      <form class="row" id="linkForm">
        <input type="text" id="url" placeholder="kick.com/kanal/videos/…  ·  /clips/clip_…  ·  …/master.m3u8  ·  kanal adı (canlı)" spellcheck="false" autocomplete="off">
        <button class="btn primary" id="fetchBtn">Getir</button>
      </form>
      <div class="hint">VOD, klip ya da canlı yayındaki kanalın adresini yapıştırın. VOD linki çalışmazsa tarayıcıdan kopyaladığınız <code>.m3u8</code> adresini de yapıştırabilirsiniz.</div>
      <div id="linkErr" class="err" hidden></div>
      <div id="infoBox"></div>
    </section>

    <section class="pane" id="tab-channel" hidden>
      <form class="row" id="chForm">
        <input type="text" id="chName" placeholder="Kanal adı (ör. xqc)" spellcheck="false" autocomplete="off">
        <button class="btn primary" id="chBtn">Listele</button>
      </form>
      <div id="chErr" class="err" hidden></div>
      <div id="chBox"></div>
    </section>
  </main>

  <aside class="card">
    <div class="head"><b>İndirmeler</b><button class="btn sm" id="clearDone">Bitenleri temizle</button></div>
    <div class="jobs" id="jobs"><div class="empty">Henüz indirme yok.</div></div>
  </aside>
</div>

<template id="tplInfo">
  <div class="info">
    <img class="thumb" alt="">
    <div>
      <span class="badge"></span>
      <div class="title"></div>
      <div class="meta"></div>
      <div class="opts">
        <div class="field"><label>Kalite</label><select class="q"></select></div>
        <div class="field vodonly"><label>Başlangıç</label><input type="text" class="start" placeholder="0:00:00"></div>
        <div class="field vodonly"><label>Bitiş</label><input type="text" class="end" placeholder="sona kadar"></div>
      </div>
      <div class="row" style="align-items:center;gap:16px;flex-wrap:wrap">
        <button class="btn primary go">İndir</button>
        <label class="check"><input type="checkbox" class="audio"> Sadece ses</label>
        <label class="check"><input type="checkbox" class="ow"> Varsa üzerine yaz</label>
      </div>
    </div>
  </div>
</template>

<script>
const TOKEN = "__TOKEN__";
const $ = (s, r=document) => r.querySelector(s);
const el = (tag, props={}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k,v] of Object.entries(props)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "text") e.textContent = v;
    else e.setAttribute(k, v);
  }
  for (const c of kids) if (c != null) e.append(c);
  return e;
};

async function call(path, body={}) {
  const r = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json","X-Token":TOKEN},
                               body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({error:"Sunucuya ulaşılamadı"}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

const fmtTime = s => { s = Math.max(0, Math.floor(s||0)); const h = Math.floor(s/3600), m = Math.floor(s%3600/60), x = s%60;
  return (h ? h + ":" + String(m).padStart(2,"0") : m) + ":" + String(x).padStart(2,"0"); };
const fmtNum = n => n >= 1e6 ? (n/1e6).toFixed(1)+" M" : n >= 1e3 ? (n/1e3).toFixed(1)+" B" : String(n);
const fmtSize = b => b > 1073741824 ? (b/1073741824).toFixed(2)+" GB" : (b/1048576).toFixed(1)+" MB";
const KIND = {vod:"VOD", clip:"KLİP", live:"CANLI"};

// ---- ayarlar
const outdir = $("#outdir"), defq = $("#defq");
outdir.value = localStorage.outdir || "";
defq.value = localStorage.defq || "best";
outdir.addEventListener("change", () => localStorage.outdir = outdir.value.trim());
defq.addEventListener("change", () => localStorage.defq = defq.value);
call("/api/config").then(c => {
  if (!outdir.value) outdir.value = c.outdir;
  $("#ffbanner").hidden = c.ffmpeg;
  if (c.ffmpeg_hint) $("#ffhint").textContent = c.ffmpeg_hint;
});
$("#openOut").onclick = () => call("/api/open", {outdir: outdir.value}).catch(e => alert(e.message));

// ---- sekmeler
function showTab(name) {
  document.querySelectorAll(".tab").forEach(t => t.setAttribute("aria-selected", t.dataset.tab === name));
  $("#tab-link").hidden = name !== "link";
  $("#tab-channel").hidden = name !== "channel";
}
document.querySelectorAll(".tab").forEach(t => t.onclick = () => showTab(t.dataset.tab));

function busy(btn, on, label) {
  btn.disabled = on;
  if (on) { btn.dataset.l = btn.textContent; btn.replaceChildren(el("span",{class:"spinner"})); }
  else btn.textContent = label || btn.dataset.l;
}
function showErr(box, msg) { box.textContent = msg || ""; box.hidden = !msg; }

// ---- indirme başlat
async function startDownload(body, btn) {
  if (btn) busy(btn, true);
  try {
    await call("/api/download", {outdir: outdir.value.trim(), quality: defq.value, ...body});
    refreshJobs();
  } catch (e) { alert(e.message); }
  finally { if (btn) busy(btn, false); }
}

// ---- bağlantı sekmesi
async function fetchInfo(url) {
  const btn = $("#fetchBtn"), box = $("#infoBox");
  showErr($("#linkErr")); box.replaceChildren();
  if (!url) return;
  busy(btn, true);
  try {
    const {media:m, variants} = await call("/api/info", {url});
    const n = $("#tplInfo").content.cloneNode(true);
    const img = $(".thumb", n);
    if (m.thumbnail) img.src = m.thumbnail; else img.style.visibility = "hidden";
    const b = $(".badge", n); b.textContent = KIND[m.kind]; b.classList.add(m.kind);
    $(".title", n).textContent = m.title;
    $(".meta", n).textContent = [m.channel, m.category, m.date,
      m.kind === "live" ? "yayında" : fmtTime(m.duration)].filter(Boolean).join(" · ");
    const q = $(".q", n);
    for (const v of variants) {
      const label = v.name === "source" ? "Kaynak" :
        v.name + (v.mbps ? `  (${v.mbps} Mbps)` : "");
      q.append(el("option", {value: v.name, text: label}));
    }
    // varsayılan kaliteye en yakın seçenek
    const want = defq.value;
    if (want === "worst") q.selectedIndex = variants.length - 1;
    else if (want !== "best") {
      const i = variants.findIndex(v => v.height && v.height <= +want);
      if (i >= 0) q.selectedIndex = i;
    }
    if (m.kind !== "vod") n.querySelectorAll(".vodonly").forEach(x => x.remove());
    const go = $(".go", n);
    if (m.kind === "live") go.textContent = "● Kaydı başlat";
    const root = n.firstElementChild;
    go.onclick = () => startDownload({
      url, quality: $(".q", root).value,
      start: $(".start", root)?.value.trim() || null,
      end: $(".end", root)?.value.trim() || null,
      audio_only: $(".audio", root).checked, overwrite: $(".ow", root).checked,
    }, go);
    box.append(n);
  } catch (e) { showErr($("#linkErr"), e.message); }
  finally { busy(btn, false, "Getir"); }
}
$("#linkForm").onsubmit = e => { e.preventDefault(); fetchInfo($("#url").value.trim()); };
$("#url").addEventListener("paste", () => setTimeout(() => fetchInfo($("#url").value.trim()), 0));

function openInLinkTab(url) { $("#url").value = url; showTab("link"); fetchInfo(url); }

// ---- kanal sekmesi
async function loadChannel(name) {
  const btn = $("#chBtn"), box = $("#chBox");
  showErr($("#chErr")); box.replaceChildren();
  if (!name) return;
  busy(btn, true);
  try {
    const d = await call("/api/channel", {channel: name});
    const c = d.channel;
    const head = el("div", {class:"chhead"},
      c.avatar ? el("img", {class:"avatar", src:c.avatar, alt:""}) : null,
      el("div", {}, el("div", {class:"title", text:c.name}),
        el("div", {class:"meta", text: fmtNum(c.followers) + " takipçi"})));
    box.append(head);
    if (c.live) {
      box.append(el("div", {class:"item"},
        el("span", {class:"badge live", text:"CANLI"}),
        el("div", {class:"main"}, el("div", {class:"t", text:c.live_title})),
        el("div", {class:"acts"},
          el("button", {class:"btn sm primary", text:"● Kaydet",
            onclick: e => startDownload({url:"https://kick.com/"+c.slug}, e.currentTarget)}))));
    }
    box.append(el("h3", {text:`VOD'lar (${d.vods.filter(v=>!v.live).length})`}));
    const list = el("div", {class:"list"});
    const vods = d.vods.filter(v => !v.live);
    if (!vods.length) list.append(el("div", {class:"empty", text:"VOD yok."}));
    for (const v of vods) {
      list.append(el("div", {class:"item"},
        el("div", {class:"main"},
          el("div", {class:"t", text:v.title, title:v.title}),
          el("div", {class:"meta", text:[v.date, fmtTime(v.duration), v.category].filter(Boolean).join(" · ")})),
        el("div", {class:"acts"},
          el("button", {class:"btn sm", text:"Ayarla", onclick: () => openInLinkTab(v.url)}),
          el("button", {class:"btn sm primary", text:"İndir",
            onclick: e => startDownload({url:v.url}, e.currentTarget)}))));
    }
    box.append(list);
    box.append(el("h3", {text:"En çok izlenen klipler"}));
    const grid = el("div", {class:"grid"});
    if (!d.clips.length) grid.append(el("div", {class:"empty", text:"Klip yok."}));
    for (const cl of d.clips) {
      grid.append(el("div", {class:"clip"},
        el("img", {class:"thumb", src:cl.thumbnail, alt:"", loading:"lazy"}),
        el("div", {class:"b"},
          el("div", {class:"t", text:cl.title, title:cl.title}),
          el("div", {class:"meta", text:`${cl.duration} sn · ${fmtNum(cl.views)} izlenme`}),
          el("div", {class:"acts"},
            el("button", {class:"btn sm", text:"Ayarla", onclick: () => openInLinkTab(cl.url)}),
            el("button", {class:"btn sm primary", text:"İndir",
              onclick: e => startDownload({url:cl.url}, e.currentTarget)})))));
    }
    box.append(grid);
  } catch (e) { showErr($("#chErr"), e.message); }
  finally { busy(btn, false, "Listele"); }
}
$("#chForm").onsubmit = e => { e.preventDefault(); loadChannel($("#chName").value.trim()); };

// ---- indirme listesi
const STATUS = {queued:"Sırada", downloading:"İndiriliyor", recording:"Kaydediliyor",
                done:"Tamamlandı", error:"Hata", cancelled:"İptal edildi"};
function renderJob(j) {
  const active = ["queued","downloading","recording"].includes(j.status);
  const pct = j.total > 0 ? Math.min(100, j.done / j.total * 100) : 0;
  const bar = el("div", {class:"bar"}, el("i"));
  if (j.status === "recording") bar.classList.add("rec","indet");
  else if (j.status === "queued" || (j.status === "downloading" && !j.total)) bar.classList.add("indet");
  else bar.firstChild.style.width = (j.status === "done" ? 100 : pct) + "%";

  let left, right = "";
  const sizeSpeed = [j.size ? fmtSize(j.size) : "", j.speed].filter(Boolean).join(" · ");
  if (j.status === "downloading") { left = j.total ? `${pct.toFixed(1)}% · ${fmtTime(j.done)} / ${fmtTime(j.total)}` : fmtTime(j.done); right = sizeSpeed; }
  else if (j.status === "recording") { left = el("span", {}, el("span",{class:"dot"}), "Kaydediliyor · " + fmtTime(j.done)); right = sizeSpeed; }
  else if (j.status === "done") { left = "Tamamlandı"; right = fmtSize(j.size); }
  else left = STATUS[j.status];

  const acts = el("div", {class:"acts"});
  if (active) acts.append(el("button", {class:"btn sm danger", text: j.status === "recording" ? "■ Durdur" : "İptal",
      onclick: () => call("/api/cancel", {id:j.id}).then(refreshJobs)}));
  if (j.status === "done") {
    acts.append(el("button", {class:"btn sm", text:"Aç", onclick: () => call("/api/open", {id:j.id, file:true}).catch(e=>alert(e.message))}));
    acts.append(el("button", {class:"btn sm", text:"Klasör", onclick: () => call("/api/open", {id:j.id}).catch(e=>alert(e.message))}));
  }
  if (!active) acts.append(el("button", {class:"btn sm", text:"Kaldır",
      onclick: () => call("/api/remove", {id:j.id}).then(refreshJobs)}));

  return el("div", {class:"job"},
    el("div", {class:"top"},
      el("span", {class:"badge " + j.kind, text: KIND[j.kind]}),
      el("div", {class:"t", text:j.title, title: j.path || j.title})),
    bar,
    el("div", {class:"st"},
      el("span", {class:"s-" + j.status}, left),
      el("span", {text: [j.audio_only ? "ses" : j.quality, right].filter(Boolean).join(" · ")})),
    j.error ? el("div", {class:"err", text:j.error}) : null,
    acts);
}
let timer;
async function refreshJobs() {
  clearTimeout(timer);
  try {
    const {jobs} = await call("/api/jobs");
    const box = $("#jobs");
    box.replaceChildren(...(jobs.length ? jobs.map(renderJob) : [el("div",{class:"empty",text:"Henüz indirme yok."})]));
    const active = jobs.some(j => ["queued","downloading","recording"].includes(j.status));
    document.title = active ? `(${jobs.filter(j=>j.status==="downloading"||j.status==="recording").length}) Kick İndirici` : "Kick İndirici";
    timer = setTimeout(refreshJobs, active ? 1000 : 4000);
  } catch { timer = setTimeout(refreshJobs, 3000); }
}
$("#clearDone").onclick = async () => {
  const {jobs} = await call("/api/jobs");
  await Promise.all(jobs.filter(j => ["done","error","cancelled"].includes(j.status))
                        .map(j => call("/api/remove", {id:j.id})));
  refreshJobs();
};
refreshJobs();
$("#url").focus();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
def main() -> None:
    k.fix_console()
    ap = argparse.ArgumentParser(description="Kick İndirici arayüzü")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="Tarayıcıyı otomatik açma")
    a = ap.parse_args()

    srv = None
    for port in range(a.port, a.port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if not srv:
        raise SystemExit("Boş port bulunamadı.")
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"Kick İndirici v{k.__version__} çalışıyor: {url}\nKapatmak için Ctrl+C")
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nKapatılıyor…")
        for j in list(JOBS.values()):
            j.cancel.set()
        time.sleep(1)


if __name__ == "__main__":
    main()
