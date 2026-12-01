#!/usr/bin/env python3
"""kick_dl — Kick.com VOD, klip ve canlı yayın indirici.

Gereksinimler: Python 3.8+, ffmpeg (PATH'te). Ek Python paketi gerekmez.

Örnekler:
  kick_dl.py https://kick.com/kanal/videos/<uuid>
  kick_dl.py "https://.../master.m3u8"              # tarayıcıdan kopyalanan oynatma adresi
  kick_dl.py https://kick.com/kanal/clips/clip_XXXX
  kick_dl.py https://kick.com/kanal?clip=clip_XXXX
  kick_dl.py https://kick.com/kanal                 # canlıysa kaydeder (Ctrl+C ile durdur)
  kick_dl.py URL -q 720p60 -o ~/Videolar
  kick_dl.py URL --start 1:00:00 --end 1:15:30      # sadece bir bölüm
  kick_dl.py URL -F                                 # kaliteleri listele
  kick_dl.py --list kanal                           # kanalın VOD'larını listele
  kick_dl.py --clips kanal                          # kanalın kliplerini listele
"""
from __future__ import annotations

import argparse
import bisect
import collections
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

__version__ = "1.4"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
API = "https://kick.com/api"
IS_WIN = os.name == "nt"

UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CLIP_RE = r"clip_[0-9A-Za-z]+"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class HTTPFail(SystemExit):
    """HTTP hatası; SystemExit olduğu için eski davranış korunur, ama .status okunabilir."""

    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


def http_get(url: str, accept: str = "application/json", retries: int = 3) -> bytes:
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://kick.com/",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                raise HTTPFail(f"Bulunamadı (404): {url}", 404)
            if e.code in (403, 429, 503) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            break
        except urllib.error.URLError as e:
            last = e
            time.sleep(2 * (attempt + 1))
    hint = ""
    if isinstance(last, urllib.error.HTTPError) and last.code == 403:
        hint = ("\nKick (Cloudflare) isteği engelledi. Birkaç dakika sonra tekrar deneyin "
                "veya farklı bir ağdan deneyin.")
    status = last.code if isinstance(last, urllib.error.HTTPError) else None
    raise HTTPFail(f"İstek başarısız: {url}\n  {last}{hint}", status)


def api(path: str) -> dict | list:
    return json.loads(http_get(f"{API}{path}"))


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class Media:
    kind: str            # "vod" | "clip" | "live"
    channel: str
    title: str
    date: str            # YYYY-MM-DD
    m3u8: str
    duration: float      # saniye; canlı için 0
    ident: str
    thumbnail: str = ""
    category: str = ""


@dataclass
class Variant:
    name: str
    url: str
    height: int
    fps: float
    bandwidth: int


def resolve(target: str) -> Media:
    """URL'yi (veya çıplak uuid / clip id / kanal adını) Media nesnesine çevirir."""
    t = target.strip()
    if re.match(r"https?://", t, re.I) and ".m3u8" in t.lower():
        return resolve_m3u8(t)
    m = re.search(CLIP_RE, t)
    if m:
        return resolve_clip(m.group(0))
    m = re.search(UUID_RE, t)
    if m:
        return resolve_vod(m.group(0))

    u = urllib.parse.urlparse(t if "://" in t else f"https://kick.com/{t}")
    parts = [p for p in u.path.split("/") if p]
    if not parts:
        raise SystemExit(f"Tanınmayan adres: {target}")
    return resolve_live(parts[0])


def _thumb(t) -> str:
    if isinstance(t, dict):
        return t.get("src") or t.get("url") or ""
    return t or ""


def _category(cats) -> str:
    if isinstance(cats, list) and cats:
        return cats[0].get("name") or ""
    return ""


VOD_405_HELP = (
    "Kick, VOD bilgisini veren eski API adresini kapattı (HTTP 405). Bu yüzden VOD sayfa "
    "linkinden oynatma adresi şu an alınamıyor.\n"
    "Geçici çözüm: VOD'u tarayıcıda açıp oynatın, F12 → Network (Ağ) sekmesinde filtreye "
    "m3u8 yazın, 'master.m3u8' (ya da ilk .m3u8) satırına sağ tıklayıp Copy → Copy URL "
    "deyin ve o adresi buraya yapıştırın."
)


