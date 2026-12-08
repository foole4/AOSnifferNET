import argparse
import ctypes
from ctypes import wintypes
import json
import math
from pathlib import Path
from queue import Empty, Full, Queue
import sys
import threading
import time
import tkinter as tk
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from calibration import GuidedCalibration
from navigation_test import projection_vector

PROFILE = Path(__file__).with_name("overlay-settings.json")
TRANSPARENT = "#ff00ff"
OBJECT_COLORS = {
    "fish": "#51befa", "bobber": "#78d7ff", "building": "#eeb78a", "loot": "#fcd257",
    "mount": "#d8bc7c", "portal": "#eee1ff", "player": "#e28bff", "track": "#fbaf62",
}
OBJECT_SYMBOLS = {"fish": "Р", "bobber": "П", "building": "С", "loot": "Л",
                  "mount": "М", "portal": "В", "player": "И", "track": "Т"}
BADGE_BACKGROUND = "#18222b"
TIER_COLORS = {1: "#c7ccd2", 2: "#e4bc8f", 3: "#a4e884", 4: "#70beff",
               5: "#ff7e77", 6: "#ffac53", 7: "#ffe473", 8: "#f5f9ff"}
# Each icon has a color, a silhouette, and optional dark details on a 20-pixel grid.
OBJECT_ICONS = {
    "mob": ("#ff825f", (-7, -7, -3, -4, 3, -4, 7, -7, 7, 2, 4, 5,
                         2, 5, 2, 7, -2, 7, -2, 5, -4, 5, -7, 2),
            ((-4, -1, -2, 1), (4, -1, 2, 1))),
    "WOOD": ("#dfa56c", (-6, 5, -1, 7, 7, 0, 7, -4, 2, -7, -6, 0),
             ((-6, 0, -1, 2, -1, 7), (1, 1, 5, -3))),
    "ROCK": ("#bec6d3", (-8, 4, -6, -2, -2, -6, 4, -5, 8, 1, 6, 6, -4, 7),
             ((-6, -2, 0, 1, 4, -5), (0, 1, 1, 6))),
    "FIBER": ("#9fff85", (-1, 7, -2, 3, -6, 1, -7, -5, -3, -4, -1, -1,
                           0, -7, 3, -6, 2, 0, 5, -3, 8, -3, 6, 2, 1, 4, 1, 7), ()),
    "HIDE": ("#ffc490", (-7, -6, -3, -7, 0, -4, 3, -7, 7, -6, 5, -1,
                          5, 1, 7, 6, 3, 7, 0, 4, -3, 7, -7, 6, -5, 1, -5, -1), ()),
    "ORE": ("#9cddff", (-7, 5, -7, 0, -4, -3, -3, 0, 0, -7, 4, -5, 4, 0,
                         7, -1, 8, 4, 3, 7, -3, 7),
            ((-3, 0, -2, 5), (4, -5, 1, 0, 1, 6), (4, 0, 4, 5))),
    "resource": ("#9fff62", (0, -7, 7, 0, 0, 7, -7, 0), ()),
}
DEFAULT = {"x": 0, "y": 0, "sx": 12, "sy": 8, "angle_x": 0, "angle_y": 0, "angle_z": 0,
           "shear": 0, "flip_x": False, "flip_y": False, "opacity": 0.60}


def load_profile(path, required=False):
    if not path.exists() and not required:
        return DEFAULT.copy()
    saved = json.loads(path.read_text(encoding="utf-8"))
    if "angle_z" not in saved and "angle" in saved:
        saved["angle_z"] = saved["angle"]
    settings = DEFAULT.copy()
    for key, value in settings.items():
        candidate = saved.get(key, value)
        if isinstance(value, bool):
            if type(candidate) is not bool:
                raise ValueError(f"Некорректное значение: {key}")
        elif type(candidate) not in (int, float) or not math.isfinite(candidate):
            raise ValueError(f"Некорректное значение: {key}")
        settings[key] = candidate
    if (not 0.25 <= settings["sx"] <= 80 or not 0.25 <= settings["sy"] <= 80
            or not 0.2 <= settings["opacity"] <= 0.9):
        raise ValueError("Масштаб или прозрачность вне диапазона")
    return settings


