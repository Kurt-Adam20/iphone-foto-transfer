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
import queue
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

    def device(self) -> dict:
        try:
            import shutil
            du = shutil.disk_usage(os.path.dirname(self.root))
            if du.total > 0:
                return {"total": du.total, "free": du.free}
        except OSError:
            pass
        return {}

    def thumb_bytes(self, rel: str) -> bytes | None:
        """Miniatuur van iOS zelf, als de koppeling PhotoData bevat (gvfs/ifuse)."""
        p = os.path.join(os.path.dirname(self.root), "PhotoData", "Thumbnails", "V2", "DCIM", rel, "5005.JPG")
        try:
            with open(p, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def exists(self) -> bool:
        return os.path.isdir(self.root)

    def close(self):
        pass


# threads die iets voor het scherm laden zetten PRIORITY.fast = True
PRIORITY = threading.local()

MODELS = {
    "iPhone12,1": "iPhone 11", "iPhone12,3": "iPhone 11 Pro", "iPhone12,5": "iPhone 11 Pro Max", "iPhone12,8": "iPhone SE (2e gen.)",
    "iPhone13,1": "iPhone 12 mini", "iPhone13,2": "iPhone 12", "iPhone13,3": "iPhone 12 Pro", "iPhone13,4": "iPhone 12 Pro Max",
    "iPhone14,4": "iPhone 13 mini", "iPhone14,5": "iPhone 13", "iPhone14,2": "iPhone 13 Pro", "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,6": "iPhone SE (3e gen.)", "iPhone14,7": "iPhone 14", "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro", "iPhone15,3": "iPhone 14 Pro Max", "iPhone15,4": "iPhone 15", "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro", "iPhone16,2": "iPhone 15 Pro Max", "iPhone17,3": "iPhone 16", "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,1": "iPhone 16 Pro", "iPhone17,2": "iPhone 16 Pro Max", "iPhone17,5": "iPhone 16e",
    "iPhone18,3": "iPhone 17", "iPhone18,1": "iPhone 17 Pro", "iPhone18,2": "iPhone 17 Pro Max", "iPhone18,4": "iPhone Air",
}


class _AfcReader(io.RawIOBase):
    """Bestand op de iPhone als gewone, alleen-lezen stream. Houdt één verbinding
    uit de pool vast zolang het open is."""

    def __init__(self, src: "AfcSource", path: str):
        self.src, self.path = src, path
        self.client = src.checkout()
        try:
            self.h = src.call(lambda afc: afc.fopen(path, "r"), self.client)
        except Exception:
            src.checkin(self.client)
            self.client = None
            raise

    def readable(self):
        return True

    def readinto(self, b):
        data = self.src.call(lambda afc: afc.fread(self.h, len(b)), self.client)
        n = len(data)
        b[:n] = data
        return n

    def seek_abs(self, pos: int) -> bool:
        seek = getattr(self.client, "fseek", None) or getattr(self.client, "lseek", None)
        if seek is None:
            return False
        self.src.call(lambda afc: seek(self.h, pos, 0), self.client)
        return True

    def close(self):
        if not self.closed and self.client is not None:
            try:
                self.src.call(lambda afc: afc.fclose(self.h), self.client)
            except Exception:
                pass
            self.src.checkin(self.client)
            self.client = None
        super().close()


class AfcSource:
    readonly_note = "alleen lezen via AFC"
    POOL = 3   # verbindingen voor inlezen, kopiëren en analyse
    FAST = 3   # aparte verbindingen voor wat op het scherm staat: die gaan altijd voor

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.readonly = True
        self.root = "/DCIM"
        self.afc = None
        self.lockdown = None
        self.pool: "queue.Queue" = queue.Queue()
        self.fast: "queue.Queue" = queue.Queue()
        self.clients = []
        self.name = "iPhone"
        self._fast_clients = []

    # pymobiledevice3 mengt sync en async: alles loopt via één event-loop,
    # maar elke verbinding uit de pool kan tegelijk met de andere werken
    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    async def _aw(self, x):
        return (await x) if inspect.isawaitable(x) else x

    def checkout(self):
        if getattr(PRIORITY, "fast", False):
            return self.fast.get()
        return self.pool.get()

    def checkin(self, client):
        (self.fast if client in self._fast_clients else self.pool).put(client)

    def call(self, fn, client=None):
        own = client is None
        if own:
            client = self.checkout()
        try:
            async def go():
                return await self._aw(fn(client))
            return self._run(go())
        finally:
            if own:
                self.checkin(client)

    def connect(self):
        """Maak verbinding. Gooit een uitzondering als de iPhone vergrendeld of niet vertrouwd is."""
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.afc import AfcService

        async def go():
            ld = await self._aw(create_using_usbmux(autopair=True))
            return ld, [AfcService(ld) for _ in range(self.POOL + self.FAST)]

        self.lockdown, self.clients = self._run(go())
        self.afc = self.clients[0]
        self._fast_clients = self.clients[self.POOL:]
        for c in self.clients[:self.POOL]:
            self.pool.put(c)
        for c in self._fast_clients:
            self.fast.put(c)
        try:
            vals = self.lockdown.all_values
            self.name = vals.get("DeviceName") or "iPhone"
        except Exception:
            pass
        return self

    def scan(self, progress=None):
        """Alle mappen tegelijk inlezen over de verbindingspool."""
        from concurrent.futures import ThreadPoolExecutor
        top = sorted(d for d in self.call(lambda a: a.listdir(self.root)) if d not in (".", ".."))
        count = [0]
        lock = threading.Lock()

        def folder_items(d):
            folder = f"{self.root}/{d}"
            client = self.checkout()
            res = []
            try:
                try:
                    names = sorted(n for n in self.call(lambda a: a.listdir(folder), client) if n not in (".", ".."))
                except Exception:
                    return res
                for fn in names:
                    if _ext(fn) not in MEDIA_EXT:
                        continue
                    p = f"{folder}/{fn}"
                    try:
                        st = self.call(lambda a: a.stat(p), client)
                    except Exception:
                        continue
                    if st.get("st_ifmt") != "S_IFREG":
                        continue
                    mt = st.get("st_birthtime") or st.get("st_mtime")
                    mt = mt.timestamp() if isinstance(mt, datetime) else float(mt or 0)
                    res.append((p, f"{d}/{fn}", fn, int(st.get("st_size", 0)), mt))
                    with lock:
                        count[0] += 1
                        if progress and count[0] % 100 == 0:
                            progress(count[0])
            finally:
                self.checkin(client)
            return res

        out = []
        with ThreadPoolExecutor(max_workers=self.POOL) as ex:
            for res in ex.map(folder_items, top):
                out.extend(res)
        return out

    def open(self, path):
        return io.BufferedReader(_AfcReader(self, path), buffer_size=1024 * 1024)

    def read_all(self, path) -> bytes:
        with self.open(path) as fh:
            return fh.read()

    def head_tail(self, path, size, n=256 * 1024) -> bytes:
        if size <= 2 * n:
            return self.read_all(path)
        r = _AfcReader(self, path)
        try:
            head = self._read_n(r, n)
            tail = b""
            if r.seek_abs(size - n):
                tail = self._read_n(r, n)
        finally:
            r.close()
        return head + tail

    @staticmethod
    def _read_n(r, n):
        out = b""
        while len(out) < n:
            more = r.read(n - len(out))
            if not more:
                break
            out += more
        return out

    def device(self) -> dict:
        """Opslag, model en iOS-versie."""
        out = {}
        try:
            info = self.call(lambda a: a.get_device_info())
            out["total"] = int(info.get("FSTotalBytes", 0))
            out["free"] = int(info.get("FSFreeBytes", 0))
        except Exception:
            pass
        try:
            v = self.lockdown.all_values
            pt = v.get("ProductType", "")
            out["model"] = MODELS.get(pt, pt or "iPhone")
            if v.get("ProductVersion"):
                out["ios"] = v["ProductVersion"]
        except Exception:
            pass
        return out

    def thumb_bytes(self, rel: str) -> bytes | None:
        """De miniatuur die iOS zelf bewaart (60 tot 160 KB), ook voor video's."""
        try:
            return self.call(lambda a: a.get_file_contents(f"/PhotoData/Thumbnails/V2/DCIM/{rel}/5005.JPG"))
        except Exception:
            return None

    def local_path(self, path):
        return None

    def exists(self) -> bool:
        try:
            self.call(lambda a: a.listdir(self.root))
            return True
        except Exception:
            return False

    def close(self):
        for c in self.clients:
            try:
                self._run(self._aw(c.close()))
            except Exception:
                pass
        self.clients = []
        self.loop.call_soon_threadsafe(self.loop.stop)
