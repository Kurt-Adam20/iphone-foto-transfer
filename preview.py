"""Voorbeeldweergave: foto groot bekijken, video en Live Photo afspelen.

Pijl links/rechts = vorige/volgende, spatie = meenemen aan/uit, Esc = terug.
Video's van de iPhone worden eerst naar een tijdelijke map op deze computer
gelezen (alleen lezen, op de iPhone verandert niets) en daarna afgespeeld.
"""
from __future__ import annotations

import hashlib
import os
import threading
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

import core  # noqa: E402
from core import human_size  # noqa: E402
from swipe import load_preview  # noqa: E402

PREVIEW_DIR = core.CACHE_DIR / "preview"


def _local_copy(src, path: str, size: int, progress, cancel: threading.Event) -> str | None:
    """Geeft een lokaal pad terug; leest zo nodig het bestand van de iPhone in een cachemap."""
    lp = src.local_path(path)
    if lp:
        return lp
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    out = PREVIEW_DIR / (hashlib.sha1(f"{path}|{size}".encode()).hexdigest()[:16] + os.path.splitext(path)[1])
    if out.exists() and out.stat().st_size == size:
        return str(out)
    _trim_cache()
    tmp = str(out) + ".part"
    done = 0
    with src.open(path) as fh, open(tmp, "wb") as w:
        while True:
            if cancel.is_set():
                w.close()
                os.unlink(tmp)
                return None
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            w.write(buf)
            done += len(buf)
            progress(done / size if size else 0)
    os.replace(tmp, out)
    return str(out)


_HW = None


def can_play_hevc() -> bool:
    """Heeft GStreamer een H.265-decoder? Zo niet, dan zetten we om voor het voorbeeld."""
    global _HW
    if _HW is None:
        _HW = False
        try:
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
            Gst.init(None)
            _HW = any(Gst.ElementFactory.find(n) for n in (
                "avdec_h265", "vah265dec", "vaapih265dec", "nvh265dec", "d3d11h265dec", "mfh265dec", "vtdec"))
        except Exception:
            _HW = False
    return _HW


def playable(path: str, duration_cb, progress, cancel: threading.Event) -> str | None:
    """Pad dat GTK kan afspelen: het origineel of een snelle VP9-omzetting (alleen voor het voorbeeld)."""
    if can_play_hevc():
        return path
    import subprocess
    out = path.rsplit(".", 1)[0] + ".preview.webm"
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    ff = core.ffmpeg_exe()
    if not ff:
        return path
    tmp = out + ".part.webm"
    cmd = [ff, "-v", "error", "-y", "-i", path, "-vf", "scale=-2:'min(720,ih)'",
           "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1", "-b:v", "2M",
           "-c:a", "libopus", "-b:a", "96k", "-progress", "pipe:1", "-nostats", tmp]
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          **core._no_window())
    dur = duration_cb()
    for line in pr.stdout:
        if cancel.is_set():
            pr.kill()
            break
        if line.startswith("out_time_us=") and dur:
            try:
                progress(min(1.0, int(line.split("=")[1]) / 1e6 / dur))
            except ValueError:
                pass
    pr.wait()
    if cancel.is_set() or pr.returncode != 0:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None if cancel.is_set() else path
    os.replace(tmp, out)
    return out


def _duration(path: str) -> float:
    import re
    import subprocess
    ff = core.ffmpeg_exe()
    try:
        r = subprocess.run([ff, "-i", path], capture_output=True, text=True, timeout=20, **core._no_window())
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    except Exception:
        pass
    return 0.0