def resolve_vod(uuid: str) -> Media:
    try:
        d = api(f"/v1/video/{uuid}")
    except HTTPFail as e:
        if e.status == 405:
            raise SystemExit(VOD_405_HELP) from None
        raise
    ls = d.get("livestream") or {}
    src = d.get("source") or ls.get("source")
    if not src:
        raise SystemExit("Bu VOD için oynatma adresi bulunamadı (özel/silinmiş olabilir).")
    ch = (ls.get("channel") or {}).get("slug") or "kick"
    return Media(
        kind="vod",
        channel=ch,
        title=ls.get("session_title") or uuid,
        date=(ls.get("start_time") or d.get("created_at") or "")[:10],
        m3u8=src,
        duration=(ls.get("duration") or 0) / 1000.0,
        ident=uuid,
        thumbnail=_thumb(ls.get("thumbnail")),
        category=_category(ls.get("categories")),
    )


def playlist_duration(url: str) -> float:
    """Medya listesindeki #EXTINF sürelerini toplar (master verilirse en iyi kaliteye iner)."""
    text = http_get(url, accept="*/*").decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" in text:
        vs = variants(url, text)
        if not vs or vs[0].url == url:
            return 0.0
        text = http_get(vs[0].url, accept="*/*").decode("utf-8", "replace")
    return sum(float(x) for x in re.findall(r"#EXTINF:\s*([\d.]+)", text))


@dataclass
class Segment:
    url: str
    dur: float


def media_playlist(url: str) -> tuple[list[Segment], bool]:
    """Medya listesindeki parçalar ve bunları kendimiz indirip indiremeyeceğimiz.

    Düz .ts parçalı, bitmiş (#EXT-X-ENDLIST) listeleri kendimiz indiriyoruz. Şifreli,
    fMP4 (#EXT-X-MAP) ya da byte-range kullanan listeleri ffmpeg'in HLS okuyucusuna
    bırakıyoruz.
    """
    text = http_get(url, accept="*/*").decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" in text:
        return [], False
    segs: list[Segment] = []
    ok = "#EXT-X-ENDLIST" in text
    dur = 0.0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            m = re.match(r"#EXTINF:\s*([\d.]+)", line)
            dur = float(m.group(1)) if m else 0.0
        elif line.startswith("#EXT-X-KEY"):
            if "METHOD=NONE" not in line:
                ok = False
        elif line.startswith(("#EXT-X-MAP", "#EXT-X-BYTERANGE")):
            ok = False
        elif not line.startswith("#"):
            segs.append(Segment(urllib.parse.urljoin(url, line), dur))
            dur = 0.0
    return segs, ok and bool(segs)


class Cancelled(Exception):
    pass


