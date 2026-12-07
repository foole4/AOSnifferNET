import heapq
import math
from collections import defaultdict
from functools import lru_cache
from xml.etree import ElementTree as ET


def pair(text):
    values = list(map(float, text.split()))
    return values[0], values[-1]


class MapCatalog:
    def __init__(self, root):
        self.clusters = defaultdict(list)
        self.templates = defaultdict(list)
        for path in sorted((root / "cluster").glob("*.cluster.xml")):
            name = path.name.removesuffix(".cluster.xml")
            self.clusters[name.split("_", 1)[0]].append(path)
        for path in sorted((root / "templates").rglob("*.template.xml")):
            self.templates[path.name.removesuffix(".template.xml")].append(path)

    @lru_cache(maxsize=32)
    def load(self, zone):
        variants = self.clusters.get(zone, [])
        if not variants:
            raise ValueError(f"Зона {zone} отсутствует в дампе")
        if len(variants) > 1:
            raise ValueError(f"Для зоны {zone} несколько вариантов карты")
        path = variants[0]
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
        return {"zone": zone, "name": path.name.removesuffix(".cluster.xml"), "nodes": nodes,
                "edges": sorted(edges), "joins": sorted(joins), "exits": exits, "bounds": bounds}

    def route(self, zone, source, destination):
        data = self.load(zone)
        nodes = data["nodes"]
        graph = defaultdict(list)
        for a, b in data["edges"] + data["joins"]:
            distance = math.dist(nodes[a], nodes[b])
            graph[a].append((b, distance))
            graph[b].append((a, distance))
        if not graph:
            raise ValueError("В этой зоне нет дорожного графа")
        exits = {entry["id"]: entry["pos"] for entry in data["exits"]}
        if source not in exits or destination not in exits:
            raise ValueError("Выберите два выхода на карте")
        endpoints = [exits[source], exits[destination]]
        start, finish = [min(graph, key=lambda i: math.dist(nodes[i], pos)) for pos in endpoints]
        if any(math.dist(nodes[i], pos) > 85 for i, pos in zip((start, finish), endpoints)):
            raise ValueError("Один из выходов слишком далеко от дорожного графа")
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
