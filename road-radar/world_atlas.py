import heapq
import json
import math
import threading
from collections import defaultdict
from itertools import count


class LocalData:
    def __init__(self, path=None):
        self.path = path
        self.lock = threading.Lock()
        self.data = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
        self.revision = 0

    def get(self, key):
        with self.lock:
            return self.data.get(key)

    def values(self):
        with self.lock:
            return list(self.data.values())

    def put(self, key, value):
        with self.lock:
            updated = {**self.data, key: value}
            if updated == self.data:
                return
            if self.path:
                temporary = self.path.with_suffix(".tmp")
                temporary.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
                temporary.replace(self.path)
            self.data = updated
            self.revision += 1


class WorldAtlas:
    def __init__(self, catalog, recordings, transitions=None):
        self.catalog = catalog
        self.recordings = recordings
        self.transitions = transitions or LocalData()
        self.last_plan = None

    def nearby_exit(self, zone, pos):
        try:
            exits = self.catalog.load(zone)["exits"]
        except ValueError:
            return None
        ranked = sorted((math.dist(pos, entry["pos"]), entry["id"]) for entry in exits)
        if ranked and ranked[0][0] <= 22 and (len(ranked) == 1 or ranked[1][0] - ranked[0][0] >= 4):
            return ranked[0][1]
        return None

    def observe_join(self, previous, zone, position, now):
        source = previous.get("zone")
        if (not source or source == zone or previous.get("status") not in ("Move", "Join")
                or previous.get("status") == "Join" and not previous.get("marked_exit")
                or previous.get("pos") is None
                or not previous.get("updated") or now - previous["updated"] > 12):
            return
        marked = previous.get("marked_exit")
        exit_id = (marked["id"] if marked and math.dist(marked["pos"], previous["pos"]) <= 18
                   else self.nearby_exit(source, previous["pos"]))
        if exit_id:
            self.transitions.put(json.dumps([source, exit_id]), {
                "zone": source, "exit": exit_id, "to_zone": zone,
                "to_exit": self.nearby_exit(zone, position), "arrival": position,
            })

    def snapshot(self):
        zones = {zone: name for zone, name in self.catalog.zone_names.items()}
        for zone in self.catalog.clusters:
            zones.setdefault(zone, zone)
        links = self.transitions.values()
        roads = self.recordings.all_roads()
        for link in links:
            for zone in (link["zone"], link["to_zone"]):
                zones.setdefault(zone, zone)
        return {"zones": [{"id": zone, "name": name} for zone, name in sorted(zones.items())],
                "links": links, "roads": roads}

    def plan(self, zone, position, goal):
        if not zone or position is None:
            raise ValueError("Ожидаем координаты персонажа.")
        if zone == goal:
            return []
        request = zone, tuple(position), goal, self.transitions.revision, self.recordings.revision
        cached = self.last_plan
        if cached and cached[0] == request:
            if cached[1] is None:
                raise ValueError("До цели пока нет цепочки подтверждённых переходов и записанных дорог.")
            return cached[1]
        outgoing = defaultdict(list)
        for link in self.transitions.values():
            outgoing[link["zone"]].append(link)
        order = count()
        queue = [(0, next(order), zone, tuple(position), [])]
        visited = set()
        while queue:
            distance, _, area, pos, stages = heapq.heappop(queue)
            if area == goal:
                self.last_plan = request, stages
                return stages
            key = area, pos
            if key in visited:
                continue
            visited.add(key)
            for link in outgoing[area]:
                route = self.recordings.plan(area, pos, link["exit"])
                if route is None or route["entry_offset"] > 18:
                    continue
                leg = {**link, "distance": route["distance"], "entry_offset": route["entry_offset"]}
                total = distance + route["distance"] + route["entry_offset"] + 10
                heapq.heappush(queue, (total, next(order), link["to_zone"], tuple(link["arrival"]), stages + [leg]))
        self.last_plan = request, None
        raise ValueError("До цели пока нет цепочки подтверждённых переходов и записанных дорог.")
