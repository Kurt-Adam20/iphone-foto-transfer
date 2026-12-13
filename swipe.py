"""Swipe-modus: foto's één voor één beoordelen.

rechts (of pijl rechts)  = meenemen naar de bestemming
links  (of pijl links)   = niet meenemen (blijft op de iPhone)
omhoog (of pijl op)      = verwijderen van de iPhone (pas na bevestiging, naar Recent verwijderd)
omlaag (of pijl neer)    = twijfel, later nog eens bekijken
Backspace of Ctrl+Z                = vorige terug
"""
from __future__ import annotations

import io
import threading
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, GLib, Graphene, Gsk, Gtk, Pango  # noqa: E402

import core  # noqa: E402

KEEP, SKIP, DOUBT, DELETE = "keep", "skip", "doubt", "delete"
STAMP = {KEEP: ("MEENEMEN", (0.13, 0.62, 0.33)), SKIP: ("NIET MEENEMEN", (0.42, 0.45, 0.50)),
         DOUBT: ("TWIJFEL", (0.85, 0.55, 0.05)), DELETE: ("VERWIJDEREN", (0.84, 0.20, 0.18))}
THRESHOLD = 130


def _rgba(rgb, a=1.0):
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = rgb[0], rgb[1], rgb[2], a
    return c


def load_preview(item) -> Gdk.Texture | None:
    """Groter beeld voor de kaart: eerst de miniatuur van iOS, anders het bestand zelf (max 1400 px)."""
    from PIL import Image, ImageOps
    data = None
    try:
        data = item.src.thumb_bytes(item.rel) if hasattr(item.src, "thumb_bytes") else None
        if item.kind == "photo" and not item.cloud and (data is None or len(data) < 40_000):
            data = item.src.read_all(item.path)
        if not data:
            p = core.make_thumbnail(item)
            if not p:
                return None
            return Gdk.Texture.new_from_filename(p)
        with Image.open(io.BytesIO(data)) as im:
            im.draft("RGB", (1400, 1400))
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((1400, 1400))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=88)
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(buf.getvalue()))
    except Exception:
        try:
            p = core.make_thumbnail(item)
            return Gdk.Texture.new_from_filename(p) if p else None
        except Exception:
            return None


