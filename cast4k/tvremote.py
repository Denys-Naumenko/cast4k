"""Пульт Android TV (протокол Android TV Remote v2) — ті самі кнопки, що на фізичному пульті.

Гучність тут іде як натискання VOLUME_UP/DOWN, тож ТВ сам передає її далі на саундбар/колонки
(HDMI-ARC/CEC, оптика), на відміну від гучності Chromecast, яка крутить лише внутрішній мікшер.
"""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth

CERT_DIR = Path.home() / ".cast4k"
KEYS = {"VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE", "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT",
        "DPAD_CENTER", "BACK", "HOME", "POWER", "MENU", "SETTINGS"}


class NeedPairing(RuntimeError):
    def __init__(self):
        super().__init__("Пульт ще не підключено до ТВ")


class TVRemote:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="tvremote").start()
        self.remotes: dict[str, AndroidTVRemote] = {}
        self.connected: set[str] = set()
        self.unpaired: set[str] = set()
        self.pairing: dict[str, AndroidTVRemote] = {}
        self.trying: set[str] = set()

    def _run(self, coro, timeout: float = 15):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _new(self, host: str) -> AndroidTVRemote:
        CERT_DIR.mkdir(mode=0o700, exist_ok=True)
        r = AndroidTVRemote("Cast4K", str(CERT_DIR / "atv-cert.pem"), str(CERT_DIR / "atv-key.pem"), host,
                            enable_ime=False)
        await r.async_generate_cert_if_missing()
        return r

    async def _ensure(self, host: str) -> AndroidTVRemote:
        if host in self.connected:
            return self.remotes[host]
        if host in self.unpaired:
            raise NeedPairing()
        r = await self._new(host)
        try:
            await r.async_connect()
        except InvalidAuth:
            self.unpaired.add(host)
            raise NeedPairing() from None
        except (CannotConnect, ConnectionClosed) as e:
            raise RuntimeError(f"ТВ не відповідає на пульт ({e})") from None

        def lost():
            self.connected.discard(host)
            self.unpaired.add(host)

        r.keep_reconnecting(lost)
        self.remotes[host] = r
        self.connected.add(host)
        return r

    # ---------- public (викликаються з HTTP-потоків) ----------
    def state(self, host: str) -> dict:
        """Не блокує: повертає відоме, а підключення пробує у фоні."""
        if host in self.connected:
            v = self.remotes[host].volume_info or {}
            return {"paired": True, "level": v.get("level"), "max": v.get("max"), "muted": v.get("muted")}
        if host not in self.unpaired and host not in self.trying:
            self.trying.add(host)

            async def bg():
                try:
                    await self._ensure(host)
                except Exception:  # noqa: BLE001 — стан видно через paired/unpaired
                    pass
                finally:
                    self.trying.discard(host)

            asyncio.run_coroutine_threadsafe(bg(), self.loop)
        return {"paired": False, "checking": host not in self.unpaired}

    def start_pairing(self, host: str):
        async def go():
            old = self.pairing.pop(host, None)
            if old:
                old.disconnect()
            r = await self._new(host)
            try:
                await r.async_start_pairing()
            except (CannotConnect, ConnectionClosed) as e:
                raise RuntimeError(f"ТВ не відповів — він увімкнений? ({e})") from None
            self.pairing[host] = r

        self._run(go())

    def finish_pairing(self, host: str, code: str):
        async def go():
            r = self.pairing.get(host)
            if not r:
                raise RuntimeError("Спочатку натисни «Підключити» — на ТВ з'явиться код")
            try:
                await r.async_finish_pairing(code.strip().upper())
            except InvalidAuth:
                raise RuntimeError("Код не підійшов — перевір і введи ще раз") from None
            except ConnectionClosed:
                self.pairing.pop(host, None)
                raise RuntimeError("ТВ закрив підключення — натисни «Підключити» ще раз") from None
            self.pairing.pop(host, None)
            self.unpaired.discard(host)
            await self._ensure(host)

        self._run(go())

    def key(self, host: str, key: str):
        if key not in KEYS:
            raise RuntimeError("невідома кнопка")

        async def go():
            r = await self._ensure(host)
            try:
                r.send_key_command("KEYCODE_" + key)
            except ConnectionClosed:
                raise RuntimeError("Зв'язок із ТВ обірвався, спробуй ще раз") from None

        self._run(go())
