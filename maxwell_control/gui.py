"""GTK 4 / libadwaita window for Maxwell Control."""

from __future__ import annotations

import queue
import sys
import threading
import traceback
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import NoDeviceError, __version__, open_headset  # noqa: E402
from . import firmware as fw  # noqa: E402
from . import protocol as p  # noqa: E402
from .headset import Headset, HeadsetTimeout, Status  # noqa: E402
from .protocol import ProtocolError  # noqa: E402
from .transport import DeviceInfo, TransportError, list_devices, reset_usb  # noqa: E402

APP_ID = "io.github.maxwellcontrol.MaxwellControl"
POLL_SECONDS = 15
RECONNECT_SECONDS = 3
RECHECK_SECONDS = 2  # while the headset isn't answering


class Worker:
    """Runs device I/O off the GTK main loop, one job at a time."""

    def __init__(self) -> None:
        self._q: "queue.Queue[Optional[Callable[[], None]]]" = queue.Queue()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def submit(self, fn: Callable[[], None]) -> None:
        self._q.put(fn)

    def stop(self) -> None:
        self._q.put(None)

    def _run(self) -> None:
        while (fn := self._q.get()) is not None:
            try:
                fn()
            except Exception:  # never kill the worker
                traceback.print_exc()


class MaxwellWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="Maxwell Control")
        self.set_default_size(480, 760)
        self.worker = Worker()
        self.headset: Optional[Headset] = None
        self.info: Optional[DeviceInfo] = None
        self._syncing = False
        self._sidetone_timer = 0
        self._voice_timer = 0
        self._busy = False
        self._retry_id = 0
        self._recheck_id = 0
        self._hotplug_id = 0
        self._reachable = False
        self._misses = 0
        self._last_failed: list = []
        self._versions: tuple = (None, None)

        self.toasts = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh(full=True))
        header.pack_end(self.refresh_btn)
        toolbar.add_top_bar(header)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", lambda *_: self._reset_dongle())
        toolbar.add_top_bar(self.banner)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.empty = Adw.StatusPage(
            icon_name="audio-headset-symbolic",
            title="Looking for your Maxwell…",
            description="Plug in the wireless dongle or a USB-C cable.",
        )
        self.stack.add_named(self.empty, "empty")
        self.stack.add_named(self._build_page(), "main")
        self.toasts.set_child(self.stack)
        toolbar.set_content(self.toasts)
        self.set_content(toolbar)

        self.connect("close-request", self._on_close)
        GLib.timeout_add_seconds(POLL_SECONDS, self._tick)
        # hidraw nodes come and go when the dongle is plugged in and also when the headset is
        # switched on or off, so watching them picks up changes at once.
        self._dev_monitor = None
        try:
            self._dev_monitor = Gio.File.new_for_path("/dev").monitor_directory(
                Gio.FileMonitorFlags.NONE, None)
            self._dev_monitor.connect("changed", self._on_dev_changed)
        except GLib.Error:
            pass  # the timers still cover it, just more slowly
        self.connect_device()

    # -- layout -----------------------------------------------------------------------------

    def _build_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        status = Adw.PreferencesGroup(title="Status")
        self.battery_row = Adw.ActionRow(title="Battery")
        self.battery_bar = Gtk.LevelBar(min_value=0, max_value=100, valign=Gtk.Align.CENTER, hexpand=True)
        self.battery_bar.set_size_request(120, -1)
        self.battery_bar.add_offset_value("low", 20)
        self.battery_bar.add_offset_value("high", 50)
        self.battery_label = Gtk.Label(width_chars=5, xalign=1)
        self.battery_row.add_suffix(self.battery_bar)
        self.battery_row.add_suffix(self.battery_label)
        status.add(self.battery_row)

        self.mic_row = Adw.ActionRow(title="Microphone", subtitle="Mute state as reported by the headset")
        self.mic_label = Gtk.Label()
        self.mic_row.add_suffix(self.mic_label)
        status.add(self.mic_row)

        self.chatmix_row = Adw.ActionRow(title="Game / chat mix", subtitle="Set with the wheel on the headset")
        self.chatmix_bar = Gtk.LevelBar(min_value=0, max_value=p.CHATMIX_MAX, valign=Gtk.Align.CENTER)
        self.chatmix_bar.set_size_request(120, -1)
        self.chatmix_bar.remove_offset_value("low")
        self.chatmix_bar.remove_offset_value("high")
        self.chatmix_bar.remove_offset_value("full")
        self.chatmix_label = Gtk.Label(width_chars=10, xalign=1)
        self.chatmix_row.add_suffix(self.chatmix_bar)
        self.chatmix_row.add_suffix(self.chatmix_label)
        status.add(self.chatmix_row)

        self.device_row = Adw.ActionRow(title="Device", subtitle_selectable=True)
        status.add(self.device_row)
        self.fw_row = Adw.ActionRow(title="Firmware", subtitle="—", subtitle_selectable=True)
        self.fw_btn = Gtk.Button(label="Check for update", valign=Gtk.Align.CENTER)
        self.fw_btn.connect("clicked", self._on_check_firmware)
        self.fw_row.add_suffix(self.fw_btn)
        status.add(self.fw_row)
        page.add(status)

        sound = Adw.PreferencesGroup(title="Sound")
        self.eq_row = Adw.ComboRow(title="EQ preset",
                                   model=Gtk.StringList.new(list(p.EQ_PRESETS.values())))
        self.eq_row.connect("notify::selected", self._on_eq)
        sound.add(self.eq_row)
        anc = Adw.ActionRow(
            title="Noise cancelling / transparency",
            subtitle="Not available yet: the command for this hasn't been documented by anyone. "
                     "Use the button on the headset. See the README to help find it.",
        )
        anc.set_sensitive(False)
        sound.add(anc)
        page.add(sound)

        mic = Adw.PreferencesGroup(title="Microphone")
        self.nf_row = Adw.ComboRow(title="AI noise filter",
                                   model=Gtk.StringList.new(list(p.NOISE_FILTER_LEVELS.values())))
        self.nf_row.connect("notify::selected", self._on_noise_filter)
        mic.add(self.nf_row)
        self.sidetone_switch = Adw.SwitchRow(title="Sidetone", subtitle="Hear your own voice")
        self.sidetone_switch.connect("notify::active", self._on_sidetone_switch)
        mic.add(self.sidetone_switch)
        self.sidetone_row = Adw.ActionRow(title="Sidetone level")
        self.sidetone_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, p.DEFAULT_SIDETONE_MAX, 1)
        self.sidetone_scale.set_hexpand(True)
        self.sidetone_scale.set_draw_value(True)
        self.sidetone_scale.set_digits(0)
        self.sidetone_scale.set_size_request(200, -1)
        self.sidetone_scale.connect("value-changed", self._on_sidetone_level)
        self.sidetone_row.add_suffix(self.sidetone_scale)
        mic.add(self.sidetone_row)
        page.add(mic)

        other = Adw.PreferencesGroup(title="Headset")
        self.voice_row = Adw.ActionRow(title="Voice prompt volume", subtitle="0 turns prompts off")
        self.voice_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, p.VOICE_PROMPT_MAX, 1)
        self.voice_scale.set_hexpand(True)
        self.voice_scale.set_digits(0)
        self.voice_scale.set_size_request(200, -1)
        self.voice_scale.connect("value-changed", self._on_voice)
        self.voice_row.add_suffix(self.voice_scale)
        other.add(self.voice_row)
        labels = ["Never" if m == 0 else f"{m} minutes" if m < 60 else
                  f"{m // 60} hour{'s' if m >= 120 else ''}" + (" 30 min" if m % 60 else "")
                  for m in p.AUTO_OFF_MINUTES]
        self.autooff_row = Adw.ComboRow(title="Auto power-off", model=Gtk.StringList.new(labels))
        self.autooff_row.connect("notify::selected", self._on_auto_off)
        other.add(self.autooff_row)
        page.add(other)

        self.controls = [self.eq_row, self.nf_row, self.sidetone_switch, self.sidetone_row,
                         self.voice_row, self.autooff_row]
        return page

    # -- connection & polling -----------------------------------------------------------------

    def connect_device(self) -> None:
        def job():
            if self.headset is not None:
                return  # an earlier attempt already got there
            try:
                headset, info = open_headset()
            except NoDeviceError:
                GLib.idle_add(self._show_disconnected, None)
                return
            except TransportError as e:
                GLib.idle_add(self._show_disconnected, str(e))
                return
            self.headset, self.info = headset, info
            GLib.idle_add(self._on_connected)
            self._refresh_job(full=True)

        self.worker.submit(job)

    def _show_disconnected(self, error: Optional[str]) -> bool:
        self.stack.set_visible_child_name("empty")
        if error:
            self.empty.set_title("Can't open the headset")
            self.empty.set_description(error)
        else:
            self.empty.set_title("Looking for your Maxwell…")
            self.empty.set_description("Plug in the wireless dongle or a USB-C cable.")
        self._reachable, self._misses = False, 0
        self.banner.set_revealed(False)
        if not self._retry_id:
            self._retry_id = GLib.timeout_add_seconds(RECONNECT_SECONDS, self._retry_connect)
        self.get_application().update_tray(None, connected=False)
        return False

    def _retry_connect(self) -> bool:
        self._retry_id = 0
        if self.headset is None:
            self.connect_device()
        return False

    def _on_connected(self) -> bool:
        # Controls stay disabled until the first status read has filled them with real values.
        for c in self.controls:
            c.set_sensitive(False)
        self._last_failed = []
        self.stack.set_visible_child_name("main")
        self.device_row.set_subtitle(f"{self.info.model}\n{self.info.path} · {self.info.vendor_id:04x}:"
                                     f"{self.info.product_id:04x}")
        return False

    def _lost(self, retry_now: bool = False) -> None:
        if self.headset:
            try:
                self.headset.close()
            except Exception:
                pass
        self.headset = None
        GLib.idle_add(self._show_disconnected, None)
        if retry_now:
            GLib.idle_add(self._retry_now)

    def _on_dev_changed(self, _monitor, file, _other, _event) -> None:
        if not (file.get_basename() or "").startswith("hidraw"):
            return
        # Several nodes change at once, and udev sets permissions slightly later: let it settle.
        if self._hotplug_id:
            GLib.source_remove(self._hotplug_id)
        self._hotplug_id = GLib.timeout_add(800, self._after_hotplug)

    def _after_hotplug(self) -> bool:
        self._hotplug_id = 0
        self.worker.submit(lambda: self._check_node(hotplug=True))
        return False

    def _check_node(self, hotplug: bool = False) -> None:
        """Reopen if our device moved to another node, or if it's silent and one was just added."""
        if self.headset is None:
            GLib.idle_add(self._retry_now)
            return
        if self.info.path != "(simulated)":
            devices = list_devices()
            same = any((d.path, d.product_id) == (self.info.path, self.info.product_id) for d in devices)
            if not same or (hotplug and not self._reachable and len(devices) > 1):
                self._lost(retry_now=True)
                return
        self._refresh_job(full=False)

    def _retry_now(self) -> bool:
        if self.headset is None:
            self.connect_device()
        return False

    def _recheck(self) -> bool:
        self._recheck_id = 0
        self.worker.submit(self._check_node)
        return False

    def _reset_dongle(self) -> None:
        self.banner.set_button_label(None)
        self.banner.set_title("Resetting the dongle…")

        def job():
            if self.info is None:
                return
            try:
                reset_usb(self.info.path)
            except TransportError as e:
                GLib.idle_add(self._toast, str(e))
                return
            self._lost()

        self.worker.submit(job)

    def _on_check_firmware(self, _btn) -> None:
        if self.info is None:
            return
        product_id = self.info.product_id
        self.fw_btn.set_sensitive(False)

        def job():
            try:
                newest, error = fw.fetch_newest(product_id), None
            except (OSError, ValueError) as e:
                newest, error = None, f"Couldn't check for updates: {e}"
            GLib.idle_add(show, newest, error)

        def show(newest, error):
            self.fw_btn.set_sensitive(True)
            if error:
                self._toast(error)
            else:
                names = ("Headset", "Dongle")
                self.fw_row.set_subtitle("\n".join(
                    f"{n} {v}: {fw.compare(v, newest)}" for n, v in zip(names, self._versions) if v)
                    or f"Newest listed: {newest}")
            return False

        threading.Thread(target=job, daemon=True).start()

    def _tick(self) -> bool:
        if self.headset is not None and not self._busy:
            self.refresh(full=False)
        return True

    def refresh(self, full: bool) -> None:
        if self.headset is None:
            self.connect_device()
            return
        self.worker.submit(lambda: self._refresh_job(full))

    def _refresh_job(self, full: bool) -> None:
        h = self.headset
        if h is None:
            return
        self._busy = True
        try:
            status = h.status(include_firmware=full)
        except TransportError:
            # Gone, or failing persistently (single failures are already retried): reopen.
            self._lost()
            return
        finally:
            self._busy = False
        GLib.idle_add(self._apply_status, status, full)

    def _apply_status(self, s: Status, full: bool) -> bool:
        if self.headset is None:
            return False  # disconnected while this was on its way
        if not s.headset_reachable:
            self._misses += 1
            if not self._recheck_id:
                self._recheck_id = GLib.timeout_add_seconds(RECHECK_SECONDS, self._recheck)
            if self._reachable and self._misses < 2:
                return False  # one bad round isn't "off": keep the display until it's confirmed
        else:
            self._misses = 0
            if not self._reachable and not full:
                self.refresh(full=True)  # just came on: firmware hasn't been read yet
        self._reachable = s.headset_reachable
        self._syncing = True
        try:
            reachable = s.headset_reachable
            if reachable:
                self.banner.set_revealed(False)
            else:
                stuck = s.dongle_answers is False
                self.banner.set_title("The dongle has stopped answering. Replug it, or try a reset." if stuck
                                      else "Headset not responding. Is it switched on and in range?")
                self.banner.set_button_label("Reset dongle" if stuck else None)
                self.banner.set_revealed(True)
            for c in self.controls:
                c.set_sensitive(reachable)

            if s.battery is not None:
                self.battery_bar.set_value(s.battery)
                self.battery_label.set_label(f"{s.battery}%")
            else:
                self.battery_bar.set_value(0)
                self.battery_label.set_label("—")
            self.mic_label.set_label("—" if s.mic_muted is None else "Muted" if s.mic_muted else "Live")
            if s.chatmix is not None:
                self.chatmix_bar.set_value(s.chatmix)
                self.chatmix_label.set_label("Balanced" if s.chatmix == 10 else
                                             "More game" if s.chatmix < 10 else "More chat")
            if s.eq_preset in p.EQ_PRESETS:
                self.eq_row.set_selected(list(p.EQ_PRESETS).index(s.eq_preset))
            if s.noise_filter in p.NOISE_FILTER_LEVELS:
                self.nf_row.set_selected(s.noise_filter)
            if s.sidetone is not None:
                self.sidetone_switch.set_active(s.sidetone.enabled)
                self.sidetone_scale.set_range(0, s.sidetone.max_level)
                self.sidetone_scale.set_value(s.sidetone.level)
                self.sidetone_row.set_sensitive(s.sidetone.enabled)
            if s.voice_prompt_level is not None:
                self.voice_scale.set_value(s.voice_prompt_level)
            if s.auto_off_minutes in p.AUTO_OFF_MINUTES:
                self.autooff_row.set_selected(p.AUTO_OFF_MINUTES.index(s.auto_off_minutes))
            if full and (s.headset_firmware or s.dongle_firmware):
                parts = []
                if s.headset_firmware:
                    parts.append(f"Headset {s.headset_firmware}")
                if s.dongle_firmware:
                    parts.append(f"Dongle {s.dongle_firmware}")
                self.fw_row.set_subtitle(" · ".join(parts))
                self._versions = (s.headset_firmware, s.dongle_firmware)
            failed = [k for k in s.errors if k != "battery" or reachable]
            if reachable and failed != self._last_failed:
                if failed and self.get_visible():
                    self._toast("Couldn't read: " + ", ".join(failed))
                self._last_failed = failed
        finally:
            self._syncing = False
        self.get_application().update_tray(s, connected=True)
        return False

    # -- writes -------------------------------------------------------------------------------

    def _write(self, description: str, fn: Callable[[Headset], None]) -> None:
        if self._syncing or self.headset is None:
            return

        def job():
            h = self.headset
            if h is None:
                return
            try:
                fn(h)
            except TransportError:
                self._lost()
                return
            except (HeadsetTimeout, ProtocolError, ValueError) as e:
                GLib.idle_add(self._toast, f"{description} failed: {e}")
            self._refresh_job(full=False)

        self.worker.submit(job)

    def _on_eq(self, row, _pspec) -> None:
        preset = list(p.EQ_PRESETS)[row.get_selected()]
        self._write("Changing EQ preset", lambda h: h.set_eq_preset(preset))

    def _on_noise_filter(self, row, _pspec) -> None:
        level = row.get_selected()
        self._write("Changing noise filter", lambda h: h.set_noise_filter(level))

    def _on_sidetone_switch(self, row, _pspec) -> None:
        on = row.get_active()
        self.sidetone_row.set_sensitive(on)
        self._write("Switching sidetone", lambda h: h.set_sidetone_enabled(on))

    def _debounced(self, attr: str, fn: Callable[[], None]) -> None:
        if getattr(self, attr):
            GLib.source_remove(getattr(self, attr))

        def fire():
            setattr(self, attr, 0)
            fn()
            return False

        setattr(self, attr, GLib.timeout_add(350, fire))

    def _on_sidetone_level(self, scale) -> None:
        if self._syncing:
            return
        level = int(round(scale.get_value()))
        self._debounced("_sidetone_timer",
                        lambda: self._write("Setting sidetone level", lambda h: h.set_sidetone_level(level)))

    def _on_voice(self, scale) -> None:
        if self._syncing:
            return
        level = int(round(scale.get_value()))
        self._debounced("_voice_timer",
                        lambda: self._write("Setting voice prompts", lambda h: h.set_voice_prompt_level(level)))

    def _on_auto_off(self, row, _pspec) -> None:
        minutes = p.AUTO_OFF_MINUTES[row.get_selected()]
        self._write("Setting auto power-off", lambda h: h.set_auto_off(minutes))

    # -- misc ---------------------------------------------------------------------------------

    def _toast(self, text: str) -> bool:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))
        return False

    # Actions offered by the tray menu --------------------------------------------------------

    def tray_set_eq(self, preset: int) -> None:
        self._write("Changing EQ preset", lambda h: h.set_eq_preset(preset))

    def tray_set_sidetone(self, on: bool) -> None:
        self._write("Switching sidetone", lambda h: h.set_sidetone_enabled(on))

    def tray_set_noise_filter(self, level: int) -> None:
        self._write("Changing noise filter", lambda h: h.set_noise_filter(level))

    def _on_close(self, *_):
        app = self.get_application()
        tray = app.tray
        if tray is not None and tray.registered:
            self.set_visible(False)  # keep running in the tray
            return True
        # No tray to come back from: quit for real (the app holds itself open for the tray).
        GLib.idle_add(lambda: (app.quit(), False)[1])
        return False

    def shutdown(self) -> None:
        self.worker.stop()
        if self.headset:
            self.headset.close()
            self.headset = None


