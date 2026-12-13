"""Bronnen waar foto's vandaan komen. Alle bronnen zijn alleen-lezen:
er bestaat in deze module geen enkele functie die schrijft of wist.

* LocalSource: een gewone map (gvfs/ifuse-koppeling op Linux, of testmap)
* AfcSource:   rechtstreeks via Apple's AFC-protocol met pymobiledevice3.
               Werkt op Linux (usbmuxd) en Windows (Apple Mobile Device Service).
"""
from __future__ import annotations

import asyncio
import inspect
import io
import os
import threading
from datetime import datetime

PHOTO_EXT = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".dng", ".gif", ".webp", ".tif", ".tiff"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".3gp"}
MEDIA_EXT = PHOTO_EXT | VIDEO_EXT


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lower()


class LocalSource:
    readonly_note = "alleen lezen door deze app"

    def __init__(self, root: str, name: str = "iPhone", readonly: bool = False):
        self.root = root          # de DCIM-map
        self.name = name
        self.readonly = readonly

    def scan(self, progress=None):
        """Geeft (pad, relatief pad, naam, grootte, mtime) voor elk media-bestand."""
        out = []
        for root, dirs, files in os.walk(self.root):
            dirs.sort()
            for fn in sorted(files):
                if _ext(fn) not in MEDIA_EXT:
                    continue
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out.append((p, os.path.relpath(p, self.root).replace("\\", "/"), fn, st.st_size, st.st_mtime))
                if progress and len(out) % 50 == 0:
                    progress(len(out))
        return out

    def open(self, path):
        return open(path, "rb")

    def read_all(self, path) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def head_tail(self, path, size, n=256 * 1024) -> bytes:
        with open(path, "rb") as fh:
            data = fh.read(n)
            if size > 2 * n:
                fh.seek(-n, os.SEEK_END)
                data += fh.read()
        return data

    def local_path(self, path):
        return path

    def exists(self) -> bool:
        return os.path.isdir(self.root)

    def close(self):
        pass


class _AfcReader(io.RawIOBase):
    """Bestand op de iPhone als gewone, alleen-lezen stream."""

    def __init__(self, src: "AfcSource", path: str):
        self.src, self.path = src, path
        self.h = src.call(lambda afc: afc.fopen(path, "r"))

    def readable(self):
        return True

    def readinto(self, b):
        data = self.src.call(lambda afc: afc.fread(self.h, len(b)))
        n = len(data)
        b[:n] = data
        return n

    def close(self):
        if not self.closed and self.h is not None:
            try:
                self.src.call(lambda afc: afc.fclose(self.h))
            except Exception:
                pass
            self.h = None
        super().close()


class AfcSource:
    readonly_note = "alleen lezen via AFC"

    def __init__(self, lockdown_factory=None):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.lock = threading.Lock()
        self.readonly = True
        self.root = "/DCIM"
        self.afc = None
        self.lockdown = None
        self.name = "iPhone"

    # alle calls lopen via één event-loop; pymobiledevice3 mengt sync en async
    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    async def _aw(self, x):
        return (await x) if inspect.isawaitable(x) else x

    def call(self, fn):
        async def go():
            return await self._aw(fn(self.afc))
        with self.lock:
            return self._run(go())

    def connect(self):
        """Maak verbinding. Gooit een uitzondering als de iPhone vergrendeld of niet vertrouwd is."""
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.afc import AfcService

        async def go():
            ld = await self._aw(create_using_usbmux(autopair=True))
            return ld, AfcService(ld)

        self.lockdown, self.afc = self._run(go())
        try:
            vals = self.lockdown.all_values
            self.name = vals.get("DeviceName") or "iPhone"
        except Exception:
            pass
        return self

    def scan(self, progress=None):
        out = []
        top = sorted(d for d in self.call(lambda a: a.listdir(self.root)) if d not in (".", ".."))
        for d in top:
            folder = f"{self.root}/{d}"
            try:
                names = sorted(n for n in self.call(lambda a: a.listdir(folder)) if n not in (".", ".."))
            except Exception:
                continue
            for fn in names:
                if _ext(fn) not in MEDIA_EXT:
                    continue
                p = f"{folder}/{fn}"
                try:
                    st = self.call(lambda a: a.stat(p))
                except Exception:
                    continue
                if st.get("st_ifmt") != "S_IFREG":
                    continue
                mt = st.get("st_birthtime") or st.get("st_mtime")
                mt = mt.timestamp() if isinstance(mt, datetime) else float(mt or 0)
                out.append((p, f"{d}/{fn}", fn, int(st.get("st_size", 0)), mt))
                if progress and len(out) % 50 == 0:
                    progress(len(out))
        return out

    def open(self, path):
        return io.BufferedReader(_AfcReader(self, path), buffer_size=1024 * 1024)

    def read_all(self, path) -> bytes:
        with self.open(path) as fh:
            return fh.read()

    def head_tail(self, path, size, n=256 * 1024) -> bytes:
        if size <= 2 * n:
            return self.read_all(path)
        with self.open(path) as fh:
            head = fh.read(n)
        # AFC kent seek, maar niet elke versie van pymobiledevice3 biedt het aan: lees dan door
        r = _AfcReader(self, path)
        try:
            seek = getattr(self.afc, "fseek", None) or getattr(self.afc, "lseek", None)
            if seek is None:
                raise AttributeError
            self.call(lambda a: seek(r.h, size - n, 0))
            tail = r.read(n) or b""
            while len(tail) < n:
                more = r.read(n - len(tail))
                if not more:
                    break
                tail += more
        except Exception:
            tail = b""
        finally:
            r.close()
        return head + tail

    def local_path(self, path):
        return None

    def exists(self) -> bool:
        try:
            self.call(lambda a: a.listdir(self.root))
            return True
        except Exception:
            return False

    def close(self):
        try:
            if self.afc is not None:
                self.call(lambda a: a.close())
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
