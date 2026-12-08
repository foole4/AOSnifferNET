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
from xml.etree import ElementTree as ET

from maps import MapCatalog
from navigation_test import NavigationTest
from recorded_routes import RecordedRoutes
from trails import Trails
from world_atlas import LocalData, WorldAtlas

HERE = Path(__file__).resolve().parent
LINE = re.compile(r"^\[(onResponse|onRequest|onEvent)\]\[\d+\]\s+(\w+):\s+(\{.*\})$")
SPAWNS = {"NewMob": "mob", "NewHarvestableObject": "resource",
          "NewSimpleHarvestableObjectList": "resource", "NewBuilding": "building",
          "NewFishingZoneObject": "fish", "NewFloatObject": "bobber", "NewLoot": "loot",
          "NewMountObject": "mount", "NewRandomDungeonExit": "portal", "NewExit": "portal",
          "NewCharacter": "player", "NewHuntTrack": "track", "NewIslandAccessPoint": "portal"}
OBJECT_FIELDS = {"NewBuilding": ("packetID", "pos"), "NewFishingZoneObject": ("objectID", "zonePos"),
                 "NewFloatObject": ("bobberID", "bobberPos"), "NewLoot": ("lootId", "pos"),
                 "NewHuntTrack": ("0", "1"), "NewIslandAccessPoint": ("0", "2")}


def valid_point(pos):
    return (isinstance(pos, list) and len(pos) == 2 and
            all(type(value) in (int, float) and math.isfinite(value) for value in pos))


def load_resource_families(path):
    try:
        entries = ET.parse(path).getroot().findall("Harvestable")
    except (OSError, ET.ParseError):
        return {}
    # The network type is the zero-based position in the full harvestables table.
    return {index: entry.get("resource") for index, entry in enumerate(entries)}


