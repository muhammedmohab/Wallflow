#!/usr/bin/env python3
"""Wallflow desktop app and local control commands."""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import re
import secrets
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

import core

APP_PATH = Path(__file__).resolve()
MODE_NAMES = {
    "inherit": "Use default renderer",
    "xvideo": "XVideo · low GPU (X11)",
    "opengl-light": "OpenGL · efficient",
    "opengl-standard": "OpenGL · standard",
    "vaapi-direct": "Direct VA-API · experimental (not recommended)",
}

@dataclass(frozen=True)
class VideoInfo:
    width: int
    height: int
    codec: str
    fps: Fraction | None

    @property
    def is_4k(self):
        # Landscape, portrait, DCI, UHD and ultrawide 4K-class video.
        return max(self.width, self.height) >= 3840 or min(self.width, self.height) >= 2160

    def as_json(self):
        return dict(width=self.width, height=self.height, codec=self.codec,
                    fps=str(self.fps) if self.fps else None, is_4k=self.is_4k)

def parse_video_probe(raw):
    streams = raw.get("streams", [])
    if not streams:
        raise ValueError("No playable video stream found.")
    stream = streams[0]
    width, height = int(stream["width"]), int(stream["height"])
    if min(width, height) < 1:
        raise ValueError("Invalid video dimensions.")
    fps = None
    for value in (stream.get("avg_frame_rate"), stream.get("r_frame_rate")):
        try:
            candidate = Fraction(value)
            if candidate > 0:
                fps = candidate
                break
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    rotation = next((d["rotation"] for d in stream.get("side_data_list", []) if "rotation" in d),
                    stream.get("tags", {}).get("rotate", 0))
    try:
        if round(float(rotation)) % 180 == 90:
            width, height = height, width
    except (ValueError, TypeError, OverflowError):
        pass
    return VideoInfo(width, height, stream.get("codec_name", "unknown"), fps)

def probe_video(source):
    source = Path(source).expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Choose an existing video file.")
    if not shutil.which("ffprobe"):
        raise RuntimeError("FFprobe is required: sudo apt install ffmpeg")
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0",
         "-show_entries", "stream=width,height,codec_name,avg_frame_rate,r_frame_rate:stream_side_data=rotation:stream_tags=rotate",
         "-of", "json", str(source)],
        text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "FFprobe could not read video.")
    return parse_video_probe(json.loads(result.stdout))

def resolution_bounds(info, resolution):
    if resolution not in ("720", "1080"):
        raise ValueError("Choose 720 or 1080.")
    size = (1280,720) if resolution == "720" else (1920,1080)
    return size[::-1] if info.height > info.width else size

def optimize_video(source, target, width, height, fps=None, info=None):
    """Create a separate H.264 copy, never replacing the source or an existing file."""
    source, target = Path(source).resolve(), Path(target).expanduser().absolute()
    if not source.is_file() or target.exists() or target.is_symlink() or source == target:
        raise ValueError("Choose an existing source and a new output filename.")
    if target.suffix.lower() != ".mp4":
        raise ValueError("Output must end with .mp4")
    if width < 2 or height < 2 or fps not in (None, 24, 30, 60):
        raise ValueError("Invalid resolution or frame rate.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("Install ffmpeg first: sudo apt install ffmpeg")
    if not target.parent.is_dir():
        raise ValueError("Output directory does not exist.")
    info = info or probe_video(source)
    filt = (f"scale=w='min({width},iw)':h='min({height},ih)':"
            "force_original_aspect_ratio=decrease:force_divisible_by=2")
    if fps is not None:
        selected = min(info.fps, Fraction(fps)) if info.fps else Fraction(fps)
        filt += f",fps={selected}"
    fd, tmp = tempfile.mkstemp(prefix=".wallflow-", suffix=".mp4", dir=target.parent)
    os.close(fd)
    try:
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(source),
               "-map", "0:V:0", "-vf", filt, "-c:v", "libx264", "-preset", "medium", "-crf", "20",
               "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart"]
        if fps is None:
            cmd += ["-fps_mode", "vfr"]
        cmd += [tmp]
        result = subprocess.run(cmd, text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "FFmpeg failed.")
        if Path(tmp).stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty output.")
        os.link(tmp, target)  # atomic creation, refuses to replace a file
    finally:
        Path(tmp).unlink(missing_ok=True)
    return str(target)

