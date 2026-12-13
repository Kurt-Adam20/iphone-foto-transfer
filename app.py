#!/usr/bin/env python3
"""iPhone Foto Transfer: foto's en video's van een iPhone naar een USB-stick.

Start:  ./start.sh
Test zonder toestel:  ./start.sh --bron /pad/naar/DCIM --doel /pad/naar/map
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

def _early_log():
    """Log zo vroeg mogelijk: de Windows-exe heeft geen console, en een crash bij het
    laden van GTK zou anders onzichtbaar blijven."""
    path = None
    if "--log" in sys.argv[:-1]:
        path = sys.argv[sys.argv.index("--log") + 1]
    elif sys.stdout is None or getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "iPhoneFotoTransfer", "app-log.txt")
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        fh = open(path, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh
        import faulthandler
        faulthandler.enable(fh)
        print(f"--- start {time.strftime('%Y-%m-%d %H:%M:%S')} frozen={getattr(sys, 'frozen', False)} "
              f"exe={sys.executable}", flush=True)
    except OSError:
        pass


_early_log()

if sys.platform.startswith("win") and getattr(sys, "frozen", False):
    # in de exe: GTK-gegevens (schema's, pictogrammen) staan naast de exe
    _base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    _schemas = os.path.join(_base, "share", "glib-2.0", "schemas")
    if os.path.isdir(_schemas):
        os.environ.setdefault("GSETTINGS_SCHEMA_DIR", _schemas)
    os.environ.setdefault("XDG_DATA_DIRS", os.path.join(_base, "share"))
    # GTK 4 (niet GTK 3): typelibs en DLL's staan in de exe-map
    os.environ["GI_TYPELIB_PATH"] = os.path.join(_base, "gi_typelibs")
    os.add_dll_directory(_base)
    print("typelibs:", [f for f in os.listdir(os.environ["GI_TYPELIB_PATH"]) if f.startswith(("Gtk", "Adw"))]
          if os.path.isdir(os.environ["GI_TYPELIB_PATH"]) else "geen", flush=True)
    print("share aanwezig:", sorted(os.listdir(os.path.join(_base, "share")))
          if os.path.isdir(os.path.join(_base, "share")) else "nee", flush=True)

if sys.platform.startswith("win") and not getattr(sys, "frozen", False):
    # Windows-Python zoekt DLL's niet via PATH: wijs de GTK-map expliciet aan
    for _d in (os.environ.get("GTK_BIN"), r"C:\gtk\bin"):
        if _d and os.path.isdir(_d):
            os.add_dll_directory(_d)

print("gi laden", flush=True)
import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

print("GTK geladen", Gtk.get_major_version(), Gtk.get_minor_version(), flush=True)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import core  # noqa: E402
import deleter  # noqa: E402
import devices  # noqa: E402
from source import LocalSource  # noqa: E402
from preview import PreviewPage  # noqa: E402
from swipe import SwipePage  # noqa: E402
from core import Copier, MediaItem, human_size, month_label  # noqa: E402

APP_ID = "nl.lokaal.iPhoneFotoTransfer"


def nl_int(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def plural(n: int, one: str, many: str) -> str:
    return f"{nl_int(n)} {one if n == 1 else many}"


# --------------------------------------------------------------------- model

class MediaObj(GObject.Object):
    __gtype_name__ = "MediaObj"
    selected = GObject.Property(type=bool, default=False)
    texture = GObject.Property(type=Gdk.Texture)
    role = GObject.Property(type=str, default="")

    def __init__(self, item: MediaItem):
        super().__init__()
        self.item = item
        self.future = None


# --------------------------------------------------------------------- ui bits

def section_label(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.add_css_class("section-title")
    return lbl


def dim(text: str = "", xalign=0) -> Gtk.Label:
    lbl = Gtk.Label(label=text, xalign=xalign, wrap=True)
    lbl.add_css_class("dim-label")
    return lbl


def _fast_thread():
    import source
    source.PRIORITY.fast = True


class Window(Adw.ApplicationWindow):
    def __init__(self, app, args):
        super().__init__(application=app, title="iPhone Foto Transfer")
        self.args = args
        self.set_default_size(1180, 760)
        self.phone: devices.Phone | None = None
        self.items: list[MediaItem] = []
        self.objs: list[MediaObj] = []
        self.months: "OrderedDict[str, list[MediaObj]]" = OrderedDict()
        self.filter_month: str | None = None
        self.filter_clean: str | None = None
        self.clean: dict = {}
        self.roles: dict = {}
        self.sticks: list[devices.Stick] = []
        self.stick: devices.Stick | None = None
        self.copier: Copier | None = None
        self.pool = ThreadPoolExecutor(max_workers=3, initializer=_fast_thread)
        self.state = None
        self.mount_attempt = 0.0
        self.scanning = False
        self._month_checks: dict[str, Gtk.CheckButton] = {}
        self._updating_checks = False

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        split = Adw.NavigationSplitView()
        split.set_min_sidebar_width(250)
        split.set_max_sidebar_width(300)
        self.toasts.set_child(split)
        split.set_sidebar(self._build_sidebar())
        split.set_content(self._build_content())

        if not core.WINDOWS:
            vm = Gio.VolumeMonitor.get()
            for sig in ("mount-added", "mount-removed", "volume-added", "volume-removed"):
                vm.connect(sig, lambda *a: GLib.timeout_add(400, self._refresh_devices_once))

        self.refresh_sticks()
        self._set_page("empty")
        GLib.idle_add(self._refresh_devices_once)
        GLib.timeout_add_seconds(2, self._poll)
        if args.screenshot and not args.bron and not args.kopieer:
            GLib.timeout_add(int(args.na * 1000), self._shot_and_quit)

    # ------------------------------------------------------------ sidebar
    def _build_sidebar(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        hb.set_show_title(False)
        tv.add_top_bar(hb)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_bottom(16)

        box.append(section_label("iPhone"))
        self.phone_name = Gtk.Label(label="Niet aangesloten", xalign=0, wrap=True)
        self.phone_name.add_css_class("phone-name")
        self.phone_info = dim("Sluit je iPhone aan met een kabel")
        self.phone_info.add_css_class("caption")
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        pbox.add_css_class("side-block")
        pbox.append(self.phone_name)
        self.phone_model = dim("")
        self.phone_model.add_css_class("caption")
        self.phone_model.set_visible(False)
        pbox.append(self.phone_model)
        self.phone_space = Gtk.LevelBar(min_value=0, max_value=1)
        self.phone_space.add_css_class("space")
        self.phone_space.set_margin_top(6)
        self.phone_space.set_visible(False)
        pbox.append(self.phone_space)
        self.phone_free = Gtk.Label(xalign=0, wrap=True)
        self.phone_free.add_css_class("caption")
        self.phone_free.set_visible(False)
        pbox.append(self.phone_free)
        pbox.append(self.phone_info)
        box.append(pbox)

        box.append(section_label("Opruimen"))
        self.clean_list = Gtk.ListBox()
        self.clean_list.add_css_class("navigation-sidebar")
        self.clean_list.connect("row-activated", self._on_clean_row)
        self.clean_rows = {}
        for key, title in CLEAN_CATS:
            row = Gtk.ListBoxRow()
            b = Gtk.Box(spacing=8)
            b.append(Gtk.Label(label=title, xalign=0, hexpand=True))
            val = dim("", 1)
            val.set_wrap(False)
            val.add_css_class("numeric")
            val.add_css_class("caption")
            b.append(val)
            row.set_child(b)
            row._key = key
            self.clean_rows[key] = val
            self.clean_list.append(row)
        self.clean_list.set_visible(False)
        self.clean_hint = dim("Verschijnt zodra de iPhone gelezen is")
        self.clean_hint.add_css_class("caption")
        self.clean_hint.set_margin_start(6)
        box.append(self.clean_list)
        box.append(self.clean_hint)

        box.append(section_label("Maanden"))
        self.month_list = Gtk.ListBox()
        self.month_list.add_css_class("navigation-sidebar")
        self.month_list.connect("row-activated", self._on_month_row)
        box.append(self.month_list)

        box.append(section_label("Bestemming"))
        self.stick_list = Gtk.ListBox()
        self.stick_list.add_css_class("navigation-sidebar")
        self.stick_list.connect("row-activated", self._on_stick_row)
        box.append(self.stick_list)
        self.stick_hint = dim("Steek een USB-stick in de laptop")
        self.stick_hint.add_css_class("caption")
        self.stick_hint.set_margin_start(6)
        box.append(self.stick_hint)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(box)
        tv.set_content(sw)
        return Adw.NavigationPage(title="Importeren", child=tv)

    # ------------------------------------------------------------ content
    def _build_content(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        self.wtitle = Adw.WindowTitle(title="iPhone Foto Transfer", subtitle="")
        hb.set_title_widget(self.wtitle)
        self.import_btn = Gtk.Button(label="Importeer")
        self.import_btn.add_css_class("suggested-action")
        self.import_btn.add_css_class("pill-btn")
        self.import_btn.connect("clicked", self.on_import)
        hb.pack_end(self.import_btn)
        self.skip_btn = Gtk.Button(label="Niet meenemen")
        self.skip_btn.add_css_class("pill-btn")
        self.skip_btn.connect("clicked", self.on_skip_clean)
        self.skip_btn.set_visible(False)
        hb.pack_end(self.skip_btn)
        self.swipe_btn = Gtk.Button(label="Swipen", tooltip_text="Foto's één voor één beoordelen: "
                                    "rechts = meenemen, links = niet, omhoog/omlaag = twijfel")
        self.swipe_btn.add_css_class("pill-btn")
        self.swipe_btn.connect("clicked", self.on_swipe)
        hb.pack_end(self.swipe_btn)
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Opnieuw inlezen")
        self.refresh_btn.add_css_class("flat")
        self.refresh_btn.connect("clicked", lambda *_: self.on_refresh())
        hb.pack_start(self.refresh_btn)
        self.selall_btn = Gtk.Button(label="Selecteer alles")
        self.selall_btn.add_css_class("flat")
        self.selall_btn.connect("clicked", self.on_select_all)
        hb.pack_end(self.selall_btn)
        tv.add_top_bar(hb)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=180)

        # leeg
        self.empty_page = Adw.StatusPage(icon_name="phone-symbolic", title="Sluit je iPhone aan",
                                         description="Gebruik een USB-kabel en ontgrendel de iPhone.\n"
                                                     "Je foto's blijven op de iPhone staan, er wordt niets gewist.")
        self.stack.add_named(self.empty_page, "empty")

        # vertrouwen
        trust = Adw.StatusPage(icon_name="dialog-password-symbolic", title="Vertrouw deze computer")
        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, halign=Gtk.Align.CENTER)
        tbox.add_css_class("steps")
        for i, txt in enumerate(["Ontgrendel je iPhone met je toegangscode of Face ID.",
                                 "Tik op Vertrouw bij de vraag “Vertrouw deze computer?”",
                                 "Voer je toegangscode in als de iPhone erom vraagt.",
                                 "Laat de iPhone ontgrendeld tot de foto's hier verschijnen."], 1):
            row = Gtk.Box(spacing=14)
            row.add_css_class("step-row")
            n = Gtk.Label(label=str(i))
            n.add_css_class("step-num")
            row.append(n)
            row.append(Gtk.Label(label=txt, xalign=0, wrap=True, max_width_chars=48))
            tbox.append(row)
        self.trust_msg = dim("", 0.5)
        self.trust_msg.set_margin_top(12)
        tbox.append(self.trust_msg)
        retry = Gtk.Button(label="Opnieuw proberen", halign=Gtk.Align.CENTER)
        retry.add_css_class("pill-btn")
        retry.set_margin_top(18)
        retry.connect("clicked", lambda *_: self._try_mount(force=True))
        tbox.append(retry)
        trust.set_child(tbox)
        self.stack.add_named(trust, "trust")

        # laden
        lbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                       halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        sp = Gtk.Spinner(spinning=True, width_request=32, height_request=32)
        lbox.append(sp)
        self.load_lbl = Gtk.Label(label="Fotobibliotheek lezen")
        self.load_lbl.add_css_class("title-3")
        lbox.append(self.load_lbl)
        self.load_sub = dim("", 0.5)
        lbox.append(self.load_sub)
        self.stack.add_named(lbox, "loading")

        # raster
        self.store = Gio.ListStore(item_type=MediaObj)
        fac = Gtk.SignalListItemFactory()
        fac.connect("setup", self._cell_setup)
        fac.connect("bind", self._cell_bind)
        fac.connect("unbind", self._cell_unbind)
        self.grid = Gtk.GridView(model=Gtk.NoSelection(model=self.store), factory=fac,
                                 max_columns=24, min_columns=2, single_click_activate=True)
        self.grid.add_css_class("photo-grid")
        self.grid.connect("activate", self._on_cell_activate)
        gsw = Gtk.ScrolledWindow(vexpand=True)
        gsw.set_child(self.grid)
        self.stack.add_named(gsw, "grid")

        self.swipe_page = SwipePage(on_close=lambda: self._set_page("grid"), on_change=self._swipe_change,
                                    on_delete=self.confirm_delete)
        self.stack.add_named(self.swipe_page, "swipe")
        self.preview_page = PreviewPage(on_close=lambda: self._set_page("grid"), on_toggle=self._swipe_change)
        self.stack.add_named(self.preview_page, "preview")
        self.stack.add_named(self._build_copy_page(), "copy")
        self.stack.add_named(self._build_done_page(), "done")

        tv.set_content(self.stack)
        tv.add_bottom_bar(self._build_bottom_bar())
        return Adw.NavigationPage(title="Foto's", child=tv)

    def _build_bottom_bar(self):
        bar = Gtk.Box(spacing=22)
        bar.add_css_class("bottom-bar")
        self.sw_heic = self._switch(bar, "HEIC omzetten naar JPG", False)
        self.sw_live = self._switch(bar, "Live Photos meenemen", True)
        self.sw_dupe = self._switch(bar, "Dubbele overslaan", True)
        self.sw_move = self._switch(bar, "Verplaatsen (van iPhone wissen)", True)
        self.sw_move.set_tooltip_text("Na kopiëren en controleren wordt het origineel van de iPhone gewist. "
                                      "Het staat daarna 30 dagen in Recent verwijderd.")
        for s in (self.sw_live,):
            s.connect("notify::active", lambda *_: self.update_summary())
        spacer = Gtk.Box(hexpand=True)
        bar.append(spacer)
        self.summary = Gtk.Label(xalign=1)
        self.summary.add_css_class("summary")
        bar.append(self.summary)
        self.bottom = bar
        return bar

    def _switch(self, bar, text, active):
        b = Gtk.Box(spacing=8)
        sw = Gtk.Switch(active=active, valign=Gtk.Align.CENTER)
        lbl = Gtk.Label(label=text)
        lbl.set_mnemonic_widget(sw)
        b.append(sw)
        b.append(lbl)
        bar.append(b)
        return sw

    def _build_copy_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, width_request=460)
        t = Gtk.Label(label="Kopiëren naar de stick", xalign=0)
        t.add_css_class("title-1")
        box.append(t)
        self.copy_counts = dim("")
        box.append(self.copy_counts)
        self.copy_bar = Gtk.ProgressBar()
        self.copy_bar.add_css_class("copy-bar")
        self.copy_bar.set_margin_top(10)
        box.append(self.copy_bar)
        row = Gtk.Box()
        self.copy_file = dim("")
        self.copy_file.set_hexpand(True)
        self.copy_file.set_ellipsize(3)
        self.copy_eta = dim("", 1)
        row.append(self.copy_file)
        row.append(self.copy_eta)
        box.append(row)
        note = dim("Elk bestand wordt na het kopiëren opnieuw gelezen en vergeleken met het origineel.")
        note.add_css_class("caption")
        note.set_margin_top(14)
        box.append(note)
        cancel = Gtk.Button(label="Stoppen", halign=Gtk.Align.START)
        cancel.add_css_class("pill-btn")
        cancel.set_margin_top(10)
        cancel.connect("clicked", self.on_cancel)
        box.append(cancel)
        return box

    def _build_done_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER, width_request=480)
        self.done_title = Gtk.Label(label="Klaar", xalign=0)
        self.done_title.add_css_class("title-1")
        box.append(self.done_title)
        self.done_sub = dim("")
        box.append(self.done_sub)
        self.done_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.done_list.add_css_class("boxed-list")
        self.done_list.set_margin_top(14)
        box.append(self.done_list)
        self.done_errors = dim("")
        self.done_errors.add_css_class("caption")
        box.append(self.done_errors)
        btns = Gtk.Box(spacing=10)
        btns.set_margin_top(18)
        self.eject_btn = Gtk.Button(label="Ontkoppel iPhone en stick")
        self.eject_btn.add_css_class("suggested-action")
        self.eject_btn.add_css_class("pill-btn")
        self.eject_btn.connect("clicked", self.on_eject)
        btns.append(self.eject_btn)
        openb = Gtk.Button(label="Map openen")
        openb.add_css_class("pill-btn")
        openb.connect("clicked", self.on_open_folder)
        btns.append(openb)
        more = Gtk.Button(label="Terug naar foto's")
        more.add_css_class("flat")
        more.connect("clicked", lambda *_: self._set_page("grid"))
        btns.append(more)
        box.append(btns)
        return box

    # ------------------------------------------------------------ cells
    def _cell_setup(self, fac, li):
        ov = Gtk.Overlay()
        ov.add_css_class("thumb")
        ov.set_overflow(Gtk.Overflow.HIDDEN)
        ov.set_size_request(132, 132)
        pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        pic.add_css_class("thumb-pic")
        ov.set_child(pic)
        ring = Gtk.Box(can_target=False)
        ring.add_css_class("ring")
        ring.set_visible(False)
        ov.add_overlay(ring)
        badge = Gtk.Label(label="", halign=Gtk.Align.START, valign=Gtk.Align.END, can_target=False)
        badge.add_css_class("badge")
        ov.add_overlay(badge)
        check = Gtk.Image(icon_name="object-select-symbolic", halign=Gtk.Align.END,
                          valign=Gtk.Align.END, can_target=False)
        check.add_css_class("check")
        check.set_visible(False)
        ov.add_overlay(check)
        eye = Gtk.Button(icon_name="view-reveal-symbolic", halign=Gtk.Align.END, valign=Gtk.Align.START,
                         tooltip_text="Bekijken")
        eye.add_css_class("eye")
        eye.connect("clicked", lambda *_: self.open_preview(ov._obj))
        ov.add_overlay(eye)
        li.set_child(ov)
        ov._parts = (pic, ring, badge, check)

    def _cell_bind(self, fac, li):
        obj: MediaObj = li.get_item()
        ov = li.get_child()
        pic, ring, badge, check = ov._parts
        ov._obj = obj
        it = obj.item

        def upd_badge(*_):
            role = obj.role
            badge.remove_css_class("keep")
            if role:
                badge.set_label(role)
                badge.set_visible(True)
                if role == "BEWAREN":
                    badge.add_css_class("keep")
            elif it.cloud:
                badge.set_label("ICLOUD")
                badge.set_visible(True)
            elif it.kind == "video":
                badge.set_label("VIDEO")
                badge.set_visible(True)
            elif it.live_mov is not None:
                badge.set_label("LIVE")
                badge.set_visible(True)
            else:
                badge.set_visible(False)

        upd_badge()
        ov.set_tooltip_text(f"{it.name} · {human_size(it.total_size(True))}")

        def upd_sel(*_):
            ring.set_visible(obj.selected)
            check.set_visible(obj.selected)

        def upd_tex(*_):
            pic.set_paintable(obj.texture)

        upd_sel()
        upd_tex()
        ov._handlers = (obj, obj.connect("notify::selected", upd_sel), obj.connect("notify::texture", upd_tex),
                        obj.connect("notify::role", upd_badge))
        if obj.texture is None and obj.future is None:
            obj.future = self.pool.submit(self._load_thumb, obj)

    def _cell_unbind(self, fac, li):
        ov = li.get_child()
        h = getattr(ov, "_handlers", None)
        if h:
            obj = h[0]
            for hid in h[1:]:
                obj.disconnect(hid)
            if obj.future is not None and obj.texture is None and obj.future.cancel():
                obj.future = None
        ov._parts[0].set_paintable(None)

    def _load_thumb(self, obj: MediaObj):
        path = core.make_thumbnail(obj.item)

        def apply():
            if path:
                try:
                    obj.texture = Gdk.Texture.new_from_filename(path)
                except GLib.Error:
                    pass
            return False

        GLib.idle_add(apply)

    def _set_sel(self, o, val):
        val = bool(val) and not o.item.cloud
        o.item.selected = val
        o.selected = val

    def _on_cell_activate(self, grid, pos):
        obj = self.store.get_item(pos)
        if obj.item.cloud:
            self.toasts.add_toast(Adw.Toast(title="Deze staat alleen in iCloud, niet op de iPhone. "
                                                  "Kopiëren kan dus niet via de kabel.", timeout=4))
            return
        self._set_sel(obj, not obj.item.selected)
        self.update_summary()

    # ------------------------------------------------------------ devices
    def _poll(self):
        if self.state in ("copy",):
            return True
        if self.phone is None and not self.scanning:
            self._refresh_devices_once()
        elif self.phone is not None and not self.scanning and self.state in ("grid", "done"):
            self._tick = getattr(self, "_tick", 0) + 1
            if self._tick % 2 == 0 and not self.phone.src.exists():
                self._phone_gone()
            if core.WINDOWS and self._tick % 3 == 0:
                self.refresh_sticks()
        if self.phone is None and core.WINDOWS:
            self.refresh_sticks()
        return True

    def _refresh_devices_once(self):
        self.refresh_sticks()
        if self.args.bron:
            if self.phone is None and not self.scanning:
                self.phone = devices.Phone("Test-iPhone", LocalSource(self.args.bron, "Test-iPhone", True), "test")
                self._start_scan()
            return False
        if self.state == "copy" or self.scanning:
            return False
        if self.phone is not None:
            if self.phone.backend != "afc" and not self.phone.src.exists():
                self._phone_gone()
            return False
        st, phone, msg = devices.detect_phone(self.args.backend)
        if st == devices.PhoneState.READY:
            self.phone = phone
            self._start_scan()
        elif st == devices.PhoneState.LOCKED:
            self.phone_name.set_label("iPhone gevonden")
            self.phone_info.set_label("Wacht op toestemming")
            self._set_page("trust")
            self.trust_msg.set_label(msg or "")
            self._try_mount()
        else:
            self._phone_gone()
        return False

    def _try_mount(self, force=False):
        if not force and time.monotonic() - self.mount_attempt < 4:
            return
        self.mount_attempt = time.monotonic()

        def done(ok, msg):
            if ok:
                GLib.timeout_add(500, self._refresh_devices_once)
            elif msg:
                self.trust_msg.set_label("De iPhone geeft nog geen toegang. Ontgrendel hem en tik op Vertrouw.")

        devices.try_mount_phone(done)

    def _phone_gone(self):
        if self.phone is not None and self.phone.backend == "afc":
            self.phone.src.close()
        if self.phone is not None or self.state in (None, "grid", "trust", "loading"):
            self.phone = None
            self.items, self.objs = [], []
            self.store.remove_all()
            self.months.clear()
            self._rebuild_months()
            self.clean = {}
            self.filter_clean = None
            self.clean_list.set_visible(False)
            self.clean_hint.set_visible(True)
            self.phone_name.set_label("Niet aangesloten")
            for w in (self.phone_model, self.phone_space, self.phone_free):
                w.set_visible(False)
            self.phone_info.set_label("Sluit je iPhone aan met een kabel")
            if self.state != "done":
                self._set_page("empty")
            self.update_summary()

    def refresh_sticks(self):
        if self.args.doel:
            p = self.args.doel
            os.makedirs(p, exist_ok=True)
            free, total = core.free_space(p)
            new = [devices.Stick("Teststick", p, free, total, core.fs_type(p))]
        else:
            new = devices.list_sticks()
        usb = list(new)
        try:
            new.append(devices.folder_dest(devices.pictures_dir(), "Deze computer (Afbeeldingen)"))
        except OSError:
            pass
        known = {s.path for s in new}
        for f in getattr(self, "extra_dests", []):
            if f.path not in known and os.path.isdir(f.path):
                f.free, f.total = core.free_space(f.path)
                new.append(f)
        cur = self.stick.path if self.stick else None
        self.sticks = new
        self.stick = next((s for s in new if s.path == cur), None)
        if self.stick is None and new:
            self.stick = usb[0] if usb else new[0]
        self._rebuild_sticks()
        self.update_summary()
        return False

    def _rebuild_sticks(self):
        while (row := self.stick_list.get_row_at_index(0)) is not None:
            self.stick_list.remove(row)
        for s in self.sticks:
            row = Gtk.ListBoxRow()
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            b.set_margin_top(6)
            b.set_margin_bottom(6)
            top = Gtk.Box(spacing=6)
            name = Gtk.Label(label=s.name, xalign=0, hexpand=True, wrap=True)
            name.add_css_class("row-title")
            top.append(name)
            if self.stick is s:
                top.append(Gtk.Image(icon_name="object-select-symbolic"))
            b.append(top)
            lvl = Gtk.LevelBar(min_value=0, max_value=1, value=1 - (s.free / s.total if s.total else 0))
            lvl.add_css_class("space")
            b.append(lvl)
            fs = {"vfat": "FAT32", "exfat": "exFAT", "ntfs": "NTFS", "ntfs3": "NTFS", "ext4": "ext4"}.get(
                s.fstype, s.fstype)
            info = dim(f"{human_size(s.free)} vrij van {human_size(s.total)}" + (f" · {fs}" if fs else ""))
            info.add_css_class("caption")
            b.append(info)
            row.set_child(b)
            row._stick = s
            self.stick_list.append(row)
        if not self.args.doel:
            pick = Gtk.ListBoxRow()
            lbl = Gtk.Label(label="Andere map kiezen\u2026", xalign=0)
            lbl.set_margin_top(4)
            lbl.set_margin_bottom(4)
            pick.set_child(lbl)
            pick._stick = None
            self.stick_list.append(pick)
        self.stick_hint.set_visible(not any(s.kind == "usb" for s in self.sticks))

    def _on_stick_row(self, lb, row):
        if row._stick is None:
            dlg = Gtk.FileDialog(title="Kies waar de foto's naartoe gaan")

            def done(d, res):
                try:
                    f = d.select_folder_finish(res)
                except GLib.Error:
                    return
                path = f.get_path()
                if not path:
                    return
                dest = devices.folder_dest(path, os.path.basename(path.rstrip("/\\")) or path)
                self.extra_dests = [x for x in getattr(self, "extra_dests", []) if x.path != path] + [dest]
                self.stick = dest
                self.refresh_sticks()

            dlg.select_folder(self, None, done)
            return
        self.stick = row._stick
        self._rebuild_sticks()
        self.update_summary()

    # ------------------------------------------------------------ scan
    def _start_scan(self):
        self.scanning = True
        self.phone_name.set_label(self.phone.name)
        self.phone_info.set_label("Bibliotheek lezen")
        self.load_sub.set_label("")
        self._set_page("loading")

        def prog(n):
            GLib.idle_add(self.load_sub.set_label, plural(n, "item", "items") + " gevonden")

        def work():
            try:
                items = core.scan_dcim(self.phone.src, prog)
                err = None
            except Exception as e:  # noqa: BLE001
                items, err = [], str(e)
            GLib.idle_add(self._scan_done, items, err)

        threading.Thread(target=work, daemon=True).start()

    def _scan_done(self, items, err):
        self.scanning = False
        if err:
            self.trust_msg.set_label(f"Lezen mislukt: {err}")
            self.phone = None
            self._set_page("trust")
            return False
        self.items = items
        self.objs = [MediaObj(i) for i in items]
        self.by_id = {id(o.item): o for o in self.objs}
        self.filter_clean = None
        self.months = OrderedDict()
        for o in reversed(self.objs):  # nieuwste maand eerst
            self.months.setdefault(o.item.month, []).append(o)
        for k in self.months:
            self.months[k].reverse()
        n_photo = sum(1 for i in items if i.kind == "photo")
        n_vid = len(items) - n_photo
        n_live = sum(1 for i in items if i.live_mov)
        n_cloud = sum(1 for i in items if i.cloud)
        self._show_device(sum(i.total_size(True) for i in items))
        ro = self.phone.readonly_note
        self.phone_info.set_label(f"{plural(n_photo, 'foto', 'foto’s')} · {plural(n_vid, 'video', 'video’s')}"
                                  + (f"\n{nl_int(n_live)} Live Photos" if n_live else "")
                                  + (f"\n{nl_int(n_cloud)} alleen in iCloud" if n_cloud else "") + f"\nGekoppeld, {ro}")
        self.filter_month = None
        self._rebuild_months()
        self._apply_filter()
        self._set_page("grid" if items else "empty")
        if items:
            self._start_analysis()
        if not items:
            self.empty_page.set_title("Geen foto's gevonden")
            self.empty_page.set_description("De iPhone is gekoppeld, maar er staan geen foto's of video's in DCIM.")
        self._demo_hooks()
        return False

    def _show_device(self, media_bytes):
        info = {}
        try:
            info = self.phone.src.device()
        except Exception:
            pass
        bits = [b for b in (info.get("model"), f"iOS {info['ios']}" if info.get("ios") else "") if b]
        self.phone_model.set_label(" \u00b7 ".join(bits))
        self.phone_model.set_visible(bool(bits))
        total, free = info.get("total", 0), info.get("free", 0)
        show = total > 0
        self.phone_space.set_visible(show)
        self.phone_free.set_visible(show)
        if show:
            used = 1 - free / total
            self.phone_space.set_value(used)
            self.phone_free.remove_css_class("warn")
            txt = f"{human_size(free)} vrij van {human_size(total)}"
            if free / total < 0.05:
                txt = "Bijna vol: " + txt
                self.phone_free.add_css_class("warn")
            self.phone_free.set_label(f"{txt}\nFoto's en video's: {human_size(media_bytes)}")

    def _rebuild_months(self):
        while (row := self.month_list.get_row_at_index(0)) is not None:
            self.month_list.remove(row)
        self._month_checks.clear()
        if not self.months:
            return
        self.month_list.append(self._month_row(None, "Alle items", len(self.objs)))
        for k, objs in self.months.items():
            self.month_list.append(self._month_row(k, month_label(k).capitalize(), len(objs)))
        self.month_list.select_row(self.month_list.get_row_at_index(0))
        self._sync_checks()

    def _month_row(self, key, label, count):
        row = Gtk.ListBoxRow()
        b = Gtk.Box(spacing=8)
        cb = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        cb.set_tooltip_text("Hele maand selecteren")
        cb.connect("toggled", self._on_month_check, key)
        b.append(cb)
        b.append(Gtk.Label(label=label, xalign=0, hexpand=True))
        c = dim(nl_int(count), 1)
        c.add_css_class("numeric")
        b.append(c)
        row.set_child(b)
        row._key = key
        self._month_checks[key or "*"] = cb
        return row

    def _on_month_row(self, lb, row):
        self.clean_list.unselect_all()
        self.filter_clean = None
        self.filter_month = row._key
        self._apply_filter()

    def _on_clean_row(self, lb, row):
        if row._key not in self.clean:
            self.toasts.add_toast(Adw.Toast(title="Nog bezig met zoeken, even geduld.", timeout=3))
            return
        self.month_list.unselect_all()
        self.filter_clean = row._key
        self._apply_filter()

    def _set_roles(self, roles):
        for o in getattr(self, "_role_objs", []):
            if id(o.item) not in roles:
                o.role = ""
        self._role_objs = [self.by_id[k] for k in roles if k in self.by_id]
        for o in self._role_objs:
            if o.role != roles[id(o.item)]:
                o.role = roles[id(o.item)]

    def _apply_filter(self):
        self._set_roles(self.clean[self.filter_clean]["roles"] if self.filter_clean else {})
        if self.filter_clean:
            c = self.clean[self.filter_clean]
            self.roles = c["roles"]
            objs = [self.by_id[id(i)] for i in c["show"]]
            self.store.splice(0, self.store.get_n_items(), objs)
            self.wtitle.set_title(c["title"])
            self.wtitle.set_subtitle(c["sub"])
            self.skip_btn.set_label(c["action"])
            self.skip_btn.set_visible(self.state == "grid" and bool(c["show"]) and bool(c["action"]))
            self.update_summary()
            return
        self.skip_btn.set_visible(False)
        objs = self.objs if self.filter_month is None else self.months.get(self.filter_month, [])
        if self.filter_month is None:
            objs = list(reversed(objs))  # nieuwste bovenaan
        self.store.splice(0, self.store.get_n_items(), objs)
        title = "Alle items" if self.filter_month is None else month_label(self.filter_month).capitalize()
        self.wtitle.set_title(title)
        self.wtitle.set_subtitle(plural(len(objs), "item", "items"))
        self.update_summary()

    # ------------------------------------------------------------ opruimen
    def _start_analysis(self):
        items = self.items
        self.clean = {}
        self.clean_list.set_visible(True)
        self.clean_hint.set_visible(False)
        for v in self.clean_rows.values():
            v.set_label("zoeken")

        def put(key, data):
            def ui():
                if self.items is not items:
                    return False
                self.clean[key] = data
                self.clean_rows[key].set_label(data["badge"])
                if self.filter_clean == key:
                    self._apply_filter()
                return False
            GLib.idle_add(ui)

        def row_progress(key, done, total):
            GLib.idle_add(lambda: (self.clean_rows[key].set_label(f"{int(100 * done / max(total, 1))}%"), False)[1])

        def work():
            cl = core.cloud_only(items)
            put("cloud", dict(show=cl, extras=[], roles={}, title="Alleen in iCloud",
                              sub=(f"{plural(len(cl), 'item staat', 'items staan')} alleen in iCloud. "
                                   "Zet op de iPhone \u201cDownload en bewaar originelen\u201d aan om ze te kunnen kopiëren.")
                              if cl else "Alles staat op de iPhone zelf",
                              action="", badge=nl_int(len(cl)) if cl else "geen"))
            sc = core.screenshots(items)
            put("shots", self._cat(sc, sc, {}, "Screenshots", "Niet meenemen",
                                   "schermafbeeldingen"))
            lv = core.live_photos(items)
            mov = sum(i.live_mov.size for i in lv)
            put("live", dict(show=lv, extras=lv, roles={}, title="Live Photos",
                             sub=f"{plural(len(lv), 'Live Photo', 'Live Photos')} · de video's zijn samen {human_size(mov)}",
                             action="Alleen de foto meenemen",
                             badge=f"{nl_int(len(lv))} · {human_size(mov)}" if lv else "geen", live=True))
            big = core.large_videos(items)
            put("big", self._cat(big, big, {}, "Grote video's", "Niet meenemen", "video's van 500 MB of meer"))
            if self.items is not items:
                return
            dups = core.find_duplicates(items, lambda d, t: row_progress("dups", d, t))
            show, extras, roles = [], [], {}
            for g in dups:
                show += g
                extras += g[1:]
                roles[id(g[0])] = "BEWAREN"
                for x in g[1:]:
                    roles[id(x)] = "KOPIE"
            put("dups", self._cat(show, extras, roles, "Dubbele foto's en video's", "Kopieën niet meenemen",
                                  "exacte kopieën"))
            if self.items is not items:
                return
            sim = core.find_similar(items, progress=lambda d, t: row_progress("similar", d, t))
            show, extras, roles = [], [], {}
            for g, best in sim:
                show += g
                for x in g:
                    if x is best:
                        roles[id(x)] = "BEWAREN"
                    else:
                        extras.append(x)
                        roles[id(x)] = "LIJKT OP"
            put("similar", self._cat(show, extras, roles, "Gelijkende foto's", "Alleen de scherpste meenemen",
                                     "bijna dezelfde foto's"))

        threading.Thread(target=work, daemon=True).start()

    def _cat(self, show, extras, roles, title, action, what):
        size = sum(i.size for i in extras)
        sub = (f"{plural(len(extras), 'item', 'items')} {what} · {human_size(size)} te besparen"
               if extras else f"Geen {what} gevonden")
        if roles and extras:
            sub = f"{nl_int(len(extras))} {what} · {human_size(size)} te besparen"
        return dict(show=show, extras=extras, roles=roles, title=title, sub=sub, action=action,
                    badge=f"{nl_int(len(extras))} · {human_size(size)}" if extras else "geen")

    def on_skip_clean(self, *_):
        c = self.clean.get(self.filter_clean)
        if not c:
            return
        if c.get("live"):
            self.sw_live.set_active(False)
            self.toasts.add_toast(Adw.Toast(title="Live Photos worden als gewone foto meegenomen, zonder video.",
                                            timeout=4))
            return
        n = 0
        for it in c["extras"]:
            if it.selected:
                n += 1
            it.selected = False
            self.by_id[id(it)].selected = False
        self.update_summary()
        self.toasts.add_toast(Adw.Toast(
            title=f"{plural(len(c['extras']), 'item', 'items')} gaan niet mee naar de stick. Op de iPhone blijft alles staan.",
            timeout=4))

    def _on_month_check(self, cb, key):
        if self._updating_checks:
            return
        target = self.objs if key is None else self.months.get(key, [])
        val = cb.get_active() or cb.get_inconsistent()
        if cb.get_inconsistent():
            val = True
        for o in target:
            self._set_sel(o, val)
        self.update_summary()

    def _sync_checks(self):
        self._updating_checks = True
        for k, cb in self._month_checks.items():
            objs = [o for o in (self.objs if k == "*" else self.months.get(k, [])) if not o.item.cloud]
            n = sum(1 for o in objs if o.item.selected)
            cb.set_inconsistent(0 < n < len(objs))
            cb.set_active(n == len(objs) and n > 0)
        self._updating_checks = False

    # ------------------------------------------------------------ selection
    def visible_objs(self):
        return [self.store.get_item(i) for i in range(self.store.get_n_items())]

    def on_select_all(self, *_):
        vis = [o for o in self.visible_objs() if not o.item.cloud]
        val = not all(o.item.selected for o in vis)
        for o in vis:
            self._set_sel(o, val)
        self.update_summary()

    def selection(self):
        return [o.item for o in self.objs if o.item.selected]

    def update_summary(self):
        sel = self.selection()
        live = self.sw_live.get_active() if hasattr(self, "sw_live") else True
        size = sum(i.total_size(live) for i in sel)
        if hasattr(self, "_month_checks"):
            self._sync_checks()
        vis = self.visible_objs() if hasattr(self, "store") else []
        if hasattr(self, "selall_btn"):
            self.selall_btn.set_label("Niets selecteren" if vis and all(o.item.selected for o in vis if not o.item.cloud)
                                      else "Selecteer alles")
            self.selall_btn.set_sensitive(bool(vis) and self.state == "grid")
        parts = []
        if sel:
            parts.append(f"{nl_int(len(sel))} geselecteerd · {human_size(size)}")
        else:
            parts.append("Niets geselecteerd" if self.objs else "")
        if self.stick:
            parts.append(f"naar {self.stick.name}")
        elif self.objs:
            parts.append("kies een USB-stick")
        if hasattr(self, "summary"):
            self.summary.set_label("  ·  ".join(p for p in parts if p))
        if hasattr(self, "import_btn"):
            self.import_btn.set_label(f"Importeer {nl_int(len(sel))}" if sel else "Importeer")
            self.import_btn.set_sensitive(bool(sel) and self.stick is not None and self.state == "grid")

    def _swipe_change(self, obj, val):
        self._set_sel(obj, val)
        self.update_summary()

    def on_swipe(self, *_):
        objs = self.visible_objs()
        if not objs:
            return
        self._set_page("swipe")
        self.swipe_page.start(objs)

    def open_preview(self, obj):
        if obj is None:
            return
        self._set_page("preview")
        self.preview_page.open(self.visible_objs(), obj)

    def _set_page(self, name):
        pend = getattr(self, "_pending_items", None)
        if name == "grid" and pend is not None:
            self._pending_items = None
            self._scan_done(pend, None)
            return
        self.state = name
        if hasattr(self, "swipe_btn"):
            self.swipe_btn.set_visible(name == "grid")
            self.selall_btn.set_visible(name == "grid")
        self.stack.set_visible_child_name(name)
        if hasattr(self, "bottom"):
            self.bottom.set_visible(name == "grid")
        if name in ("copy", "done") and hasattr(self, "wtitle"):
            self.wtitle.set_title("Importeren")
            self.wtitle.set_subtitle(self.stick.name if self.stick else "")
        elif name == "grid" and hasattr(self, "wtitle"):
            GLib.idle_add(lambda: (self._apply_filter(), False)[1])
        self.update_summary()

    # ------------------------------------------------------------ copy
    def on_import(self, *_):
        sel = self.selection()
        if not sel or not self.stick:
            return
        if self.sw_move.get_active() and isinstance(self.phone.src, LocalSource) is False:
            ok, why = deleter.available()
            if not ok:
                self._alert("Verplaatsen kan nog niet", why + "\nZet ‘Verplaatsen’ uit om alleen te kopiëren.")
                return
            d = Adw.AlertDialog(
                heading=f"{plural(len(sel), 'item', 'items')} verplaatsen?",
                body=f"Ze worden naar {self.stick.name} gekopieerd en gecontroleerd. Alleen wat exact gelijk "
                     "op de bestemming staat, wordt daarna van de iPhone gewist en komt in ‘Recent verwijderd’ "
                     "(30 dagen terug te zetten). HEIC die je naar JPG omzet, blijft op de iPhone staan.\n\n"
                     "Houd de iPhone ontgrendeld tot het klaar is.")
            d.add_response("cancel", "Annuleren")
            d.add_response("copy", "Alleen kopiëren")
            d.add_response("move", "Verplaatsen")
            d.set_response_appearance("move", Adw.ResponseAppearance.DESTRUCTIVE)
            d.set_default_response("cancel")

            def resp(dlg, r):
                if r in ("copy", "move"):
                    self._do_import(sel, move=(r == "move"))
            d.connect("response", resp)
            d.present(self)
            return
        self._do_import(sel, move=False)

    def _alert(self, heading, body):
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response("ok", "OK")
        d.present(self)

    def _do_import(self, sel, move):
        self.copy_move = move
        cop = Copier(sel, self.stick.path, heic_to_jpg=self.sw_heic.get_active(),
                     live=self.sw_live.get_active(), skip_dupes=self.sw_dupe.get_active(),
                     progress=lambda *a: GLib.idle_add(self._on_progress, *a), move=move)
        need = cop.total_bytes()
        free, _ = core.free_space(self.stick.path)
        if need > free:
            d = Adw.AlertDialog(heading="Niet genoeg ruimte op de stick",
                                body=f"Je selectie is {human_size(need)}, op {self.stick.name} is "
                                     f"{human_size(free)} vrij. Kies minder foto's of een grotere stick.")
            d.add_response("ok", "OK")
            d.present(self)
            return
        self.copier = cop
        self.copy_start = time.monotonic()
        self.copy_counts.set_label(f"{plural(len(cop.jobs()), 'bestand', 'bestanden')} · {human_size(need)}")
        self.copy_bar.set_fraction(0)
        self._set_page("copy")

        def work():
            rep = cop.run()
            GLib.idle_add(self._copy_done, rep)

        threading.Thread(target=work, daemon=True).start()

    def _on_progress(self, frac, idx, n, name, done, total):
        self.copy_bar.set_fraction(frac)
        self.copy_counts.set_label(f"{nl_int(min(idx + 1, n))} van {nl_int(n)} · "
                                   f"{human_size(done)} van {human_size(total)}")
        self.copy_file.set_label(name)
        el = time.monotonic() - self.copy_start
        if frac > 0.02 and el > 2:
            rest = el / frac - el
            self.copy_eta.set_label("nog minder dan een minuut" if rest < 60 else f"nog ongeveer {int(rest // 60) + 1} min")
        return False

    def on_cancel(self, *_):
        if self.copier:
            self.copier.cancel.set()

    def _copy_done(self, rep: core.CopyReport):
        rep.deleted, rep.del_errors = [], []
        if getattr(self, "copy_move", False) and rep.safe:
            self.copy_file.set_label("Wissen op de iPhone… houd hem ontgrendeld")
            self.copy_eta.set_label("")
            self.copy_bar.set_fraction(0)

            def prog(i, n, name):
                GLib.idle_add(lambda: (self.copy_bar.set_fraction(i / max(n, 1)),
                                       self.copy_counts.set_label(f"{nl_int(i)} van {nl_int(n)} gewist"), False)[2])

            def work():
                try:
                    done, errs = deleter.delete_items(rep.safe, prog)
                except Exception as e:  # noqa: BLE001
                    done, errs = [], [f"Wissen niet gelukt: {e}"]
                rep.deleted, rep.del_errors = done, errs
                GLib.idle_add(self._show_done, rep)
            threading.Thread(target=work, daemon=True).start()
            return False
        return self._show_done(rep)

    def _show_done(self, rep: core.CopyReport):
        self.report = rep
        self.done_title.set_label("Gestopt" if rep.cancelled else ("Klaar, met problemen" if rep.errors else "Klaar"))
        self.done_sub.set_label(f"Opgeslagen in {rep.dest_dir}")
        while (row := self.done_list.get_row_at_index(0)) is not None:
            self.done_list.remove(row)
        rows = [("Gekopieerd en gecontroleerd", rep.verified),
                ("Al op de stick, overgeslagen", rep.skipped)]
        if rep.converted:
            rows.append(("Waarvan omgezet naar JPG", rep.converted))
        if rep.cloud:
            rows.append(("Alleen in iCloud, niet gekopieerd", rep.cloud))
        rows.append(("Niet gelukt", len(rep.errors)))
        if getattr(self, "copy_move", False):
            rows.append(("Van iPhone gewist (in Recent verwijderd)", len(rep.deleted)))
            rep.errors = rep.errors + rep.del_errors
        for title, val in rows:
            r = Adw.ActionRow(title=title)
            v = Gtk.Label(label=nl_int(val))
            v.add_css_class("numeric")
            v.add_css_class("row-value")
            r.add_suffix(v)
            self.done_list.append(r)
        self.done_errors.set_label("\n".join(rep.errors[:8]) + ("\n…" if len(rep.errors) > 8 else ""))
        self.done_errors.set_visible(bool(rep.errors))
        self.eject_btn.set_sensitive(True)
        usb = bool(self.stick and self.stick.kind == "usb")
        self.eject_btn.set_label("Ontkoppel iPhone en stick" if usb else "Ontkoppel iPhone")
        self.copier = None
        self._set_page("done")
        if self.stick:
            self.stick.free, self.stick.total = core.free_space(self.stick.path)
            self._rebuild_sticks()
        if rep.deleted:
            self._remove_items(rep.deleted)
        self._demo_after_copy()
        return False

    # ------------------------------------------------------------ wissen
    def confirm_delete(self, objs, done_cb=None):
        items = [o.item for o in objs if not o.item.cloud]
        if not items:
            return
        ok, why = deleter.available()
        if not ok or isinstance(self.phone.src, LocalSource):
            self._alert("Verwijderen kan niet", why or "Dit is een testmap, geen iPhone.")
            return
        d = Adw.AlertDialog(
            heading=f"{plural(len(items), 'item', 'items')} van je iPhone verwijderen?",
            body="Ze worden niet gekopieerd. Op de iPhone komen ze in ‘Recent verwijderd’ en zijn ze "
                 "30 dagen terug te zetten. Houd de iPhone ontgrendeld.")
        d.add_response("cancel", "Annuleren")
        d.add_response("delete", "Verwijderen")
        d.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response("cancel")

        def resp(dlg, r):
            if r != "delete":
                return
            toast = Adw.Toast(title="Verwijderen…", timeout=0)
            self.toasts.add_toast(toast)

            def work():
                try:
                    done, errs = deleter.delete_items(items)
                except Exception as e:  # noqa: BLE001
                    done, errs = [], [str(e)]

                def fin():
                    toast.dismiss()
                    msg = f"{plural(len(done), 'item', 'items')} verwijderd"
                    if errs:
                        msg += f", {len(errs)} niet: {errs[0]}"
                    self.toasts.add_toast(Adw.Toast(title=msg, timeout=6))
                    if done:
                        self._remove_items(done)
                    if done_cb:
                        done_cb({id(i) for i in done})
                    return False
                GLib.idle_add(fin)
            threading.Thread(target=work, daemon=True).start()
        d.connect("response", resp)
        d.present(self)

    def _remove_items(self, gone):
        ids = {id(i) for i in gone}
        remaining = [i for i in self.items if id(i) not in ids]
        if self.state == "grid":
            self._scan_done(remaining, None)
        else:
            self._pending_items = remaining
        self._show_device(sum(i.total_size(True) for i in remaining))

    def on_refresh(self):
        if self.phone and not getattr(self, "scanning", False) and self.state in ("grid", "empty"):
            self._start_scan()

    def on_open_folder(self, *_):
        if getattr(self, "report", None):
            if core.WINDOWS:
                os.startfile(self.report.dest_dir)  # noqa: S606
            else:
                Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(self.report.dest_dir).get_uri(), None)

    def on_eject(self, *_):
        self.eject_btn.set_sensitive(False)
        msgs = []
        pending = {"n": 2}

        def fin(what, ok, msg):
            if not ok:
                msgs.append(f"{what}: {msg}")
            pending["n"] -= 1
            if pending["n"] == 0:
                if msgs:
                    self.toasts.add_toast(Adw.Toast(title="Ontkoppelen lukte niet helemaal. " + "; ".join(msgs),
                                                    timeout=8))
                    self.eject_btn.set_sensitive(True)
                else:
                    self.toasts.add_toast(Adw.Toast(title="Je kunt de iPhone en de stick nu veilig loskoppelen.",
                                                    timeout=10))
                    self.phone = None
                    self._phone_gone()
                    self._set_page("empty")
                    self.empty_page.set_title("Veilig loskoppelen")
                    self.empty_page.set_description("De iPhone en de stick zijn ontkoppeld.\n"
                                                    "Sluit opnieuw aan om meer te importeren.")
                    GLib.timeout_add(1500, self.refresh_sticks)

        if self.phone:
            devices.unmount_phone(self.phone, lambda ok, m: fin("iPhone", ok, m))
        else:
            fin("iPhone", True, "")
        if self.stick and self.stick.kind == "usb":
            devices.eject_stick(self.stick, lambda ok, m: fin("Stick", ok, m))
        else:
            fin("Stick", True, "")

    # ------------------------------------------------------------ test hooks
    def _demo_hooks(self):
        if getattr(self, "_demo_done", False):
            return
        self._demo_done = True
        a = self.args
        if a.selecteer:
            for o in self.objs[-a.selecteer:]:
                o.item.selected = True
                o.selected = True
            self.update_summary()
        if a.opruimen:
            def go():
                if a.opruimen in self.clean:
                    for i in range(self.clean_list.get_row_at_index(0) and 6):
                        r = self.clean_list.get_row_at_index(i)
                        if r is not None and r._key == a.opruimen:
                            self.clean_list.select_row(r)
                            self._on_clean_row(self.clean_list, r)
                    return False
                return True
            GLib.timeout_add(500, go)
        if a.swipe:
            GLib.timeout_add(int(a.swipe * 1000), lambda: (self.on_swipe(), False)[1])
        if a.voorbeeld is not None:
            GLib.timeout_add(1200, lambda: (self.open_preview(self.visible_objs()[a.voorbeeld]), False)[1])
        if a.kopieer:
            GLib.timeout_add(1500, lambda: (self.on_import(), False)[1])
        elif a.screenshot:
            GLib.timeout_add(int(a.na * 1000), self._shot_and_quit)

    def _demo_after_copy(self):
        if self.args.kopieer and self.args.screenshot:
            GLib.timeout_add(800, self._shot_and_quit)

    def _shot_and_quit(self):
        w, h = self.get_width(), self.get_height()
        paint = Gtk.WidgetPaintable.new(self)
        snap = Gtk.Snapshot()
        paint.snapshot(snap, w, h)
        node = snap.to_node()
        if node is not None:
            tex = self.get_renderer().render_texture(node, None)
            tex.save_to_png(self.args.screenshot)
            if sys.stdout:
                print("screenshot:", self.args.screenshot)
        self.get_application().quit()
        return False


CLEAN_CATS = [("cloud", "Alleen in iCloud"), ("dups", "Dubbele"), ("similar", "Gelijkende foto's"), ("shots", "Screenshots"),
              ("live", "Live Photos"), ("big", "Grote video's")]

CSS = """
window, .main, label, button { font-family: "Inter Variable", "Inter", sans-serif; }
@define-color accent_bg_color #0a84ff;
@define-color accent_color #0071e3;
.section-title { font-size: 12px; font-weight: 600; opacity: 0.55; margin: 14px 6px 2px 6px; }
.phone-name { font-size: 15px; font-weight: 600; }
.side-block { padding: 6px 6px 4px 6px; }
.row-title { font-weight: 500; }
levelbar.space trough { min-height: 4px; border-radius: 2px; }
levelbar.space block { min-height: 4px; border-radius: 2px; }
.photo-grid { background: transparent; padding: 10px 14px; }
.photo-grid > child { padding: 3px; background: transparent; border-radius: 6px; }
.photo-grid > child:hover .thumb-pic { opacity: 0.9; }
.thumb { border-radius: 6px; background: alpha(currentColor, 0.06); }
.ring { border: 3px solid @accent_bg_color; border-radius: 6px; }
.check { background: @accent_bg_color; color: white; border-radius: 99px; padding: 3px;
         margin: 7px; -gtk-icon-size: 12px; box-shadow: 0 0 0 2px white; }
