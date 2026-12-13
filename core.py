"""Kern van iPhone Foto Transfer: apparaat zoeken, bibliotheek lezen,
miniaturen maken en veilig kopiëren met controle.

Niets in dit bestand schrijft ooit naar de iPhone: bronbestanden worden
alleen met 'rb' geopend en er wordt nergens gewist op de bron.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_OK = True
except Exception:  # pragma: no cover
    HEIF_OK = False

from source import PHOTO_EXT, VIDEO_EXT  # noqa: E402

WINDOWS = sys.platform.startswith("win")
HEIC_EXT = {".heic", ".heif"}
if WINDOWS:
    CACHE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "iPhoneFotoTransfer" / "cache"
else:
    CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "iphone-foto-transfer"
THUMB_DIR = CACHE_DIR / "thumbs"
THUMB_SIZE = 320
DEST_FOLDER = "iPhone-fotos"
MANIFEST = ".iphone-foto-transfer.json"
FAT_LIMIT = 4 * 1024**3 - 1

MONTHS = ["januari", "februari", "maart", "april", "mei", "juni", "juli",
          "augustus", "september", "oktober", "november", "december"]


# ---------------------------------------------------------------- helpers

def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{n:.0f} {unit}"
            return f"{n:.1f} {unit}".replace(".", ",")
        n /= 1000
    return f"{n} B"


def month_label(key: str) -> str:
    y, m = key.split("-")
    return f"{MONTHS[int(m) - 1]} {y}"


def fs_type(path: str) -> str:
    """Bestandssysteem van het koppelpunt waar path onder valt."""
    if WINDOWS:
        import ctypes
        buf = ctypes.create_unicode_buffer(64)
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        ok = ctypes.windll.kernel32.GetVolumeInformationW(root, None, 0, None, None, None, buf, 64)
        return {"FAT32": "vfat", "FAT": "vfat", "EXFAT": "exfat", "NTFS": "ntfs"}.get(buf.value.upper(), buf.value.lower()) if ok else ""
    best, typ = "", ""
    try:
        with open("/proc/mounts") as fh:
            for line in fh:
                parts = line.split()
                mnt = parts[1].replace("\\040", " ")
                if (path == mnt or path.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best):
                    best, typ = mnt, parts[2]
    except OSError:
        pass
    return typ


def free_space(path: str) -> tuple[int, int]:
    du = shutil.disk_usage(path)
    return du.free, du.total


def sync_disks():
    if hasattr(os, "sync"):
        os.sync()


def ffmpeg_exe() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def apple_usb_present() -> bool:
    """Is er een Apple-toestel via USB aangesloten (ook als het nog niet vertrouwd is)?"""
    if WINDOWS:
        return False
    try:
        out = subprocess.run(["lsusb", "-d", "05ac:"], capture_output=True, text=True, timeout=3).stdout
        return bool(out.strip())
    except Exception:
        return False


# ---------------------------------------------------------------- media

@dataclass
class MediaItem:
    path: str            # absoluut pad op de bron (alleen-lezen)
    rel: str             # pad binnen DCIM
    name: str
    size: int
    mtime: float
    kind: str            # "photo" of "video"
    src: object = None   # source.LocalSource of source.AfcSource
    live_mov: "MediaItem | None" = None
    selected: bool = False

    @property
    def month(self) -> str:
        return datetime.fromtimestamp(self.mtime).strftime("%Y-%m")

    @property
    def cloud(self) -> bool:
        """0 bytes: iCloud-opslag optimaliseren, het origineel staat alleen in iCloud."""
        return self.size == 0

    @property
    def is_heic(self) -> bool:
        return Path(self.name).suffix.lower() in HEIC_EXT

    @property
    def key(self) -> str:
        return f"{self.rel}|{self.size}|{int(self.mtime)}"

    def total_size(self, live: bool) -> int:
        return self.size + (self.live_mov.size if (live and self.live_mov) else 0)


def scan_dcim(src, progress=None) -> list[MediaItem]:
    """Lees alle foto's en video's onder DCIM. Live Photo-video's worden aan
    hun foto gekoppeld en niet los getoond. src: een map (str) of een bron."""
    if isinstance(src, (str, os.PathLike)):
        from source import LocalSource
        src = LocalSource(str(src))
    found: list[MediaItem] = []
    for p, rel, fn, size, mtime in src.scan(progress):
        ext = Path(fn).suffix.lower()
        found.append(MediaItem(p, rel, fn, size, mtime, "photo" if ext in PHOTO_EXT else "video", src))
    # Live Photos: zelfde map en naam, foto + .MOV
    stills = {}
    for it in found:
        if it.kind == "photo":
            stills[(os.path.dirname(it.rel), Path(it.name).stem.upper())] = it
    items = []
    for it in found:
        if it.kind == "video":
            still = stills.get((os.path.dirname(it.rel), Path(it.name).stem.upper()))
            if still is not None and Path(it.name).suffix.lower() == ".mov":
                still.live_mov = it
                continue
        items.append(it)
    items.sort(key=lambda i: (i.mtime, i.name))
    return items


# ---------------------------------------------------------------- thumbnails

def _no_window():
    if WINDOWS:
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def _square(im: Image.Image) -> Image.Image:
    im = im.convert("RGB")
    return ImageOps.fit(im, (THUMB_SIZE, THUMB_SIZE), Image.Resampling.LANCZOS)


def _save_atomic(im, out: Path):
    tmp = out.with_name(f"{out.stem}.{threading.get_ident()}.part")
    im.save(tmp, "JPEG", quality=85)
    os.replace(tmp, out)


def make_thumbnail(item: MediaItem) -> str | None:
    """Maak (of hergebruik) een vierkante JPG-miniatuur in ~/.cache. Lokaal, nooit online."""
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    out = THUMB_DIR / (hashlib.sha1(item.key.encode()).hexdigest() + ".jpg")
    if out.exists():
        return str(out)
    tmp = out.with_name(f"{out.stem}.{threading.get_ident()}.tmp.jpg")
    try:
        # 1. de miniatuur die iOS zelf bewaart: klein en snel, ook voor video's
        tb = item.src.thumb_bytes(item.rel) if hasattr(item.src, "thumb_bytes") else None
        if tb:
            with Image.open(io.BytesIO(tb)) as im:
                im.draft("RGB", (THUMB_SIZE * 2, THUMB_SIZE * 2))
                _save_atomic(_square(ImageOps.exif_transpose(im)), out)
            return str(out)
        if item.kind == "video":
            if item.src.local_path(item.path) is None:
                return None  # nooit een hele video over de kabel halen voor een voorbeeld
            ff = ffmpeg_exe()
            if not ff:
                return None
            vpath = item.src.local_path(item.path)
            pulled = None
            if vpath is None:
                if item.size > 400 * 1000**2:
                    return None
                pulled = THUMB_DIR / f"video.{threading.get_ident()}{Path(item.name).suffix}"
                with item.src.open(item.path) as fh, open(pulled, "wb") as dst:
                    shutil.copyfileobj(fh, dst, 1024 * 1024)
                vpath = str(pulled)
            try:
                subprocess.run([ff, "-v", "error", "-y", "-ss", "0.3", "-i", vpath,
                                "-frames:v", "1", "-vf", "scale=480:-2", str(tmp)],
                               timeout=60, check=True, **_no_window())
            finally:
                if pulled:
                    pulled.unlink(missing_ok=True)
            with Image.open(tmp) as im:
                _save_atomic(_square(im), out)
            tmp.unlink(missing_ok=True)
            return str(out)
        data = io.BytesIO(item.src.read_all(item.path))
        if item.is_heic and HEIF_OK:
            hf = pillow_heif.open_heif(data)
            thumbs = getattr(hf, "thumbnails", None) or []
            if thumbs and max(thumbs[0].size) >= 160:
                im = thumbs[0].to_pillow() if hasattr(thumbs[0], "to_pillow") else Image.frombytes(
                    thumbs[0].mode, thumbs[0].size, bytes(thumbs[0].data), "raw", thumbs[0].mode, thumbs[0].stride)
            else:
                im = hf.to_pillow()
            _save_atomic(_square(im), out)
            return str(out)
        with Image.open(data) as im:
            try:
                im.draft("RGB", (THUMB_SIZE * 2, THUMB_SIZE * 2))
            except Exception:
                pass
            im = ImageOps.exif_transpose(im)
            _save_atomic(_square(im), out)
        return str(out)
    except Exception:
        tmp.unlink(missing_ok=True)
        return None


# ---------------------------------------------------------------- copy

@dataclass
class CopyReport:
    copied: int = 0
    skipped: int = 0
    converted: int = 0
    verified: int = 0
    bytes_done: int = 0
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False
    cloud: int = 0
    dest_dir: str = ""
    safe: list = field(default_factory=list)  # items waarvan het origineel gecontroleerd op de bestemming staat


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    n = 2
    while True:
        cand = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not cand.exists():
            return cand
        n += 1


def _sha256_file(path: Path, drop_cache: bool = True) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        if drop_cache:
            try:
                os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except (AttributeError, OSError):
                pass
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Copier:
    """Kopieert een selectie naar <stick>/iPhone-fotos/JJJJ/JJJJ-MM/.

    * dubbele bestanden (eerder geïmporteerd of zelfde naam + grootte) worden overgeslagen
    * elk gekopieerd bestand wordt na fsync opnieuw van de stick gelezen en de
      SHA-256 vergeleken met die van de bron (omgezette JPG's: opnieuw geopend en gecontroleerd)
    """

    def __init__(self, items: list[MediaItem], dest_root: str, *, heic_to_jpg: bool,
                 live: bool, skip_dupes: bool, progress=None, move: bool = False):
        self.items = items
        self.move = move
        self.dest_root = Path(dest_root)
        self.heic_to_jpg = heic_to_jpg
        self.live = live
        self.skip_dupes = skip_dupes
        self.progress = progress
        self.cancel = threading.Event()
        self.fat = fs_type(dest_root) in ("vfat", "msdos", "fat")

    # taken: (bron-item, omzetten?)
    def jobs(self):
        out = []
        for it in self.items:
            out.append((it, self.heic_to_jpg and it.is_heic))
            if self.live and it.live_mov:
                out.append((it.live_mov, False))
        return out

    def total_bytes(self) -> int:
        return sum(j.size for j, _ in self.jobs())

    def _load_manifest(self) -> dict:
        try:
            return json.loads((self.dest_root / DEST_FOLDER / MANIFEST).read_text())
        except Exception:
            return {}

    def _save_manifest(self, data: dict):
        p = self.dest_root / DEST_FOLDER / MANIFEST
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=0))
        os.replace(tmp, p)

    def run(self) -> CopyReport:
        rep = CopyReport(dest_dir=str(self.dest_root / DEST_FOLDER))
        jobs = self.jobs()
        total = sum(j.size for j, _ in jobs) or 1
        (self.dest_root / DEST_FOLDER).mkdir(parents=True, exist_ok=True)
        manifest = self._load_manifest()
        last_save = time.monotonic()
        ok = set()  # keys waarvan het origineel exact (SHA-256) op de bestemming staat
        for idx, (it, convert) in enumerate(jobs):
            if self.cancel.is_set():
                rep.cancelled = True
                break
            self._emit(rep, total, idx, len(jobs), it.name, 0)
            dt = datetime.fromtimestamp(it.mtime)
            folder = self.dest_root / DEST_FOLDER / dt.strftime("%Y") / dt.strftime("%Y-%m")
            name = Path(it.name).stem + ".JPG" if convert else it.name
            target = folder / name
            mkey = it.key + ("|jpg" if convert else "")
            if it.cloud:
                rep.cloud += 1
                continue
            try:
                prev = manifest.get(mkey)
                if self.skip_dupes and prev and (self.dest_root / prev).exists():
                    rep.skipped += 1
                    rep.bytes_done += it.size
                    if self.move and not convert and self._same(it, self.dest_root / prev):
                        ok.add(it.key)
                    continue
                if self.skip_dupes and not convert and target.exists() and target.stat().st_size == it.size:
                    manifest[mkey] = str(target.relative_to(self.dest_root))
                    rep.skipped += 1
                    rep.bytes_done += it.size
                    if self.move and self._same(it, target):
                        ok.add(it.key)
                    continue
                if self.fat and not convert and it.size > FAT_LIMIT:
                    rep.errors.append(f"{it.name}: groter dan 4 GB, past niet op een FAT32-stick")
                    rep.bytes_done += it.size
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                target = _unique(target)
                part = target.with_name(target.name + ".part")
                if convert:
                    self._convert(it, part)
                    os.replace(part, target)
                    with Image.open(target) as chk:
                        chk.verify()
                    rep.converted += 1
                    rep.bytes_done += it.size
                else:
                    src_hash = self._copy(it, part, rep, total, idx, len(jobs))
                    if self.cancel.is_set():
                        part.unlink(missing_ok=True)
                        rep.cancelled = True
                        break
                    os.replace(part, target)
                    if target.stat().st_size != it.size or _sha256_file(target) != src_hash:
                        target.unlink(missing_ok=True)
                        raise IOError("controle mislukt: kopie wijkt af van het origineel")
                try:
                    os.utime(target, (it.mtime, it.mtime))
                except OSError:
                    pass
                rep.copied += 1
                rep.verified += 1
                if not convert:
                    ok.add(it.key)
                manifest[mkey] = str(target.relative_to(self.dest_root))
            except Exception as exc:  # fout bij één bestand: doorgaan met de rest
                rep.errors.append(f"{it.name}: {exc}")
                for leftover in folder.glob("*.part"):
                    leftover.unlink(missing_ok=True)
            if time.monotonic() - last_save > 5:
                self._save_manifest(manifest)
                last_save = time.monotonic()
        self._save_manifest(manifest)
        sync_disks()
        if self.move and not rep.cancelled:
            # alleen wissen wat volledig en ongewijzigd veilig staat; bij een Live Photo
            # ook de video (anders zou die met de foto verdwijnen)
            rep.safe = [it for it in self.items if it.key in ok
                        and (it.live_mov is None or it.live_mov.key in ok)]
        self._emit(rep, total, len(jobs), len(jobs), "", 0)
        return rep

    def _same(self, it: MediaItem, dest: Path) -> bool:
        """Is de bestaande kopie exact gelijk aan het origineel? (voor verplaatsen)"""
        try:
            if dest.stat().st_size != it.size:
                return False
            h = hashlib.sha256()
            with it.src.open(it.path) as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest() == _sha256_file(dest)
        except Exception:
            return False

    def _copy(self, it: MediaItem, part: Path, rep, total, idx, n) -> str:
        h = hashlib.sha256()
        with it.src.open(it.path) as src, open(part, "wb") as dst:
            while True:
                if self.cancel.is_set():
                    break
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                dst.write(chunk)
                rep.bytes_done += len(chunk)
                self._emit(rep, total, idx, n, it.name, 1)
            dst.flush()
            os.fsync(dst.fileno())
        return h.hexdigest()

    def _convert(self, it: MediaItem, part: Path):
        with Image.open(io.BytesIO(it.src.read_all(it.path))) as im:
            exif = im.info.get("exif")
            icc = im.info.get("icc_profile")
            rgb = im.convert("RGB")
            kw = {"quality": 92, "optimize": True}
            if exif:
                kw["exif"] = exif
            if icc:
                kw["icc_profile"] = icc
            with open(part, "wb") as fh:
                rgb.save(fh, "JPEG", **kw)
                fh.flush()
                os.fsync(fh.fileno())

    _last = 0.0

    def _emit(self, rep, total, idx, n, name, throttle):
        if not self.progress:
            return
        now = time.monotonic()
        if throttle and now - self._last < 0.1:
            return
        self._last = now
        self.progress(min(rep.bytes_done / total, 1.0), idx, n, name, rep.bytes_done, total)


# ---------------------------------------------------------------- opruimen
# Alles hieronder leest alleen. "Opruimen" betekent: niet meenemen naar de stick.

SCREEN_EXT = {".png"}
LARGE_VIDEO = 500 * 1000**2


def _quick_hash(path: str, size: int) -> str:
    """SHA-1 van grootte + eerste en laatste 256 KB: snel over de kabel."""
    raise NotImplementedError


def _quick_hash_item(it: MediaItem) -> str:
    h = hashlib.sha1(str(it.size).encode())
    h.update(it.src.head_tail(it.path, it.size))
    return h.hexdigest()


def find_duplicates(items: list[MediaItem], progress=None) -> list[list[MediaItem]]:
    """Exacte kopieën: zelfde grootte en zelfde inhoud. Oudste eerst (die blijft)."""
    by_size: dict[int, list[MediaItem]] = {}
    for it in items:
        if it.size > 0:
            by_size.setdefault(it.size, []).append(it)
    cands = [g for g in by_size.values() if len(g) > 1]
    flat = [it for g in cands for it in g]
    hashes: dict[int, str] = {}

    def h(it):
        try:
            return id(it), _quick_hash_item(it)
        except Exception:
            return id(it), None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:  # 2 van de 4 verbindingen, de rest blijft voor miniaturen
        for n, (k, v) in enumerate(ex.map(h, flat)):
            hashes[k] = v
            if progress and n % 20 == 0:
                progress(n + 1, len(flat))
    groups = []
    for g in cands:
        by_hash: dict[str, list[MediaItem]] = {}
        for it in g:
            if hashes.get(id(it)):
                by_hash.setdefault(hashes[id(it)], []).append(it)
        for grp in by_hash.values():
            if len(grp) > 1:
                groups.append(sorted(grp, key=lambda i: (i.mtime, i.name)))
    return groups


def _dhash_and_sharpness(thumb: str) -> tuple[int, float]:
    from PIL import ImageFilter, ImageStat
    with Image.open(thumb) as im:
        g = im.convert("L")
        small = g.resize((9, 8), Image.Resampling.LANCZOS)
        px = list(small.getdata())
        bits = 0
        for r in range(8):
            for c in range(8):
                bits = (bits << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
        g.thumbnail((160, 160))
        sharp = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).var[0]
    return bits, sharp


def find_similar(items: list[MediaItem], gap: float = 8.0, max_dist: int = 10,
                 progress=None) -> list[tuple[list[MediaItem], MediaItem]]:
    """Gelijkende foto's: kort na elkaar genomen en bijna hetzelfde beeld.
    Geeft (groep, scherpste) terug; de scherpste is de aanrader om te houden."""
    photos = sorted((i for i in items if i.kind == "photo" and not i.cloud
                     and Path(i.name).suffix.lower() not in SCREEN_EXT),
                    key=lambda i: i.mtime)
    runs, cur = [], []
    for it in photos:
        if cur and it.mtime - cur[-1].mtime > gap:
            if len(cur) > 1:
                runs.append(cur)
            cur = []
        cur.append(it)
    if len(cur) > 1:
        runs.append(cur)
    total = sum(len(r) for r in runs)
    out = []
    feats = {}

    def feat(it):
        t = make_thumbnail(it)
        try:
            return id(it), (_dhash_and_sharpness(t) if t else None)
        except Exception:
            return id(it), None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:  # miniaturen van iOS zelf: klein en snel
        for n, (k, v) in enumerate(ex.map(feat, [it for run in runs for it in run])):
            if v:
                feats[k] = v
            if progress and n % 10 == 0:
                progress(n + 1, total)
    for run in runs:
        grp: list[MediaItem] = []
        for it in run:
            if id(it) not in feats:
                continue
            if grp and bin(feats[id(grp[-1])][0] ^ feats[id(it)][0]).count("1") <= max_dist:
                grp.append(it)
            else:
                if len(grp) > 1:
                    out.append(grp)
                grp = [it]
        if len(grp) > 1:
            out.append(grp)
    return [(g, max(g, key=lambda i: feats[id(i)][1])) for g in out]


def cloud_only(items):
    return [i for i in items if i.cloud]


def screenshots(items):
    return [i for i in items if Path(i.name).suffix.lower() in SCREEN_EXT]


def large_videos(items):
    return sorted((i for i in items if i.kind == "video" and i.size >= LARGE_VIDEO), key=lambda i: -i.size)


def live_photos(items):
    return [i for i in items if i.live_mov is not None]