def fetch_segment(url: str, stop: threading.Event, tries: int = 6) -> bytes:
    """Bir parçayı indirir; geçici hatalarda artan beklemeyle tekrar dener."""
    delay, last = 1.0, None
    for attempt in range(tries):
        if stop.is_set():
            raise Cancelled()
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": "*/*", "Referer": "https://kick.com/"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 403, 404, 410) and attempt >= 2:
                break
        except OSError as e:            # URLError, zaman aşımı, bağlantı koptu…
            last = e
        if stop.wait(delay):
            raise Cancelled()
        delay = min(delay * 2, 15)
    hint = ""
    if isinstance(last, urllib.error.HTTPError) and last.code in (401, 403, 410):
        hint = "\n  Bağlantının süresi dolmuş olabilir; .m3u8 adresini tarayıcıdan yeniden kopyalayın."
    raise SystemExit(f"Parça indirilemedi: {url}\n  {last}{hint}")


class SegmentProgress:
    """ffmpeg'in her parça için yazdığı "Opening '…' for reading" satırlarını sayar.

    ffmpeg'in kendi zaman bilgisi (out_time) reklam eklenmiş / zaman damgası atlayan
    akışlarda takılabiliyor; parça sayısı ise her durumda ilerler.
    """
    OPEN_RE = re.compile(r"Opening '([^']+)' for reading")

    def __init__(self, durations: list[float]):
        self.starts = [0.0]
        for d in durations:
            self.starts.append(self.starts[-1] + d)
        self.opened = 0

    def feed(self, line: str) -> None:
        m = self.OPEN_RE.search(line)
        if m and not urllib.parse.urlparse(m.group(1)).path.lower().endswith(".m3u8"):
            self.opened += 1

    def done(self) -> float | None:
        if not self.opened or len(self.starts) < 2:
            return None
        return self.starts[min(self.opened - 1, len(self.starts) - 2)]


def resolve_m3u8(url: str) -> Media:
    """Tarayıcıdan kopyalanmış doğrudan .m3u8 adresi."""
    path = urllib.parse.urlparse(url).path
    # Kick'in yeni adreslerinde VOD uuid'si yolda geçiyor (…/kick-vod/<uuid>/…); oturum
    # kısmı her seferinde değiştiği için dosya adını uuid'den türetelim.
    m = re.search(UUID_RE, path, re.I)
    ident = m.group(0)[:8].lower() if m else hashlib.sha1(path.encode()).hexdigest()[:8]
    m = re.search(r"/(20\d\d)/(\d\d)/(\d\d)/", path)  # IVS kayıt yolları tarih içerir
    date = "-".join(m.groups()) if m else time.strftime("%Y-%m-%d")
    try:
        duration = playlist_duration(url)
    except SystemExit:
        duration = 0.0
    return Media(kind="vod", channel="kick", title=f"VOD {ident}", date=date,
                 m3u8=url, duration=duration, ident=ident)


def resolve_clip(clip_id: str) -> Media:
    c = api(f"/v2/clips/{clip_id}").get("clip") or {}
    src = c.get("video_url") or c.get("clip_url")
    if not src:
        raise SystemExit("Klip bulunamadı.")
    ch = (c.get("channel") or {}).get("slug") or str(c.get("channel_id", "kick"))
    return Media(
        kind="clip",
        channel=ch,
        title=c.get("title") or clip_id,
        date=(c.get("created_at") or "")[:10],
        m3u8=src,
        duration=float(c.get("duration") or 0),
        ident=clip_id,
        thumbnail=c.get("thumbnail_url") or "",
        category=(c.get("category") or {}).get("name") or "",
    )


def resolve_live(channel: str) -> Media:
    d = api(f"/v2/channels/{channel}")
    ls = d.get("livestream")
    if not ls or not ls.get("is_live") or not d.get("playback_url"):
        raise SystemExit(f"'{channel}' şu anda canlı değil. VOD'lar için: --list {channel}")
    return Media(
        kind="live",
        channel=d.get("slug") or channel,
        title=ls.get("session_title") or "canli",
        date=time.strftime("%Y-%m-%d_%H%M"),
        m3u8=d["playback_url"],
        duration=0,
        ident=channel,
        thumbnail=_thumb(ls.get("thumbnail")),
        category=_category(ls.get("categories")),
    )


# --------------------------------------------------------------------------- #
# HLS
# --------------------------------------------------------------------------- #
def variants(master_url: str, text: str | None = None) -> list[Variant]:
    if text is None:
        text = http_get(master_url, accept="*/*").decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" not in text:
        # Zaten tek kaliteli medya listesi (klipler böyle)
        return [Variant("source", master_url, 0, 0, 0)]
    out: list[Variant] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        attrs = dict(re.findall(r'([A-Z\-]+)=("[^"]*"|[^,]*)', line))
        attrs = {k: v.strip('"') for k, v in attrs.items()}
        uri = next((l for l in lines[i + 1:] if l and not l.startswith("#")), None)
        if not uri:
            continue
        res = attrs.get("RESOLUTION", "0x0")
        h = int(res.split("x")[-1]) if "x" in res else 0
        fps = float(attrs.get("FRAME-RATE", 0) or 0)
        name = attrs.get("VIDEO") or ""
        if not name or name == "chunked":     # canlı yayında kaynak kalite "chunked" diye gelir
            name = f"{h}p{round(fps) if fps > 30 else ''}" if h else "audio"
        out.append(Variant(name, urllib.parse.urljoin(master_url, uri), h,
                           fps, int(attrs.get("BANDWIDTH", 0) or 0)))
    out.sort(key=lambda v: (v.height, v.fps, v.bandwidth), reverse=True)
    return out