.badge { color: white; font-size: 10px; font-weight: 700; letter-spacing: 0.06em; margin: 7px 8px;
         text-shadow: 0 1px 3px rgba(0,0,0,0.6); }
.bottom-bar { padding: 10px 18px; border-top: 1px solid alpha(currentColor, 0.1); }
.summary { font-weight: 500; font-feature-settings: "tnum"; }
.badge.keep { background: @accent_bg_color; border-radius: 4px; padding: 1px 5px; text-shadow: none; }
.eye { min-width: 26px; min-height: 26px; padding: 0; margin: 6px; border-radius: 13px;
       background: alpha(black, 0.45); color: white; opacity: 0.8; transition: opacity 120ms; }
.thumb:hover .eye { opacity: 1; }
.eye:hover { background: alpha(black, 0.7); }
.swipe-top { padding: 10px 16px; }
.swipe-date { font-weight: 600; font-size: 15px; }
.swipe-count { opacity: 0.7; margin: 0 6px; }
.swipe-bar { margin: 14px 0 8px 0; }
.swipe-keep { background: #1f9d55; color: white; }
.swipe-skip { background: alpha(currentColor, 0.12); }
.swipe-del { background: #d6332e; color: white; }
.swipe-doubt { background: #d98c0d; color: white; }
.warn { color: @error_color; font-weight: 600; }
.pill-btn { border-radius: 99px; padding: 6px 16px; font-weight: 600; }
.steps { margin-top: 8px; }
.step-row { padding: 12px 4px; border-bottom: 1px solid alpha(currentColor, 0.1); }
.step-num { font-weight: 700; min-width: 22px; color: @accent_color; font-feature-settings: "tnum"; }
.copy-bar trough { min-height: 8px; border-radius: 4px; }
.copy-bar progress { min-height: 8px; border-radius: 4px; }
.row-value { font-weight: 600; font-size: 15px; }
.title-1 { font-weight: 700; letter-spacing: -0.01em; }
"""


def register_fonts():
    """Inter meeleveren: Windows laadt het privé voor dit proces, Linux via ~/.local/share/fonts."""
    font = HERE / "fonts" / "InterVariable.ttf"
    if not font.exists():
        return
    if core.WINDOWS:
        import ctypes
        ctypes.windll.gdi32.AddFontResourceExW(str(font), 0x10, 0)  # FR_PRIVATE
        return
    dest = Path.home() / ".local" / "share" / "fonts" / "Inter" / font.name
    if not dest.exists():
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            import shutil
            import subprocess
            shutil.copy2(font, dest)
            subprocess.run(["fc-cache", "-f", str(dest.parent)], capture_output=True, timeout=30)
        except Exception:
            pass


class App(Adw.Application):
    def __init__(self, args):
        super().__init__(application_id=APP_ID if not args.bron else APP_ID + ".Test",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.args = args

    def do_activate(self):
        sm = Adw.StyleManager.get_default()
        if self.args.donker:
            sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        elif self.args.licht:
            sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        win = Window(self, self.args)
        win.present()


def main():
    ap = argparse.ArgumentParser(description="iPhone Foto Transfer")
    ap.add_argument("--bron", help="test: gebruik deze map als DCIM in plaats van een iPhone")
    ap.add_argument("--doel", help="test: gebruik deze map als USB-stick")
    ap.add_argument("--selecteer", type=int, default=0, help="test: selecteer de laatste N items")
    ap.add_argument("--kopieer", action="store_true", help="test: start meteen met kopiëren")
    ap.add_argument("--screenshot", help="test: sla een screenshot op en sluit af")
    ap.add_argument("--na", type=float, default=3.0, help="test: seconden tot de screenshot")
    ap.add_argument("--log", help="schrijf uitvoer en fouten naar dit bestand (handig voor de Windows-exe)")
    ap.add_argument("--swipe", type=float, help="test: open de swipe-modus na zoveel seconden")
    ap.add_argument("--voorbeeld", type=int, help="test: open het voorbeeld van item N in het raster")
    ap.add_argument("--opruimen", help="test: open deze opruimcategorie (dups, similar, shots, live, big)")
    ap.add_argument("--backend", choices=["ifuse", "afc", "gvfs"], help="kies hoe de iPhone gelezen wordt")
    ap.add_argument("--donker", action="store_true")
    ap.add_argument("--licht", action="store_true")
    args = ap.parse_args()
    register_fonts()
    return App(args).run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