def prepare_video(source, resolution, fps=None, info=None):
    """Return the existing source, or a safe, reusable display-sized copy."""
    source = Path(source).expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Choose a video file.")
    if resolution == "original":
        return str(source)
    info = info or probe_video(source)
    width, height = resolution_bounds(info, resolution)
    fps_exceeds = fps is not None and (info.fps is None or info.fps > fps)
    if info.width <= width and info.height <= height and not fps_exceeds:
        return str(source)
    core.private_dir(core.OPTIMIZED_DIR)
    stat = source.stat()
    # Source version + processing parameters, not simply the basename.
    key = json.dumps([str(source), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                      width, height, fps, "h264-crf20-v1"])
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", source.stem).strip(".")[:60] or "wallpaper"
    target = core.OPTIMIZED_DIR / f"{stem}-{width}x{height}-{fps or 'source'}fps-{digest}.mp4"
    if target.exists() or target.is_symlink():
        if not target.is_symlink() and target.is_file():
            try:
                cached = probe_video(target)
                if cached.codec == "h264" and cached.width <= width and cached.height <= height and (
                        fps is None or cached.fps is not None and cached.fps <= fps):
                    return str(target)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                pass
        # Never overwrite an invalid cached file; use a new name.
        target = target.with_name(f"{target.stem}-{secrets.token_hex(4)}.mp4")
    return optimize_video(source, target, width, height, fps, info)


