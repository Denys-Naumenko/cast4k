"""Cast4K: локальний сервер на Mac, що віддає фільм на Android TV (Chromecast built-in)."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import media
from .philips import KEYMAP as PHILIPS_KEYS, PhilipsRemote
from .tvremote import NeedPairing, TVRemote

UI_FILE = Path(__file__).with_name("ui.html")
DEFAULT_FOLDERS = [Path.home() / "Downloads", Path.home() / "Movies", Path.home() / "Desktop"]
TOKEN_FILE = Path.home() / ".cast4k-key"
LOG_FILE = Path.home() / "Library" / "Logs" / "cast4k.log"
log = logging.getLogger("cast4k")


def load_token() -> str:
    """Ключ пульта для телефона. Зберігається, щоб закладка на телефоні жила між запусками."""
    try:
        tok = TOKEN_FILE.read_text().strip()
        if len(tok) >= 16:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(16)
    try:
        TOKEN_FILE.write_text(tok)
        TOKEN_FILE.chmod(0o600)
    except OSError:
        pass
    return tok


def local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def lan_blocked() -> bool:
    """macOS «Локальна мережа» заборонена цій програмі: будь-який вихід у LAN дає EHOSTUNREACH."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(b"", ("224.0.0.251", 5353))
        return False
    except OSError as e:
        return e.errno == 65
    finally:
        s.close()


