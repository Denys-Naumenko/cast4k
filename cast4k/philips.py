"""Рідний API телевізорів Philips (JointSpace, порт 1926) — кнопки проходять тим самим шляхом,
що й фізичний пульт, тому гучність доходить до зовнішніх колонок/саундбара.

Android TV Remote для цього не годиться: на Philips із зовнішнім звуком його VOLUME-кнопки
крутять лише внутрішній мікшер Android (рівень завжди 0).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from haphilipsjs import PhilipsTV

CREDS = Path.home() / ".cast4k" / "philips.json"
KEYMAP = {"VOLUME_UP": "VolumeUp", "VOLUME_DOWN": "VolumeDown", "VOLUME_MUTE": "Mute"}


class PhilipsRemote:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="philips").start()
        try:
            self.creds: dict = json.loads(CREDS.read_text())
        except (OSError, ValueError):
            self.creds = {}
        self.tvs: dict[str, PhilipsTV] = {}
        self.pending: dict[str, tuple] = {}
        self.vol: dict[str, dict] = {}
        self.vol_at: dict[str, float] = {}

    def _run(self, coro, timeout: float = 12):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def paired(self, host: str) -> bool:
        return host in self.creds

    def _tv(self, host: str) -> PhilipsTV:
        if host not in self.tvs:
            c = self.creds[host]
            self.tvs[host] = PhilipsTV(host, 6, secured_transport=True, username=c["user"], password=c["pass"])
        return self.tvs[host]

    async def _refresh(self, host: str):
        try:
            v = await self._tv(host).getReq("audio/volume")
            if v:
                self.vol[host] = v
        except Exception:  # noqa: BLE001 — ТВ міг заснути; лишаємо старе значення
            pass

    # ---------- public ----------
    def state(self, host: str) -> dict:
        if not self.paired(host):
            return {"paired": False}
        if time.time() - self.vol_at.get(host, 0) > 2:
            self.vol_at[host] = time.time()
            asyncio.run_coroutine_threadsafe(self._refresh(host), self.loop)
        v = self.vol.get(host, {})
        return {"paired": True, "level": v.get("current"), "max": v.get("max"), "muted": v.get("muted")}

    def start_pairing(self, host: str):
        async def go():
            tv = PhilipsTV(host, 6, secured_transport=True)
            try:
                st = await tv.pairRequest("cast4k", "Cast4K", "Mac", "macOS", "native")
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"ТВ не відповів на запит пари ({e.__class__.__name__}: {e})") from None
            self.pending[host] = (tv, st)

        self._run(go(), 20)

    def finish_pairing(self, host: str, pin: str):
        async def go():
            if host not in self.pending:
                raise RuntimeError("Спочатку натисни «Підключити» — на ТВ з'явиться код")
            tv, st = self.pending[host]
            try:
                user, pw = await tv.pairGrant(st, pin.strip())
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"Код не підійшов ({e.__class__.__name__})") from None
            self.pending.pop(host, None)
            self.creds[host] = {"user": user, "pass": pw}
            CREDS.parent.mkdir(mode=0o700, exist_ok=True)
            CREDS.write_text(json.dumps(self.creds))
            CREDS.chmod(0o600)
            self.tvs.pop(host, None)
            await self._refresh(host)

        self._run(go(), 20)

    def key(self, host: str, key: str):
        async def go():
            try:
                await self._tv(host).sendKey(KEYMAP[key])
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"ТВ не прийняв кнопку ({e.__class__.__name__}: {e})") from None
            await self._refresh(host)

        self._run(go())

    def set_volume(self, host: str, level: int) -> dict:
        async def go():
            tv = self._tv(host)
            await self._refresh(host)
            v = self.vol.get(host) or {}
            lo, hi = int(v.get("min", 0)), int(v.get("max", 60))
            try:
                await tv.postReq("audio/volume", {"current": max(lo, min(hi, int(level))), "muted": False})
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"ТВ не прийняв гучність ({e.__class__.__name__}: {e})") from None
            await asyncio.sleep(0.4)
            await self._refresh(host)
            return self.vol.get(host, {})

        return self._run(go())