def gui():
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gio, GLib, Gdk, Pango
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as Indicator
    except (ValueError, ImportError):
        Indicator = None

    css = b"""
    .wallflow-title { font-size: 23px; font-weight: 700; }
    .wallflow-subtitle { color: @theme_unfocused_fg_color; }
    .wallflow-panel { border: 1px solid alpha(@theme_fg_color, 0.12); border-radius: 8px; padding: 14px; }
    .wallflow-status { font-weight: 600; }
    .wallflow-section { font-weight: 700; font-size: 15px; }
    .wallflow-muted { color: alpha(@theme_fg_color, .72); }
    """
    provider = Gtk.CssProvider()
    # Some system themes don't supply the unfocused named color; prefer stable fg.
    provider.load_from_data(css.replace(b"@theme_unfocused_fg_color", b"alpha(@theme_fg_color,.72)"))

    class Window(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title="Wallflow")
            self.set_default_size(820, 690)
            self.set_size_request(620, 520)
            Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                                     Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.config = core.load_config()
            self.baseline = deepcopy(self.config)
            self.monitors = []
            self.current_monitor = ""
            self.updating = False
            self.tray = None
            self.converting = False
            self.daemon_pending = False
            self.pending_save = False
            self.last_status = {}
            self.failed_polls = 0
            self.connect("delete-event", self.on_close)

            header = Gtk.HeaderBar(show_close_button=True)
            header.set_title("Wallflow")
            self.set_titlebar(header)
            self.start_button = Gtk.Button(label="Start")
            self.start_button.get_style_context().add_class("suggested-action")
            self.start_button.connect("clicked", self.start_stop)
            header.pack_end(self.start_button)
            self.pause_button = Gtk.Button(label="Pause")
            self.pause_button.connect("clicked", self.pause_resume)
            header.pack_end(self.pause_button)
            self.next_button = Gtk.Button(label="Next")
            self.next_button.connect("clicked", lambda *_: self.command("next"))
            header.pack_end(self.next_button)

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
            self.add(outer)
            banner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            banner.get_style_context().add_class("wallflow-panel")
            title = Gtk.Label(label="Live wallpapers", xalign=0)
            title.get_style_context().add_class("wallflow-title")
            banner.pack_start(title, False, False, 0)
            self.status_label = Gtk.Label(label="Connecting to the playback service…", xalign=0)
            self.status_label.get_style_context().add_class("wallflow-status")
            self.status_label.set_line_wrap(True)
            banner.pack_start(self.status_label, False, False, 0)
            self.detail = Gtk.Label(label="X11 · Intel VA-API · Per-display controls", xalign=0)
            self.detail.get_style_context().add_class("wallflow-muted")
            self.detail.set_line_wrap(True)
            self.detail.set_selectable(True)
            banner.pack_start(self.detail, False, False, 0)
            outer.pack_start(banner, False, False, 0)

            notebook = Gtk.Notebook()
            outer.pack_start(notebook, True, True, 0)
            library = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
            notebook.append_page(library, Gtk.Label(label="Wallpapers"))
            monitor_line = Gtk.Box(spacing=8)
            monitor_line.pack_start(Gtk.Label(label="Display", xalign=0), False, False, 0)
            self.display = Gtk.ComboBoxText()
            self.display.connect("changed", self.display_changed)
            monitor_line.pack_start(self.display, True, True, 0)
            self.display_on = Gtk.Switch()
            self.display_on.set_tooltip_text("Enable this monitor")
            self.display_on.connect("notify::active", self.display_enabled)
            monitor_line.pack_start(Gtk.Label(label="Enabled"), False, False, 0)
            monitor_line.pack_start(self.display_on, False, False, 0)
            library.pack_start(monitor_line, False, False, 0)

            render_line = Gtk.Box(spacing=8)
            render_line.pack_start(Gtk.Label(label="Renderer", xalign=0), False, False, 0)
            self.render = Gtk.ComboBoxText()
            self.render.connect("changed", self.render_changed)
            render_line.pack_start(self.render, True, True, 0)
            library.pack_start(render_line, False, False, 0)

            self.inherit_label = Gtk.Label(xalign=0)
            self.inherit_label.set_line_wrap(True)
            self.inherit_label.get_style_context().add_class("wallflow-muted")
            library.pack_start(self.inherit_label, False, False, 0)
            self.store = Gtk.ListStore(str, str)
            self.tree = Gtk.TreeView(model=self.store, headers_visible=True)
            self.tree.get_selection().set_mode(Gtk.SelectionMode.SINGLE)
            name = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn("Video", name, text=0)
            col.set_expand(True)
            self.tree.append_column(col)
            path = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.MIDDLE)
            col = Gtk.TreeViewColumn("File path", path, text=1)
            col.set_expand(True)
            self.tree.append_column(col)
            self.tree.set_tooltip_column(1)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            scroll.set_min_content_height(180)
            scroll.add(self.tree)
            library.pack_start(scroll, True, True, 0)
            buttons = Gtk.Box(spacing=6)
            for label, action in [("Add videos", self.add_files), ("Remove", self.remove_file),
                                  ("Move up", lambda *_: self.move_file(-1)), ("Move down", lambda *_: self.move_file(1))]:
                btn = Gtk.Button(label=label)
                btn.connect("clicked", action)
                buttons.pack_start(btn, False, False, 0)
            library.pack_start(buttons, False, False, 0)
            actions = Gtk.Box(spacing=6)
            for label, callback in [("Use selected video on all displays", self.use_on_all),
                                    ("Optimize copy…", self.optimize_dialog)]:
                btn = Gtk.Button(label=label)
                btn.connect("clicked", callback)
                actions.pack_start(btn, False, False, 0)
            library.pack_start(actions, False, False, 0)
            self.optimize_status = Gtk.Label(xalign=0)
            self.optimize_status.set_line_wrap(True)
            library.pack_start(self.optimize_status, False, False, 0)

            options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
            options_scroll = Gtk.ScrolledWindow()
            options_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            options_scroll.add(options)
            notebook.append_page(options_scroll, Gtk.Label(label="Performance & startup"))
            self.switches = {}
            for key, heading, description in [
                ("pause_max", "Pause covered wallpaper", "Pause the monitor covered by the active maximized or fullscreen window."),
                ("pause_all_max", "Pause all displays when maximized", "When the covered-wallpaper setting is on, pause all displays instead of only the covered display."),
                ("pause_lock", "Pause when the screen is locked", "Uses GNOME screen-lock status where available."),
                ("pause_battery", "Pause on battery power", "Saves laptop battery while disconnected from AC."),
                ("fill", "Fill display", "Crop to fill each monitor instead of adding letterbox bars."),
                ("shuffle", "Shuffle playlist", "Randomize the next video when rotation is enabled."),
                ("autostart", "Start after login", "Starts the playback service only; your current wallpaper settings will be retained."),
            ]:
                row = Gtk.Box(spacing=10)
                txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                txt.pack_start(Gtk.Label(label=heading, xalign=0), False, False, 0)
                note = Gtk.Label(label=description, xalign=0, wrap=True)
                note.get_style_context().add_class("wallflow-muted")
                txt.pack_start(note, False, False, 0)
                row.pack_start(txt, True, True, 0)
                toggle = Gtk.Switch(valign=Gtk.Align.CENTER)
                toggle.set_active(core.autostart_enabled() if key == "autostart" else self.config[key])
                toggle.connect("notify::active", self.option_changed, key)
                self.switches[key] = toggle
                row.pack_end(toggle, False, False, 0)
                options.pack_start(row, False, False, 0)
                options.pack_start(Gtk.Separator(), False, False, 0)
            time_row = Gtk.Box(spacing=8)
            time_row.pack_start(Gtk.Label(label="Rotate after (minutes; 0 = loop current video)", xalign=0), True, True, 0)
            self.interval = Gtk.SpinButton.new_with_range(0, 1440, 1)
            self.interval.set_value(self.config["interval"] / 60)
            self.interval.connect("value-changed", self.interval_changed)
            time_row.pack_end(self.interval, False, False, 0)
            options.pack_start(time_row, False, False, 0)
            options.pack_start(Gtk.Separator(), False, False, 0)
            import_row = Gtk.Box(spacing=8)
            import_row.pack_start(Gtk.Label(label="When adding 4K videos", xalign=0), True, True, 0)
            self.import_policy = Gtk.ComboBoxText()
            for key, label in (("ask", "Ask every time"), ("720", "Optimize to 720p"),
                               ("1080", "Optimize to 1080p"), ("original", "Keep original")):
                self.import_policy.append(key, label)
            self.import_policy.set_active_id(self.config["import_policy"])
            self.import_policy.connect("changed", self.import_policy_changed)
            import_row.pack_end(self.import_policy, False, False, 0)
            options.pack_start(import_row, False, False, 0)
            about = Gtk.Label(label="For high GPU load: try XVideo, disable an unused display, or create a 720p / 30 FPS copy. Use efficient OpenGL if XVideo fails.", xalign=0, wrap=True)
            about.get_style_context().add_class("wallflow-muted")
            options.pack_start(about, False, False, 0)

            footer = Gtk.Box(spacing=6)
            footer.pack_start(Gtk.Label(label="Settings are saved automatically.", xalign=0), True, True, 0)
            log_button = Gtk.Button(label="Open logs")
            log_button.connect("clicked", self.open_logs)
            footer.pack_end(log_button, False, False, 0)
            shutdown = Gtk.Button(label="Quit service")
            shutdown.connect("clicked", self.shutdown_service)
            footer.pack_end(shutdown, False, False, 0)
            outer.pack_start(footer, False, False, 0)

            self.set_monitors(core.get_monitors() or [])
            if Indicator is not None and not core.panel_extension_enabled():
                self.setup_tray()
            self.show_all()
            self.refresh()
            self.start_daemon()
            GLib.timeout_add_seconds(2, self.refresh)

        def alert(self, message):
            dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                       buttons=Gtk.ButtonsType.OK, text=str(message))
            dialog.run()
            dialog.destroy()

        def start_daemon(self, action=None):
            if self.daemon_pending:
                return
            self.daemon_pending = True
            def worker():
                try:
                    ok = core.ensure_daemon(APP_PATH)
                    if ok and action:
                        response = core.request(action, timeout=3)
                        if not response.get("ok"):
                            raise RuntimeError(response.get("error"))
                    error = None if ok else "Service failed to start. See daemon.log."
                except Exception as exc:
                    error = str(exc)
                GLib.idle_add(done, error)
            def done(error):
                self.daemon_pending = False
                if error:
                    self.status_label.set_text(error)
                self.refresh()
                return False
            threading.Thread(target=worker, daemon=True).start()

        def command(self, action):
            # Control I/O in a worker so a slow renderer never freezes GTK.
            self.start_daemon(action)

        def shutdown_service(self, *_):
            try:
                core.request("shutdown", timeout=2)
            except (OSError, RuntimeError):
                pass
            self.refresh()

        def start_stop(self, *_):
            self.command("stop" if self.last_status.get("enabled", False) else "start")

        def pause_resume(self, *_):
            self.command("resume" if self.last_status.get("manual_pause") else "pause")

        def write(self):
            # Preserve current service start/stop state; avoid undoing an external CLI stop.
            try:
                self.config["enabled"] = self.baseline["enabled"]
                self.config = core.update_config(lambda latest: core.merge_config_changes(self.baseline, self.config, latest))
                self.baseline = deepcopy(self.config)
                try:
                    core.request("reload", timeout=0.15)
                except (OSError, RuntimeError):
                    pass
            except (OSError, ValueError) as exc:
                self.alert(exc)

        def set_monitors(self, monitors):
            names = [(m.name, m.geometry) for m in monitors]
            current = self.current_monitor
            self.monitors = names
            self.updating = True
            self.display.remove_all()
            self.display.append("__default__", "All displays · default playlist")
            for name, geom in names:
                self.display.append(name, f"{name}  ·  {geom}")
            for name in self.config["monitors"]:
                if not any(name == n for n, _ in names):
                    self.display.append(name, f"{name}  ·  disconnected")
            self.display.set_active_id(current if current in dict(names) or current in self.config["monitors"] else "__default__")
            self.updating = False
            self.display_changed()

        def entry(self):
            if self.current_monitor:
                return self.config["monitors"].setdefault(self.current_monitor, dict(enabled=True, playlist=[], renderer="inherit"))
            return self.config

        def display_changed(self, *_):
            if self.updating:
                return
            ident = self.display.get_active_id()
            self.current_monitor = ident if ident and ident != "__default__" else ""
            entry = self.entry()
            self.updating = True
            self.display_on.set_sensitive(bool(self.current_monitor))
            self.display_on.set_active(entry.get("enabled", True) if self.current_monitor else True)
            self.render.remove_all()
            for mode, label in MODE_NAMES.items():
                if mode != "inherit" or self.current_monitor:
                    self.render.append(mode, label)
            self.render.set_active_id(entry.get("renderer", "inherit" if self.current_monitor else "opengl-light"))
            self.store.clear()
            for path in entry.get("playlist", []):
                self.store.append([Path(path).name, path])
            self.inherit_label.set_text("A monitor with an empty playlist uses the default playlist." if self.current_monitor else
                                        "Default videos are used on every display without a custom playlist.")
            self.updating = False

        def display_enabled(self, widget, *_):
            if not self.updating and self.current_monitor:
                self.entry()["enabled"] = widget.get_active()
                self.write()

        def render_changed(self, widget):
            mode = widget.get_active_id()
            if not self.updating and mode:
                self.entry()["renderer"] = mode
                self.write()

        def add_files(self, *_):
            if self.converting:
                self.alert("A video import or conversion is already running.")
                return
            dialog = Gtk.FileChooserDialog(title="Add wallpaper videos", parent=self,
                                           action=Gtk.FileChooserAction.OPEN)
            dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Add", Gtk.ResponseType.OK)
            dialog.set_select_multiple(True)
            filt = Gtk.FileFilter()
            filt.set_name("Video files")
            for ext in ("*.mp4", "*.mkv", "*.webm", "*.mov", "*.avi", "*.m4v", "*.MP4", "*.MKV"):
                filt.add_pattern(ext)
            dialog.add_filter(filt)
            allfiles = Gtk.FileFilter()
            allfiles.set_name("All files")
            allfiles.add_pattern("*")
            dialog.add_filter(allfiles)
            paths = dialog.get_filenames() if dialog.run() == Gtk.ResponseType.OK else []
            dialog.destroy()
            if not paths:
                return
            monitor = self.current_monitor
            self.converting = True
            self.optimize_status.set_text("Checking video resolutions…")

            def worker():
                checked, errors = [], []
                for path in paths:
                    try:
                        checked.append((path, probe_video(path)))
                    except Exception as exc:
                        errors.append(f"{Path(path).name}: {exc}")
                GLib.idle_add(self.import_checked, monitor, checked, errors)

            threading.Thread(target=worker, daemon=True).start()

        def import_checked(self, monitor, checked, errors):
            high_res = [(path, info) for path, info in checked if info.is_4k]
            choice = self.config["import_policy"]
            if high_res and choice == "ask":
                dialog = Gtk.Dialog(title="High-resolution videos detected", transient_for=self, modal=True)
                dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Import", Gtk.ResponseType.OK)
                box = dialog.get_content_area()
                box.set_spacing(10)
                box.set_border_width(14)
                box.add(Gtk.Label(label="4K or higher can increase GPU load. Choose the size to use for these wallpapers.", xalign=0, wrap=True))
                lines = [f"{Path(path).name}  ·  {info.width} × {info.height}"
                         + (f"  ·  {float(info.fps):g} FPS" if info.fps else "")
                         for path, info in high_res]
                names = Gtk.Label(label="\n".join(lines[:8]) + (f"\n…and {len(lines)-8} more" if len(lines) > 8 else ""),
                                  xalign=0, wrap=True)
                names.set_max_width_chars(64)
                box.add(names)
                combo = Gtk.ComboBoxText()
                for key, label in (("720", "720p · 1280 × 720 (lower GPU load)"),
                                   ("1080", "1080p · 1920 × 1080"),
                                   ("original", "Keep original resolution")):
                    combo.append(key, label)
                combo.set_active_id("720")
                box.add(combo)
                box.add(Gtk.Label(label="The original file, aspect ratio and source frame rate are preserved.", xalign=0, wrap=True))
                remember = Gtk.CheckButton(label="Remember this choice for future 4K imports")
                box.add(remember)
                box.show_all()
                response = dialog.run()
                choice = combo.get_active_id()
                save_choice = remember.get_active()
                dialog.destroy()
                if response != Gtk.ResponseType.OK:
                    self.converting = False
                    self.optimize_status.set_text("Import cancelled.")
                    return False
                if save_choice:
                    self.config["import_policy"] = choice
                    self.write()
                    self.updating = True
                    self.import_policy.set_active_id(self.config["import_policy"])
                    self.updating = False

            optimize_count = len(high_res) if choice in ("720", "1080") else 0
            self.optimize_status.set_text(
                f"Optimizing {optimize_count} video(s) to {choice}p… CPU use may rise temporarily."
                if optimize_count else "Adding videos…")

            def worker():
                results = []
                for path, info in checked:
                    try:
                        result = prepare_video(path, choice, info=info) if info.is_4k and choice in ("720", "1080") else path
                        results.append(result)
                    except Exception as exc:
                        errors.append(f"{Path(path).name}: {exc}")
                GLib.idle_add(self.import_finished, monitor, results, errors)

            threading.Thread(target=worker, daemon=True).start()
            return False

        def import_finished(self, monitor, results, errors):
            self.converting = False
            self.sync_preferences()
            entry = self.config["monitors"].setdefault(monitor, dict(enabled=True, playlist=[], renderer="inherit")) if monitor else self.config
            added = 0
            for path in results:
                if path not in entry["playlist"]:
                    entry["playlist"].append(path)
                    added += 1
            if added:
                self.write()
                self.display_changed()
            self.optimize_status.set_text(f"Added {added} video(s)." + (f" {len(errors)} could not be imported." if errors else ""))
            if errors:
                self.alert("Some videos could not be imported:\n" + "\n".join(errors[:8]) +
                           (f"\n…and {len(errors)-8} more" if len(errors) > 8 else ""))
            return False

        def import_policy_changed(self, widget):
            if not self.updating and widget.get_active_id():
                self.config["import_policy"] = widget.get_active_id()
                self.write()

        def selected_index(self):
            model, it = self.tree.get_selection().get_selected()
            return model.get_path(it).get_indices()[0] if it is not None else None

        def use_on_all(self, *_):
            index = self.selected_index()
            if index is None:
                self.alert("Select a video first.")
                return
            source = self.entry()["playlist"][index]
            dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                       buttons=Gtk.ButtonsType.OK_CANCEL,
                                       text="Use this video on all connected displays?")
            dialog.format_secondary_text("This replaces the default playlist and overrides on connected displays. Video files will not be modified.")
            response = dialog.run()
            dialog.destroy()
            if response != Gtk.ResponseType.OK:
                return
            try:
                monitors = core.get_monitors()
                if not monitors:
                    raise RuntimeError("No X11 monitors detected.")
                renderer = core.choose_renderer(self.config, self.current_monitor)
                self.config = core.configure_wallpaper(self.config, source, monitors, renderer)
                self.write()
                self.current_monitor = ""
                self.set_monitors(monitors)
                self.updating = True
                self.interval.set_value(0)
                self.switches["shuffle"].set_active(False)
                self.updating = False
            except (ValueError, OSError, RuntimeError) as exc:
                self.alert(exc)

        def remove_file(self, *_):
            index = self.selected_index()
            if index is not None:
                del self.entry()["playlist"][index]
                self.write()
                self.display_changed()

        def move_file(self, offset):
            index = self.selected_index()
            playlist = self.entry()["playlist"]
            if index is not None and 0 <= index + offset < len(playlist):
                playlist[index], playlist[index + offset] = playlist[index + offset], playlist[index]
                self.write()
                self.display_changed()
                self.tree.set_cursor(Gtk.TreePath.new_from_indices([index+offset]))

        def option_changed(self, widget, _, key):
            if self.updating:
                return
            if key == "autostart":
                try:
                    core.set_autostart(widget.get_active())
                except (OSError, RuntimeError) as exc:
                    self.alert(exc)
                    self.updating = True
                    widget.set_active(core.autostart_enabled())
                    self.updating = False
            else:
                self.config[key] = widget.get_active()
                self.write()

        def interval_changed(self, widget):
            if self.updating:
                return
            self.config["interval"] = int(widget.get_value()) * 60
            self.write()

        def optimize_dialog(self, *_):
            if self.converting:
                self.alert("A video conversion is already running.")
                return
            selected = self.selected_index()
            if selected is None:
                self.alert("Select a video from the playlist first.")
                return
            source = self.entry()["playlist"][selected]
            monitor = self.current_monitor
            dialog = Gtk.Dialog(title="Create optimized copy", transient_for=self, modal=True)
            dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Create", Gtk.ResponseType.OK)
            box = dialog.get_content_area()
            box.set_spacing(8)
            box.set_border_width(12)
            box.add(Gtk.Label(label="Create a separate H.264 MP4. The original stays unchanged.", xalign=0, wrap=True))
            res = Gtk.ComboBoxText()
            for option in ("1920x1080", "1280x720", "2560x1440", "3840x2160"):
                res.append_text(option)
            res.set_active(1)  # 720p, benchmarked low-load profile
            fps = Gtk.ComboBoxText()
            for option in ("30", "60", "24"):
                fps.append_text(option)
            fps.set_active(0)
            box.add(Gtk.Label(label="Maximum resolution", xalign=0))
            box.add(res)
            box.add(Gtk.Label(label="Maximum frames per second", xalign=0))
            box.add(fps)
            box.show_all()
            response = dialog.run()
            if response != Gtk.ResponseType.OK:
                dialog.destroy()
                return
            width, height = map(int, res.get_active_text().split("x"))
            rate = int(fps.get_active_text())
            dialog.destroy()
            chooser = Gtk.FileChooserDialog(title="Save optimized MP4", parent=self, action=Gtk.FileChooserAction.SAVE)
            chooser.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Save", Gtk.ResponseType.OK)
            chooser.set_current_folder(str(Path(source).parent))
            chooser.set_current_name(f"{Path(source).stem}-{width}x{height}-{rate}fps.mp4")
            response = chooser.run()
            target = chooser.get_filename()
            chooser.destroy()
            if response != Gtk.ResponseType.OK or not target:
                return
            self.converting = True
            self.optimize_status.set_text("Creating optimized copy… CPU use may rise temporarily during encoding.")
            def worker():
                try:
                    result = optimize_video(source, target, width, height, rate)
                    GLib.idle_add(done, result, None)
                except Exception as exc:
                    GLib.idle_add(done, None, str(exc))
            def done(result, error):
                self.converting = False
                if error:
                    self.optimize_status.set_text("Conversion failed: " + error)
                else:
                    if monitor:
                        entry = self.config["monitors"].setdefault(monitor, dict(enabled=True, playlist=[], renderer="inherit"))
                    else:
                        entry = self.config
                    entry["playlist"].append(result)
                    self.write()
                    self.display_changed()
                    self.optimize_status.set_text("Optimized copy added. Remove the original from the playlist if you want to use only the new version.")
                return False
            threading.Thread(target=worker, daemon=True).start()

        def sync_preferences(self):
            latest = core.load_config()
            changed = latest != self.baseline
            autostart = core.autostart_enabled()
            if not changed and self.switches["autostart"].get_active() == autostart:
                return
            if changed:
                self.config = deepcopy(latest)
                self.baseline = deepcopy(latest)
            self.updating = True
            for key, widget in self.switches.items():
                widget.set_active(autostart if key == "autostart" else self.config[key])
            self.interval.set_value(self.config["interval"] / 60)
            self.import_policy.set_active_id(self.config["import_policy"])
            self.updating = False
            if changed:
                self.display_changed()

        def refresh(self):
            try:
                self.sync_preferences()
                s = core.request("status", timeout=0.15)
                self.last_status = s
                self.failed_polls = 0
                monitors = [core.Monitor(**m) for m in s["monitors"]]
                if [(m.name, m.geometry) for m in monitors] != self.monitors:
                    self.set_monitors(monitors)
                players = s.get("players", {})
                running = sum(bool(p["running"] and p.get("paused") is not True) for p in players.values())
                paused_n = sum(bool(p["running"] and p.get("paused") is True) for p in players.values())
                self.start_button.set_label("Stop" if s["enabled"] else "Start")
                self.pause_button.set_label("Resume" if s["manual_pause"] else "Pause")
                self.pause_button.set_sensitive(s["enabled"])
                self.next_button.set_sensitive(s["enabled"])
                state = "Stopped" if not s["enabled"] else (
                    f"Paused · {', '.join(s['reasons'])}" if s["reasons"] else
                    f"Playing on {running} · paused on {paused_n}" if running or paused_n else "Ready · add videos to a playlist")
                self.status_label.set_text(state)
                details = [f"{name}: {'Paused' if p.get('paused') else 'Playing' if p.get('running') else 'Stopped'} · {Path(p['video']).name} · {MODE_NAMES.get(p['renderer'], p['renderer'])}" for name, p in players.items() if p["video"]]
                errors = [p["error"] for p in players.values() if p["error"]]
                if s["error"]:
                    errors.insert(0, s["error"])
                self.detail.set_text("\n".join(errors + details) if errors or details else "Hardware decoding · X11 · no GNOME extension")
            except (OSError, ValueError, KeyError, RuntimeError):
                self.failed_polls += 1
                if self.last_status and self.failed_polls < 3:
                    return True
                self.last_status = {}
                self.start_button.set_label("Start")
                self.pause_button.set_sensitive(False)
                self.next_button.set_sensitive(False)
                if not self.daemon_pending:
                    self.status_label.set_text("Playback service is not running")
                self.detail.set_text("Select Start to launch the service.")
            return True

        def open_logs(self, *_):
            try:
                core.private_dir(core.STATE_DIR)
                Gio.AppInfo.launch_default_for_uri(core.STATE_DIR.as_uri(), None)
            except Exception as exc:
                self.alert(exc)

        def setup_tray(self):
            try:
                self.tray = Indicator.Indicator.new("wallflow", "video-display", Indicator.IndicatorCategory.APPLICATION_STATUS)
                menu = Gtk.Menu()
                for title, handler in [("Open Wallflow", lambda *_: self.present()),
                                       ("Pause / resume", self.pause_resume), ("Start / stop", self.start_stop),
                                       ("Next wallpaper", lambda *_: self.command("next")),
                                       ("Quit interface (keep wallpapers)", lambda *_: self.get_application().quit())]:
                    item = Gtk.MenuItem(label=title)
                    item.connect("activate", handler)
                    menu.append(item)
                menu.show_all()
                self.tray.set_menu(menu)
                self.tray.set_status(Indicator.IndicatorStatus.ACTIVE)
            except Exception:
                self.tray = None

        def on_close(self, *_):
            if self.converting:
                self.alert("Wait for the conversion to finish before closing the manager.")
                return True
            if self.tray:
                self.hide()
                return True
            return False

    class Application(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="io.wallflow.Manager", flags=Gio.ApplicationFlags.FLAGS_NONE)
        def do_activate(self):
            windows = self.get_windows()
            if windows:
                windows[0].present()
            else:
                Window(self).present()

    return Application().run([sys.argv[0]])

