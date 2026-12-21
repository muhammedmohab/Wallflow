"""Wallflow: X11 wallpaper orchestration. No GUI dependencies."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass

VERSION = "0.5.0"
APP = "wallflow"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP
CONFIG = CONFIG_DIR / "settings.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / APP
OPTIMIZED_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / APP / "optimized"
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", Path.home() / ".cache")) / APP
CONTROL = RUNTIME / "control.sock"
AUTOSTART = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart/wallflow.desktop"
LAUNCHER = Path.home() / ".local/bin/wallflow"
PANEL_UUID = "wallflow-panel@wallflow.local"
RENDERERS = ("xvideo", "opengl-light", "vaapi-direct", "opengl-standard")
DEFAULTS = dict(enabled=False, playlist=[], monitors={}, renderer="opengl-light",
                fill=True, interval=0, shuffle=False, pause_max=True,
                pause_lock=True, pause_battery=False, pause_all_max=False, import_policy="ask")

def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise RuntimeError(f"Unsafe directory: {path}")
    path.chmod(0o700)

def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wallflow-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def clean_playlist(value):
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(str(Path(x).expanduser()) for x in value
                              if isinstance(x, str) and x and Path(x).expanduser().is_absolute()))

def normalize(raw):
    if not isinstance(raw, dict):
        raise ValueError("Settings must be a JSON object")
    settings = DEFAULTS.copy()
    settings["playlist"] = clean_playlist(raw.get("playlist"))
    settings["monitors"] = {}
    monitors = raw.get("monitors", {})
    if isinstance(monitors, dict):
        for name, config in monitors.items():
            if isinstance(name, str) and isinstance(config, dict):
                mode = config.get("renderer", "inherit")
                settings["monitors"][name] = {
                    "enabled": config.get("enabled", True) is not False,
                    "playlist": clean_playlist(config.get("playlist")),
                    "renderer": mode if mode in RENDERERS else "inherit",
                }
    for key in ("enabled", "fill", "shuffle", "pause_max", "pause_lock", "pause_battery", "pause_all_max"):
        if isinstance(raw.get(key), bool):
            settings[key] = raw[key]
    if raw.get("renderer") in RENDERERS:
        settings["renderer"] = raw["renderer"]
    if raw.get("import_policy") in ("ask", "720", "1080", "original"):
        settings["import_policy"] = raw["import_policy"]
    value = raw.get("interval", 0)
    settings["interval"] = min(86400, max(0, value)) if type(value) is int else 0
    return settings

def load_config():
    if not CONFIG.exists():
        return normalize({})
    return normalize(json.loads(CONFIG.read_text(encoding="utf-8")))

def save_config(config):
    private_dir(CONFIG_DIR)
    atomic_write(CONFIG, json.dumps(normalize(config), indent=2, ensure_ascii=False) + "\n")

def update_config(change):
    """Serialize settings edits from the GUI, panel and service."""
    private_dir(CONFIG_DIR)
    with (CONFIG_DIR / "settings.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        config = load_config()
        edited = change(config)
        if edited is not None:
            config = edited
        save_config(config)
        return normalize(config)

def merge_config_changes(base, edited, latest):
    """Apply only fields changed by this UI, preserving concurrent panel edits."""
    from copy import deepcopy
    if not isinstance(base, dict) or not isinstance(edited, dict) or not isinstance(latest, dict):
        return deepcopy(latest if edited == base else edited)
    result = deepcopy(latest)
    for key in set(base) | set(edited):
        if key not in edited:
            if key in base:
                result.pop(key, None)
            continue
        if key not in base:
            if isinstance(edited[key], dict) and isinstance(latest.get(key), dict):
                result[key] = merge_config_changes({}, edited[key], latest[key])
            else:
                result[key] = deepcopy(edited[key])
        elif edited[key] != base[key]:
            result[key] = merge_config_changes(base[key], edited[key], latest.get(key, base[key]))
    return result

def set_monitor_enabled(name, enabled):
    if not isinstance(name, str) or not name or len(name) > 200:
        raise ValueError("Invalid display name.")
    def change(config):
        entry = config["monitors"].setdefault(name, dict(enabled=True, playlist=[], renderer="inherit"))
        entry["enabled"] = bool(enabled)
    return update_config(change)

def set_preference(key, enabled):
    if key == "autostart":
        set_autostart(bool(enabled))
        return
    if key not in ("pause_max", "pause_all_max", "pause_lock", "pause_battery"):
        raise ValueError("Unknown panel preference.")
    update_config(lambda config: config.update({key: bool(enabled)}))

def notify_reload():
    try:
        request("reload", timeout=1.0)
    except (OSError, RuntimeError, ValueError):
        pass

def panel_status():
    """A read-only status snapshot, including when the daemon is stopped."""
    config = load_config()
    try:
        data = request("status", timeout=1.1)
        if not data.get("ok"):
            raise RuntimeError("Invalid service status")
        data["service"] = "running"
    except (OSError, RuntimeError, ValueError):
        data = {"ok": True, "enabled": False, "manual_pause": False, "reasons": [],
                "monitors": [dict(name=m.name, geometry=m.geometry, primary=m.primary) for m in (get_monitors() or [])],
                "players": {}, "error": "", "service": "unavailable" if CONTROL.exists() else "stopped"}
    data["monitor_enabled"] = {m["name"]: config["monitors"].get(m["name"], {}).get("enabled", True)
                               for m in data.get("monitors", [])}
    data["preferences"] = {key: config[key] for key in ("pause_max", "pause_all_max", "pause_lock", "pause_battery")}
    data["preferences"]["autostart"] = autostart_enabled()
    return data

def autostart_enabled():
    return AUTOSTART.exists()

def set_autostart(enabled):
    if enabled:
        if not LAUNCHER.is_file():
            raise RuntimeError("Install Wallflow before enabling startup.")
        # Desktop entry Exec quoting, no shell evaluation.
        quoted = str(LAUNCHER).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`").replace("%", "%%")
        atomic_write(AUTOSTART, '[Desktop Entry]\nType=Application\nName=Wallflow\n'
                     f'Exec="{quoted}" daemon\nTerminal=false\n'
                     'X-GNOME-Autostart-enabled=true\n')
    else:
        AUTOSTART.unlink(missing_ok=True)

@dataclass(frozen=True)
class Monitor:
    name: str
    geometry: str
    primary: bool = False

# Example: 0: +*eDP-1 1920/344x1080/193+0+0 eDP-1
MONITOR_RE = re.compile(r"^\s*\d+:\s+([+*]*)(\S+)\s+(\d+)(?:/\d+)?x(\d+)(?:/\d+)?([+-]\d+)([+-]\d+)(?:\s+.*)?$")

def parse_monitors(text):
    result = []
    for line in text.splitlines():
        m = MONITOR_RE.match(line)
        if m:
            flags, name, w, h, x, y = m.groups()
            result.append(Monitor(name, f"{w}x{h}{x}{y}", "*" in flags))
    return result

def command_text(*args, timeout=1.5):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                check=True, env={**os.environ, "LC_ALL": "C"})
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return None

def panel_extension_enabled():
    # Avoid displaying a second tray icon when the native panel is active.
    info = command_text("gnome-extensions", "list", "--enabled", timeout=0.8)
    return PANEL_UUID in (info or "").splitlines()

def get_monitors():
    output = command_text("xrandr", "--listmonitors")
    return None if output is None else parse_monitors(output)

def find_xwinwrap():
    local = Path.home() / ".local/bin/xwinwrap"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else shutil.which("xwinwrap")

def check_session():
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" or not os.environ.get("DISPLAY"):
        raise RuntimeError("Wallflow requires a GNOME/Xorg (X11) desktop session.")

def is_locked():
    result = command_text("gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                          "--object-path", "/org/gnome/ScreenSaver", "--method",
                          "org.gnome.ScreenSaver.GetActive", timeout=0.8)
    if result is not None:
        return "true" in result.lower()
    session = os.environ.get("XDG_SESSION_ID")
    if session:
        result = command_text("loginctl", "show-session", session, "-p", "LockedHint", "--value", timeout=0.8)
        return bool(result and result.strip().lower() == "yes")
    return False

def is_discharging():
    p = Path("/sys/class/power_supply")
    for device in p.glob("*"):
        try:
            if (device / "type").read_text().strip() == "Battery" and (device / "status").read_text().strip() == "Discharging":
                return True
        except OSError:
            pass
    return False

def active_maximized_window():
    data = command_text("xprop", "-root", "_NET_ACTIVE_WINDOW", timeout=0.8)
    ids = re.findall(r"0x[0-9a-fA-F]+", data or "")
    if not ids or int(ids[-1], 16) == 0:
        return None
    data = command_text("xprop", "-id", ids[-1], "_NET_WM_STATE", "_NET_WM_WINDOW_TYPE", timeout=0.8) or ""
    if any(marker in data for marker in ("_NET_WM_WINDOW_TYPE_DESKTOP", "_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_STATE_HIDDEN")):
        return None
    if "_NET_WM_STATE_FULLSCREEN" in data or (
        "_NET_WM_STATE_MAXIMIZED_VERT" in data and "_NET_WM_STATE_MAXIMIZED_HORZ" in data):
        return ids[-1]
    return None

def is_active_maximized():
    return active_maximized_window() is not None

def geometry_rect(geometry):
    match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", geometry)
    if not match:
        return None
    w, h, x, y = map(int, match.groups())
    return x, y, w, h

def window_rect(text):
    fields = [re.search(pattern, text or "", re.MULTILINE) for pattern in (
        r"^\s*Absolute upper-left X:\s*(-?\d+)\s*$",
        r"^\s*Absolute upper-left Y:\s*(-?\d+)\s*$",
        r"^\s*Width:\s*(\d+)\s*$",
        r"^\s*Height:\s*(\d+)\s*$",
    )]
    if not all(fields):
        return None
    return tuple(int(field.group(1)) for field in fields)

def intersection_area(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return max(0, min(ax+aw, bx+bw)-max(ax,bx)) * max(0,min(ay+ah,by+bh)-max(ay,by))

def monitors_covered_by_window(window, monitors):
    if not window:
        return set()
    rect = window_rect(command_text("xwininfo", "-id", window, timeout=0.8))
    if rect is None:
        return set()
    covered = set()
    for monitor in monitors:
        bounds = geometry_rect(monitor.geometry)
        if bounds and bounds[2] and bounds[3] and intersection_area(rect, bounds) / (bounds[2]*bounds[3]) >= 0.65:
            covered.add(monitor.name)
    return covered

def configure_wallpaper(config, path, monitors, renderer="opengl-light"):
    """Explicit 'use on all displays': replace the default playlist and current overrides."""
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Select an existing video file.")
    config = normalize(config)
    config["playlist"] = [str(path)]
    if renderer not in RENDERERS:
        raise ValueError("Unknown rendering backend.")
    config["renderer"] = renderer
    config["interval"] = 0
    config["shuffle"] = False
    for monitor in monitors:
        config["monitors"][monitor.name] = dict(enabled=True, playlist=[], renderer="inherit")
    return config

def choose_playlist(config, monitor):
    override = config["monitors"].get(monitor, {})
    if override.get("enabled") is False:
        return []
    return override.get("playlist") or config["playlist"]

def choose_renderer(config, monitor):
    mode = config["monitors"].get(monitor, {}).get("renderer", "inherit")
    return mode if mode in RENDERERS else config["renderer"]

def player_args(wrapper, geometry, path, renderer, ipc_path, fill):
    cmd = [wrapper, "-g", geometry, "-fdt", "-ni", "-b", "-nf", "-un", "-s", "-st", "-sp",
           "--", "mpv", "-wid", "WID", "--no-config",
           "--hwdec=" + ("vaapi-copy" if renderer == "xvideo" else "vaapi"),
           "--loop-file=inf", "--no-audio", "--no-osc", "--no-osd-bar", "--no-input-default-bindings",
           "--stop-screensaver=no", "--no-interpolation", "--msg-level=all=warn",
           "--input-ipc-server=" + str(ipc_path), "--panscan=" + ("1" if fill else "0")]
    if renderer == "xvideo":
        cmd += ["--vo=xv"]
    elif renderer == "vaapi-direct":
        cmd += ["--vo=vaapi"]
    else:
        cmd += ["--vo=gpu", "--gpu-context=x11egl"]
        if renderer == "opengl-light":
            cmd += ["--scale=bilinear", "--cscale=bilinear", "--dscale=bilinear", "--deband=no", "--dither-depth=no"]
    return cmd + ["--", str(path)]

def socket_request(path, payload, timeout=0.8):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall((json.dumps(payload) + "\n").encode())
        with client.makefile("rb") as stream:
            raw = stream.readline(1024 * 1024)
            if not raw:
                raise RuntimeError("No reply")
            return json.loads(raw)

def mpv_pause(path, paused):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.25)
            client.connect(str(path))
            client.sendall((json.dumps({"command": ["set_property", "pause", paused], "request_id": 1}) + "\n").encode())
            with client.makefile("rb") as stream:
                for _ in range(10):
                    line = stream.readline(16384)
                    if not line:
                        break
                    response = json.loads(line)
                    if response.get("request_id") == 1:
                        return response.get("error") == "success"
    except (OSError, ValueError):
        return False
    return False

class Player:
    def __init__(self, monitor):
        self.monitor = monitor
        ident = hashlib.sha256(monitor.name.encode()).hexdigest()[:12]
        self.ipc = RUNTIME / (ident + ".sock")
        self.log = STATE_DIR / (ident + ".log")
        self.proc = None
        self.current = None
        self.mode = None
        self.fill = None
        self.playlist = []
        self.paused = None
        self.error = ""
        self.retry_after = 0
        self.elapsed = 0.0

    def stop(self):
        if self.proc is not None:
            # Only our own process group. Never kill unrelated mpv/xwinwrap instances.
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=0.8)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.proc.wait(timeout=1)
            self.proc = None
        self.ipc.unlink(missing_ok=True)
        self.paused = None

    def start(self, path, mode, fill):
        self.stop()
        self.current = path
        self.mode = mode
        self.fill = fill
        self.elapsed = 0.0
        self.error = ""
        wrapper = find_xwinwrap()
        if not wrapper or not shutil.which("mpv"):
            self.error = "MPV or Xwinwrap is missing"
            self.retry_after = time.monotonic() + 20
            return
        try:
            with self.log.open("w", encoding="utf-8") as log:
                self.proc = subprocess.Popen(player_args(wrapper, self.monitor.geometry, path, mode, self.ipc, fill),
                                             stdout=log, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            self.error = str(exc)
            self.retry_after = time.monotonic() + 20

    def set_pause(self, paused):
        if self.paused != paused and self.proc and mpv_pause(self.ipc, paused):
            self.paused = paused

    def next_file(self, shuffle=False):
        if len(self.playlist) < 2:
            return self.current or (self.playlist[0] if self.playlist else None)
        if self.current not in self.playlist:
            return self.playlist[0]
        if shuffle:
            return random.choice([x for x in self.playlist if x != self.current])
        return self.playlist[(self.playlist.index(self.current) + 1) % len(self.playlist)]

class Engine:
    def __init__(self):
        self.players = {}
        self.monitors = []
        self.manual_pause = False
        self.reasons = []
        self.monitor_reasons = {}
        self.error = ""
        self.next_scan = 0.0
        self.last_tick = time.monotonic()
        self.config = load_config()
        self.exit = False

    def tick(self):
        now = time.monotonic()
        delta = min(5, max(0, now - self.last_tick))
        self.last_tick = now
        try:
            self.config = load_config()
            self.error = ""
        except (OSError, ValueError) as exc:
            self.error = f"Settings error: {exc}"
        if now >= self.next_scan:
            monitors = get_monitors()
            if monitors is not None:
                self.monitors = monitors
            else:
                self.error = "Unable to detect X11 monitors"
            self.next_scan = now + 10
        config = self.config
        self.reasons = []
        self.monitor_reasons = {}
        if self.manual_pause:
            self.reasons.append("Manual pause")
        if config["enabled"]:
            if config["pause_lock"] and is_locked():
                self.reasons.append("Screen locked")
            if config["pause_battery"] and is_discharging():
                self.reasons.append("On battery")
            if config["pause_max"]:
                active = active_maximized_window()
                if active:
                    if config["pause_all_max"]:
                        self.reasons.append("Maximized or fullscreen window")
                    else:
                        for name in monitors_covered_by_window(active, self.monitors):
                            self.monitor_reasons[name] = ["Maximized or fullscreen window"]
        wanted = {}
        if config["enabled"]:
            for mon in self.monitors:
                playlist = list(filter(lambda p: Path(p).is_file(), choose_playlist(config, mon.name)))
                if playlist:
                    wanted[mon.name] = (mon, playlist, choose_renderer(config, mon.name))
        for name in list(self.players):
            if name not in wanted or self.players[name].monitor.geometry != wanted[name][0].geometry:
                self.players.pop(name).stop()
        for name, (mon, playlist, mode) in wanted.items():
            if name not in self.players:
                self.players[name] = Player(mon)
            player = self.players[name]
            player.playlist = playlist
            current = player.current if player.current in playlist else playlist[0]
            if player.proc and player.proc.poll() is not None:
                exitcode = player.proc.returncode
                player.stop()
                player.error = f"Player exited ({exitcode}); see {player.log}"
                player.retry_after = now + 20
            changed = player.current != current or player.mode != mode or player.fill != config["fill"]
            if changed or (player.proc is None and now >= player.retry_after):
                player.start(current, mode, config["fill"])
            if player.proc:
                paused = bool(self.reasons or self.monitor_reasons.get(name))
                player.set_pause(paused)
                if not paused and player.paused is False:
                    player.elapsed += delta
                if config["interval"] and player.elapsed >= config["interval"] and len(playlist) > 1:
                    player.start(player.next_file(config["shuffle"]), mode, config["fill"])
        missing = [m.name for m in self.monitors if config["enabled"] and choose_playlist(config, m.name)
                   and not any(Path(x).is_file() for x in choose_playlist(config, m.name))]
        if missing:
            self.error = "No existing video files for: " + ", ".join(missing)

    def status(self):
        return {"ok": True, "enabled": self.config["enabled"], "manual_pause": self.manual_pause,
                "reasons": self.reasons, "monitor_reasons": self.monitor_reasons, "error": self.error,
                "monitors": [dict(name=m.name, geometry=m.geometry, primary=m.primary) for m in self.monitors],
                "players": {name: dict(video=p.current, renderer=p.mode, paused=p.paused,
                                       error=p.error, running=bool(p.proc and p.proc.poll() is None),
                                       pause_reasons=self.reasons + self.monitor_reasons.get(name, []))
                            for name, p in self.players.items()}}

    def handle(self, action):
        if action == "status":
            return self.status()
        if action in ("start", "stop"):
            config = update_config(lambda current: current.update({"enabled": action == "start"}))
            self.config = config
            if action == "stop":
                self.manual_pause = False
                for player in self.players.values():
                    player.stop()
                self.players.clear()
            else:
                self.manual_pause = False
        elif action == "pause":
            self.manual_pause = True
        elif action == "resume":
            self.manual_pause = False
        elif action == "next":
            for p in self.players.values():
                n = p.next_file(self.config["shuffle"])
                if n and n != p.current:
                    p.start(n, p.mode, p.fill)
        elif action == "reload":
            self.next_scan = 0
        elif action == "shutdown":
            self.exit = True
        else:
            return {"ok": False, "error": "Unknown command"}
        return {"ok": True}

    def close(self):
        for player in self.players.values():
            player.stop()

def run_daemon():
    check_session()
    private_dir(RUNTIME)
    private_dir(STATE_DIR)
    # One daemon, including when autostart and UI open concurrently.
    with (RUNTIME / "daemon.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        CONTROL.unlink(missing_ok=True)
        engine = Engine()
        def terminate(*_):
            engine.exit = True
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(CONTROL))
            CONTROL.chmod(0o600)
            server.listen(8)
            server.settimeout(0.4)
            next_tick = 0
            try:
                while not engine.exit:
                    if time.monotonic() >= next_tick:
                        engine.tick()
                        next_tick = time.monotonic() + 1.8
                    try:
                        client, _ = server.accept()
                    except TimeoutError:
                        continue
                    with client:
                        client.settimeout(0.6)
                        try:
                            with client.makefile("rb") as data:
                                request = json.loads(data.readline(16384))
                                response = engine.handle(request.get("action"))
                            client.sendall((json.dumps(response) + "\n").encode())
                        except (ValueError, OSError, RuntimeError, AttributeError) as exc:
                            try:
                                client.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode())
                            except OSError:
                                pass
            finally:
                engine.close()
                CONTROL.unlink(missing_ok=True)
        return 0

def request(action, timeout=0.8):
    return socket_request(CONTROL, {"action": action}, timeout=timeout)

def ensure_daemon(app_path, wait=3.0):
    try:
        request("status", timeout=0.4)
        return True
    except (OSError, ValueError, RuntimeError):
        pass
    check_session()
    private_dir(STATE_DIR)
    with (STATE_DIR / "daemon.log").open("a") as log:
        subprocess.Popen([sys.executable, str(app_path), "daemon"], stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    until = time.monotonic() + wait
    while time.monotonic() < until:
        time.sleep(0.12)
        try:
            request("status", timeout=0.4)
            return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False
