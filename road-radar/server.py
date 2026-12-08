import argparse
import json
import math
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from maps import MapCatalog
from navigation_test import NavigationTest

HERE = Path(__file__).resolve().parent
LINE = re.compile(r"^\[(onResponse|onRequest|onEvent)\]\[\d+\]\s+(\w+):\s+(\{.*\})$")
SPAWNS = {"NewMob": "mob", "NewHarvestableObject": "resource",
          "NewSimpleHarvestableObjectList": "resource"}


def valid_point(pos):
    return (isinstance(pos, list) and len(pos) == 2 and
            all(type(value) in (int, float) and math.isfinite(value) for value in pos))


class Capture:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"zone": None, "pos": None, "updated": None, "status": "Ожидаем Join"}
        self.objects = {}
        self.route = None
        self.moves = deque(maxlen=64)

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def overlay_snapshot(self):
        with self.lock:
            return {**self.state, "objects": list(self.objects.values()), "route": self.route,
                    "moves": list(self.moves)}

    def publish_route(self, zone, route):
        with self.lock:
            if zone != self.state["zone"]:
                raise ValueError("Зона изменилась, выберите выходы заново")
            self.route = route

    def accept_object(self, event, data):
        with self.lock:
            if not self.state["zone"]:
                return
            if event == "Leave":
                self.objects.pop(data.get("entityId"), None)
                return
            entries = data.get("harvestableObjectList", []) if event.endswith("List") else [data]
            for entry in entries:
                if isinstance(entry, dict) and type(entry.get("id")) is int and valid_point(entry.get("pos")):
                    self.objects[entry["id"]] = {"kind": SPAWNS[event], "pos": entry["pos"]}

    def accept(self, line):
        line = line.strip()
        match = LINE.match(line)
        if not match:
            if line.startswith(("Error while listening for devices:", "Unhandled Exception:",
                                "[ERROR] FATAL UNHANDLED EXCEPTION:")):
                self.update(status=line[:240])
            elif line.startswith("Open physical device:"):
                with self.lock:
                    status = self.state["status"]
                    if status.startswith("Сниффер запущен"):
                        self.state["status"] = "Сниффер пытается открыть сетевой адаптер · ожидаем Join"
            elif line.startswith(("[ServerRegion]", "[onLogin]", "Game UDP 5056 detected on:")) and not self.snapshot()["zone"]:
                self.update(status="Игровой трафик обнаружен · ожидаем Join")
            return
        kind, event, payload = match.groups()
        try:
            data = json.loads(payload)
            if kind == "onEvent":
                if event in SPAWNS or event == "Leave":
                    self.accept_object(event, data)
                return
            if event not in ("Join", "Move"):
                return
            pos = data.get("pos")
            if not valid_point(pos):
                print(f"[radar] {event}: missing or invalid coordinates", flush=True)
                return
            if event == "Join" and kind == "onResponse":
                zone = str(data.get("cluster") or "").strip()
                if zone:
                    with self.lock:
                        if self.state["zone"] != zone:
                            self.route = None
                        self.objects.clear()
                        self.moves.clear()
                        self.state.update(zone=zone, pos=pos, target=None, updated=time.time(), status="Join")
                else:
                    print("[radar] Join: missing zone", flush=True)
            elif event == "Move" and kind == "onRequest":
                if self.snapshot()["zone"]:
                    now = time.time()
                    target = data.get("target")
                    with self.lock:
                        self.state.update(pos=pos, target=target if valid_point(target) else None,
                                          updated=now, status="Move")
                        self.moves.append({"time": now, "pos": pos,
                                           "target": target if valid_point(target) else None})
                else:
                    self.update(status="Сниффер получает Move · ожидаем Join для определения зоны")
        except (ValueError, TypeError, AttributeError, OverflowError):
            print(f"[radar] Could not read {event} from sniffer output", flush=True)

    def read(self, child):
        previous = None
        for line in child.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line != previous:
                print(f"[sniffer] {line}", flush=True)
            previous = line
            self.accept(line)
        code = child.wait()
        print(f"[radar] Sniffer exited with code {code}", flush=True)
        self.update(pos=None, status=f"Сниффер завершился (код {code}) · см. окно start.bat")