class Capture:
    def __init__(self, catalog=None, trails=None, recordings=None, atlas=None, resource_families=None):
        self.lock = threading.Lock()
        self.state = {"zone": None, "pos": None, "updated": None, "status": "Ожидаем Join"}
        self.objects = {}
        self.route = None
        self.moves = deque(maxlen=64)
        self.catalog = catalog
        self.trails = trails or Trails()
        self.recordings = recordings
        self.atlas = atlas
        self.resource_families = resource_families if resource_families is not None else {}

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def overlay_snapshot(self):
        with self.lock:
            return {**self.state, "objects": [item for item in self.objects.values() if item["pos"] is not None],
                    "route": self.route,
                    "moves": list(self.moves), "walked": self.trails.for_zone(self.state["zone"])}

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
            if event == "Move":
                identity = data.get("ID")
                pos = [data.get("posX"), data.get("posY")]
                if type(identity) is int and identity in self.objects and valid_point(pos):
                    self.objects[identity] = {**self.objects[identity], "pos": pos}
                return
            entries = data.get("harvestableObjectList", []) if event.endswith("List") else [data]
            if not isinstance(entries, list):
                return
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                id_field, pos_field = OBJECT_FIELDS.get(event, ("id", "pos"))
                identity, pos = entry.get(id_field), entry.get(pos_field)
                if not valid_point(pos):
                    continue
                if event == "NewExit":
                    identity = (event, *pos)
                if type(identity) not in (int, tuple):
                    continue
                item = {"kind": SPAWNS[event],
                        "pos": None if event == "NewCharacter" and pos == [0, 0] else pos}
                if item["kind"] == "resource":
                    resource_type, tier = entry.get("type"), entry.get("tier")
                    if type(resource_type) is int:
                        item["type"] = resource_type
                        item["family"] = self.resource_families.get(resource_type)
                    if type(tier) is int and 1 <= tier <= 8:
                        item["tier"] = tier
                self.objects[identity] = item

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
                if event in SPAWNS or event in ("Leave", "Move"):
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
                        now = time.time()
                        if self.atlas:
                            try:
                                self.atlas.observe_join(self.state, zone, pos, now)
                            except OSError as error:
                                print(f"[radar] Could not save observed transition: {error}", flush=True)
                        if self.state["zone"] != zone:
                            self.route = None
                        self.objects.clear()
                        self.moves.clear()
                        self.trails.reset()
                        if self.recordings is not None:
                            self.recordings.on_join()
                        name = self.catalog.zone_names.get(zone) if self.catalog else None
                        self.state.update(zone=zone, zone_name=name, pos=pos,
                                          target=None, updated=now, status="Join", marked_exit=None)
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
                        if self.recordings is not None:
                            self.recordings.observe(self.state["zone"], pos, time.monotonic())
                        else:
                            self.trails.observe(self.state["zone"], pos, time.monotonic())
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
            route_path = self.path in ("/api/overlay/route", "/api/test/route")
            playback_path = self.path == "/api/recorded/goal"
            world_path = self.path == "/api/world/goal"
            edit_path = self.path == "/api/recorded/edit"
            settings_path = self.path == "/api/settings/calibration"
            if (not route_path and not playback_path and not world_path and not edit_path and not settings_path
                    or self.path == "/api/test/route" and (navigation_test is None or navigation_test.manual)
                    or playback_path and (navigation_test is None or navigation_test.recordings is None)
                    or (world_path or edit_path or settings_path) and not capture.atlas):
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
                if settings_path:
                    navigation_test.set_calibration_enabled(selection.get("enabled"))
                    self.send_bytes(json.dumps({"enabled": navigation_test.calibration_enabled}).encode(),
                                    "application/json")
                    return
                zone, destination = (selection.get(key) for key in ("zone", "to"))
                if not all(isinstance(value, str) for value in (zone, destination)):
                    raise ValueError("Некорректный запрос маршрута")
                if world_path:
                    navigation_test.select_world(destination)
                    route = None
                elif edit_path:
                    source = selection.get("from")
                    if not isinstance(source, str) or zone != capture.snapshot()["zone"]:
                        raise ValueError("Дорогу можно редактировать только в текущей зоне.")
                    navigation_test.edit_road(zone, source, destination, selection)
                    route = None
                elif playback_path:
                    navigation_test.select_playback(zone, destination)
                    route = navigation_test.snapshot(zone)["route"]
                elif self.path == "/api/test/route":
                    if navigation_test.recordings is not None:
                        source = selection.get("from")
                        if not isinstance(source, str):
                            raise ValueError("Выберите два выхода.")
                        route = navigation_test.select_recorded(zone, source, destination, selection.get("width"),
                                                                selection.get("update_width") is True)
                    else:
                        route = navigation_test.select(zone, destination)
                else:
                    source = selection.get("from")
                    if not isinstance(source, str):
                        raise ValueError("Некорректный запрос маршрута")
                    capture.publish_route(zone, None)
                    route = catalog.route(zone, source, destination) if source and destination and source != destination else None
                    capture.publish_route(zone, route)
                self.send_bytes(json.dumps(route).encode(), "application/json")
            except (AttributeError, ValueError, OSError) as error:
                self.send_bytes(json.dumps({"error": str(error)}).encode(), "application/json", 422)

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/api/state":
                    response = capture.snapshot()
                    response["walked"] = capture.trails.for_zone(response["zone"])
                    if navigation_test is not None and not navigation_test.manual:
                        response["navigation_test"] = navigation_test.snapshot(response["zone"])
                elif url.path == "/api/overlay":
                    response = capture.overlay_snapshot()
                    if navigation_test is not None:
                        response["navigation_test"] = navigation_test.snapshot(response["zone"])
                elif url.path == "/api/map":
                    zone = query.get("zone", [""])[0]
                    response = catalog.load(zone)
                    if capture.recordings is not None:
                        response = {**response, "edges": [], "joins": [], "nodes": []}
                    if capture.atlas:
                        links = {link["exit"]: link["to_zone"] for link in capture.atlas.transitions.values()
                                 if link["zone"] == zone}
                        response["exits"] = [{**entry, "to_zone": links.get(entry["id"]),
                                              "to_name": catalog.zone_names.get(links.get(entry["id"]),
                                                                                links.get(entry["id"]))}
                                             for entry in response["exits"]]
                elif url.path == "/api/recorded/list" and capture.atlas:
                    response = capture.recordings.all_roads(capture.snapshot()["zone"], geometry=True)
                elif url.path == "/api/world" and capture.atlas:
                    response = {**capture.atlas.snapshot(), **navigation_test.world_snapshot()}
                elif url.path == "/api/route":
                    response = catalog.route(*(query.get(key, [""])[0]
                                               for key in ("zone", "from", "to")))
                elif url.path in ("/", "/app.js", "/style.css", "/world.html", "/world.js"):
                    name, mime = {
                        "/": ("index.html", "text/html"),
                        "/app.js": ("app.js", "text/javascript"),
                        "/style.css": ("style.css", "text/css"),
                        "/world.html": ("world.html", "text/html"),
                        "/world.js": ("world.js", "text/javascript"),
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
    test_mode.add_argument("--test-combined", action="store_true")
    test_mode.add_argument("--recorded", action="store_true")
    parser.add_argument("--test-hold", action="store_true")
    args = parser.parse_args()
    movement_test = args.test_walk or args.test_manual or args.test_combined or args.recorded
    if movement_test and not args.demo and sys.platform != "win32":
        parser.error("The movement test requires Windows.")
    if args.overlay and sys.platform != "win32":
        parser.error("The desktop overlay requires Windows.")
    if args.overlay == "route" and not (HERE / "overlay-settings.json").is_file():
        parser.error("Run calibrate.bat and save a profile before using start2.bat.")
    if not (args.data / "cluster").is_dir() or not (args.data / "templates").is_dir():
        parser.error("Map dump is missing cluster/ or templates/.")
    if not args.demo and (not args.sniffer or not args.sniffer.is_file()):
        parser.error("Pass the path to AOSnifferNET.exe using --sniffer.")
    trails = Trails(None if args.demo or args.recorded else HERE / "walked-paths.sqlite3")
    recordings = RecordedRoutes(None if args.demo else HERE / "recorded-routes.json") if args.recorded else None
    custom_exits = LocalData(None if args.demo else HERE / "custom-exits.json") if recordings else None
    catalog = MapCatalog(args.data, trails, custom_exits=custom_exits)
    atlas = WorldAtlas(catalog, recordings, LocalData(None if args.demo else HERE / "world-links.json")) if recordings else None
    profiles = LocalData(None if args.demo else HERE / "zone-profiles.json") if recordings else None
    resource_families = load_resource_families(args.data / "harvestables.xml")
    capture = Capture(catalog, trails, recordings, atlas, resource_families=resource_families)
    navigation_test = (NavigationTest(catalog, capture, hold=args.test_hold, manual=args.test_manual,
                                      combined=args.test_combined or args.recorded, recordings=recordings,
                                      atlas=atlas, profiles=profiles)
                       if movement_test else None)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(catalog, capture, navigation_test)) as server:
        child = None
        overlay = None
        driver = None
        try:
            if args.demo:
                capture.update(zone="0201", pos=[40, 60], status="Демо · тестовая позиция")
                capture.accept_object("NewMob", {"id": 1, "pos": [48, 73]})
                for identity, (resource_type, tier, pos) in enumerate((
                    (0, 3, [28, 67]), (7, 4, [52, 64]), (14, 5, [28, 60]),
                    (20, 6, [52, 56]), (27, 8, [28, 53]),
                ), start=2):
                    capture.accept_object("NewHarvestableObject", {
                        "id": identity, "type": resource_type, "tier": tier, "pos": pos,
                    })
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
            if navigation_test is not None:
                if navigation_test.combined and sys.platform == "win32":
                    overlay_mode = "combined"
                elif not args.demo:
                    overlay_mode = "manual" if navigation_test.manual else "test"
            if overlay_mode:
                print(f"[overlay] Launching {overlay_mode} window", flush=True)
                overlay = subprocess.Popen([sys.executable, str(HERE / "overlay.py"), overlay_mode, address])
            if navigation_test is not None and not args.demo:
                import ctypes
                ctypes.windll.user32.SetProcessDPIAware()
                driver = threading.Thread(target=navigation_test.run)
                driver.start()
                print("[test] F1 = calibration, F2 = playback, F4 = record/save, F5 = mark exit." if args.recorded else
                      "[test] F1 = manual calibration, F2 = route start/stop." if args.test_combined else
                      "[test] F1 in Albion Online to start or stop.", flush=True)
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
            trails.close()


if __name__ == "__main__":
    main()