def pick(vs: list[Variant], quality: str) -> Variant:
    q = quality.lower()
    if len(vs) == 1:          # tek kalite (klipler): ne istenirse istensin onu al
        return vs[0]
    if q == "best":
        return vs[0]
    if q == "worst":
        return vs[-1]
    for v in vs:
        if v.name.lower() == q:
            return v
    # "720" / "720p" gibi gevşek eşleşme: o yükseklikteki en iyi
    m = re.match(r"(\d+)", q)
    if m:
        h = int(m.group(1))
        same = [v for v in vs if v.height == h]
        if same:
            return same[0]
        lower = [v for v in vs if 0 < v.height <= h]
        if lower:
            print(f"! {quality} yok, {lower[0].name} seçildi.", file=sys.stderr)
            return lower[0]
    names = ", ".join(v.name for v in vs)
    raise SystemExit(f"Kalite '{quality}' bulunamadı. Mevcut: {names}")


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #
_HLS_OPTS: list[str] | None = None


def hls_input_opts() -> list[str]:
    """Kurulu ffmpeg'in HLS demuxer'ına göre eklenecek giriş seçenekleri.

    Yeni ffmpeg sürümleri, adresi tanıdık bir uzantıyla (.ts, .mp4…) bitmeyen HLS
    parçalarını reddediyor ("is not in allowed_segment_extensions"). Kick'in yeni VOD
    parçaları ise uzantısız (…/segment/…/0/0). Eski sürümlerde bu seçenekler yok ve
    bilinmeyen seçenek ffmpeg'i durdurur; bu yüzden önce destekleniyor mu bakıyoruz.
    """
    global _HLS_OPTS
    if _HLS_OPTS is None:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-h", "demuxer=hls"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20)
            help_text = r.stdout + r.stderr
        except (OSError, subprocess.SubprocessError):
            help_text = ""
        _HLS_OPTS = hls_opts_from_help(help_text)
    return list(_HLS_OPTS)


def hls_opts_from_help(help_text: str) -> list[str]:
    if re.search(r"^\s*-extension_picky\b", help_text, re.M):
        return ["-extension_picky", "0"]            # kontrolü tamamen kapatır
    if re.search(r"^\s*-allowed_segment_extensions\b", help_text, re.M):
        return ["-allowed_segment_extensions", "ALL"]
    return []                                       # eski ffmpeg: kontrol zaten yok


def ffmpeg_hint() -> str:
    if IS_WIN:
        return "winget install Gyan.FFmpeg  (kurduktan sonra terminali kapatıp yeniden açın)"
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    return "sudo dnf install ffmpeg  (veya sudo apt install ffmpeg)"


def parse_time(s: str | None) -> float | None:
    if not s:
        return None
    parts = [float(p) for p in s.split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def safe_name(s: str, limit: int = 120) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:limit].rstrip(" .") or "video"


def output_path(media: Media, out: str | None, ext: str) -> str:
    base = safe_name(f"{media.channel} - {media.date} - {media.title}")
    if out and (out.endswith(os.sep) or os.path.isdir(out)):
        os.makedirs(out, exist_ok=True)
        path = os.path.join(out, f"{base}.{ext}")
    elif out:
        path = out if os.path.splitext(out)[1] else f"{out}.{ext}"
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    else:
        path = f"{base}.{ext}"
    return os.path.expanduser(path)


def fmt_size(n: int) -> str:
    return f"{n / 1073741824:.2f} GB" if n >= 1073741824 else f"{n / 1048576:.1f} MB"


def progress_bar(done: float, total: float, speed: str, size: int = 0, width: int = 30) -> str:
    sz = fmt_size(size) if size else ""
    if total > 0:
        frac = min(done / total, 1.0)
        fill = int(frac * width)
        return (f"\r[{'#' * fill}{'.' * (width - fill)}] {frac * 100:5.1f}% "
                f"{fmt_time(done)}/{fmt_time(total)} {sz:>9} {speed:>10}")
    return f"\r● {fmt_time(done)} {sz:>9} {speed:>10}"


