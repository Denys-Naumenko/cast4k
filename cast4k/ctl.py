"""Керування запущеним Cast4K одним рядком (для термінала та асистентів).

    python -m cast4k.ctl play spider --at 40m      # знайти фільм за словами в назві й увімкнути з 40-ї хвилини
    python -m cast4k.ctl pause | resume | stop | status | link
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = "http://localhost:8765"
ROOT = Path(__file__).resolve().parent.parent


def api(path: str, body: dict | None = None, timeout: float = 90) -> dict:
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit("Помилка: " + json.load(e).get("error", str(e))) from None


def ensure_server():
    try:
        api("/api/pair", timeout=2)
        return
    except SystemExit:
        raise
    except OSError:
        pass
    # Через Terminal.app: лише так macOS пускає сервер у локальну мережу до ТВ
    subprocess.run(["open", str(ROOT / "Cast4K.command")], check=True)
    for _ in range(40):
        time.sleep(0.5)
        try:
            api("/api/pair", timeout=2)
            return
        except OSError:
            pass
    raise SystemExit("Cast4K не запустився")


def seconds(s: str) -> float:
    """'40m', '1h20m', '1:20:00', '2400' -> секунди."""
    if ":" in s:
        out = 0.0
        for part in s.split(":"):
            out = out * 60 + float(part)
        return out
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", s.strip().lower())
    if not m or not any(m.groups()):
        raise SystemExit(f"Не розумію час: {s}")
    if not (m[1] or m[2]) :
        return float(m[3])
    return int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + int(m[3] or 0)


def link() -> str:
    return api("/api/pair")["url"]


def main():
    ap = argparse.ArgumentParser(prog="cast4k.ctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("play")
    p.add_argument("query", nargs="+", help="слова з назви файлу")
    p.add_argument("--at", default="0", help="з якого місця: 40m, 1h20m, 1:20:00")
    p.add_argument("--lang", default="ukr", help="мова аудіо (ukr, eng…)")
    p.add_argument("--tv", default="", help="частина назви ТВ, якщо їх кілька")
    v = sub.add_parser("vol")
    v.add_argument("level", type=int, help="гучність колонок, число")
    for c in ("pause", "resume", "stop", "status", "link"):
        sub.add_parser(c)
    a = ap.parse_args()
    ensure_server()

    if a.cmd == "play":
        words = [w.lower() for w in a.query]
        files = [f for f in api("/api/files")["files"] if all(w in f["name"].lower() for w in words)]
        if not files:
            raise SystemExit("Не знайшов такого фільму в Downloads/Movies/Desktop")
        f = files[0]
        devs = [d for d in api("/api/devices")["devices"] if a.tv.lower() in d["name"].lower()]
        if not devs:
            raise SystemExit("Не бачу телевізора в мережі (він увімкнений?)")
        info = api("/api/info?id=" + f["id"])
        audio = next((t["index"] for t in info["audio"] if t["label"].startswith(a.lang)), None)
        api("/api/play", {"file": f["id"], "device": devs[0]["id"], "audio": audio, "start": seconds(a.at)})
        print(f"▶︎ {f['name']} → {devs[0]['name']} з {a.at}")
    elif a.cmd in ("pause", "stop"):
        api("/api/control", {"action": a.cmd})
    elif a.cmd == "vol":
        devs = api("/api/devices")["devices"]
        r = api("/api/speakers/volume", {"device": devs[0]["id"], "level": a.level})
        print("🔊 Гучність:", r["volume"].get("current"), "/", r["volume"].get("max"))
    elif a.cmd == "resume":
        api("/api/control", {"action": "play"})
    if a.cmd != "link":
        st = api("/api/status")
        print(f"Стан: {st.get('state', 'не підключено')} · {int(st.get('position', 0)) // 60} хв")
    print("📱 Пульт:", link())


if __name__ == "__main__":
    sys.exit(main())