def _trim_cache(limit=2 * 1024 ** 3):
    try:
        files = sorted(PREVIEW_DIR.iterdir(), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for p in files:
            if total <= limit:
                break
            total -= p.stat().st_size
            p.unlink()
    except OSError:
        pass


class PreviewPage(Gtk.Box):
    def __init__(self, on_close, on_toggle):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("preview-page")
        self.on_close = on_close
        self.on_toggle = on_toggle  # (obj) -> zet selectie om
        self.objs = []
        self.pos = 0
        self.cancel = threading.Event()
        self.gen = 0

        top = Gtk.Box(spacing=8)
        top.add_css_class("swipe-top")
        back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Terug (Esc)")
        back.add_css_class("flat")
        back.connect("clicked", lambda *_: self.close())
        top.append(back)
        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.title = Gtk.Label(xalign=0)
        self.title.add_css_class("swipe-date")
        self.sub = Gtk.Label(xalign=0)
        self.sub.add_css_class("dim-label")
        self.sub.add_css_class("caption")
        tbox.append(self.title)
        tbox.append(self.sub)
        top.append(tbox)
        self.live_btn = Gtk.Button(label="Live afspelen")
        self.live_btn.add_css_class("pill-btn")
        self.live_btn.connect("clicked", lambda *_: self._play_live())
        top.append(self.live_btn)
        self.sel_btn = Gtk.ToggleButton(label="Meenemen")
        self.sel_btn.add_css_class("pill-btn")
        self.sel_handler = self.sel_btn.connect("toggled", self._toggled)
        top.append(self.sel_btn)
        self.count = Gtk.Label()
        self.count.add_css_class("numeric")
        self.count.add_css_class("swipe-count")
        top.append(self.count)
        self.append(top)

        body = Gtk.Overlay(vexpand=True)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
        self.pic.set_margin_start(16)
        self.pic.set_margin_end(16)
        self.pic.set_margin_bottom(16)
        self.stack.add_named(self.pic, "photo")
        self.video = Gtk.Video(autoplay=True)
        self.video.set_margin_start(16)
        self.video.set_margin_end(16)
        self.video.set_margin_bottom(16)
        self.stack.add_named(self.video, "video")
        lbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, halign=Gtk.Align.CENTER,
                       valign=Gtk.Align.CENTER)
        self.load_lbl = Gtk.Label(label="Laden…")
        self.load_lbl.add_css_class("dim-label")
        self.load_bar = Gtk.ProgressBar(width_request=260)
        lbox.append(self.load_lbl)
        lbox.append(self.load_bar)
        self.stack.add_named(lbox, "loading")
        body.set_child(self.stack)
        for icon, d, al in (("go-previous-symbolic", -1, Gtk.Align.START), ("go-next-symbolic", 1, Gtk.Align.END)):
            b = Gtk.Button(icon_name=icon, halign=al, valign=Gtk.Align.CENTER)
            b.add_css_class("circular")
            b.add_css_class("osd")
            b.set_margin_start(20)
            b.set_margin_end(20)
            b.connect("clicked", lambda _b, d=d: self.step(d))
            body.add_overlay(b)
        self.append(body)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

    # ------------------------------------------------------------
    def open(self, objs, obj):
        self.objs = list(objs)
        self.pos = self.objs.index(obj) if obj in self.objs else 0
        self._show()
        self.grab_focus()

    def close(self):
        self._stop()
        self.on_close()

    def step(self, d):
        if not self.objs:
            return
        self.pos = (self.pos + d) % len(self.objs)
        self._show()

    def _stop(self):
        self.cancel.set()
        self.cancel = threading.Event()
        self.gen += 1
        st = self.video.get_media_stream()
        if st is not None:
            st.pause()
        self.video.set_file(None)

    def _show(self):
        self._stop()
        obj = self.objs[self.pos]
        it = obj.item
        dt = datetime.fromtimestamp(it.mtime)
        self.title.set_label(f"{dt.day} {core.MONTHS[dt.month - 1]} {dt.year} · {dt:%H:%M}")
        kind = "Video" if it.kind == "video" else ("Live Photo" if it.live_mov else "Foto")
        self.sub.set_label(f"{it.name} · {kind} · {human_size(it.total_size(True))}"
                           + (" · alleen in iCloud" if it.cloud else ""))
        self.count.set_label(f"{self.pos + 1}/{len(self.objs)}")
        self.sel_btn.handler_block(self.sel_handler)
        self.sel_btn.set_active(it.selected)
        self.sel_btn.set_sensitive(not it.cloud)
        self.sel_btn.handler_unblock(self.sel_handler)
        self.live_btn.set_visible(it.live_mov is not None and not it.cloud)
        if it.kind == "video" and not it.cloud:
            self._load_video(it.src, it.path, it.size, loop=False)
        else:
            self._load_photo(obj)

    def _load_photo(self, obj):
        gen = self.gen
        if obj.texture is not None:
            self.pic.set_paintable(obj.texture)
            self.stack.set_visible_child_name("photo")
        else:
            self.load_lbl.set_label("Laden…")
            self.load_bar.set_visible(False)
            self.stack.set_visible_child_name("loading")

        def work():
            import source
            source.PRIORITY.fast = True
            tex = load_preview(obj.item)

            def put():
                if gen == self.gen and tex is not None:
                    self.pic.set_paintable(tex)
                    self.stack.set_visible_child_name("photo")
                return False
            GLib.idle_add(put)
        threading.Thread(target=work, daemon=True).start()

    def _play_live(self):
        it = self.objs[self.pos].item
        if it.live_mov is not None:
            self._stop()
            self._load_video(it.src, it.live_mov.path, it.live_mov.size, loop=True)

    def _load_video(self, src, path, size, loop):
        gen = self.gen
        cancel = self.cancel
        self.load_lbl.set_label(f"Video laden · {human_size(size)}")
        self.load_bar.set_visible(True)
        self.load_bar.set_fraction(0)
        self.stack.set_visible_child_name("loading")

        def prog(f):
            GLib.idle_add(lambda: (gen == self.gen and self.load_bar.set_fraction(f), False)[1])

        def work():
            import source
            source.PRIORITY.fast = True
            try:
                local = _local_copy(src, path, size, prog, cancel)
                if local and not can_play_hevc():
                    GLib.idle_add(lambda: (gen == self.gen and self.load_lbl.set_label(
                        "Video klaarzetten voor het voorbeeld\u2026"), False)[1])
                    local = playable(local, lambda: _duration(local), prog, cancel)
                err = None
            except Exception as e:  # noqa: BLE001
                local, err = None, str(e)

            def put():
                if gen != self.gen:
                    return False
                if local:
                    self.video.set_loop(loop)
                    self.video.set_file(Gio.File.new_for_path(local))
                    self.stack.set_visible_child_name("video")
                elif err:
                    self.load_lbl.set_label(f"Kan video niet laden: {err}")
                    self.load_bar.set_visible(False)
                return False
            GLib.idle_add(put)
        threading.Thread(target=work, daemon=True).start()

    def _toggled(self, btn):
        obj = self.objs[self.pos]
        self.on_toggle(obj, btn.get_active())

    def _key(self, ctl, keyval, code, state):
        k = Gdk.keyval_name(keyval)
        if k == "Left":
            self.step(-1)
        elif k == "Right":
            self.step(1)
        elif k == "Escape":
            self.close()
        elif k == "space":
            if self.sel_btn.get_sensitive():
                self.sel_btn.set_active(not self.sel_btn.get_active())
        else:
            return False
        return True