# --------------------------------------------------------------------------- #
# İndirme
# --------------------------------------------------------------------------- #
def download(media: Media, quality: str, out: str | None, start: float | None,
             end: float | None, overwrite: bool, audio_only: bool,
             on_progress=None, cancel=None, on_start=None) -> str:
    """on_progress(done_sec, total_sec, speed, size_bytes): ilerleme bildirimi
    (verilmezse terminale çizer).
    cancel: threading.Event; set edilince indirme durur (canlı yayında kayıt kapatılır).
    on_start(path, variant_name): dosya yolu belli olunca çağrılır."""
    if not shutil.which("ffmpeg"):
        raise SystemExit(f"ffmpeg bulunamadı. Kurun: {ffmpeg_hint()}")

    v = pick(variants(media.m3u8), quality)
    live = media.kind == "live"
    ext = "m4a" if audio_only else ("ts" if live else "mp4")
    path = output_path(media, out, ext)
    if on_start:
        on_start(path, v.name)

    if os.path.exists(path) and not overwrite:
        print(f"✓ Zaten var, atlanıyor: {path}  (üzerine yazmak için --overwrite)")
        return path

    # Seçilen kalitenin parça listesi: hem toplam süre hem parça sayarak ilerleme için
    segs: list[Segment] = []
    pipe_ok = False
    if not live and ".m3u8" in urllib.parse.urlparse(v.url).path.lower():
        try:
            segs, pipe_ok = media_playlist(v.url)
        except SystemExit:
            segs = []
    seg_durs = [x.dur for x in segs]

    print(f"→ {media.kind.upper()} | {media.channel} | {media.title[:70]}")
    print(f"  Kalite: {v.name}  →  {path}")

    if pipe_ok:
        return _download_pipe(segs, path, start, end, audio_only, on_progress, cancel)

    full = media.duration or sum(seg_durs)
    total = full
    if start is not None or end is not None:
        s = start or 0.0
        e = end if end is not None else full
        total = max(e - s, 0) if e else 0
    # -ss ile ortadan başlanınca hangi parçadan başladığını bilemeyiz; o durumda sayma
    seg = SegmentProgress(seg_durs) if seg_durs and not start else None

    # "info" seviyesi: ffmpeg her parçayı açarken log yazsın (ilerleme için).
    # "level+" her satıra [error]/[info] etiketi ekler; hataları buradan ayıklıyoruz.
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "level+info"]
    if not IS_WIN:
        cmd += ["-nostdin"]          # Windows'ta stdin'den "q" ile durduracağız
    cmd += ["-user_agent", UA, "-headers", "Referer: https://kick.com/\r\n",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
    if start:
        cmd += ["-ss", str(start)]
    if ".m3u8" in urllib.parse.urlparse(v.url).path.lower():
        cmd += hls_input_opts()
    cmd += ["-i", v.url]
    if end is not None:
        cmd += ["-t", str(end - (start or 0))]
    if audio_only:
        cmd += ["-vn", "-c:a", "copy"]
    else:
        cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
    if not live:
        cmd += ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"]
    root, dot_ext = os.path.splitext(path)
    part = f"{root}.part{dot_ext}"          # ffmpeg formatı uzantıdan anlasın
    cmd += ["-progress", "pipe:1", "-nostats", "-y", part]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if IS_WIN else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    # stderr'i ayrı okuyalım (dolarsa ffmpeg takılır): parçaları say, hataları topla
    err_lines: list[str] = []
    tail: collections.deque[str] = collections.deque(maxlen=20)

    def read_stderr() -> None:
        assert proc.stderr
        for line in proc.stderr:
            if seg:
                seg.feed(line)
            tail.append(line.rstrip())
            if re.search(r"\[(error|fatal|panic)\] ", line):
                err_lines.append(re.sub(r"\[(error|fatal|panic)\] ", "", line.rstrip()))

    err_thread = threading.Thread(target=read_stderr, daemon=True)
    err_thread.start()
    interrupted = False
    # İlerleme: ffmpeg'in -progress çıktısı gelmese bile çalışsın diye boyutu diskteki
    # yarım dosyadan, hızı boyut artışından, konumu sayılan parçalardan hesaplıyoruz.
    st = {"time": 0.0, "size": 0, "rate": 0.0, "sample": (time.time(), 0), "stop": False}
    lock = threading.Lock()

    def report(final: bool = False) -> None:
        with lock:
            if st["stop"]:
                return
            try:
                disk = os.path.getsize(part)
            except OSError:
                disk = 0
            size = max(st["size"], disk)
            now = time.time()
            t0, s0 = st["sample"]
            if now - t0 >= 1.0:
                st["rate"] = max(0.0, (size - s0) / (now - t0))
                st["sample"] = (now, size)
            seg_done = seg.done() if seg else None
            done = seg_done if seg_done is not None else st["time"]
            if final:
                done, st["stop"] = total, True
            speed = f"{st['rate'] / 1048576:.1f} MB/s" if st["rate"] else ""
            if on_progress:
                on_progress(done, total, speed, size)
            else:
                sys.stdout.write(progress_bar(done, total, speed, size))
                sys.stdout.flush()

    def ticker() -> None:
        while proc.poll() is None:
            report()
            time.sleep(1)

    threading.Thread(target=ticker, daemon=True).start()

    def stop_ffmpeg() -> None:
        if proc.poll() is not None:
            return
        try:
            if IS_WIN:
                # Windows'ta Popen.send_signal(SIGINT) desteklenmez (ValueError).
                # ffmpeg'e "q" göndermek dosyayı düzgün kapatır.
                proc.stdin.write("q")
                proc.stdin.flush()
            else:
                proc.send_signal(signal.SIGINT)   # ffmpeg dosyayı düzgün kapatsın
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    if cancel is not None:
        def watch() -> None:
            while proc.poll() is None:
                if cancel.wait(0.5):
                    stop_ffmpeg()
                    return
        threading.Thread(target=watch, daemon=True).start()

    try:
        assert proc.stdout
        for line in proc.stdout:
            k, _, val = line.strip().partition("=")
            if k == "out_time_us" and val.isdigit():
                st["time"] = int(val) / 1e6
            elif k == "total_size" and val.isdigit():
                st["size"] = int(val)
            elif k == "progress":
                report()
        proc.wait()
        if proc.returncode == 0 and total and not live and not (cancel and cancel.is_set()):
            report(final=True)     # parça sayımı son parçanın başında kalır; bitince %100
    except KeyboardInterrupt:
        interrupted = True
        stop_ffmpeg()
    if cancel is not None and cancel.is_set():
        interrupted = True
    if not on_progress:
        print()

    err_thread.join(timeout=5)
    err = "\n".join(err_lines[-15:]) or "\n".join(tail)
    if interrupted and not live:
        if os.path.exists(part):
            os.remove(part)
        raise SystemExit("İptal edildi.")
    if proc.returncode != 0 and not (interrupted and live):
        hint = ""
        if "allowed_segment_extensions" in err or "mismatches allowed extensions" in err:
            hint = ("\n\nKurulu ffmpeg sürümü uzantısız HLS parçalarını açmayı reddediyor. "
                    "ffmpeg'i güncelleyin" + (" (winget upgrade Gyan.FFmpeg)" if IS_WIN else "")
                    + " ve tekrar deneyin.")
        raise SystemExit(f"✗ ffmpeg hata verdi ({proc.returncode}):\n{err.strip()[-1500:]}{hint}")

    if os.path.exists(part):
        os.replace(part, path)
    size = os.path.getsize(path) / 1024 / 1024 if os.path.exists(path) else 0
    print(f"✓ Bitti: {path}  ({size:.1f} MB)")
    if live:
        print("  İpucu: MP4'e çevirmek için:  ffmpeg -i "
              f"\"{path}\" -c copy \"{os.path.splitext(path)[0]}.mp4\"")
    return path


def _download_pipe(segs: list[Segment], path: str, start: float | None,
                   end: float | None, audio_only: bool, on_progress, cancel,
                   workers: int = 4, window: int = 8) -> str:
    """VOD'u parça parça kendimiz indirir, ffmpeg'e stdin'den verir (o sadece MP4'e çevirir).

    Neden: ffmpeg'in HLS okuyucusu -ss ile ileri sarınca MPEG-TS zaman damgasının
    ~26,5 saatte bir başa sarmasını hesaba katmıyor; uzun VOD'larda hedefi hiç bulamayıp
    tüm videoyu boşuna okuyor. Burada başlangıç parçasını listeden biz seçiyoruz.
    """
    starts = [0.0]
    for x in segs:
        starts.append(starts[-1] + x.dur)
    full = starts[-1]
    s = max(start or 0.0, 0.0)
    e = min(end, full) if end is not None else full
    if s >= full:
        raise SystemExit(f"Başlangıç zamanı videonun süresinden ({fmt_time(full)}) büyük.")
    i0 = max(bisect.bisect_right(starts, s) - 1, 0)          # s'yi içeren parça
    i1 = max(bisect.bisect_left(starts, e) - 1, i0)          # e'den önce başlayan son parça
    sel = segs[i0:i1 + 1]
    offset = s - starts[i0]                                  # ilk parçanın içinden kesilecek
    total = e - s
    trimmed = start is not None or end is not None

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "mpegts", "-i", "pipe:0"]
    if offset > 0.05:
        cmd += ["-ss", f"{offset:.3f}"]
    if trimmed:
        cmd += ["-t", f"{total:.3f}"]
    if audio_only:
        cmd += ["-vn", "-c:a", "copy"]
    else:
        cmd += ["-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy"]
    cmd += ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"]
    root, dot_ext = os.path.splitext(path)
    part = f"{root}.part{dot_ext}"
    cmd += ["-y", part]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    err_buf: list[bytes] = []
    err_thread = threading.Thread(target=lambda: err_buf.append(proc.stderr.read()),
                                  daemon=True)
    err_thread.start()

    stop = threading.Event()
    st = {"bytes": 0, "fed": 0.0, "rate": 0.0, "sample": (time.time(), 0), "stop": False}
    lock = threading.Lock()

    def report(final: bool = False) -> None:
        with lock:
            if st["stop"]:
                return
            now = time.time()
            t0, b0 = st["sample"]
            if now - t0 >= 1.0:
                st["rate"] = max(0.0, (st["bytes"] - b0) / (now - t0))
                st["sample"] = (now, st["bytes"])
            done = min(max(st["fed"] - offset, 0.0), total)
            if final:
                done, st["stop"] = total, True
            speed = f"{st['rate'] / 1048576:.1f} MB/s" if st["rate"] else ""
            if on_progress:
                on_progress(done, total, speed, st["bytes"])
            else:
                sys.stdout.write(progress_bar(done, total, speed, st["bytes"]))
                sys.stdout.flush()

    def ticker() -> None:
        while not stop.is_set() and proc.poll() is None:
            report()
            stop.wait(1)

    threading.Thread(target=ticker, daemon=True).start()

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    pending: collections.deque = collections.deque()
    it = iter(sel)

    def submit_next() -> None:
        x = next(it, None)
        if x is not None:
            pending.append((x, ex.submit(fetch_segment, x.url, stop)))

    def abort() -> None:
        stop.set()
        for _, f in pending:
            f.cancel()
        ex.shutdown(wait=False)
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass

    try:
        for _ in range(window):
            submit_next()
        while pending:
            x, fut = pending.popleft()
            while True:                      # iptali yarım saniyede bir kontrol et
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                try:
                    data = fut.result(timeout=0.5)
                    break
                except concurrent.futures.TimeoutError:
                    continue
            submit_next()
            try:
                proc.stdin.write(data)
            except OSError:                  # ffmpeg kapandı (-t doldu ya da hata verdi)
                break
            st["bytes"] += len(data)
            st["fed"] += x.dur
            report()
        stop.set()
        ex.shutdown(wait=False)
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.wait()
    except (Cancelled, KeyboardInterrupt):
        abort()
        if not on_progress:
            print()
        raise SystemExit("İptal edildi.") from None
    except BaseException:
        abort()
        if not on_progress:
            print()
        raise

    err_thread.join(timeout=5)
    err = b"".join(err_buf).decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        if not on_progress:
            print()
        if os.path.exists(part):
            os.remove(part)
        raise SystemExit(f"✗ ffmpeg hata verdi ({proc.returncode}):\n{err[-1500:]}")
    report(final=True)
    if not on_progress:
        print()
    os.replace(part, path)
    size = os.path.getsize(path) / 1024 / 1024 if os.path.exists(path) else 0
    print(f"✓ Bitti: {path}  ({size:.1f} MB)")
    return path