def main():
    parser = argparse.ArgumentParser(description="Wallflow · MPV/Xwinwrap wallpaper manager")
    parser.add_argument("--version", action="version", version=core.VERSION)
    subs = parser.add_subparsers(dest="command")
    for c in ("gui", "daemon", "start", "stop", "pause", "resume", "next", "status", "shutdown"):
        subs.add_parser(c)
    conv = subs.add_parser("optimize", help="Create a separate H.264 MP4 copy")
    conv.add_argument("source")
    conv.add_argument("output")
    conv.add_argument("--width", type=int, default=1280)
    conv.add_argument("--height", type=int, default=720)
    conv.add_argument("--fps", type=int, choices=[24, 30, 60], default=30)
    inspect = subs.add_parser("inspect", help="Detect video resolution and 4K-class sources")
    inspect.add_argument("video")
    prepare = subs.add_parser("prepare", help="Create or reuse a display-sized wallpaper copy")
    prepare.add_argument("video")
    prepare.add_argument("--resolution", choices=["720", "1080", "original"], required=True)
    prepare.add_argument("--max-fps", type=int, choices=[24, 30, 60])
    setup = subs.add_parser("setup", help="Use a video independently on every connected X11 display")
    setup.add_argument("video")
    setup.add_argument("--resolution", choices=["720", "1080", "original"], default="original",
                       help="Optimize an oversized source before configuring displays; preserves source FPS")
    setup.add_argument("--max-fps", type=int, choices=[24, 30, 60])
    setup.add_argument("--renderer", choices=core.RENDERERS, default="opengl-light", help="Choose backend (xvideo uses VA-API copy; OpenGL is default)")
    setup.add_argument("--play", action="store_true", help="Start playback immediately")
    setup.add_argument("--autostart", action="store_true", help="Enable launch at login")
    subs.add_parser("panel-status", help="JSON status for the GNOME top-bar companion")
    monitor_cmd = subs.add_parser("monitor", help="Enable or disable an individual display")
    monitor_cmd.add_argument("name")
    monitor_cmd.add_argument("state", choices=["on", "off"])
    preference = subs.add_parser("preference", help="Change a top-bar playback preference")
    preference.add_argument("key", choices=["pause_max", "pause_all_max", "pause_lock", "pause_battery", "autostart"])
    preference.add_argument("state", choices=["on", "off"])
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            print(json.dumps(probe_video(args.video).as_json(), indent=2))
            return 0
        if args.command == "prepare":
            if args.resolution == "original" and args.max_fps is not None:
                raise ValueError("--max-fps requires resolution 720 or 1080.")
            print(prepare_video(args.video, args.resolution, args.max_fps))
            return 0
        if args.command == "panel-status":
            print(json.dumps(core.panel_status(), ensure_ascii=False))
            return 0
        if args.command in ("monitor", "preference"):
            if args.command == "monitor":
                core.set_monitor_enabled(args.name, args.state == "on")
            else:
                core.set_preference(args.key, args.state == "on")
            core.notify_reload()
            print(json.dumps({"ok": True}))
            return 0
        if args.command == "setup":
            core.check_session()
            monitors = core.get_monitors()
            if not monitors:
                raise RuntimeError("No X11 monitors detected.")
            if args.resolution == "original" and args.max_fps is not None:
                raise ValueError("--max-fps requires resolution 720 or 1080.")
            video = prepare_video(args.video, args.resolution, args.max_fps)
            def configure(config):
                config = core.configure_wallpaper(config, video, monitors, args.renderer)
                config["enabled"] = bool(args.play)
                return config
            config = core.update_config(configure)
            if args.autostart:
                core.set_autostart(True)
            if args.play:
                if not core.ensure_daemon(APP_PATH):
                    raise RuntimeError("Service failed to start; see daemon.log.")
                result = core.request("start", timeout=4)
                if not result.get("ok"):
                    raise RuntimeError(result.get("error", "Could not start playback."))
                core.request("reload", timeout=4)
            else:
                try:
                    core.request("stop", timeout=3)
                except (OSError, RuntimeError):
                    pass
            print(json.dumps({"configured": video, "renderer":
                              config["renderer"], "displays": [m.name for m in monitors],
                              "play_requested": args.play, "autostart": core.autostart_enabled()}, indent=2))
            return 0
        if args.command == "optimize":
            print(optimize_video(args.source, args.output, args.width, args.height, args.fps))
            return 0
        if args.command == "daemon":
            return core.run_daemon()
        if args.command in ("start", "stop", "pause", "resume", "next", "status", "shutdown"):
            if args.command == "start" and not core.ensure_daemon(APP_PATH):
                raise RuntimeError("Service failed to start; see daemon.log.")
            try:
                result = core.request(args.command, timeout=4)
            except OSError:
                if args.command == "stop":
                    core.update_config(lambda config: config.update({"enabled": False}))
                    return 0
                if args.command == "shutdown":
                    return 0
                raise RuntimeError("Playback service is not running.")
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result.get("ok") else 1
        core.check_session()
        return gui()
    except (ValueError, OSError, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Wallflow: {exc}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
