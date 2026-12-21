import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import shutil
import sys
import time

import core
from app import optimize_video, prepare_video, probe_video, parse_video_probe, resolution_bounds
from fractions import Fraction

def unix_sockets_available():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM):
            return True
    except OSError:
        return False

class CoreTests(unittest.TestCase):
    def test_multi_monitor_layout(self):
        text = """Monitors: 3
 0: +*eDP-1 1920/344x1080/194+0+0 eDP-1
 1: +HDMI-1 2560/600x1440/340+1920+0 HDMI-1
 2: +DP-2 1280/300x1024/200-1280+56 DP-2
"""
        m = core.parse_monitors(text)
        self.assertEqual([x.geometry for x in m],
                         ["1920x1080+0+0", "2560x1440+1920+0", "1280x1024-1280+56"])
        self.assertEqual(m[0].name, "eDP-1")
        self.assertTrue(m[0].primary)
        self.assertEqual(core.parse_monitors("Monitors: 0"), [])

    def test_config_and_overrides(self):
        c = core.normalize({"playlist": ["/a.mp4", "/a.mp4", "relative.mp4"],
                            "renderer":"opengl-standard", "interval": -9,
                            "monitors": {"A": {"playlist": ["/b.mp4"], "renderer":"vaapi-direct"},
                                         "B": {"enabled":False}, "C": {"playlist":[]}}})
        self.assertEqual(c["playlist"], ["/a.mp4"])
        self.assertEqual(c["interval"], 0)
        self.assertEqual(core.choose_playlist(c, "A"), ["/b.mp4"])
        self.assertEqual(core.choose_playlist(c, "B"), [])
        self.assertEqual(core.choose_playlist(c, "C"), ["/a.mp4"])
        self.assertEqual(core.choose_renderer(c, "A"), "vaapi-direct")
        self.assertEqual(core.choose_renderer(c, "N"), "opengl-standard")

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            core.normalize([])
        self.assertEqual(core.normalize({"renderer": "invalid", "interval": True})["renderer"], "opengl-light")
        self.assertEqual(core.normalize({"interval": True})["interval"], 0)

    def test_player_args_preserve_geometry_and_spaces(self):
        args = core.player_args("/xwinwrap", "1920x1080+1920+0", "/a b.mp4", "opengl-light", "/tmp/mpv.sock", True)
        self.assertEqual(args[1:3], ["-g", "1920x1080+1920+0"])
        self.assertNotIn("-fs", args)
        self.assertIn("WID", args)
        self.assertEqual(args[-1], "/a b.mp4")
        self.assertIn("--hwdec=vaapi", args)
        self.assertIn("--scale=bilinear", args)
        self.assertIn("--vo=gpu", args)
        other = core.player_args("/x", "1x1+0+0", "/a.mp4", "vaapi-direct", "/tmp/z", False)
        self.assertIn("--vo=vaapi", other)
        self.assertNotIn("--gpu-context=x11egl", other)
        self.assertIn("--panscan=0", other)

    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "conf"
            with patch.object(core, "CONFIG_DIR", folder), patch.object(core, "CONFIG", folder/"settings.json"):
                core.save_config({"playlist": ["/test.mp4"], "enabled": True})
                self.assertTrue(core.load_config()["enabled"])
                self.assertEqual(core.load_config()["playlist"], ["/test.mp4"])
                self.assertEqual((folder/"settings.json").stat().st_mode & 0o777, 0o600)

    def test_playlist_rotation(self):
        p = core.Player(core.Monitor("A", "1920x1080+0+0"))
        p.playlist = ["/a", "/b", "/c"]
        p.current = "/b"
        self.assertEqual(p.next_file(), "/c")
        self.assertIn(p.next_file(True), {"/a", "/c"})
        p.current = "/c"
        self.assertEqual(p.next_file(), "/a")
        p.playlist = ["/c"]
        self.assertEqual(p.next_file(), "/c")

    @unittest.skipUnless(unix_sockets_available(), "Environment blocks UNIX sockets")
    def test_mpv_pause_ipc(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base)/"mpv.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                server.listen(1)
                seen = []
                def fake():
                    cli, _ = server.accept()
                    with cli:
                        with cli.makefile("rb") as stream:
                            seen.append(json.loads(stream.readline()))
                        cli.sendall(b'{"event":"idle"}\n{"request_id":1,"error":"success"}\n')
                t = threading.Thread(target=fake)
                t.start()
                self.assertTrue(core.mpv_pause(path, True))
                t.join(2)
                self.assertEqual(seen[0]["command"], ["set_property", "pause", True])

    def test_mpv_pause_protocol_mocked(self):
        import io
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.__enter__.return_value = conn
        stream = io.BytesIO(b'{"event":"idle"}\n{"request_id":1,"error":"success"}\n')
        conn.makefile.return_value = stream
        with patch.object(core.socket, "socket", return_value=conn):
            self.assertTrue(core.mpv_pause("/private/mpv.sock", True))
        payload = json.loads(conn.sendall.call_args.args[0])
        self.assertEqual(payload["command"], ["set_property", "pause", True])

    def test_engine_control_state(self):
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "conf"
            with patch.object(core, "CONFIG_DIR", folder), patch.object(core, "CONFIG", folder/"settings.json"):
                engine = core.Engine()
                self.assertTrue(engine.handle("start")["ok"])
                self.assertTrue(engine.status()["enabled"])
                self.assertTrue(engine.handle("pause")["ok"])
                self.assertTrue(engine.status()["manual_pause"])
                self.assertTrue(engine.handle("resume")["ok"])
                self.assertFalse(engine.status()["manual_pause"])
                fake = MagicMock()
                engine.players["one"] = fake
                self.assertTrue(engine.handle("stop")["ok"])
                fake.stop.assert_called_once()
                self.assertFalse(engine.status()["enabled"])
                self.assertTrue(engine.handle("shutdown")["ok"])
                self.assertTrue(engine.exit)

    def test_panel_config_merge_preserves_external_display_toggle(self):
        from copy import deepcopy
        base = core.normalize({"playlist":["/old.mp4"],"enabled":True,
                               "monitors":{"A":{"enabled":True},"B":{"enabled":True}}})
        edited = deepcopy(base)
        edited["playlist"] = ["/new.mp4"]
        latest = deepcopy(base)
        latest["monitors"]["B"]["enabled"] = False
        latest["enabled"] = False
        merged = core.merge_config_changes(base,edited,latest)
        self.assertEqual(merged["playlist"],["/new.mp4"])
        self.assertFalse(merged["monitors"]["B"]["enabled"])
        self.assertFalse(merged["enabled"])

    def test_panel_preference_and_monitor_persist(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)/"config"
            with patch.object(core,"CONFIG_DIR",folder), patch.object(core,"CONFIG",folder/"settings.json"):
                core.set_monitor_enabled("HDMI-1", False)
                core.set_preference("pause_battery",True)
                config=core.load_config()
                self.assertFalse(config["monitors"]["HDMI-1"]["enabled"])
                self.assertTrue(config["pause_battery"])
                self.assertTrue(config["pause_max"])
                with self.assertRaises(ValueError):
                    core.set_preference("invalid",True)

    def test_panel_status_running_and_offline(self):
        screen=core.Monitor("L","1920x1080+0+0")
        config=core.normalize({"monitors":{"L":{"enabled":False}},"pause_lock":False})
        snapshot={"ok":True,"enabled":True,"monitors":[dict(name="L",geometry=screen.geometry,primary=False)],
                  "players":{}}
        with patch.object(core,"load_config",return_value=config),patch.object(core,"request",return_value=snapshot),patch.object(core,"autostart_enabled",return_value=True):
            status=core.panel_status()
            self.assertEqual(status["service"],"running")
            self.assertFalse(status["monitor_enabled"]["L"])
            self.assertFalse(status["preferences"]["pause_lock"])
            self.assertTrue(status["preferences"]["autostart"])
        with patch.object(core,"load_config",return_value=config),patch.object(core,"request",side_effect=OSError),patch.object(core,"get_monitors",return_value=[screen]),patch.object(core,"autostart_enabled",return_value=False):
            status=core.panel_status()
            self.assertIn(status["service"],("stopped","unavailable"))
            self.assertFalse(status["enabled"])
            self.assertEqual(status["monitors"][0]["name"],"L")

    def test_xvideo_args_and_per_monitor_selection(self):
        args = core.player_args("/xwinwrap", "1920x1080+1920+0", "/a b.mp4", "xvideo", "/tmp/mpv.sock", True)
        self.assertIn("--vo=xv", args)
        self.assertIn("--hwdec=vaapi-copy", args)
        self.assertNotIn("--hwdec=vaapi", args)
        self.assertNotIn("--vo=gpu", args)
        self.assertNotIn("--gpu-context=x11egl", args)
        self.assertNotIn("--scale=bilinear", args)
        self.assertEqual(args[1:3], ["-g", "1920x1080+1920+0"])
        config = core.normalize({"renderer":"xvideo", "monitors":{"right":{"renderer":"opengl-light"}}})
        self.assertEqual(core.choose_renderer(config, "left"), "xvideo")
        self.assertEqual(core.choose_renderer(config, "right"), "opengl-light")

    def test_setup_xvideo_all_displays(self):
        monitors = [core.Monitor("HDMI-1","1920x1080+0+0"),core.Monitor("eDP-1","1920x1080+1920+0")]
        with tempfile.TemporaryDirectory() as d:
            video=Path(d)/"tanjiro-720p.mp4"
            video.touch()
            config=core.configure_wallpaper({"monitors":{"HDMI-1":{"enabled":False}}},video,monitors,"xvideo")
            self.assertEqual(config["renderer"],"xvideo")
            for monitor in monitors:
                self.assertEqual(core.choose_renderer(config,monitor.name),"xvideo")
                self.assertEqual(core.choose_playlist(config,monitor.name),[str(video)])
            with self.assertRaises(ValueError):
                core.configure_wallpaper({},video,monitors,"invalid")

    def test_setup_both_displays_preserves_disconnected_override(self):
        monitors = [core.Monitor("L", "1920x1080+0+0"), core.Monitor("R", "1920x1080+1920+0")]
        with tempfile.TemporaryDirectory() as d:
            video = Path(d)/"tanjiro-720p.mp4"
            video.touch()
            config = core.configure_wallpaper({
                "renderer": "vaapi-direct", "interval": 300, "shuffle": True,
                "monitors": {"L":{"enabled":False}, "R":{"playlist":["/other.mp4"]},
                             "disconnected":{"enabled":False}}},
                video, monitors)
            for monitor in monitors:
                self.assertEqual(core.choose_playlist(config, monitor.name), [str(video)])
                self.assertEqual(core.choose_renderer(config, monitor.name), "opengl-light")
            self.assertFalse(config["monitors"]["disconnected"]["enabled"])
            self.assertEqual(config["interval"], 0)
            self.assertFalse(config["shuffle"])
            self.assertFalse(config["pause_all_max"])

    def test_covered_monitors_geometry(self):
        monitors = [core.Monitor("L", "1920x1080+0+0"), core.Monitor("R", "2560x1440+1920+0")]
        info = """xwininfo: Window id: 0x10
  Absolute upper-left X:  1920
  Absolute upper-left Y:  32
  Width: 2560
  Height: 1408
"""
        with patch.object(core, "command_text", return_value=info):
            self.assertEqual(core.monitors_covered_by_window("0x10", monitors), {"R"})
        with patch.object(core, "command_text", return_value=None):
            self.assertEqual(core.monitors_covered_by_window("0x10", monitors), set())
        self.assertEqual(core.geometry_rect("1280x1024-1280+56"), (-1280,56,1280,1024))
        self.assertEqual(core.intersection_area((0,0,10,10),(5,5,10,10)),25)

    def test_engine_dual_display_pause_and_unplug(self):
        from unittest.mock import MagicMock
        left = core.Monitor("L", "1920x1080+0+0")
        right = core.Monitor("R", "1920x1080+1920+0")
        with tempfile.TemporaryDirectory() as d:
            video = Path(d)/"tanjiro-720p.mp4"; video.touch()
            config = core.configure_wallpaper({"enabled":True, "pause_lock":False}, video, [left,right])
            def fake_player(mon):
                p = MagicMock()
                p.monitor = mon
                p.current = p.mode = p.fill = p.proc = None
                p.retry_after = p.elapsed = 0
                p.error = ""
                p.paused = None
                def start(path, mode, fill):
                    p.current, p.mode, p.fill = path, mode, fill
                    p.proc = MagicMock()
                    p.proc.poll.return_value = None
                p.start.side_effect = start
                def pause(paused): p.paused = paused
                p.set_pause.side_effect = pause
                return p
            with patch.object(core, "load_config", return_value=config), patch.object(core, "get_monitors", return_value=[left,right]) as get_monitors, patch.object(core,"Player",side_effect=fake_player), patch.object(core,"active_maximized_window",return_value="0x10"), patch.object(core,"monitors_covered_by_window",return_value={"R"}):
                engine = core.Engine(); engine.tick()
                self.assertEqual(set(engine.players), {"L","R"})
                self.assertFalse(engine.players["L"].paused)
                self.assertTrue(engine.players["R"].paused)
                self.assertTrue(engine.status()["players"]["R"]["pause_reasons"])
                config["pause_all_max"] = True
                engine.tick()
                self.assertTrue(engine.players["L"].paused)
                r = engine.players["R"]
                get_monitors.return_value = [left]
                engine.next_scan = 0
                engine.tick()
                self.assertEqual(set(engine.players), {"L"})
                r.stop.assert_called_once()

    def test_setup_cli_with_fake_xrandr_no_start(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d); fakebin=p/"bin"; fakebin.mkdir()
            video=p/"tanjiro-720p.mp4"; video.touch()
            xrandr=fakebin/"xrandr"
            xrandr.write_text("#!/bin/sh\nprintf 'Monitors: 2\\n 0: +*LEFT 1920/300x1080/200+0+0 LEFT\\n 1: +RIGHT 1920/300x1080/200+1920+0 RIGHT\\n'\n")
            xrandr.chmod(0o755)
            env={**os.environ,"HOME":str(p),"XDG_SESSION_TYPE":"x11","DISPLAY":":fake",
                 "XDG_CONFIG_HOME":str(p/"config"),"XDG_RUNTIME_DIR":str(p/"run"),
                 "XDG_STATE_HOME":str(p/"state"),"PATH":str(fakebin)+":"+os.environ["PATH"]}
            output=subprocess.check_output([sys.executable,str(Path(__file__).parent/"app.py"),"setup",str(video),"--renderer","xvideo"],env=env,text=True)
            result=json.loads(output)
            self.assertEqual(result["displays"],["LEFT","RIGHT"])
            self.assertFalse(result["play_requested"])
            saved=json.loads((p/"config/wallflow/settings.json").read_text())
            self.assertEqual(saved["playlist"],[str(video)])
            self.assertEqual(saved["renderer"],"xvideo")
            self.assertFalse(saved["enabled"])
            self.assertTrue(saved["monitors"]["LEFT"]["enabled"])
            self.assertTrue(saved["monitors"]["RIGHT"]["enabled"])

    def test_pause_detection(self):
        with patch.object(core, "command_text", side_effect=["_NET_ACTIVE_WINDOW(WINDOW): window id # 0xabc",
                    "_NET_WM_STATE_MAXIMIZED_VERT, _NET_WM_STATE_MAXIMIZED_HORZ"]):
            self.assertTrue(core.is_active_maximized())
        with patch.object(core, "command_text", side_effect=["0xabc", "_NET_WM_STATE_FULLSCREEN, _NET_WM_WINDOW_TYPE_DESKTOP"]):
            self.assertFalse(core.is_active_maximized())

    def test_4k_resolution_detection(self):
        def probe(w, h, **rest):
            return parse_video_probe({"streams": [{"width": w, "height": h, "codec_name": "hevc",
                                                   "avg_frame_rate": "30000/1001", **rest}]})
        self.assertTrue(probe(3840, 2160).is_4k)
        self.assertTrue(probe(4096, 2160).is_4k)
        self.assertTrue(probe(2160, 3840).is_4k)
        self.assertTrue(probe(3840, 1644).is_4k)
        self.assertFalse(probe(1920, 1080).is_4k)
        self.assertFalse(probe(2560, 1440).is_4k)
        rotated = probe(3840, 2160, side_data_list=[{"rotation": -90}])
        self.assertEqual((rotated.width, rotated.height), (2160, 3840))
        self.assertEqual(rotated.fps, Fraction(30000, 1001))
        self.assertEqual(resolution_bounds(rotated, "720"), (720,1280))
        self.assertEqual(resolution_bounds(rotated, "1080"), (1080,1920))
        with self.assertRaises(ValueError):
            parse_video_probe({"streams": []})

    def test_import_policy_and_config_merge(self):
        self.assertEqual(core.normalize({})["import_policy"], "ask")
        self.assertEqual(core.normalize({"import_policy": "invalid"})["import_policy"], "ask")
        for policy in ("ask", "720", "1080", "original"):
            self.assertEqual(core.normalize({"import_policy": policy})["import_policy"], policy)
        baseline = core.normalize({})
        edited = {**baseline, "import_policy": "720"}
        latest = {**baseline, "pause_battery": True}
        result = core.merge_config_changes(baseline, edited, latest)
        self.assertEqual(result["import_policy"], "720")
        self.assertTrue(result["pause_battery"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg missing")
    def test_prepare_4k_to_both_resolutions_and_reuse(self):
        with tempfile.TemporaryDirectory() as base:
            source = Path(base) / "4K source.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=blue:s=3840x2160:r=25:d=0.24", "-c:v", "libx264", "-threads", "2",
                            "-preset", "ultrafast", str(source)], check=True)
            original = source.read_bytes()
            with patch.object(core, "OPTIMIZED_DIR", Path(base)/"optimized"):
                info = probe_video(source)
                self.assertTrue(info.is_4k)
                self.assertEqual(info.fps, Fraction(25))
                first = prepare_video(source, "720", info=info)
                result = probe_video(first)
                self.assertEqual((result.width, result.height, result.codec, result.fps),
                                 (1280, 720, "h264", Fraction(25)))
                with patch("app.optimize_video", side_effect=AssertionError("Cache should be reused")):
                    self.assertEqual(prepare_video(source, "720"), first)
                    self.assertEqual(prepare_video(first, "1080"), first)
                    self.assertEqual(prepare_video(source, "original"), str(source))
                second = prepare_video(source, "1080")
                result = probe_video(second)
                self.assertEqual((result.width, result.height, result.codec, result.fps),
                                 (1920, 1080, "h264", Fraction(25)))
                self.assertNotEqual(first, second)
                self.assertEqual(source.read_bytes(), original)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg missing")
    def test_conversion_preserves_source_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as base:
            source = Path(base)/"original.mp4"
            target = Path(base)/"copy.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=blue:s=320x240:r=60:d=0.6", "-c:v", "libx264", str(source)], check=True)
            original = source.read_bytes()
            optimize_video(source, target, 160, 120, 30)
            self.assertEqual(source.read_bytes(), original)
            probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                            "-show_entries", "stream=width,height,avg_frame_rate",
                                            "-of", "json", str(target)], text=True)
            result = json.loads(probe)["streams"][0]
            self.assertEqual((result["width"], result["height"], result["avg_frame_rate"]), (160,120,"30/1"))
            with self.assertRaises(ValueError):
                optimize_video(source, target, 160, 120, 30)
            self.assertEqual(source.read_bytes(), original)

    @unittest.skipUnless(unix_sockets_available(), "Environment blocks UNIX sockets")
    def test_real_daemon_control_with_fake_xrandr(self):
        with tempfile.TemporaryDirectory() as base:
            p = Path(base)
            fakebin = p/"bin"; fakebin.mkdir()
            xrandr = fakebin/"xrandr"
            xrandr.write_text("#!/bin/sh\nprintf 'Monitors: 1\\n 0: +*TEST 1920/300x1080/200+0+0 TEST\\n'\n")
            xrandr.chmod(0o755)
            env = {**os.environ, "XDG_SESSION_TYPE":"x11", "DISPLAY":":test",
                   "HOME":str(p), "XDG_CONFIG_HOME":str(p/"config"), "XDG_STATE_HOME":str(p/"state"),
                   "XDG_RUNTIME_DIR":str(p/"run"), "PATH":str(fakebin)+":"+os.environ["PATH"]}
            env["XDG_SESSION_ID"] = ""
            proc = subprocess.Popen([sys.executable, str(Path(__file__).parent/"app.py"), "daemon"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            control = p/"run/wallflow/control.sock"
            try:
                deadline = time.monotonic()+5
                while not control.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                status = core.socket_request(control, {"action":"status"}, 3)
                self.assertEqual(status["monitors"][0]["name"], "TEST")
                self.assertFalse(status["enabled"])
                self.assertTrue(core.socket_request(control, {"action":"pause"})["ok"])
                self.assertTrue(core.socket_request(control, {"action":"status"})["manual_pause"])
                self.assertTrue(core.socket_request(control, {"action":"resume"})["ok"])
                self.assertFalse(core.socket_request(control, {"action":"status"})["manual_pause"])
                self.assertTrue(core.socket_request(control, {"action":"stop"})["ok"])
                self.assertTrue(core.socket_request(control, {"action":"shutdown"})["ok"])
                self.assertEqual(proc.wait(timeout=4), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                stdout, stderr = proc.communicate()
                if stderr:
                    print(stderr.decode(errors="replace"))

if __name__ == "__main__":
    unittest.main()
