import heapq
import json
import math
import threading
import time
from collections import defaultdict

from maps import project_on_edge


class RecordedRoutes:
    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        saved = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
        self.routes = {}
        for old_key, route in saved.items():
            zone, source, destination = json.loads(old_key)
            self.routes[self.key((zone, source, destination))] = self.oriented(route, source, destination)
        self.networks = {}
        self.last_plan = None
        self.revision = 0
        self.active = None
        self.status = ""

    @staticmethod
    def key(selection):
        zone, source, destination = selection[:3]
        return json.dumps((zone, *sorted((source, destination))), separators=(",", ":"))

    @staticmethod
    def oriented(route, source, destination):
        if source > destination:
            return {**route, "points": list(reversed(route["points"]))}
        return route

    def persist(self, key, route):
        routes = {**self.routes, key: route}
        if route is None:
            del routes[key]
        if self.path:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(routes, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        self.routes = routes
        self.revision += 1
        self.networks.clear()
        self.last_plan = None

    def all_roads(self, zone=None, geometry=False):
        with self.lock:
            result = []
            for key, route in self.routes.items():
                area, source, destination = json.loads(key)
                if zone is None or zone == area:
                    entry = {"zone": area, "from": source, "to": destination, "width": route["width"],
                             "name": route.get("name", ""), "distance": route["distance"]}
                    if geometry:
                        entry["points"] = route["points"]
                    result.append(entry)
            return result

    def edit(self, zone, source, destination, *, width=None, name=None, delete=False):
        with self.lock:
            if self.active:
                raise ValueError("Сначала завершите запись клавишей F4.")
            key = self.key((zone, source, destination))
            route = self.routes.get(key)
            if not route:
                raise ValueError("Записанная дорога отсутствует.")
            if delete:
                self.persist(key, None)
                return
            if type(width) not in (int, float) or not 2 <= width <= 30:
                raise ValueError("Ширина должна быть от 2 до 30.")
            if not isinstance(name, str) or len(name) > 64:
                raise ValueError("Название должно содержать не более 64 символов.")
            self.persist(key, {**route, "width": width, "name": name.strip()})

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
            if route:
                route = self.oriented(route, selection[1], selection[2])
            if self.active and self.active["selection"] == selection:
                route = {"points": list(self.active["points"]), "width": selection[3]}
            return route, bool(self.active), self.status

    def plan(self, zone, position, destination):
        with self.lock:
            request = zone, tuple(position), destination
            if self.last_plan and self.last_plan[0] == request:
                return self.last_plan[1]
            if zone not in self.networks:
                routes = [(key[1:], route) for stored, route in self.routes.items()
                          if (key := json.loads(stored))[0] == zone]
                self.networks[zone] = RoadNetwork(routes)
            result = self.networks[zone].plan(position, destination)
            self.last_plan = request, result
            return result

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
        key = self.key(selection)
        route = {"points": points, "width": selection[3], "name": self.routes.get(key, {}).get("name", ""),
                 "distance": round(sum(math.dist(a, b) for a, b in zip(points, points[1:]))),
                 "approaches": []}
        try:
            self.persist(key, self.oriented(route, selection[1], selection[2]))
        except OSError as error:
            self.status = f"Не удалось записать маршрут: {error}"
            return
        self.status = f"Маршрут сохранён: {len(points)} точек, {route['distance']} ед."


class RoadNetwork:
    def __init__(self, routes):
        self.links = defaultdict(dict)
        self.exits = defaultdict(list)
        self.goal_cache = None
        for (source, destination), route in routes:
            points = [tuple(point) for point in route["points"]]
            width = route["width"]
            for a, b in zip(points, points[1:]):
                self.connect(a, b, width)
            self.exits[source].append((points[0], width))
            self.exits[destination].append((points[-1], width))
        # Join at the same exit only where the two recorded corridors overlap.
        for endpoints in self.exits.values():
            for i, (a, width_a) in enumerate(endpoints):
                for b, width_b in endpoints[i+1:]:
                    if math.dist(a, b) <= (width_a + width_b) / 2:
                        self.connect(a, b, min(width_a, width_b))
        self.edges = [(a, b, width) for a, links in self.links.items()
                      for b, width in links.items() if a < b]

    def connect(self, a, b, width):
        if a != b:
            width = max(width, self.links[a].get(b, 0))
            self.links[a][b] = self.links[b][a] = width

    def paths_to(self, destination):
        if self.goal_cache and self.goal_cache[0] == destination:
            return self.goal_cache[1:]
        distances = {point: 0 for point, _ in self.exits.get(destination, ())}
        queue = [(0, point) for point in distances]
        heapq.heapify(queue)
        following = {}
        while queue:
            length, point = heapq.heappop(queue)
            if length != distances[point]:
                continue
            for neighbor in self.links[point]:
                candidate = length + math.dist(point, neighbor)
                if candidate < distances.get(neighbor, math.inf):
                    distances[neighbor] = candidate
                    following[neighbor] = point
                    heapq.heappush(queue, (candidate, neighbor))
        self.goal_cache = destination, distances, following
        return distances, following

    def plan(self, position, destination):
        distances, following = self.paths_to(destination)
        best = None
        for a, b, width in self.edges:
            if a not in distances:
                continue
            anchor = project_on_edge(position, a, b)
            offset = math.dist(position, anchor)
            next_point = min((a, b), key=lambda p: math.dist(anchor, p) + distances[p])
            remaining = math.dist(anchor, next_point) + distances[next_point]
            rank = offset > width / 2, offset, remaining
            if best is None or rank < best[0]:
                best = rank, anchor, next_point, width
        if best is None:
            return None
        (outside, offset, remaining), anchor, point, width = best
        points, widths = [anchor], []
        if point != anchor:
            points.append(point)
            widths.append(width)
        while point in following:
            next_point = following[point]
            points.append(next_point)
            widths.append(self.links[point][next_point])
            point = next_point
        return {"points": points, "width": width, "segment_widths": widths, "distance": round(remaining),
                "approaches": [[position, anchor]] if outside else [], "entry_offset": offset,
                "in_corridor": not outside}