def handler_for(catalog, capture, navigation_test=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/api/overlay/route" and (
                    self.path != "/api/test/route" or navigation_test is None or navigation_test.manual):
                self.send_error(404)
                return
            if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Некорректный запрос маршрута")
                selection = json.loads(self.rfile.read(length))
                zone, destination = (selection.get(key) for key in ("zone", "to"))
                if not all(isinstance(value, str) for value in (zone, destination)):
                    raise ValueError("Некорректный запрос маршрута")
                if self.path == "/api/test/route":
                    route = navigation_test.select(zone, destination)
                else:
                    source = selection.get("from")
                    if not isinstance(source, str):
                        raise ValueError("Некорректный запрос маршрута")
                    capture.publish_route(zone, None)
                    route = catalog.route(zone, source, destination) if source and destination and source != destination else None
                    capture.publish_route(zone, route)
                self.send_bytes(json.dumps(route).encode(), "application/json")
            except (AttributeError, ValueError) as error:
                self.send_bytes(json.dumps({"error": str(error)}).encode(), "application/json", 422)

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/api/state":
                    response = capture.snapshot()
                    if navigation_test is not None and not navigation_test.manual:
                        response["navigation_test"] = navigation_test.snapshot(response["zone"])
                elif url.path == "/api/overlay":
                    response = capture.overlay_snapshot()
                    if navigation_test is not None:
                        response["navigation_test"] = navigation_test.snapshot(response["zone"])
                elif url.path == "/api/map":
                    response = catalog.load(query.get("zone", [""])[0])
                elif url.path == "/api/route":
                    response = catalog.route(*(query.get(key, [""])[0]
                                               for key in ("zone", "from", "to")))
                elif url.path in ("/", "/app.js", "/style.css"):
                    name, mime = {
                        "/": ("index.html", "text/html"),
                        "/app.js": ("app.js", "text/javascript"),
                        "/style.css": ("style.css", "text/css"),
                    }[url.path]
                    self.send_bytes((HERE / name).read_bytes(), mime)
                    return
                else:
                    self.send_error(404)
                    return
            except ValueError as error:
                self.send_bytes(json.dumps({"error": str(error)}).encode(), "application/json", 422)
                return
            self.send_bytes(json.dumps(response).encode(), "application/json")

        def send_bytes(self, body, mime, status=200):
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=HERE / "ao-bin-dumps")
    parser.add_argument("--sniffer", type=Path)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--overlay", choices=("calibrate", "route"))
    test_mode = parser.add_mutually_exclusive_group()
    test_mode.add_argument("--test-walk", action="store_true")
    test_mode.add_argument("--test-manual", action="store_true")
    parser.add_argument("--test-hold", action="store_true")
    args = parser.parse_args()
    if (args.test_walk or args.test_manual) and not args.demo and sys.platform != "win32":
        parser.error("The movement test requires Windows.")
    if args.overlay and sys.platform != "win32":
        parser.error("The desktop overlay requires Windows.")
    if args.overlay == "route" and not (HERE / "overlay-settings.json").is_file():
        parser.error("Run calibrate.bat and save a profile before using start2.bat.")
    if not (args.data / "cluster").is_dir() or not (args.data / "templates").is_dir():
        parser.error("Map dump is missing cluster/ or templates/.")
    if not args.demo and (not args.sniffer or not args.sniffer.is_file()):
        parser.error("Pass the path to AOSnifferNET.exe using --sniffer.")
    catalog = MapCatalog(args.data)
    capture = Capture()
    navigation_test = (NavigationTest(catalog, capture, hold=args.test_hold, manual=args.test_manual)
                       if args.test_walk or args.test_manual else None)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(catalog, capture, navigation_test)) as server:
        child = None
        overlay = None
        driver = None
        try:
            if args.demo:
                capture.update(zone="0201", pos=[40, 60], status="Демо · тестовая позиция")
                capture.accept_object("NewMob", {"id": 1, "pos": [48, 67]})
                capture.accept_object("NewHarvestableObject", {"id": 2, "pos": [28, 58]})
            else:
                exe = args.sniffer.resolve()
                try:
                    child = subprocess.Popen([str(exe)], cwd=exe.parent, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                             errors="replace")
                except OSError as error:
                    print(f"[radar] Could not start {exe}: {error}", flush=True)
                    capture.update(status=f"Ошибка запуска сниффера: {error}")
                else:
                    print(f"[radar] Started sniffer (PID {child.pid}): {exe}", flush=True)
                    capture.update(status=f"Сниффер запущен (PID {child.pid}) · ожидаем Join")
                    threading.Thread(target=capture.read, args=(child,), daemon=True).start()
            address = f"http://127.0.0.1:{server.server_port}"
            print(f"Albion Road Radar: {address}", flush=True)
            overlay_mode = args.overlay
            if navigation_test is not None and not args.demo:
                overlay_mode = "manual" if navigation_test.manual else "test"
            if overlay_mode:
                overlay = subprocess.Popen([sys.executable, str(HERE / "overlay.py"), overlay_mode, address])
            if navigation_test is not None and not args.demo:
                import ctypes
                ctypes.windll.user32.SetProcessDPIAware()
                driver = threading.Thread(target=navigation_test.run)
                driver.start()
                print("[test] F1 in Albion Online to start or stop.", flush=True)
            if not args.no_browser:
                webbrowser.open(address)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if driver is not None:
                navigation_test.stopped.set()
                driver.join()
            if overlay is not None and overlay.poll() is None:
                overlay.terminate()
                overlay.wait()
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait()


if __name__ == "__main__":
    main()