class StreamStats:
    """Скільки даних реально забирає ТВ: поточна швидкість і пік (≈ стеля каналу Mac→ТВ)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset({})

    def reset(self, meta: dict):
        with self.lock:
            self.meta, self.total, self.peak, self.buckets, self.last = meta, 0, 0.0, {}, 0.0

    def add(self, n: int):
        now = time.time()
        sec = int(now)
        with self.lock:
            self.total += n
            self.last = now
            self.buckets[sec] = self.buckets.get(sec, 0) + n
            done = self.buckets.get(sec - 1, 0) * 8 / 1e6
            self.peak = max(self.peak, done)
            for k in [k for k in self.buckets if k < sec - 6]:
                del self.buckets[k]

    def snapshot(self) -> dict:
        sec = int(time.time())
        with self.lock:
            recent = [self.buckets.get(sec - i, 0) for i in (1, 2, 3)]
            return {**self.meta, "mbps": round(sum(recent) * 8 / 3e6, 1), "peak": round(self.peak, 1),
                    "sent_gb": round(self.total / 1e9, 2)}


class Library:
    """Відображає файли на непрозорі id, щоб сервер не віддавав довільні шляхи."""

    def __init__(self, folders: list[Path]):
        self.folders = folders
        self.files: dict[str, Path] = {}
        self.info: dict[str, media.MediaInfo] = {}
        self.lock = threading.Lock()
        # Id залежить від випадкового ключа цього запуску: знаючи шлях, id не вгадати.
        self.salt = secrets.token_bytes(16)

    def add(self, p: Path) -> str:
        p = p.expanduser().resolve()
        fid = hmac.new(self.salt, str(p).encode(), hashlib.sha256).hexdigest()[:20]
        with self.lock:
            self.files[fid] = p
        return fid

    def refresh(self) -> list[dict]:
        out = []
        for p in media.scan(self.folders):
            fid = self.add(p)
            out.append({"id": fid, "name": p.name, "folder": str(p.parent),
                        "size_gb": round(p.stat().st_size / 1e9, 1)})
        return out

    def get_info(self, fid: str) -> media.MediaInfo:
        if fid not in self.info:
            self.info[fid] = media.probe(self.files[fid])
        return self.info[fid]


class Caster:
    """Пошук ТВ і керування відтворенням через pychromecast."""

    def __init__(self):
        self.devices: dict[str, object] = {}
        self.cast = None
        self.session: dict = {}
        self.lock = threading.Lock()

    def discover(self, timeout: float = 6) -> list[dict]:
        import pychromecast
        casts, browser = pychromecast.get_chromecasts(timeout=timeout)
        # Пошук лишаємо живим: підключення до ТВ резолвить адресу через той самий zeroconf.
        old, self.browser = getattr(self, "browser", None), browser
        if old is not None and not (self.cast and self.cast.socket_client.is_connected):
            try:
                old.stop_discovery()
            except Exception:  # noqa: BLE001
                pass
        for c in casts:
            self.devices[str(c.uuid)] = c
        return [{"id": str(c.uuid), "name": c.cast_info.friendly_name, "model": c.cast_info.model_name}
                for c in casts]

    def connect(self, dev_id: str):
        if dev_id not in self.devices:  # сервер перезапускали, а телефон пам'ятає ТВ
            self.discover()
        c = self.devices[dev_id]
        if self.cast is not c:
            c.wait(timeout=15)
            self.cast = c
        return c

    def load(self, url: str, title: str, mode: str, offset: float, duration: float,
             subs_url: str | None, start_at: float = 0):
        mc = self.cast.media_controller
        if mc.status.player_state in ("PLAYING", "BUFFERING", "PAUSED"):
            # Повторне завантаження поверх активного потоку вішає приймач цього ТВ (звук без картинки,
            # вічна буферизація). Тому перед кожним новим потоком/перемоткою закриваємо приймач начисто.
            self.cast.quit_app()
            deadline = time.time() + 8
            while time.time() < deadline and self.cast.status and self.cast.status.app_id == mc.supporting_app_id:
                time.sleep(0.3)
            time.sleep(1.0)
        st0 = self.cast.status
        log.info("before load: app=%s (%s) media_state=%s", st0.display_name if st0 else None,
                 st0.app_id if st0 else None, mc.status.player_state)
        if not st0 or st0.app_id != mc.supporting_app_id:
            # На ТВ відкрито іншу програму — явно піднімаємо медіаприймач Chromecast і чекаємо його
            self.cast.start_app(mc.supporting_app_id, force_launch=True)
            deadline = time.time() + 20
            while time.time() < deadline and (not self.cast.status or self.cast.status.app_id != mc.supporting_app_id):
                time.sleep(0.3)
            st0 = self.cast.status
            log.info("after launch: app=%s (%s)", st0.display_name if st0 else None, st0.app_id if st0 else None)
            if not st0 or st0.app_id != mc.supporting_app_id:
                raise RuntimeError("ТВ не запустив приймач Chromecast (прокинь ТВ пультом і спробуй ще раз)")
        meta = {"metadataType": 1, "title": title}
        mc.play_media(url, "video/mp4", title=title, metadata=meta, stream_type="BUFFERED",
                      current_time=start_at if mode == "direct" else None,
                      subtitles=subs_url, subtitles_lang="uk", subtitle_id=1)
        mc.block_until_active(timeout=20)
        # block_until_active спрацьовує й на чужу стару сесію — чекаємо саме наш потік
        deadline = time.time() + 25
        while time.time() < deadline:
            st = mc.status
            if st.content_id == url and st.player_state in ("PLAYING", "PAUSED"):
                break
            if st.content_id == url and st.player_state == "IDLE" and st.idle_reason == "ERROR":
                raise RuntimeError("ТВ не зміг відкрити потік (перевір, що ТВ бачить Mac у мережі)")
            time.sleep(0.5)
        else:
            log.warning("load timeout: state=%s content=%s idle=%s", mc.status.player_state,
                        mc.status.content_id, mc.status.idle_reason)
            raise RuntimeError("ТВ не почав відтворення за 25 с — він не забрав потік з Mac")
        self.session["url"] = url
        if subs_url:
            time.sleep(1.0)
            try:
                mc.enable_subtitle(1)
            except Exception:
                pass
        self.session.update(mode=mode, offset=offset, duration=duration, title=title)

    def status(self) -> dict:
        if not self.cast:
            return {"connected": False}
        st = self.cast.media_controller.status
        if st.content_id != self.session.get("url"):  # на ТВ грає щось не наше
            return {"connected": True, "device": self.cast.cast_info.friendly_name, "state": "IDLE",
                    "position": 0, "duration": 0, "title": "",
                    "volume": round((self.cast.status.volume_level if self.cast.status else 0) * 100)}
        pos = (st.current_time or 0) + (self.session.get("offset", 0) if self.session.get("mode") == "live" else 0)
        return {
            "connected": True,
            "device": self.cast.cast_info.friendly_name,
            "state": st.player_state,
            "position": pos + (max(0.0, time.time() - st.last_updated.timestamp())
                               if st.player_state == "PLAYING" and st.last_updated else 0),
            "duration": self.session.get("duration") or st.duration or 0,
            "title": self.session.get("title", ""),
            "volume": round((self.cast.status.volume_level if self.cast.status else 0) * 100),
        }


class App:
    def __init__(self, folders: list[Path], port: int):
        self.lib = Library(folders)
        self.caster = Caster()
        self.remote = TVRemote()
        self.philips = PhilipsRemote()
        self.stats = StreamStats()
        self.port = port
        self.ip = local_ip()
        self.token = load_token()
        self.current: dict = {}

    def base(self) -> str:
        return f"http://{self.ip}:{self.port}"

    def tv_host(self, dev: str) -> str:
        if dev not in self.caster.devices:
            self.caster.discover()
        return self.caster.devices[dev].cast_info.host

    def phone_url(self) -> str:
        return f"{self.base()}/?k={self.token}"

    def play(self, fid: str, dev: str, start: float = 0, audio: int | None = None, sub: str | None = None):
        info = self.lib.get_info(fid)
        self.caster.connect(dev)
        direct = info.can_direct(audio) or not media.have_ffmpeg()
        nonce = int(time.time())
        aq = "" if audio is None else f"&a={audio}"
        if direct:
            url, offset = f"{self.base()}/file/{fid}?n={nonce}", 0.0
        else:
            url, offset = f"{self.base()}/live/{fid}.mp4?t={start:.2f}{aq}&n={nonce}", start
        subs_url = None
        if sub:
            subs_url = f"{self.base()}/subs/{fid}.vtt?s={quote(sub)}&t={offset:.2f}&n={nonce}"
        self.current = {"fid": fid, "dev": dev, "audio": audio, "sub": sub}
        a = info.pick_audio(audio)
        acopy = direct or (a and a.codec in media.CAST_AUDIO_COPY)
        self.stats.reset({
            "mode": "напряму" if direct else "ремукс",
            "video": f"{info.resolution} {info.video_codec.upper()}" + (f" {info.hdr}" if info.hdr else ""),
            "fps": info.fps, "file_mbps": info.bitrate,
            "audio": "" if not a else (f"{a.codec.upper()} {a.channels}ch" if acopy
                                       else f"{a.codec.upper()} → AAC {min(a.channels or 2, 6)}ch"),
        })
        args = (url, info.path.stem, "direct" if direct else "live", offset, info.duration, subs_url)
        try:
            self.caster.load(*args, start_at=start)
        except RuntimeError:
            # Приймач на ТВ іноді зависає (звук є, картинки немає, вічна буферизація) —
            # лікується лише його повним перезапуском. Робимо це один раз автоматично.
            log.warning("receiver stuck — relaunching and retrying once")
            try:
                self.caster.cast.quit_app()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(5)
            self.caster.load(*args, start_at=start)

    def control(self, action: str, value: float | None):
        c = self.caster.cast
        if not c:
            raise RuntimeError("ТВ не підключено")
        mc = c.media_controller
        if action == "pause":
            mc.pause()
        elif action == "play":
            mc.play()
        elif action == "stop":
            mc.stop()
        elif action == "quit":  # закрити приймач на ТВ повністю
            c.quit_app()
            self.caster.session.clear()
        elif action == "volume":
            c.set_volume(max(0.0, min(1.0, (value or 0) / 100)))
        elif action in ("seek", "jump"):
            st = self.caster.status()
            target = float(value or 0) if action == "seek" else st["position"] + float(value or 0)
            target = max(0.0, min(target, (st["duration"] or target + 1) - 1))
            if self.caster.session.get("mode") == "direct":
                mc.seek(target)
            else:  # live-ремукс: перезапускаємо ffmpeg з нової позиції
                cur = self.current
                self.play(cur["fid"], cur["dev"], target, cur["audio"], cur["sub"])


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if not self.path.startswith("/api/status"):
                log.info("%s %s", self.client_address[0], fmt % args)
            if os.environ.get("CAST4K_DEBUG"):
                super().log_message(fmt, *args)

        # ---------- helpers ----------
        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _is_local(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _local_only(self) -> bool:
            if not self._is_local():
                self._json({"error": "forbidden"}, 403)
                return False
            return True

        def _authed(self) -> bool:
            # Керування: з самого Mac — вільно; з телефона — лише з ключем із QR. ТВ отримує тільки медіа.
            if self._is_local():
                return True
            key = self.headers.get("X-Cast4K-Key") or ""
            if hmac.compare_digest(key.encode(), app.token.encode()):
                return True
            self._json({"error": "Потрібен ключ: відскануй QR-код зі сторінки Cast4K на Mac"}, 403)
            return False

        # ---------- routes ----------
        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self):
            self.do_GET(head=True)

        def do_GET(self, head=False):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/":
                    body = UI_FILE.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if not head:
                        self.wfile.write(body)
                elif u.path == "/api/pair":
                    if self._local_only():
                        self._json({"url": app.phone_url()})
                elif u.path == "/qr.svg":
                    if self._local_only():
                        import segno
                        buf = io.BytesIO()
                        segno.make(app.phone_url(), error="m").save(buf, kind="svg", scale=6, border=2,
                                                                    dark="#000", light="#fff")
                        self.send_response(200)
                        self.send_header("Content-Type", "image/svg+xml")
                        self.send_header("Content-Length", str(buf.tell()))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        if not head:
                            self.wfile.write(buf.getvalue())
                elif u.path == "/api/files":
                    if self._authed():
                        self._json({"files": app.lib.refresh(), "folders": [str(f) for f in app.lib.folders]})
                elif u.path == "/api/info":
                    if self._authed():
                        info = app.lib.get_info(q["id"]).to_dict()
                        p = app.lib.files[q["id"]]
                        if media.external_srt(p):
                            info["subs"].insert(0, {"index": "ext", "label": "Файл " + media.external_srt(p).name})
                        info["direct"] = app.lib.get_info(q["id"]).can_direct(None)
                        self._json(info)
                elif u.path == "/api/devices":
                    if self._authed():
                        devs = app.caster.discover()
                        hint = None
                        if not devs and lan_blocked():
                            hint = ("macOS не пускає Cast4K у локальну мережу. Відкрий Системні параметри → "
                                    "Приватність і безпека → Локальна мережа й увімкни програму, з якої запущено "
                                    "Cast4K (Terminal), потім запусти Cast4K.command ще раз.")
                        self._json({"devices": devs, "hint": hint})
                elif u.path == "/api/status":
                    if self._authed():
                        st = app.caster.status()
                        if st.get("state") not in (None, "IDLE", "UNKNOWN"):
                            st["stream"] = app.stats.snapshot()
                        dev = q.get("dev")
                        if dev and dev in app.caster.devices:
                            st["remote"] = app.remote.state(app.tv_host(dev))
                            if "philips" in (app.caster.devices[dev].cast_info.model_name or "").lower():
                                st["speakers"] = app.philips.state(app.tv_host(dev))
                        self._json(st)
                elif m := re.fullmatch(r"/file/(\w+)", u.path):
                    self._serve_file(app.lib.files[m[1]], head)
                elif m := re.fullmatch(r"/live/(\w+)\.mp4", u.path):
                    a = q.get("a")
                    self._serve_live(m[1], float(q.get("t", 0)), int(a) if a else None, head)
                elif m := re.fullmatch(r"/subs/(\w+)\.vtt", u.path):
                    self._serve_subs(m[1], q.get("s", ""), float(q.get("t", 0)), head)
                else:
                    self._json({"error": "not found"}, 404)
            except KeyError:
                self._json({"error": "unknown id"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            if not self._authed():
                return
            u = urlparse(self.path)
            try:
                b = self._body()
                if u.path == "/api/play":
                    if b.get("path"):
                        b["file"] = app.lib.add(Path(b["path"]))
                    audio = b.get("audio")
                    app.play(b["file"], b["device"], float(b.get("start") or 0),
                             int(audio) if audio not in (None, "") else None, b.get("sub") or None)
                    self._json({"ok": True})
                elif u.path == "/api/control":
                    app.control(b["action"], b.get("value"))
                    self._json({"ok": True})
                elif u.path == "/api/remote/pair":
                    app.remote.start_pairing(app.tv_host(b["device"]))
                    self._json({"ok": True})
                elif u.path == "/api/remote/code":
                    app.remote.finish_pairing(app.tv_host(b["device"]), str(b.get("code") or ""))
                    self._json({"ok": True})
                elif u.path == "/api/remote/key":
                    host = app.tv_host(b["device"])
                    if b["key"] in PHILIPS_KEYS and app.philips.paired(host):
                        app.philips.key(host, b["key"])  # гучність — рідним шляхом Philips, до колонок
                    else:
                        app.remote.key(host, b["key"])
                    self._json({"ok": True})
                elif u.path == "/api/speakers/pair":
                    app.philips.start_pairing(app.tv_host(b["device"]))
                    self._json({"ok": True})
                elif u.path == "/api/speakers/code":
                    app.philips.finish_pairing(app.tv_host(b["device"]), str(b.get("code") or ""))
                    self._json({"ok": True})
                elif u.path == "/api/speakers/volume":
                    self._json({"ok": True, "volume": app.philips.set_volume(app.tv_host(b["device"]), int(b["level"]))})
                elif u.path == "/api/add":
                    p = Path(b["path"]).expanduser()
                    if not p.is_file():
                        return self._json({"error": "файл не знайдено"}, 400)
                    if p.suffix.lower() not in media.VIDEO_EXTS:
                        return self._json({"error": "це не відеофайл"}, 400)
                    self._json({"id": app.lib.add(p), "name": p.name})
                else:
                    self._json({"error": "not found"}, 404)
            except NeedPairing as e:
                self._json({"error": str(e), "need_pairing": True}, 409)
            except Exception as e:  # noqa: BLE001 — показуємо помилку в UI
                self._json({"error": str(e) or e.__class__.__name__}, 500)

        # ---------- media ----------
        def _serve_file(self, path: Path, head: bool):
            size = path.stat().st_size
            ctype = mimetypes.guess_type(path.name)[0] or "video/mp4"
            rng = self.headers.get("Range")
            start, end = 0, size - 1
            if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):
                if m[1]:
                    start = int(m[1])
                    end = int(m[2]) if m[2] else size - 1
                else:
                    start = size - int(m[2])
                end = min(end, size - 1)
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self._cors()
            self.end_headers()
            if head:
                return
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    app.stats.add(len(chunk))
                    left -= len(chunk)

        def _serve_live(self, fid: str, start: float, audio: int | None, head: bool):
            info = app.lib.get_info(fid)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Accept-Ranges", "none")
            self._cors()
            self.end_headers()
            if head:
                self.wfile.write(b"0\r\n\r\n")
                return
            proc = subprocess.Popen(media.stream_cmd(info, start, audio), stdout=subprocess.PIPE,
                                    stderr=None if os.environ.get("CAST4K_DEBUG") else subprocess.DEVNULL)
            try:
                while chunk := proc.stdout.read(1 << 18):
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    app.stats.add(len(chunk))
                self.wfile.write(b"0\r\n\r\n")
            finally:
                proc.kill()
                proc.wait()

        def _serve_subs(self, fid: str, sel: str, start: float, head: bool):
            path = app.lib.files[fid]
            if sel == "ext":
                data = media.external_vtt(media.external_srt(path), start)
            else:
                data = media.subtitles_vtt(app.lib.get_info(fid), int(sel), start)
            self.send_response(200)
            self.send_header("Content-Type", "text/vtt; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            if not head:
                self.wfile.write(data)

    return H


def main():
    ap = argparse.ArgumentParser(description="Cast4K — фільми з Mac на телевізор у 4K")
    ap.add_argument("--port", type=int, default=int(os.environ.get("CAST4K_PORT", 8765)))
    ap.add_argument("--folder", action="append", type=Path, help="папка з фільмами (можна кілька)")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=LOG_FILE, filemode="w", level=logging.INFO,
                            format="%(asctime)s %(name)s %(levelname)s %(message)s")
    except OSError:
        pass
    folders = args.folder or DEFAULT_FOLDERS
    app = App(folders, args.port)
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(app))
    srv.daemon_threads = True
    ui = f"http://localhost:{args.port}/"
    print(f"Cast4K працює: {ui}  (IP для ТВ: {app.ip})")
    print(f"\n📱 Пульт на телефоні (та сама Wi-Fi) — відскануй QR або відкрий:\n   {app.phone_url()}\n")
    try:
        import segno
        segno.make(app.phone_url(), error="m").terminal(compact=True, border=1)
    except Exception:  # noqa: BLE001 — QR лише зручність
        pass
    if not media.have_ffmpeg():
        print("⚠️  ffmpeg не знайдено — MKV/DTS не гратимуть. Встанови: brew install ffmpeg")
    if not args.no_browser:
        threading.Timer(0.7, lambda: webbrowser.open(ui)).start()
    def ticker():  # аналітика потоку в терміналі, поки ТВ щось тягне
        while True:
            time.sleep(5)
            if time.time() - app.stats.last < 6:
                x = app.stats.snapshot()
                line = (f"📊 {x.get('video', '')} · {x.get('fps', 0):g} fps · {x.get('audio', '')} · {x.get('mode', '')} · "
                        f"зараз {x['mbps']} Мбіт/с · пік {x['peak']} · файл ~{x.get('file_mbps', 0)} · "
                        f"передано {x['sent_gb']} ГБ")
                print(line)
                log.info(line)

    threading.Thread(target=ticker, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nБувай!")


if __name__ == "__main__":
    main()
