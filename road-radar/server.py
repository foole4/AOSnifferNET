import argparse
import json
import math
import re
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from maps import MapCatalog

HERE = Path(__file__).resolve().parent
LINE = re.compile(r"^\[(onResponse|onRequest)\]\[\d+\]\s+(Join|Move):\s+(\{.*\})$")


class Capture:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"zone": None, "pos": None, "updated": None, "status": "Ожидаем Join"}

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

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
            pos = data.get("pos")
            if (not isinstance(pos, list) or len(pos) != 2 or
                    not all(type(value) in (float, int) and math.isfinite(value) for value in pos)):
                print(f"[radar] {event}: missing or invalid coordinates", flush=True)
                return
            if event == "Join" and kind == "onResponse":
                zone = str(data.get("cluster") or "").strip()
                if zone:
                    self.update(zone=zone, pos=pos, updated=time.time(), status="Join")
                else:
                    print("[radar] Join: missing zone", flush=True)
            elif event == "Move" and kind == "onRequest":
                if self.snapshot()["zone"]:
                    self.update(pos=pos, updated=time.time(), status="Move")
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
        self.update(status=f"Сниффер завершился (код {code}) · см. окно start.bat")


def handler_for(catalog, capture):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/api/state":
                    response = capture.snapshot()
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
    args = parser.parse_args()
    if not (args.data / "cluster").is_dir() or not (args.data / "templates").is_dir():
        parser.error("Map dump is missing cluster/ or templates/.")
    if not args.demo and (not args.sniffer or not args.sniffer.is_file()):
        parser.error("Pass the path to AOSnifferNET.exe using --sniffer.")
    catalog = MapCatalog(args.data)
    capture = Capture()
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(catalog, capture)) as server:
        child = None
        try:
            if args.demo:
                capture.update(zone="0201", pos=[40, 60], status="Демо · тестовая позиция")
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
            if not args.no_browser:
                webbrowser.open(address)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait()


if __name__ == "__main__":
    main()
