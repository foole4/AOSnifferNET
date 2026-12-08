import json
import math
import threading
import time


class RecordedRoutes:
    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.routes = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
        self.active = None
        self.status = ""

    @staticmethod
    def key(selection):
        return json.dumps(selection[:3], separators=(",", ":"))

    def persist(self, key, route):
        routes = {**self.routes, key: route}
        if self.path:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(routes, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        self.routes = routes

    def select(self, selection):
        with self.lock:
            if self.active:
                raise ValueError("Сначала завершите запись клавишей F4.")
            key = self.key(selection)
            route = self.routes.get(key)
            if route and route["width"] != selection[3]:
                self.persist(key, {**route, "width": selection[3]})

    def snapshot(self, selection):
        with self.lock:
            route = self.routes.get(self.key(selection)) if selection else None
            if self.active and self.active["selection"] == selection:
                route = {"points": list(self.active["points"]), "width": selection[3]}
            return route, bool(self.active), self.status

    def toggle(self, selection, position, exits):
        with self.lock:
            if self.active:
                return self.finish()
            if not selection:
                raise ValueError("Сначала выберите два выхода на карте.")
            start, destination = (exits[identity]["pos"] for identity in selection[1:3])
            if math.dist(position, start) > 18:
                raise ValueError("Подойдите к выбранному выходу «Откуда», затем нажмите F4.")
            self.active = {"selection": selection, "goal": destination, "points": [tuple(position)],
                           "updated": time.monotonic()}
            self.status = "Запись началась. Добегите до выхода «Куда» и нажмите F4."

    def observe(self, zone, position, now):
        with self.lock:
            if not self.active or zone != self.active["selection"][0]:
                return
            data = self.active
            points = data["points"]
            distance = math.dist(points[-1], position)
            elapsed = now - data["updated"]
            data["updated"] = now
            if distance > 10 or (elapsed > 1.5 and distance > 3):
                self.active = None
                self.status = "Запись отменена: скачок координат или разрыв. Старая запись сохранена."
            elif distance >= .25:
                points.append(tuple(position))
                if len(points) >= 16000:
                    self.active = None
                    self.status = "Запись отменена: превышен лимит точек."

    def on_join(self):
        with self.lock:
            if self.active:
                self.finish()

    def finish(self):
        data = self.active
        self.active = None
        points = data["points"]
        if len(points) < 3 or math.dist(points[-1], data["goal"]) > 18:
            self.status = "Запись не сохранена: конец не рядом с выбранным выходом «Куда»."
            return
        selection = data["selection"]
        route = {"points": points, "width": selection[3],
                 "distance": round(sum(math.dist(a, b) for a, b in zip(points, points[1:]))),
                 "approaches": []}
        try:
            self.persist(self.key(selection), route)
        except OSError as error:
            self.status = f"Не удалось записать маршрут: {error}"
            return
        self.status = f"Маршрут сохранён: {len(points)} точек, {route['distance']} ед."
