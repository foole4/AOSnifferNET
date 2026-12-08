import heapq
import json
import math
from uuid import uuid4
from collections import defaultdict
from functools import lru_cache
from xml.etree import ElementTree as ET


def pair(text):
    values = list(map(float, text.split()))
    return values[0], values[-1]


def project_on_edge(point, a, b):
    dx, dz = b[0] - a[0], b[1] - a[1]
    length_squared = dx * dx + dz * dz
    if not length_squared:
        return a
    fraction = ((point[0] - a[0]) * dx + (point[1] - a[1]) * dz) / length_squared
    fraction = max(0, min(1, fraction))
    return a[0] + fraction * dx, a[1] + fraction * dz


class MapCatalog:
    def __init__(self, root, trails=None, custom_exits=None):
        self.root = root
        self.clusters = defaultdict(list)
        self.templates = defaultdict(list)
        self.trails = trails
        self.custom_exits = custom_exits
        try:
            records = json.loads((root / "formatted" / "world.json").read_text(encoding="utf-8-sig"))
            self.zone_names = {str(row["Index"]): row["UniqueName"] for row in records}
        except (OSError, ValueError, TypeError, KeyError):
            self.zone_names = {}
        for path in sorted((root / "cluster").glob("*.cluster.xml")):
            name = path.name.removesuffix(".cluster.xml")
            self.clusters[name.split("_", 1)[0]].append(path)
        for path in sorted((root / "templates").rglob("*.template.xml")):
            self.templates[path.name.removesuffix(".template.xml")].append(path)

    def load(self, zone):
        variants = self.clusters.get(zone, [])
        if not variants:
            variants = sorted(path for path in (self.root / "cluster").glob("*.cluster.xml")
                              if path.name.split("_", 1)[0] == zone)
        maps = []
        for path in variants:
            try:
                maps.append(self.load_variant(zone, path, path.stat().st_mtime_ns))
            except (OSError, ValueError, ET.ParseError):
                continue
        if len(maps) == 1:
            result = maps[0]
        else:
            shared = list(maps[0]["exits"]) if maps else []
            for variant in maps[1:]:
                shared = [exit for exit in shared if any(
                    exit["id"] == other["id"] and math.dist(exit["pos"], other["pos"]) <= .5
                    for other in variant["exits"])]
            result = {"zone": zone, "name": self.zone_names.get(zone, zone), "nodes": [], "edges": [],
                      "joins": [], "exits": [{k: v for k, v in entry.items() if k != "approach"}
                                             for entry in shared],
                      "bounds": maps[0]["bounds"] if maps else []}
        custom = self.custom_exits.get(zone) if self.custom_exits else None
        return {**result, "variant_count": len(maps), "exits": [*result["exits"], *(custom or [])]}

    def mark_exit(self, zone, position):
        exits = self.load(zone)["exits"]
        for entry in exits:
            if math.dist(entry["pos"], position) <= 5:
                return entry
        entry = {"id": "custom-" + uuid4().hex[:12], "pos": position, "dungeon": False, "custom": True}
        self.custom_exits.put(zone, [*(self.custom_exits.get(zone) or []), entry])
        return entry

    @lru_cache(maxsize=64)
    def load_variant(self, zone, path, mtime):
        cluster = ET.parse(path).getroot()
        nodes, edges, exits, ends = [], set(), [], []
        bounds = [pair(cluster.get(key)) for key in ("minimapBoundsMin", "minimapBoundsMax")
                  if cluster.get(key)]
        for instance in cluster.findall("templateinstance"):
            ref = instance.get("ref")
            active = {layer.get("id") for layer in instance.findall("activelayer")}
            candidates = []
            for template_path in self.templates.get(ref, []):
                template = ET.parse(template_path).getroot()
                known = {layer.get("id") for layer in template.iter("layer")}
                known.update(member.get("layerId") for member in template.iter("criticalscenemember"))
                candidates.append((len(active & known), template_path.parent.name == "RED", template))
            if not candidates:
                continue
            template = max(candidates, key=lambda row: row[:2])[2]
            offset_x, offset_z = pair(instance.get("pos", "0 0 0"))
            angle = math.radians(float(instance.get("rot", "0")))
            cosine, sine = math.cos(angle), math.sin(angle)

            def transform(point):
                x, z = point
                return (offset_x + cosine * x + sine * z, offset_z - sine * x + cosine * z)

            parents = {child: parent for parent in template.iter() for child in parent}
            for roads in template.iter("roads"):
                parent = parents.get(roads)
                while parent is not None and parent.tag != "layer":
                    parent = parents.get(parent)
                if parent is not None and parent.get("id") not in active:
                    continue
                start = len(nodes)
                points = [transform(pair(point)) for point in roads.get("nodes", "").split(";") if point.strip()]
                nodes.extend(points)
                degree = [0] * len(points)
                for link in roads.get("links", "").split(";"):
                    if link.strip():
                        a, b = map(int, link.split())
                        if 0 <= a < len(points) and 0 <= b < len(points) and a != b:
                            edges.add(tuple(sorted((start + a, start + b))))
                            degree[a] += 1
                            degree[b] += 1
                ends.extend(start + i for i, count in enumerate(degree) if count == 1)
            for member in template.iter("criticalscenemember"):
                if member.get("layerId") and member.get("layerId") not in active:
                    continue
                for tile in member.findall("tile"):
                    details = tile.find("exit")
                    if details is not None and details.get("kind") == "Cluster" and tile.get("pos"):
                        exits.append({"pos": transform(pair(tile.get("pos"))),
                                      "dungeon": details.get("staticdungeonentrance", "NoStaticDungeonExit")
                                      != "NoStaticDungeonExit",
                                      "id": f'{instance.get("id")}/{member.get("id")}'})
        # Join nearby endpoints where separately authored road pieces meet.
        joins = set()
        bins = defaultdict(list)
        tolerance = 3
        for i in ends:
            x, z = (math.floor(value / tolerance) for value in nodes[i])
            for dx in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for j in bins[x + dx, z + dz]:
                        edge = (j, i)
                        if edge not in edges and math.dist(nodes[i], nodes[j]) <= tolerance:
                            joins.add(edge)
            bins[x, z].append(i)
        for entry in exits:
            if not edges:
                break
            point = entry["pos"]
            candidates = ((project_on_edge(point, nodes[a], nodes[b]), (a, b))
                          for a, b in edges)
            anchor, edge = min(candidates, key=lambda item: (math.dist(point, item[0]), item[1]))
            # A dungeon entrance can be farther from the main road than a zone exit.
            # These links are visual estimates and are excluded from road distance.
            limit = 120 if entry["dungeon"] else 85
            if math.dist(point, anchor) <= limit:
                entry["approach"] = {"point": anchor, "edge": edge}
        return {"zone": zone, "name": self.zone_names.get(zone, path.name.removesuffix(".cluster.xml")), "nodes": nodes,
                "edges": sorted(edges), "joins": sorted(joins), "exits": exits, "bounds": bounds}

    def route(self, zone, source, destination):
        data = self.load(zone)
        exits = {entry["id"]: entry for entry in data["exits"]}
        if source not in exits or destination not in exits:
            raise ValueError("Выберите два выхода на карте")
        return self._route(data, exits[source], exits[destination])

    def route_from_position(self, zone, position, destination):
        data = self.load(zone)
        exit = next((entry for entry in data["exits"] if entry["id"] == destination), None)
        if exit is None or "approach" not in exit:
            raise ValueError("Выберите выход, у которого есть подход от дороги")
        if self.trails:
            data = self.with_walked_paths(data, self.trails.for_zone(zone))
        nodes = data["nodes"]
        neighbors = defaultdict(list)
        for a, b in data["edges"] + data["joins"]:
            neighbors[a].append(b)
            neighbors[b].append(a)
        reachable = set(exit["approach"]["edge"])
        pending = list(reachable)
        while pending:
            for adjacent in neighbors[pending.pop()]:
                if adjacent not in reachable:
                    reachable.add(adjacent)
                    pending.append(adjacent)
        candidates = ((project_on_edge(position, nodes[a], nodes[b]), (a, b))
                      for a, b in data["edges"] if a in reachable)
        anchor, edge = min(candidates, key=lambda item: (math.dist(position, item[0]), item[1]))
        return self._route(data, {"pos": position, "approach": {"point": anchor, "edge": edge}}, exit)

    def with_walked_paths(self, data, walked):
        if not walked:
            return data
        nodes = list(data["nodes"])
        edges = list(data["edges"])
        visited = {}
        for before, after in walked:
            for point in (tuple(before), tuple(after)):
                if point not in visited:
                    visited[point] = len(nodes)
                    nodes.append(point)
            a, b = visited[tuple(before)], visited[tuple(after)]
            if a != b:
                edges.append((a, b))
        joins = list(data["joins"])
        for point, index in visited.items():
            candidates = ((project_on_edge(point, nodes[a], nodes[b]), a, b) for a, b in data["edges"])
            anchor, a, b = min(candidates, key=lambda row: math.dist(point, row[0]))
            if math.dist(point, anchor) <= 1.5:
                anchor_index = len(nodes)
                nodes.append(anchor)
                joins.extend(((index, anchor_index), (anchor_index, a), (anchor_index, b)))
        return {**data, "nodes": nodes, "edges": edges, "joins": joins}

    def _route(self, data, source, destination):
        nodes = list(data["nodes"])
        graph = defaultdict(list)

        def connect(a, b):
            distance = math.dist(nodes[a], nodes[b])
            graph[a].append((b, distance))
            graph[b].append((a, distance))

        for a, b in data["edges"] + data["joins"]:
            connect(a, b)
        if not graph:
            raise ValueError("В этой зоне нет дорожного графа")
        entries = [source, destination]
        if any("approach" not in entry for entry in entries):
            raise ValueError("Один из выходов слишком далеко от дорожного графа")
        start, finish = len(nodes), len(nodes) + 1
        for index, entry in zip((start, finish), entries):
            nodes.append(entry["approach"]["point"])
            for endpoint in entry["approach"]["edge"]:
                connect(index, endpoint)
        if entries[0]["approach"]["edge"] == entries[1]["approach"]["edge"]:
            connect(start, finish)
        endpoints = [entry["pos"] for entry in entries]
        queue = [(0, start)]
        best = {start: 0}
        previous = {}
        while queue:
            distance, current = heapq.heappop(queue)
            if distance != best[current]:
                continue
            if current == finish:
                path = [finish]
                while path[-1] != start:
                    path.append(previous[path[-1]])
                points = [nodes[i] for i in reversed(path)]
                return {"points": points, "approaches": [[endpoints[0], points[0]],
                        [points[-1], endpoints[1]]], "distance": round(distance)}
            for neighbor, cost in graph[current]:
                candidate = distance + cost
                if candidate < best.get(neighbor, math.inf):
                    best[neighbor] = candidate
                    previous[neighbor] = current
                    heapq.heappush(queue, (candidate, neighbor))
        raise ValueError("В дампе нет связного дорожного маршрута между этими выходами")