def project(point, player, origin, settings):
    x, y = point[0] - player[0], point[1] - player[1]
    pitch, yaw, roll = (math.radians(settings[f"angle_{axis}"]) for axis in "xyz")
    # Rotate the ground plane about X, Y, then Z and project orthographically.
    depth = y * math.sin(pitch)
    y *= math.cos(pitch)
    x = x * math.cos(yaw) + depth * math.sin(yaw)
    horizontal = x * math.cos(roll) - y * math.sin(roll)
    vertical = x * math.sin(roll) + y * math.cos(roll)
    sx = -settings["sx"] if settings["flip_x"] else settings["sx"]
    sy = -settings["sy"] if settings["flip_y"] else settings["sy"]
    return (origin[0] + horizontal * sx + vertical * settings["shear"],
            origin[1] - vertical * sy)


def poll_state(address, messages, stopped, include_roads=False):
    map_zone = None
    zone_map = None
    while not stopped.is_set():
        try:
            with urlopen(address + "/api/overlay", timeout=1) as response:
                state = json.load(response)
        except (OSError, ValueError):
            state = {"status": "Нет связи с радаром"}
        zone = state.get("zone")
        if include_roads and zone:
            revision = (zone, state.get("navigation_test", {}).get("map_revision"))
            if revision != map_zone:
                zone_map = None
                try:
                    query = urlencode({"zone": zone})
                    with urlopen(address + "/api/map?" + query, timeout=1) as response:
                        zone_map = json.load(response)
                    map_zone = revision
                except HTTPError as error:
                    if error.code == 422:
                        map_zone = revision
                        zone_map = {"error": f"Дороги зоны {zone} недоступны"}
                except (OSError, ValueError):
                    pass
            state["map"] = zone_map
        try:
            messages.get_nowait()
        except Empty:
            pass
        try:
            messages.put_nowait(state)
        except Full:
            pass
        stopped.wait(0.10)


def listen_for_hotkeys(stopped, toggle_overlay, toggle_route):
    user32 = ctypes.windll.user32
    wm_hotkey = 0x0312
    registered = {}
    try:
        for hotkey_id, name, key, event in (
            (1, "F8", 0x77, toggle_overlay), (2, "F3", 0x72, toggle_route),
        ):
            if user32.RegisterHotKey(None, hotkey_id, 0x4000, key):  # MOD_NOREPEAT
                registered[hotkey_id] = event
            else:
                print(f"[overlay] Could not register {name}.", file=sys.stderr, flush=True)
        if not registered:
            return
        message = wintypes.MSG()
        while not stopped.is_set():
            if user32.PeekMessageW(ctypes.byref(message), None, wm_hotkey, wm_hotkey, 1):
                event = registered.get(message.wParam)
                if event is not None:
                    event.set()
            stopped.wait(0.025)
    finally:
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)


def make_click_through(window, enabled=True):
    user32 = ctypes.windll.user32
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_long)
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT)
    user32.SetWindowPos.restype = wintypes.BOOL
    hwnd = user32.GetAncestor(window.winfo_id(), 2)
    style = user32.GetWindowLongW(hwnd, -20)
    # WS_EX_LAYERED + WS_EX_TRANSPARENT + WS_EX_NOACTIVATE + WS_EX_TOOLWINDOW
    blocked = 0x08000020  # WS_EX_TRANSPARENT + WS_EX_NOACTIVATE
    desired = style | blocked | 0x00080080 if enabled else style & ~blocked
    user32.SetWindowLongW(hwnd, -20, desired)
    applied = user32.GetWindowLongW(hwnd, -20)
    if not hwnd or applied & blocked != (blocked if enabled else 0):
        raise RuntimeError("Не удалось переключить пропуск мыши")
    # Keep the window topmost without taking focus or changing its size.
    if not user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0033):
        raise RuntimeError("Не удалось закрепить оверлей")


