"""iPhone en USB-sticks vinden, koppelen en netjes ontkoppelen (Linux en Windows).

iPhone, in deze volgorde:
1. ifuse (Linux, als geïnstalleerd): fotobibliotheek gekoppeld met FUSE-optie 'ro'
2. AFC via pymobiledevice3 (Linux en Windows): de app praat zelf met de iPhone
   en gebruikt alleen lees-opdrachten
3. gvfs-afc (Linux): koppeling via GNOME, de app leest daar alleen uit
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

from core import CACHE_DIR, WINDOWS, apple_usb_present, free_space, fs_type, sync_disks
from source import AfcSource, LocalSource

if not WINDOWS:
    from gi.repository import Gio, GLib


@dataclass
class Phone:
    name: str
    src: object
    backend: str          # "ifuse", "afc", "gvfs" of "test"
    mount: object = None  # Gio.Mount bij gvfs
    mountpoint: str = ""

    @property
    def readonly_note(self):
        return {"ifuse": "alleen-lezen gekoppeld", "afc": "alleen lezen via AFC",
                "gvfs": "alleen lezen door deze app", "test": "testmap"}.get(self.backend, "")


@dataclass
class Stick:
    name: str
    path: str
    free: int
    total: int
    fstype: str
    mount: object = None  # Gio.Mount (Linux) of stationsletter (Windows)
    kind: str = "usb"     # "usb" of "folder"


class PhoneState:
    NONE = "none"           # geen Apple-toestel aan USB
    LOCKED = "locked"       # wel aangesloten, nog niet vertrouwd / vergrendeld
    READY = "ready"


def has_ifuse() -> bool:
    return bool(shutil.which("ifuse") and shutil.which("idevice_id") and shutil.which("idevicepair"))


def has_afc() -> bool:
    try:
        import pymobiledevice3  # noqa: F401
        return True
    except Exception:
        return False


def _afc_error_text(exc: Exception) -> str:
    n = type(exc).__name__
    if "Password" in n:
        return "Ontgrendel je iPhone."
    if "Pairing" in n or "Pair" in n:
        return "Tik op Vertrouw op je iPhone en voer je toegangscode in."
    if "Denied" in n:
        return "Op de iPhone is Niet vertrouwen gekozen. Koppel de kabel los en weer aan."
    if "NoDevice" in n or "ConnectionFailed" in n or "Refused" in n:
        return ""
    return f"{n}: {exc}"[:200]


# ------------------------------------------------------------------ Linux gvfs

def _afc_mounts():
    vm = Gio.VolumeMonitor.get()
    for m in vm.get_mounts():
        root = m.get_root()
        uri = root.get_uri() if root else ""
        if uri.startswith("afc://") and ":" not in uri[6:].rstrip("/"):
            yield m


def _afc_volumes():
    vm = Gio.VolumeMonitor.get()
    for v in vm.get_volumes():
        root = v.get_activation_root()
        uri = root.get_uri() if root else ""
        if uri.startswith("afc://") and ":" not in uri[6:].rstrip("/"):
            yield v


def _any_afc_volume():
    vm = Gio.VolumeMonitor.get()
    return any((v.get_activation_root() and v.get_activation_root().get_uri().startswith("afc://"))
               for v in vm.get_volumes())


# ------------------------------------------------------------------ detectie

def detect_phone(prefer: str | None = None) -> tuple[str, Phone | None, str]:
    """Geeft (status, Phone of None, melding)."""
    # 1. ifuse
    if not WINDOWS and prefer in (None, "ifuse") and has_ifuse():
        ids = subprocess.run(["idevice_id", "-l"], capture_output=True, text=True).stdout.split()
        if ids:
            udid = ids[0]
            val = subprocess.run(["idevicepair", "-u", udid, "validate"], capture_output=True, text=True)
            if val.returncode != 0:
                pair = subprocess.run(["idevicepair", "-u", udid, "pair"], capture_output=True, text=True)
                if pair.returncode != 0:
                    return PhoneState.LOCKED, None, (pair.stdout + pair.stderr).strip()
            mnt = CACHE_DIR / f"iphone-{udid[:8]}"
            mnt.mkdir(parents=True, exist_ok=True)
            if not os.path.ismount(mnt):
                r = subprocess.run(["ifuse", "-u", udid, str(mnt), "-o", "ro"], capture_output=True, text=True)
                if r.returncode != 0:
                    return PhoneState.LOCKED, None, (r.stdout + r.stderr).strip()
            name = subprocess.run(["ideviceinfo", "-u", udid, "-k", "DeviceName"],
                                  capture_output=True, text=True).stdout.strip() or "iPhone"
            return PhoneState.READY, Phone(name, LocalSource(str(mnt / "DCIM"), name, True), "ifuse", None, str(mnt)), ""
    # 2. AFC met pymobiledevice3
    afc_msg = ""
    if prefer in (None, "afc") and has_afc():
        src = AfcSource()
        try:
            src.connect()
            return PhoneState.READY, Phone(src.name, src, "afc"), ""
        except Exception as e:  # noqa: BLE001
            src.close()
            afc_msg = _afc_error_text(e)
            if afc_msg:
                return PhoneState.LOCKED, None, afc_msg
    if WINDOWS:
        if not has_afc():
            return PhoneState.NONE, None, "pymobiledevice3 ontbreekt"
        return PhoneState.NONE, None, ""
    # 3. gvfs-afc
    if prefer in (None, "gvfs"):
        for m in _afc_mounts():
            root = m.get_root().get_path()
            if root and os.path.isdir(os.path.join(root, "DCIM")):
                return PhoneState.READY, Phone(m.get_name(), LocalSource(os.path.join(root, "DCIM"), m.get_name()),
                                               "gvfs", m, root), ""
        if _any_afc_volume() or apple_usb_present():
            return PhoneState.LOCKED, None, afc_msg
    return PhoneState.NONE, None, ""


def try_mount_phone(callback):
    """Linux/gvfs: koppel de fotobibliotheek (dit kan 'Vertrouw deze computer' tonen)."""
    if WINDOWS:
        callback(False, "")
        return
    vols = list(_afc_volumes())
    if not vols:
        # gvfs toont soms alleen het documentenvolume (afc://UDID:3/). Koppel dan
        # zelf de fotobibliotheek op afc://UDID/.
        vm = Gio.VolumeMonitor.get()
        udids = {v.get_uuid() for v in vm.get_volumes()
                 if v.get_activation_root() and v.get_activation_root().get_uri().startswith("afc://")}
        udids.discard(None)
        if not udids:
            callback(False, "")
            return
        f = Gio.File.new_for_uri(f"afc://{sorted(udids)[0]}/")

        def done_file(ff, res):
            try:
                ff.mount_enclosing_volume_finish(res)
                callback(True, "")
            except GLib.Error as e:
                if e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.ALREADY_MOUNTED):
                    callback(True, "")
                else:
                    callback(False, e.message)

        f.mount_enclosing_volume(Gio.MountMountFlags.NONE, None, None, done_file)
        return

    def done(vol, res):
        try:
            vol.mount_finish(res)
            callback(True, "")
        except GLib.Error as e:
            callback(False, e.message)

    for v in vols:
        if v.get_mount() is None:
            v.mount(Gio.MountMountFlags.NONE, None, None, done)
            return
    callback(True, "")


# ------------------------------------------------------------------ sticks

def _list_sticks_windows() -> list[Stick]:
    import ctypes
    import string
    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    out = []
    for i, letter in enumerate(string.ascii_uppercase):
        if not (mask >> i) & 1:
            continue
        root = f"{letter}:\\"
        if k32.GetDriveTypeW(root) != 2:  # DRIVE_REMOVABLE
            continue
        label = ctypes.create_unicode_buffer(261)
        if not k32.GetVolumeInformationW(root, label, 261, None, None, None, None, 0):
            continue  # geen medium
        try:
            free, total = free_space(root)
        except OSError:
            continue
        name = f"{label.value or 'USB-stick'} ({letter}:)"
        out.append(Stick(name, root, free, total, fs_type(root), letter))
    return out


def list_sticks() -> list[Stick]:
    if WINDOWS:
        return _list_sticks_windows()
    out = []
    vm = Gio.VolumeMonitor.get()
    seen = set()
    for m in vm.get_mounts():
        root = m.get_root()
        path = root.get_path() if root else None
        if not path or path in seen or (root.get_uri() or "").startswith("afc://"):
            continue
        drive = m.get_drive()
        removable = m.can_eject() or (drive is not None and (drive.is_removable() or drive.is_media_removable()))
        if not removable and not path.startswith(("/media/", "/run/media/")):
            continue
        if "/gvfs/" in path:
            continue
        try:
            free, total = free_space(path)
        except OSError:
            continue
        seen.add(path)
        out.append(Stick(m.get_name(), path, free, total, fs_type(path), m))
    return out


# ------------------------------------------------------------------ ontkoppelen

def unmount_phone(phone: Phone, callback):
    if phone.backend == "afc":
        phone.src.close()
        callback(True, "")
        return
    if phone.backend == "ifuse":
        r = subprocess.run(["fusermount", "-u", phone.mountpoint], capture_output=True, text=True)
        callback(r.returncode == 0, r.stderr.strip())
        return
    if phone.backend == "gvfs" and phone.mount is not None:
        def done(m, res):
            try:
                m.unmount_with_operation_finish(res)
                callback(True, "")
            except GLib.Error as e:
                callback(False, e.message)
        phone.mount.unmount_with_operation(Gio.MountUnmountFlags.NONE, None, None, done)
        return
    callback(True, "")


def pictures_dir() -> str:
    if WINDOWS:
        return os.path.join(os.path.expanduser("~"), "Pictures")
    try:
        from gi.repository import GLib as _G
        d = _G.get_user_special_dir(_G.UserDirectory.DIRECTORY_PICTURES)
        if d:
            return d
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Afbeeldingen")


def folder_dest(path: str, name: str) -> Stick:
    os.makedirs(path, exist_ok=True)
    free, total = free_space(path)
    return Stick(name, path, free, total, fs_type(path), None, "folder")


def eject_stick(stick: Stick, callback):
    sync_disks()
    m = stick.mount
    if m is None:
        callback(True, "")
        return
    if WINDOWS:
        ps = ("$d=(New-Object -ComObject Shell.Application).Namespace(17).ParseName('%s:');"
              "if($d){$d.InvokeVerb('Eject')}" % m)
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           creationflags=0x08000000)
        callback(r.returncode == 0, r.stderr.strip())
        return

    def done(mm, res):
        try:
            if mm.can_eject():
                mm.eject_with_operation_finish(res)
            else:
                mm.unmount_with_operation_finish(res)
            callback(True, "")
        except GLib.Error as e:
            callback(False, e.message)

    if m.can_eject():
        m.eject_with_operation(Gio.MountUnmountFlags.NONE, None, None, done)
    else:
        m.unmount_with_operation(Gio.MountUnmountFlags.NONE, None, None, done)
