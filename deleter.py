"""Foto's op de iPhone wissen via de cameraverbinding (PTP), niet via AFC.

Waarom niet via AFC: dan verdwijnt alleen het bestand en weet de Foto's-app
van niets (kapotte tegels, ruimte komt niet vrij). Via PTP verwerkt iOS het
wissen zelf; het item gaat naar Recent verwijderd (30 dagen terug te zetten).

Linux: gphoto2 (pakket `gphoto2`).
Windows: Windows Portable Devices (WPD), dezelfde koppeling als Windows Foto's.

Voor elk item wordt eerst gecontroleerd dat naam én grootte kloppen; alleen
dan wordt er gewist. Een item dat niet eenduidig te vinden is, blijft staan.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

WINDOWS = sys.platform.startswith("win")


class DeleteError(Exception):
    pass


def available() -> tuple[bool, str]:
    if WINDOWS:
        try:
            import comtypes  # noqa: F401
            return True, ""
        except ImportError:
            return False, "comtypes ontbreekt"
    try:
        import gphoto2  # noqa: F401
        return True, ""
    except ImportError:
        pass
    if shutil.which("gphoto2"):
        return True, ""
    return False, "Installeer gphoto2: pip install gphoto2 (of sudo apt install gphoto2)"


def delete_items(items, progress=None) -> tuple[list, list]:
    """Wist de gegeven MediaItems (en hun Live-video). Geeft (gewist, fouten) terug."""
    if not items:
        return [], []
    if WINDOWS:
        return _WpdDeleter().delete(items, progress)
    try:
        import gphoto2  # noqa: F401
        return _PyGphotoDeleter().delete(items, progress)
    except ImportError:
        return _GphotoDeleter().delete(items, progress)


class _PyGphotoDeleter:
    """Eén PTP-sessie voor alles (gphoto2-CLI leest bij elke opdracht alle items opnieuw in)."""

    def delete(self, items, progress):
        import gphoto2 as gp
        cam = gp.Camera()
        try:
            cam.init()
        except gp.GPhoto2Error as e:
            if "claim" in str(e).lower() or e.code == -53:
                raise DeleteError("De iPhone is bezet door een ander programma. Sluit dat en probeer opnieuw.")
            raise DeleteError("De iPhone is niet bereikbaar als camera. Ontgrendel hem en houd het scherm aan.")
        try:
            stores = [n for n, _ in cam.folder_list_folders("/")]
            if not stores:
                raise DeleteError("De iPhone toont geen foto's. Ontgrendel hem en probeer opnieuw.")
            store = "/" + stores[0]
            folders = [n for n, _ in cam.folder_list_folders(store)]
            if not folders:
                raise DeleteError("De iPhone is vergrendeld. Ontgrendel hem en houd het scherm aan.")
            cache = {}

            def listing(f):
                if f not in cache:
                    cache[f] = [n for n, _ in cam.folder_list_files(f"{store}/{f}")]
                return cache[f]

            def size_of(f, name):
                try:
                    return int(cam.file_get_info(f"{store}/{f}", name).file.size)
                except gp.GPhoto2Error:
                    return -1

            def find(f_obj):
                stem = os.path.splitext(f_obj.name)[0].upper()
                ext = os.path.splitext(f_obj.name)[1].upper()
                month = datetime.fromtimestamp(f_obj.mtime).strftime("%Y%m")
                near = [f for f in folders if f[:6] in (month, _shift(month, -1), _shift(month, 1))]
                hits = []
                for f in near:
                    for name in listing(f):
                        if os.path.splitext(name)[0].upper() != stem:
                            continue
                        pext = os.path.splitext(name)[1].upper()
                        if pext == ext and size_of(f, name) == f_obj.size:
                            hits.append((f, name))
                        elif ext in (".HEIC", ".HEIF") and pext in (".JPG", ".JPEG"):
                            hits.append((f, name))   # iOS zet HEIC via PTP om: andere grootte
                return hits

            done, errors = [], []
            for k, it in enumerate(items):
                hits = find(it)
                if len(hits) != 1:
                    why = "niet gevonden" if not hits else "niet eenduidig"
                    errors.append(f"{it.name}: {why} via de cameraverbinding, niet gewist")
                    continue
                f, name = hits[0]
                try:
                    cam.file_delete(f"{store}/{f}", name)
                    done.append(it)
                    cache.pop(f, None)
                except gp.GPhoto2Error as e:
                    errors.append(f"{it.name}: {e}")
                    continue
                if it.live_mov is not None:  # losse Live-video die eventueel zichtbaar blijft
                    for f2, n2 in find(it.live_mov):
                        try:
                            cam.file_delete(f"{store}/{f2}", n2)
                        except gp.GPhoto2Error:
                            pass
                if progress:
                    progress(k + 1, len(items), it.name)
            return done, errors
        finally:
            try:
                cam.exit()
            except Exception:
                pass


# ---------------------------------------------------------------- Linux
class _GphotoDeleter:
    LINE = re.compile(r"^#(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+KB")

    def _run(self, *args, timeout=600):
        # de iPhone mag maar door één programma tegelijk via PTP gebruikt worden
        try:
            r = subprocess.run(["gphoto2", *args], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise DeleteError("De iPhone reageert niet via de cameraverbinding. Ontgrendel hem, "
                              "houd het scherm aan en probeer opnieuw.")
        out = r.stdout + r.stderr
        if "Could not claim the USB device" in out:
            raise DeleteError("De iPhone is bezet door een ander programma (bijvoorbeeld de bestandsbeheerder). "
                              "Sluit dat en probeer opnieuw.")
        return out

    def _store(self):
        out = self._run("--list-folders")
        m = re.search(r"(store_[0-9a-fA-F]+)", out)
        if not m:
            raise DeleteError("De iPhone is niet bereikbaar als camera. Ontgrendel hem en houd het scherm aan.")
        store = "/" + m[1]
        out = self._run("--list-folders", "--folder", store)
        if "Invalid Storage" in out:
            raise DeleteError("De iPhone is vergrendeld. Ontgrendel hem en houd het scherm aan.")
        folders = re.findall(r"^ - (\S+)", out, re.M)
        if not folders:
            raise DeleteError("De iPhone toont geen foto's via de cameraverbinding. Ontgrendel hem en probeer opnieuw.")
        return store, folders

    def _list(self, folder):
        files = {}
        for line in self._run("--list-files", "--folder", folder).splitlines():
            m = self.LINE.match(line.strip())
            if m:
                num, name, perm, kb = int(m[1]), m[2], m[3], int(m[4])
                files.setdefault(name, []).append((num, kb, perm))
        return files

    @staticmethod
    def _kb_ok(size, kb):
        return abs(round(size / 1024) - kb) <= 1 or abs(size // 1024 - kb) <= 1

    @staticmethod
    def _stem(name):
        return os.path.splitext(name)[0].upper()

    def _candidates(self, files, f_obj):
        """Zoekt het item in een maandmap. iOS geeft HEIC via PTP vaak als JPG
        (andere naam-extensie en grootte); dan matchen we op naam zonder extensie."""
        stem, ext = self._stem(f_obj.name), os.path.splitext(f_obj.name)[1].upper()
        out = []
        for name, hits in files.items():
            if self._stem(name) != stem or name.upper().endswith(".AAE"):
                continue
            pext = os.path.splitext(name)[1].upper()
            for num, kb, _perm in hits:
                if pext == ext and self._kb_ok(f_obj.size, kb):
                    out.append((num, name, kb))
                elif ext in (".HEIC", ".HEIF") and pext in (".JPG", ".JPEG"):
                    out.append((num, name, kb))
        return out

    def delete(self, items, progress):
        store, folders = self._store()
        cache = {}

        def listing(f):
            if f not in cache:
                cache[f] = self._list(f"{store}/{f}")
            return cache[f]

        errors, plan = [], []
        for it in items:
            month = datetime.fromtimestamp(it.mtime).strftime("%Y%m")
            near = [f for f in folders if f[:6] in (month, _shift(month, -1), _shift(month, 1))]
            found = []
            for f in near:
                found += [(f, c) for c in self._candidates(listing(f), it)]
            if len(found) != 1:
                why = "niet gevonden" if not found else "niet eenduidig"
                errors.append(f"{it.name}: {why} via de cameraverbinding, niet gewist")
                continue
            plan.append((found[0][0], found[0][1], it))

        done = []
        by_folder = {}
        for f, cand, it in plan:
            by_folder.setdefault(f, []).append((cand, it))
        n = 0
        for f, entries in by_folder.items():
            path = f"{store}/{f}"
            # van hoog naar laag nummer, zodat de nummers van de rest niet verschuiven
            for (num, pname, kb), it in sorted(entries, key=lambda e: -e[0][0]):
                cur = self._list(path)
                if not any(h[0] == num and h[1] == kb for h in cur.get(pname, [])):
                    errors.append(f"{it.name}: veranderd sinds het zoeken, niet gewist")
                    continue
                out = self._run("--folder", path, "--delete-file", str(num))
                if "*** Error" in out:
                    errors.append(f"{it.name}: {out.strip().splitlines()[-1][:120]}")
                    continue
                done.append(it)
                # Live Photo: als de video als los bestand zichtbaar blijft, ook die wissen
                if it.live_mov is not None:
                    rest = self._candidates(self._list(path), it.live_mov)
                    for num2, _n, _kb in sorted(rest, key=lambda c: -c[0])[:1]:
                        self._run("--folder", path, "--delete-file", str(num2))
                n += 1
                if progress:
                    progress(n, len(plan), it.name)
        return done, errors


def _shift(month: str, d: int) -> str:
    y, m = int(month[:4]), int(month[4:]) + d
    if m == 0:
        y, m = y - 1, 12
    elif m == 13:
        y, m = y + 1, 1
    return f"{y:04d}{m:02d}"


# ---------------------------------------------------------------- Windows
class _WpdDeleter:
    """Wissen via Windows Portable Devices (IPortableDeviceContent::Delete)."""

    def delete(self, items, progress):
        try:
            import comtypes
            import comtypes.client
        except ImportError:
            raise DeleteError("comtypes ontbreekt")
        comtypes.CoInitialize()
        try:
            api = comtypes.client.GetModule("portabledeviceapi.dll")
            types = comtypes.client.GetModule("portabledevicetypes.dll")
            mgr = comtypes.client.CreateObject(api.PortableDeviceManager,
                                               interface=api.IPortableDeviceManager)
            n = comtypes.c_ulong(0)
            mgr.GetDevices(comtypes.POINTER(comtypes.c_wchar_p)(), comtypes.pointer(n))
            ids = (comtypes.c_wchar_p * n.value)()
            mgr.GetDevices(ids, comtypes.pointer(n))
            dev_id = None
            for d in ids:
                name = self._friendly(mgr, d)
                if "iphone" in name.lower() or "apple" in name.lower():
                    dev_id = d
                    break
            if dev_id is None:
                raise DeleteError("Geen iPhone gevonden. Ontgrendel hem en installeer Apple Apparaten of iTunes.")
            client = comtypes.client.CreateObject(types.PortableDeviceValues,
                                                  interface=types.IPortableDeviceValues)
            dev = comtypes.client.CreateObject(api.PortableDeviceFTM, interface=api.IPortableDevice)
            dev.Open(dev_id, client)
            content = dev.Content()
            props = content.Properties()
            index = self._index(content, props)
            done, errors = [], []
            targets = []
            for it in items:
                targets.append((it, it))
                if it.live_mov is not None:
                    targets.append((it.live_mov, it))
            failed = set()
            for k, (f_obj, owner) in enumerate(targets):
                hits = [oid for oid, size in index.get(f_obj.name.upper(), []) if size in (f_obj.size, -1)]
                if len(hits) != 1:
                    if f_obj is owner:
                        errors.append(f"{owner.name}: niet eenduidig gevonden, niet gewist")
                        failed.add(id(owner))
                    continue
                if id(owner) in failed:
                    continue
                coll = comtypes.client.CreateObject(types.PortableDevicePropVariantCollection,
                                                    interface=types.IPortableDevicePropVariantCollection)
                var = types.tag_inner_PROPVARIANT()
                var.vt = 31  # VT_LPWSTR
                var.data.pwszVal = hits[0]
                coll.Add(var)
                try:
                    content.Delete(0, coll, None)   # PORTABLE_DEVICE_DELETE_NO_RECURSION
                    if f_obj is owner:
                        done.append(owner)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{f_obj.name}: {e}")
                    failed.add(id(owner))
                if progress:
                    progress(k + 1, len(targets), f_obj.name)
            dev.Close()
            return done, errors
        finally:
            comtypes.CoUninitialize()

    @staticmethod
    def _friendly(mgr, dev_id):
        import comtypes
        n = comtypes.c_ulong(0)
        try:
            mgr.GetDeviceFriendlyName(dev_id, None, comtypes.pointer(n))
            buf = comtypes.create_unicode_buffer(n.value)
            mgr.GetDeviceFriendlyName(dev_id, buf, comtypes.pointer(n))
            return buf.value
        except Exception:
            return ""

    def _index(self, content, props):
        """Alle bestanden op het toestel: NAAM -> [(object-id, grootte)]."""
        import comtypes.client
        types = comtypes.client.GetModule("portabledevicetypes.dll")
        from comtypes import GUID
        fmt = GUID("{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}")
        key_name = types._tagpropertykey()
        key_name.fmtid, key_name.pid = fmt, 12   # WPD_OBJECT_ORIGINAL_FILE_NAME
        key_size = types._tagpropertykey()
        key_size.fmtid, key_size.pid = fmt, 11   # WPD_OBJECT_SIZE
        index = {}
        stack = ["DEVICE"]
        seen = 0
        while stack and seen < 200000:
            parent = stack.pop()
            enum = content.EnumObjects(0, parent, None)
            while True:
                ids = (comtypes.c_wchar_p * 64)()
                got = comtypes.c_ulong(0)
                try:
                    enum.Next(64, ids, comtypes.pointer(got))
                except Exception:
                    break
                if got.value == 0:
                    break
                for oid in ids[:got.value]:
                    seen += 1
                    try:
                        vals = props.GetValues(oid, None)
                        name = vals.GetStringValue(key_name)
                    except Exception:
                        stack.append(oid)
                        continue
                    if "." in name:
                        try:
                            size = int(vals.GetUnsignedLargeIntegerValue(key_size))
                        except Exception:
                            size = -1
                        index.setdefault(name.upper(), []).append((oid, size))
                    else:
                        stack.append(oid)
        return index


if __name__ == "__main__":  # pragma: no cover
    print(available())
    _ = os