class Overlay:
    def __init__(self, mode, address):
        self.calibrating = mode == "calibrate"
        self.testing = mode in ("test", "manual", "combined")
        self.combined = mode == "combined"
        self.manual = mode in ("manual", "combined")
        if mode == "test":
            self.settings = DEFAULT.copy()
        elif self.combined:
            try:
                self.settings = load_profile(PROFILE)
            except (OSError, ValueError, AttributeError, TypeError, OverflowError) as error:
                print(f"[overlay] Saved profile could not be loaded: {error}. Using defaults.", flush=True)
                self.settings = DEFAULT.copy()
        else:
            self.settings = load_profile(PROFILE, required=mode == "route")
        self.messages = Queue(maxsize=1)
        self.stopped = threading.Event()
        self.toggle_requested = threading.Event()
        self.toggle_route_requested = threading.Event()
        self.show_route = True
        self.state = {}
        self.automatic = None
        self.panel = tk.Tk()
        self.panel.withdraw()
        self.display = tk.Toplevel(self.panel)
        self.display.withdraw()
        self.display.overrideredirect(True)
        self.width = self.display.winfo_screenwidth()
        self.height = self.display.winfo_screenheight()
        self.display.geometry(f"{self.width}x{self.height}+0+0")
        background = "#253331" if self.calibrating else TRANSPARENT
        self.display.configure(bg=background)
        self.canvas = tk.Canvas(self.display, bg=background, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        if self.calibrating:
            self.display.attributes("-topmost", True, "-alpha", self.settings["opacity"])
            self.create_controls()
        else:
            self.display.attributes("-topmost", True, "-transparentcolor", TRANSPARENT)
        self.set_visible(True)
        print(f"[overlay] Ready: {mode}, {self.width}x{self.height}. F8 toggles visibility.", flush=True)
        threading.Thread(target=poll_state,
                         args=(address, self.messages, self.stopped, self.calibrating or self.testing),
                         daemon=True).start()
        self.hotkey = threading.Thread(target=listen_for_hotkeys,
                                       args=(self.stopped, self.toggle_requested, self.toggle_route_requested),
                                       daemon=True)
        self.hotkey.start()

    def set_visible(self, visible):
        self.visible = visible
        if visible:
            self.display.deiconify()
            self.display.update_idletasks()
            if self.calibrating and not self.automatic:
                self.panel.deiconify()
                self.panel.lift()
            else:
                make_click_through(self.display)
        else:
            self.display.withdraw()
        if self.calibrating:
            self.toggle_label.set("Скрыть слой (F8)" if visible else "Показать слой (F8)")

    def toggle_visibility(self):
        self.set_visible(not self.visible)

    def create_controls(self):
        panel = self.panel
        panel.title("Калибровка Albion")
        panel.geometry("+18+18")
        panel.attributes("-topmost", True)
        panel.protocol("WM_DELETE_WINDOW", panel.destroy)
        self.display.bind("<Escape>", lambda _: panel.destroy())
        panel.bind("<Escape>", lambda _: panel.destroy())
        self.feedback = tk.StringVar(value="Перетащите карту или прокрутите колёсико")
        self.toggle_label = tk.StringVar()
        self.controls = {}
        sliders = (
            ("sx", "Масштаб X", .25, 80, .25), ("sy", "Масштаб Y", .25, 80, .25),
            ("angle_x", "Наклон X", -180, 180, .1),
            ("angle_y", "Наклон Y", -180, 180, .1),
            ("angle_z", "Поворот Z", -180, 180, .1),
            ("shear", "Скос", -40, 40, .25),
            ("x", "Сдвиг X", -self.width // 2, self.width // 2, 1),
            ("y", "Сдвиг Y", -self.height // 2, self.height // 2, 1),
            ("opacity", "Видимость", .2, .9, .01),
        )
        sliders_frame = tk.Frame(panel)
        sliders_frame.pack()
        for index, (key, title, lo, hi, resolution) in enumerate(sliders):
            value = tk.DoubleVar(value=self.settings[key])
            self.controls[key] = value
            tk.Scale(sliders_frame, label=title, variable=value, from_=lo, to=hi, resolution=resolution,
                     orient="horizontal", length=185).grid(row=index // 2, column=index % 2)
            value.trace_add("write", lambda *_, k=key, v=value: self.change(k, v.get()))
        for key, title in (("flip_x", "Отразить X"), ("flip_y", "Отразить Y")):
            value = tk.BooleanVar(value=self.settings[key])
            self.controls[key] = value
            tk.Checkbutton(panel, text=title, variable=value,
                           command=lambda k=key, v=value: self.change(k, v.get())).pack(anchor="w")
        tk.Button(panel, text="Сохранить", command=self.save).pack(fill="x")
        self.show_roads = tk.BooleanVar(value=True)
        tk.Checkbutton(panel, text="Дороги и выходы зоны", variable=self.show_roads).pack(anchor="w")
        self.auto_label = tk.StringVar(value="Автокалибровка")
        tk.Button(panel, textvariable=self.auto_label, command=self.toggle_auto).pack(fill="x")
        tk.Button(panel, textvariable=self.toggle_label, command=self.toggle_visibility).pack(fill="x")
        tk.Label(panel, textvariable=self.feedback, wraplength=250).pack()
        self.canvas.bind("<ButtonPress-1>", self.start_drag)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<MouseWheel>", self.zoom)

    def toggle_auto(self):
        if self.automatic:
            self.finish_auto("Автокалибровка отменена.")
        elif self.state.get("zone") and self.state.get("pos"):
            self.automatic = GuidedCalibration(self.state["zone"], (self.width / 2, self.height / 2))
            self.auto_label.set("Отменить автокалибровку")
            self.feedback.set("Остановитесь на ровном месте. Вернитесь в игру и нажмите в круг.")
            self.canvas.configure(bg=TRANSPARENT)
            self.display.attributes("-alpha", 1., "-transparentcolor", TRANSPARENT)
            self.set_visible(True)
            self.buttons_down = True
            self.read_mouse(self.automatic)
        else:
            self.feedback.set("Войдите в зону и дождитесь координат персонажа.")

    def read_mouse(self, session):
        if self.automatic is not session:
            return
        user32 = ctypes.windll.user32
        down = bool((user32.GetAsyncKeyState(1) | user32.GetAsyncKeyState(2)) & 0x8000)
        if down and not self.buttons_down and self.visible:
            point = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(point)):
                self.automatic.record_click(time.time() - .035, (point.x, point.y))
        self.buttons_down = down
        self.panel.after(12, self.read_mouse, session)

    def finish_auto(self, message):
        self.automatic = None
        self.auto_label.set("Автокалибровка")
        self.feedback.set(message)
        self.display.attributes("-transparentcolor", "", "-alpha", self.settings["opacity"])
        self.canvas.configure(bg="#253331")
        make_click_through(self.display, enabled=False)
        if self.visible:
            self.panel.lift()

    def advance_auto(self):
        if self.state.get("zone") != self.automatic.zone or not self.state.get("pos"):
            self.finish_auto("Потеряна позиция или изменилась зона. Запустите автокалибровку заново.")
            return
        try:
            result = self.automatic.advance(self.state.get("moves", ()), time.time())
        except ValueError as error:
            self.finish_auto(str(error))
            return
        if result:
            message, fit = result
            if fit is None:
                self.feedback.set(message)
            else:
                settings, error = fit
                for key, value in settings.items():
                    if key.startswith("flip_"):
                        self.change(key, value)
                    self.controls[key].set(value)
                self.finish_auto(f"Готово, ошибка {error:.1f} px. Уточните настройки и нажмите «Сохранить».")

    def change(self, key, value):
        self.settings[key] = value
        if key == "opacity":
            self.display.attributes("-alpha", value)

    def start_drag(self, event):
        self.drag_start = (event.x, event.y, self.settings["x"], self.settings["y"])

    def drag(self, event):
        x, y, start_x, start_y = self.drag_start
        for key, value, limit in (("x", start_x + event.x - x, self.width // 2),
                                  ("y", start_y + event.y - y, self.height // 2)):
            self.controls[key].set(max(-limit, min(limit, value)))

    def zoom(self, event):
        factor = math.pow(1.10, event.delta / 120)
        for key in ("sx", "sy"):
            self.controls[key].set(max(.25, min(80, self.settings[key] * factor)))

    def save(self):
        try:
            temporary = PROFILE.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
            temporary.replace(PROFILE)
        except OSError as error:
            self.feedback.set(str(error))
        else:
            self.feedback.set("Профиль сохранён. Закройте радар и запустите start2.bat.")

    def refresh(self):
        redraw = not self.testing or not getattr(self, "painted", False)
        if self.toggle_requested.is_set():
            self.toggle_requested.clear()
            self.toggle_visibility()
            redraw = True
        if self.toggle_route_requested.is_set():
            self.toggle_route_requested.clear()
            self.show_route = not self.show_route
            redraw = True
        try:
            state = self.messages.get_nowait()
            redraw = redraw or state != self.state
            self.state = state
        except Empty:
            pass
        if self.automatic:
            self.advance_auto()
        if self.visible and redraw:
            self.draw()
            self.painted = True
        self.panel.after(50, self.refresh)

    def draw(self):
        canvas = self.canvas
        canvas.delete("all")
        if self.testing:
            self.draw_test()
            return
        if self.automatic:
            x, y = self.automatic.guide
            text = ("Ждём Move…" if self.automatic.click else
                    "Дождитесь остановки и нажмите в круг" if self.automatic.index else
                    "Нажмите в круг, чтобы начать")
            canvas.create_oval(x-38, y-38, x+38, y+38, outline="#56ebff", width=3)
            canvas.create_text(x, y, text=f"{self.automatic.index + 1}/5",
                               fill="#56ebff", font=("Segoe UI", 15, "bold"))
            canvas.create_text(x, y-56, text=text, fill="white", font=("Segoe UI", 12, "bold"))
            return
        player = self.state.get("pos")
        origin = (self.width / 2 + self.settings["x"], self.height / 2 + self.settings["y"])
        if player:
            if self.calibrating and self.show_roads.get() and self.state.get("map"):
                self.draw_roads(self.state["map"], lambda point: project(point, player, origin, self.settings))
            self.draw_objects(lambda point: project(point, player, origin, self.settings))
            route = self.state.get("route")
            if route and self.show_route and not self.calibrating:
                self.draw_route(route, lambda point: project(point, player, origin, self.settings))
                self.draw_overview(route, player)
        if self.calibrating or player:
            self.dot(origin, "#56ebff", 7)
        if self.calibrating:
            canvas.create_text(self.width // 2, 26, fill="white",
                               text=f'Зона {self.state.get("zone") or "—"}  ·  '
                                    f'{self.state.get("status", "Ожидаем радар")}  ·  '
                                    'голубая точка — персонаж, рога — монстр, T1–T8 — тир ресурса')

    def draw_test(self):
        test = self.state.get("navigation_test", {})
        route = test.get("route") if self.show_route else None
        route_toggle = "F3 скрыть маршрут" if self.show_route else "F3 показать маршрут"
        zone = " · ".join(filter(None, (self.state.get("zone_name"), self.state.get("zone"))))
        projection = test.get("projection")
        if self.combined:
            status = (test.get("record_status") if test.get("recording") else test.get("status")) if zone else self.state.get("status")
            subtitle = " / ".join(filter(None, (status, "Проекция приблизительная" if not projection else None)))
            self.canvas.create_rectangle(16, 16, 586, 80, outline="#718d90", fill="#16252c")
            self.canvas.create_text(28, 29, anchor="w", fill="#e6fbff",
                                    text=(zone or "Albion Road Radar") + f"  ·  {route_toggle}  ·  F8 слой")
            self.canvas.create_text(28, 55, anchor="w", fill="#d0e3e8", width=546,
                                    text=subtitle or "Подключение к снифферу…")
        else:
            self.canvas.create_text(self.width // 2, 26, fill="white",
                                    text=" · ".join(filter(None, (zone, test.get("status", "Ожидаем тест"),
                                                              route_toggle, "F8 слой"))))
        if not projection and self.manual:
            projection = {"profile": self.settings, "origin": (self.width / 2, self.height / 2)}
        player = self.state.get("pos")
        if projection and player:
            origin = projection.get("origin") or (self.width / 2, self.height / 2)
            profile = projection.get("profile")
            if profile:
                origin = origin[0] + profile["x"], origin[1] + profile["y"]
            elif not projection.get("origin"):
                origin = tuple(a + b for a, b in zip(origin, projection.get("offset", (0, 0))))

            def transform(point):
                if profile:
                    x, y = project(point, player, (0, 0), profile)
                    angle = projection.get("view_angle", 0.)
                    scale = projection.get("view_scale", 1.)
                    return (origin[0] + scale * (x * math.cos(angle) - y * math.sin(angle)),
                            origin[1] + scale * (x * math.sin(angle) + y * math.cos(angle)))
                displacement = tuple(b - a for a, b in zip(player, point))
                return tuple(pixel + value for pixel, value in zip(origin, projection_vector(projection, displacement)))

            if self.state.get("map"):
                self.draw_roads(self.state["map"], transform)
            for a, b in self.state.get("walked", ()):
                self.canvas.create_line(*transform(a), *transform(b), fill="#4bdccd", width=4)
            if route:
                self.draw_route(route, transform)
            self.draw_objects(transform)
            self.dot(origin, "#56ebff", 7)
        if test.get("cursor"):
            self.dot(test["cursor"], "#ff70e0", 6)
        if self.combined and self.state.get("map"):
            self.draw_zone_overview(self.state["map"], player, route)

    def draw_zone_overview(self, zone_map, player, route):
        if zone_map.get("error"):
            return
        nodes = zone_map["nodes"]
        extent = [*zone_map["bounds"], *nodes, *(exit["pos"] for exit in zone_map["exits"])]
        if not extent:
            return
        x_values, y_values = zip(*extent)
        left, right = min(x_values), max(x_values)
        bottom, top = min(y_values), max(y_values)
        width, height = min(300, self.width // 3), min(240, self.height // 3)
        scale = min((width - 24) / max(1, right - left), (height - 30) / max(1, top - bottom))
        x0, y0 = self.width - width - 16, 16
        self.canvas.create_rectangle(x0, y0, x0 + width, y0 + height, outline="#718d90", fill="#16252c")
        self.canvas.create_text(x0 + 12, y0 + 13, anchor="w", fill="white", text="Дороги зоны")

        def fit(point):
            return (x0 + width / 2 + (point[0] - (left + right) / 2) * scale,
                    y0 + (height + 16) / 2 + ((bottom + top) / 2 - point[1]) * scale)

        for a, b in zone_map["edges"] + zone_map["joins"]:
            self.canvas.create_line(*fit(nodes[a]), *fit(nodes[b]), fill="#ffcf78", width=1)
        for exit in zone_map["exits"]:
            self.dot(fit(exit["pos"]), "#fff3bf", 3)
        for a, b in self.state.get("walked", ()):
            self.canvas.create_line(*fit(a), *fit(b), fill="#4bdccd", width=2)
        if route:
            self.draw_route(route, fit, width=2, pixels_per_unit=scale)
        self.draw_objects(fit, radius=4)
        if player:
            self.dot(fit(player), "#56ebff", 4)

    def draw_objects(self, transform, radius=10):
        compact = radius < 8
        for item in self.state.get("objects", ()):
            kind = item["kind"]
            x, y = transform(item["pos"])
            if not (0 <= x < self.width and 0 <= y < self.height):
                continue
            key = item.get("family") if kind == "resource" else kind
            icon = OBJECT_ICONS.get(key) or OBJECT_ICONS.get(kind)
            color = icon[0] if icon else OBJECT_COLORS.get(kind, "#ffffff")
            tier = item.get("tier") if kind == "resource" else None
            tier_color = TIER_COLORS.get(tier)
            self.canvas.create_rectangle(x-radius, y-radius, x+radius, y+radius,
                                         fill=BADGE_BACKGROUND, outline=tier_color or color)
            if icon:
                self.draw_object_icon(x, y, radius, icon, compact)
            else:
                self.canvas.create_text(x, y, text=OBJECT_SYMBOLS.get(kind, "?"), fill=color,
                                        font=("Segoe UI", -6 if compact else -12, "bold"))
            if tier_color and not compact:
                self.canvas.create_rectangle(x+radius-2, y+radius-5, x+radius+14, y+radius+7,
                                             fill=BADGE_BACKGROUND, outline=tier_color)
                self.canvas.create_text(x+radius+6, y+radius+1, text=f"T{tier}", fill=tier_color,
                                        font=("Segoe UI", -9, "bold"))

    def draw_object_icon(self, x, y, radius, icon, compact):
        color, silhouette, details = icon
        scale = radius / 10

        def place(coords):
            return tuple(origin + offset * scale for origin, offset in
                         zip((x, y) * (len(coords) // 2), coords))

        self.canvas.create_polygon(*place(silhouette), fill=color)
        if not compact:
            for line in details:
                self.canvas.create_line(*place(line), fill=BADGE_BACKGROUND, width=1)

    def draw_roads(self, zone_map, transform):
        if "error" in zone_map:
            self.canvas.create_text(self.width // 2, 48, fill="#ffcf78", text=zone_map["error"])
            return
        points = [transform(node) for node in zone_map["nodes"]]
        for a, b in zone_map["edges"]:
            self.canvas.create_line(*points[a], *points[b], fill="#ffcf78", width=3)
        for a, b in zone_map["joins"]:
            self.canvas.create_line(*points[a], *points[b], fill="#ffcf78", dash=(3, 4), width=2)
        for index, exit in enumerate(zone_map["exits"], 1):
            x, y = transform(exit["pos"])
            self.dot((x, y), "#fff3bf", 5)
            if 0 <= x < self.width and 0 <= y < self.height:
                self.canvas.create_text(x+10, y-9, text=str(index), fill="#fff3bf")

    def dot(self, point, color, radius):
        x, y = point
        if 0 <= x < self.width and 0 <= y < self.height:
            self.canvas.create_oval(x-radius, y-radius, x+radius, y+radius,
                                    fill=color, outline="#14211d", width=2)

    def draw_route(self, route, transform, width=4, pixels_per_unit=None):
        if "width" in route:
            points = route["points"]
            widths = route.get("segment_widths") or [route["width"]] * max(0, len(points)-1)
            start = 0
            if pixels_per_unit is not None:
                for index, band_width in enumerate(widths):
                    if index + 1 < len(widths) and widths[index + 1] == band_width:
                        continue
                    self.canvas.create_line(*(coord for p in points[start:index+2] for coord in transform(p)),
                                            fill="#80ff9f", stipple="gray25",
                                            width=max(1, band_width * pixels_per_unit),
                                            capstyle="round", joinstyle="round")
                    start = index + 1
            for a, b, band_width in zip(points, points[1:], widths) if pixels_per_unit is None else ():
                radius = band_width / 2
                dx, dy = b[0] - a[0], b[1] - a[1]
                length = math.hypot(dx, dy)
                if not length:
                    continue
                x, y = -dy * radius / length, dx * radius / length
                corners = ((a[0]+x, a[1]+y), (b[0]+x, b[1]+y),
                           (b[0]-x, b[1]-y), (a[0]-x, a[1]-y))
                screen = [transform(p) for p in corners]
                xs, ys = zip(*screen)
                if max(xs) >= 0 and min(xs) <= self.width and max(ys) >= 0 and min(ys) <= self.height:
                    self.canvas.create_polygon(*(coord for p in screen for coord in p),
                                               fill="#80ff9f", stipple="gray25")
            width = 2
        for points, dash in [(route["points"], ()), *((segment, (6, 5)) for segment in route.get("approaches", ()))]:
            coordinates = [axis for point in points for axis in transform(point)]
            if len(coordinates) >= 4:
                self.canvas.create_line(*coordinates, fill="#80ff9f", width=width, dash=dash)

    def draw_overview(self, route, player):
        points = route["points"] + [point for segment in route["approaches"] for point in segment]
        xs, ys = zip(*points)
        span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)
        scale = min(210 / max(span_x, 1), 144 / max(span_y, 1))
        x, y = self.width - 28, 32

        def fit(point):
            return (x - 105 + (point[0] - (min(xs) + max(xs)) / 2) * scale,
                    y + 72 - (point[1] - (min(ys) + max(ys)) / 2) * scale)

        self.draw_route(route, fit, width=2)
        for point, label in ((route["approaches"][0][0], "A"), (route["approaches"][-1][-1], "B")):
            px, py = fit(point)
            self.canvas.create_text(px, py - 9, text=label, fill="white")
        px, py = fit(player)
        if x - 218 <= px <= x + 8 and y - 8 <= py <= y + 152:
            self.dot((px, py), "#56ebff", 4)

    def run(self):
        self.refresh()
        try:
            self.display.mainloop()
        finally:
            self.stopped.set()
            self.hotkey.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("calibrate", "route", "test", "manual", "combined"))
    parser.add_argument("address")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("The desktop overlay requires Windows.")
    ctypes.windll.user32.SetProcessDPIAware()
    try:
        Overlay(args.mode, args.address).run()
    except (OSError, ValueError, AttributeError, RuntimeError, tk.TclError) as error:
        print(f"[overlay] {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