class MaxwellApp(Adw.Application):
    def __init__(self, use_tray: bool = True, start_hidden: bool = False) -> None:
        super().__init__(application_id=APP_ID)
        GLib.set_application_name("Maxwell Control")
        self.use_tray = use_tray
        self.start_hidden = start_hidden
        self.window: Optional[MaxwellWindow] = None
        self.tray = None
        self._last_status: Optional[Status] = None
        self._connected = False

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        if self.use_tray:
            from .tray import TrayIcon
            self.tray = TrayIcon("Maxwell Control", self.show_window)
            self.tray.start()
            self.hold()  # keep running with the window closed
            self.update_tray(None, connected=False)

    def do_activate(self) -> None:
        first = self.window is None
        if first:
            self.window = MaxwellWindow(self)
        if first and self.start_hidden and self.tray is not None:
            # Registration is asynchronous. If no tray host takes the icon, show the window
            # instead of running invisibly.
            GLib.timeout_add_seconds(5, self._check_tray_or_show)
            return
        self.window.present()

    def _check_tray_or_show(self) -> bool:
        if self.tray is not None and not self.tray.registered:
            print("maxwell-control: no system tray found; opening the window instead")
            self.show_window()
        return False

    def do_shutdown(self) -> None:
        if self.window:
            self.window.shutdown()
        if self.tray:
            self.tray.stop()
        Adw.Application.do_shutdown(self)

    def show_window(self) -> None:
        if self.window is None:
            self.window = MaxwellWindow(self)
        self.window.set_visible(True)
        self.window.present()

    def update_tray(self, s: Optional[Status], connected: bool) -> None:
        if self.tray is None:
            return
        from .tray import MenuItem, battery_icon

        self._last_status, self._connected = s, connected
        win = self.window
        reachable = bool(s and s.headset_reachable)

        if not connected:
            title, body = "Maxwell: not connected", "Plug in the dongle or USB-C cable"
        elif not reachable:
            title, body = "Maxwell: headset off", "The dongle is connected, but the headset isn't answering"
            if s and s.dongle_answers is False:
                title, body = "Maxwell: dongle not answering", "Replug the dongle, or open the window to reset it"
        else:
            title = "Maxwell: connected" if s.battery is None else f"Maxwell: {s.battery}%"
            lines = []
            if s.mic_muted is not None:
                lines.append("Mic muted" if s.mic_muted else "Mic live")
            if s.eq_preset in p.EQ_PRESETS:
                lines.append(f"EQ: {p.EQ_PRESETS[s.eq_preset]}")
            body = " · ".join(lines)
        self.tray.set_icon(battery_icon(s.battery if reachable else None))
        self.tray.set_tooltip(title, body)

        def act(fn):
            return (lambda: fn()) if win else None

        eq_items = [
            MenuItem(100 + n, label=name, toggle="radio", enabled=reachable,
                     checked=reachable and s.eq_preset == n,
                     on_click=act(lambda n=n: win.tray_set_eq(n)))
            for n, name in p.EQ_PRESETS.items()
        ]
        nf_items = [
            MenuItem(200 + n, label=name, toggle="radio", enabled=reachable,
                     checked=reachable and s.noise_filter == n,
                     on_click=act(lambda n=n: win.tray_set_noise_filter(n)))
            for n, name in p.NOISE_FILTER_LEVELS.items()
        ]
        sidetone_on = bool(reachable and s.sidetone and s.sidetone.enabled)
        items = [
            MenuItem(1, label=f"Battery: {s.battery}%" if reachable and s.battery is not None else title,
                     enabled=False),
            MenuItem(2, label=body, enabled=False, visible=bool(body)),
            MenuItem(3, separator=True),
            MenuItem(4, label="EQ preset", enabled=reachable, children=eq_items),
            MenuItem(5, label="Mic noise filter", enabled=reachable, children=nf_items),
            MenuItem(6, label="Sidetone", toggle="checkmark", checked=sidetone_on,
                     enabled=reachable and s.sidetone is not None,
                     on_click=act(lambda: win.tray_set_sidetone(not sidetone_on))),
            MenuItem(7, separator=True),
            MenuItem(8, label="Open Maxwell Control", on_click=self.show_window),
            MenuItem(9, label="Quit", on_click=self.quit),
        ]
        self.tray.set_menu(items)


def main() -> int:
    argv = list(sys.argv)
    start_hidden = "--hidden" in argv
    use_tray = "--no-tray" not in argv
    if "-h" in argv or "--help" in argv:
        print("usage: maxwell-control [--hidden] [--no-tray]\n\n"
              "  --hidden   start in the tray without opening the window (for autostart)\n"
              "  --no-tray  no tray icon; closing the window quits")
        return 0
    argv = [a for a in argv if a not in ("--hidden", "--no-tray")]
    return MaxwellApp(use_tray=use_tray, start_hidden=start_hidden).run(argv)


if __name__ == "__main__":
    sys.exit(main())