class SwipeCard(Gtk.Widget):
    """Tekent de bovenste kaart (versleepbaar, draait mee) en de volgende erachter."""

    __gtype_name__ = "SwipeCard"

    def __init__(self):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)
        self.tex = None
        self.next_tex = None
        self.dx = 0.0
        self.dy = 0.0
        self.badge = ""
        self.on_decide = None
        self.anim = None
        drag = Gtk.GestureDrag()
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        self.add_controller(drag)
        self.set_cursor(Gdk.Cursor.new_from_name("grab"))

    # ------------------------------------------------------------ slepen
    def _drag_update(self, g, x, y):
        if self.anim:
            return
        self.dx, self.dy = x, y
        self.queue_draw()

    def _drag_end(self, g, x, y):
        if self.anim:
            return
        if x > THRESHOLD:
            self.fly(KEEP)
        elif x < -THRESHOLD:
            self.fly(SKIP)
        elif y < -THRESHOLD:
            self.fly(DELETE)
        elif y > THRESHOLD:
            self.fly(DOUBT)
        else:
            self._animate_to(0, 0, 220, None)

    def fly(self, what):
        w, h = self.get_width(), self.get_height()
        if what == KEEP:
            tx, ty = w * 1.2, self.dy
        elif what == SKIP:
            tx, ty = -w * 1.2, self.dy
        elif what == DELETE:
            tx, ty = self.dx, -h * 1.2
        else:
            tx, ty = self.dx, h * 1.2
        self._animate_to(tx, ty, 240, what)

    def _animate_to(self, tx, ty, ms, what):
        sx, sy = self.dx, self.dy

        def step(v):
            self.dx = sx + (tx - sx) * v
            self.dy = sy + (ty - sy) * v
            self.queue_draw()

        target = Adw.CallbackAnimationTarget.new(step)
        anim = Adw.TimedAnimation.new(self, 0.0, 1.0, ms, target)
        anim.set_easing(Adw.Easing.EASE_OUT_CUBIC)

        def done(*_):
            self.anim = None
            if what and self.on_decide:
                self.on_decide(what)

        anim.connect("done", done)
        self.anim = anim
        anim.play()

    def reset(self):
        self.dx = self.dy = 0.0
        self.queue_draw()

    # ------------------------------------------------------------ tekenen
    def _card_rect(self, tex, w, h, scale=1.0):
        if tex is None:
            cw, ch = min(w * 0.6, h * 0.66), h * 0.88
        else:
            tw, th = tex.get_width(), tex.get_height()
            f = min(w * 0.86 / tw, h * 0.9 / th)
            cw, ch = tw * f, th * f
        cw, ch = cw * scale, ch * scale
        return (w - cw) / 2, (h - ch) / 2, cw, ch

    def _draw_card(self, snap, tex, x, y, cw, ch, dim=0.0):
        rect = Graphene.Rect().init(x, y, cw, ch)
        rr = Gsk.RoundedRect()
        rr.init_from_rect(rect, 18)
        snap.append_outset_shadow(rr, _rgba((0, 0, 0), 0.28), 0, 10, 0, 28)
        snap.push_rounded_clip(rr)
        if tex is not None:
            snap.append_texture(tex, rect)
        else:
            snap.append_color(_rgba((0.5, 0.5, 0.5), 0.25), rect)
        if dim:
            snap.append_color(_rgba((0, 0, 0), dim), rect)
        snap.pop()

    def do_snapshot(self, snap):
        w, h = self.get_width(), self.get_height()
        if w <= 0 or h <= 0:
            return
        # volgende kaart erachter, komt naar voren naarmate je verder sleept
        prog = min(1.0, max(abs(self.dx), abs(self.dy)) / (w * 0.5))
        if self.next_tex is not None:
            x, y, cw, ch = self._card_rect(self.next_tex, w, h, 0.93 + 0.07 * prog)
            self._draw_card(snap, self.next_tex, x, y, cw, ch, dim=0.25 * (1 - prog))
        if self.tex is None and not self.badge:
            return
        x, y, cw, ch = self._card_rect(self.tex, w, h)
        snap.save()
        snap.translate(Graphene.Point().init(w / 2 + self.dx, h / 2 + self.dy))
        snap.rotate(self.dx / 22.0)
        snap.translate(Graphene.Point().init(-w / 2, -h / 2))
        self._draw_card(snap, self.tex, x, y, cw, ch)
        # stempel
        what = None
        if abs(self.dx) >= abs(self.dy) and abs(self.dx) > 12:
            what = KEEP if self.dx > 0 else SKIP
        elif abs(self.dy) > 12:
            what = DELETE if self.dy < 0 else DOUBT
        if what:
            a = min(1.0, max(abs(self.dx), abs(self.dy)) / THRESHOLD)
            text, rgb = STAMP[what]
            lay = self.create_pango_layout(text)
            fd = Pango.FontDescription.from_string("Inter Variable Heavy 30")
            fd.set_weight(Pango.Weight.HEAVY)
            lay.set_font_description(fd)
            _, lr = lay.get_pixel_extents()
            pad = 14
            bw, bh = lr.width + pad * 2, lr.height + pad
            if what == KEEP:
                bx, by, ang = x + 26, y + 30, -12
            elif what == SKIP:
                bx, by, ang = x + cw - bw - 26, y + 30, 12
            elif what == DELETE:
                bx, by, ang = x + (cw - bw) / 2, y + ch - bh - 40, 0
            else:
                bx, by, ang = x + (cw - bw) / 2, y + 40, 0
            snap.save()
            snap.translate(Graphene.Point().init(bx + bw / 2, by + bh / 2))
            snap.rotate(ang)
            snap.translate(Graphene.Point().init(-bw / 2, -bh / 2))
            box = Gsk.RoundedRect()
            box.init_from_rect(Graphene.Rect().init(0, 0, bw, bh), 10)
            snap.append_color(_rgba((1, 1, 1), 0.85 * a), Graphene.Rect().init(4, 4, bw - 8, bh - 8))
            snap.append_border(box, [4, 4, 4, 4], [_rgba(rgb, a)] * 4)
            snap.translate(Graphene.Point().init(pad, pad / 2))
            snap.append_layout(lay, _rgba(rgb, a))
            snap.restore()
        if self.badge:
            lay = self.create_pango_layout(self.badge)
            fd = Pango.FontDescription.from_string("Inter Variable Bold 11")
            lay.set_font_description(fd)
            snap.save()
            snap.translate(Graphene.Point().init(x + 16, y + ch - 30))
            snap.append_layout(lay, _rgba((1, 1, 1), 0.95))
            snap.restore()
        snap.restore()