# --------------------------------------------------------------------------- #
# Listeleme
# --------------------------------------------------------------------------- #
def list_vods(channel: str) -> None:
    vids = api(f"/v2/channels/{channel}/videos")
    if not vids:
        print("VOD yok.")
        return
    for v in vids:
        vid = v.get("video") or {}
        uuid = vid.get("uuid")
        if not uuid:
            continue
        dur = fmt_time((v.get("duration") or 0) / 1000)
        live = " [CANLI]" if v.get("is_live") else ""
        print(f"{(v.get('start_time') or '')[:16]}  {dur:>8}{live}  "
              f"{safe_name(v.get('session_title') or '', 60)}")
        print(f"    https://kick.com/{channel}/videos/{uuid}")


def list_clips(channel: str, limit: int) -> None:
    cursor, n = None, 0
    while n < limit:
        q = "?sort=view&time=all" + (f"&cursor={cursor}" if cursor else "")
        d = api(f"/v2/channels/{channel}/clips{q}")
        for c in d.get("clips") or []:
            print(f"{(c.get('created_at') or '')[:10]}  {c.get('duration', 0):>3}s  "
                  f"{c.get('views', 0):>8} izlenme  {safe_name(c.get('title') or '', 50)}")
            print(f"    https://kick.com/{channel}/clips/{c['id']}")
            n += 1
            if n >= limit:
                return
        cursor = d.get("nextCursor")
        if not cursor:
            return


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def fix_console() -> None:
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(errors="replace")
        except Exception:
            pass