class SwipePage(Gtk.Box):
    """Volledige swipe-weergave met kop, kaart en knoppen."""

    def __init__(self, on_close, on_change, on_delete=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.on_close = on_close
        self.on_delete = on_delete  # (objs, klaar-callback): app vraagt bevestiging en wist
        self.on_change = on_change  # (obj, nieuwe_status) zodat de selectie meeloopt
        self.objs = []
        self.pos = 0
        self.history = []
        self.decisions = {}
        self.cache = {}
        self.loading = set()

        top = Gtk.Box(spacing=12)
        top.add_css_class("swipe-top")
        back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Terug naar het raster (Esc)")
        back.add_css_class("flat")
        back.connect("clicked", lambda *_: self.on_close())
        top.append(back)
        self.date_lbl = Gtk.Label(xalign=0, hexpand=True)
        self.date_lbl.add_css_class("swipe-date")
        top.append(self.date_lbl)
        self.count_lbl = Gtk.Label()
        self.count_lbl.add_css_class("numeric")
        self.count_lbl.add_css_class("swipe-count")
        top.append(self.count_lbl)
        undo = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Vorige terug (Backspace)")
        undo.add_css_class("flat")
        undo.connect("clicked", lambda *_: self.undo())
        top.append(undo)
        self.append(top)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.card = SwipeCard()
        self.card.on_decide = self._decided
        self.stack.add_named(self.card, "card")
        done = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER,
                       valign=Gtk.Align.CENTER, width_request=420)
        t = Gtk.Label(label="Alles bekeken", xalign=0)
        t.add_css_class("title-1")
        done.append(t)
        self.done_lbl = Gtk.Label(xalign=0, wrap=True)
        self.done_lbl.add_css_class("dim-label")
        done.append(self.done_lbl)
        row = Gtk.Box(spacing=10)
        row.set_margin_top(16)
        self.del_btn = Gtk.Button()
        self.del_btn.add_css_class("destructive-action")
        self.del_btn.add_css_class("pill-btn")
        self.del_btn.connect("clicked", lambda *_: self._delete_now())
        row.append(self.del_btn)
        self.doubt_btn = Gtk.Button(label="Twijfels opnieuw bekijken")
        self.doubt_btn.add_css_class("suggested-action")
        self.doubt_btn.add_css_class("pill-btn")
        self.doubt_btn.connect("clicked", lambda *_: self.review_doubts())
        row.append(self.doubt_btn)
        fin = Gtk.Button(label="Naar het raster")
        fin.add_css_class("pill-btn")
        fin.connect("clicked", lambda *_: self.on_close())
        row.append(fin)
        done.append(row)
        self.stack.add_named(done, "done")
        self.append(self.stack)

        bar = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        bar.add_css_class("swipe-bar")
        for label, what, css in (("Niet meenemen", SKIP, "swipe-skip"), ("Verwijderen", DELETE, "swipe-del"),
                                 ("Twijfel", DOUBT, "swipe-doubt"), ("Meenemen", KEEP, "swipe-keep")):
            b = Gtk.Button(label=label)
            b.add_css_class("pill-btn")
            b.add_css_class(css)
            b.connect("clicked", lambda _b, w=what: self.decide(w))
            bar.append(b)
        self.append(bar)
        hint = Gtk.Label(label="Sleep de foto of gebruik de pijltjes. Omhoog = verwijderen: dat gebeurt pas "
                               "nadat je het bevestigt, en de foto gaat naar Recent verwijderd.")
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        hint.set_margin_bottom(12)
        self.append(hint)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

    # ------------------------------------------------------------ data
    def start(self, objs):
        self.objs = [o for o in objs if not o.item.cloud]
        self.pos = 0
        self.history = []
        self.decisions = {}
        self._show()
        self.card.grab_focus()

    def pending_delete(self):
        return [o for o in self.objs if self.decisions.get(id(o)) == DELETE]

    def _delete_now(self):
        objs = self.pending_delete()
        if objs and self.on_delete:
            def done(deleted_ids):
                for o in self.objs:
                    if id(o.item) in deleted_ids:
                        self.decisions.pop(id(o), None)
                self._show()
            self.on_delete(objs, done)

    def review_doubts(self):
        doubts = [o for o in self.objs if self.decisions.get(id(o)) == DOUBT]
        self.start(doubts)

    def _tex(self, idx):
        if not (0 <= idx < len(self.objs)):
            return None
        o = self.objs[idx]
        k = id(o)
        if k in self.cache:
            return self.cache[k]
        if k not in self.loading:
            self.loading.add(k)

            def work():
                import source
                source.PRIORITY.fast = True
                tex = load_preview(o.item)

                def put():
                    self.cache[k] = tex
                    self.loading.discard(k)
                    if len(self.cache) > 40:
                        for old in list(self.cache)[:10]:
                            self.cache.pop(old, None)
                    self._refresh_textures()
                    return False
                GLib.idle_add(put)
            threading.Thread(target=work, daemon=True).start()
        return None

    def _refresh_textures(self):
        self.card.tex = self.cache.get(id(self.objs[self.pos])) if self.pos < len(self.objs) else None
        self.card.next_tex = self.cache.get(id(self.objs[self.pos + 1])) if self.pos + 1 < len(self.objs) else None
        self.card.queue_draw()

    def _show(self):
        if self.pos >= len(self.objs):
            keep = sum(1 for v in self.decisions.values() if v == KEEP)
            skip = sum(1 for v in self.decisions.values() if v == SKIP)
            doubt = sum(1 for v in self.decisions.values() if v == DOUBT)
            dele = len(self.pending_delete())
            self.done_lbl.set_label(f"{keep} meenemen · {skip} niet meenemen · {dele} verwijderen · {doubt} twijfel")
            self.doubt_btn.set_visible(doubt > 0)
            self.del_btn.set_visible(dele > 0 and self.on_delete is not None)
            self.del_btn.set_label(f"{dele} verwijderen van iPhone…")
            self.stack.set_visible_child_name("done")
            self.count_lbl.set_label(f"{len(self.objs)}/{len(self.objs)}")
            return
        self.stack.set_visible_child_name("card")
        it = self.objs[self.pos].item
        dt = datetime.fromtimestamp(it.mtime)
        self.date_lbl.set_label(f"{dt.day} {core.MONTHS[dt.month - 1]} {dt.year} · {dt:%H:%M}")
        self.count_lbl.set_label(f"{self.pos + 1}/{len(self.objs)}")
        self.card.badge = "VIDEO" if it.kind == "video" else ("LIVE" if it.live_mov else "")
        for i in range(self.pos, min(self.pos + 4, len(self.objs))):
            self._tex(i)
        self.card.reset()
        self._refresh_textures()

    # ------------------------------------------------------------ acties
    def decide(self, what):
        if self.pos >= len(self.objs) or self.card.anim:
            return
        self.card.fly(what)

    def _decided(self, what):
        o = self.objs[self.pos]
        self.history.append((self.pos, self.decisions.get(id(o)), o.item.selected))
        self.decisions[id(o)] = what
        if what in (KEEP, SKIP, DELETE):
            self.on_change(o, what == KEEP)
        self.pos += 1
        self._show()

    def undo(self):
        if not self.history or self.card.anim:
            return
        pos, prev, was_sel = self.history.pop()
        o = self.objs[pos]
        if prev is None:
            self.decisions.pop(id(o), None)
        else:
            self.decisions[id(o)] = prev
        self.on_change(o, was_sel)
        self.pos = pos
        self._show()

    def _key(self, ctl, keyval, code, state):
        k = Gdk.keyval_name(keyval)
        if k == "Right":
            self.decide(KEEP)
        elif k == "Left":
            self.decide(SKIP)
        elif k == "Up":
            self.decide(DELETE)
        elif k == "Down":
            self.decide(DOUBT)
        elif k == "BackSpace" or (k in ("z", "Z") and state & Gdk.ModifierType.CONTROL_MASK):
            self.undo()
        elif k == "Escape":
            self.on_close()
        else:
            return False
        return True