def main() -> None:
    fix_console()
    p = argparse.ArgumentParser(
        prog="kick_dl",
        description="Kick.com VOD / klip / canlı yayın indirici",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Örnekler:", 1)[1] if __doc__ else None,
    )
    p.add_argument("urls", nargs="*", help="Video, klip veya kanal adresi")
    p.add_argument("-q", "--quality", default="best",
                   help="best, worst, 1080p60, 720p60, 480p, 360p, 160p… (vars: best)")
    p.add_argument("-o", "--output", help="Çıktı klasörü (sonu / ile) veya dosya adı")
    p.add_argument("-F", "--list-formats", action="store_true", help="Kaliteleri listele")
    p.add_argument("--start", help="Başlangıç zamanı (ör. 1:23:45)")
    p.add_argument("--end", help="Bitiş zamanı (ör. 1:30:00)")
    p.add_argument("--audio-only", action="store_true", help="Sadece ses (.m4a)")
    p.add_argument("--overwrite", action="store_true", help="Var olan dosyanın üzerine yaz")
    p.add_argument("--list", metavar="KANAL", help="Kanalın VOD'larını listele")
    p.add_argument("--clips", metavar="KANAL", help="Kanalın kliplerini listele")
    p.add_argument("--limit", type=int, default=20, help="--clips için en fazla kaç tane")
    a = p.parse_args()

    if a.list:
        list_vods(a.list)
    if a.clips:
        list_clips(a.clips, a.limit)
    if not a.urls:
        if not (a.list or a.clips):
            p.print_help()
        return

    start, end = parse_time(a.start), parse_time(a.end)
    if start is not None and end is not None and end <= start:
        raise SystemExit("--end, --start'tan büyük olmalı.")

    failed = 0
    for url in a.urls:
        try:
            media = resolve(url)
            if a.list_formats:
                print(f"{media.channel} — {media.title[:70]}")
                for v in variants(media.m3u8):
                    res = f"{v.height}p" if v.height else "-"
                    print(f"  {v.name:<10} {res:>6} {v.fps:>5.0f}fps "
                          f"{v.bandwidth / 1e6:6.2f} Mbps")
                continue
            download(media, a.quality, a.output, start, end, a.overwrite, a.audio_only)
        except SystemExit as e:
            if len(a.urls) == 1:
                raise
            print(f"✗ {url}: {e}", file=sys.stderr)
            failed += 1
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nİptal edildi.")
        sys.exit(130)
