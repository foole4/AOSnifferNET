import math
import logging
from bisect import bisect_right
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from statistics import median
import threading
import time

from calibration import fit_profile
from maps import project_on_edge

ROAD_TOLERANCE = 5
ARRIVAL_RADIUS = 2
CURSOR_RADIUS = 40
DRIVE_RADIUS = 80
PROBE_HOLD = .35
PROBE_SETTLE = .30
PROBE_SETTLE_LIMIT = 2.5
STATIONARY_TOLERANCE = .10
REPLAN_INTERVAL = .75
RECOVERY_TIMEOUT = 10
PROBE_DISTANCE = .6
LOG_PATH = Path(__file__).with_name("navigation-test.log")


class TestStopped(Exception):
    pass


class RouteDeviation(Exception):
    pass


class ZoneChanged(TestStopped):
    pass


def calibration_axes(x_positive, x_negative, y_positive, y_negative):
    right = tuple((a - b) / 2 for a, b in zip(x_positive, x_negative))
    down = tuple((a - b) / 2 for a, b in zip(y_positive, y_negative))
    bias_x = tuple((a + b) / 2 for a, b in zip(x_positive, x_negative))
    bias_y = tuple((a + b) / 2 for a, b in zip(y_positive, y_negative))
    right_length, down_length = math.hypot(*right), math.hypot(*down)
    determinant = right[0] * down[1] - right[1] * down[0]
    if min(right_length, down_length) < PROBE_DISTANCE or abs(determinant) < .35 * right_length * down_length:
        raise TestStopped("Калибровка: движение слабое или направления совпали. Выберите открытое место.")
    disagreement = math.dist(bias_x, bias_y)
    if disagreement > max(.75, .35 * (right_length + down_length)):
        raise TestStopped(f"Калибровка: четыре пробы не согласуются (расхождение {disagreement:.2f} ед.).")
    bias = tuple((a + b) / 2 for a, b in zip(bias_x, bias_y))
    axes = right, down, determinant
    center = invert_axes(axes, (-bias[0], -bias[1]))
    return axes, center, disagreement


def invert_axes(axes, displacement):
    right, down, determinant = axes
    x, y = displacement
    return ((x * down[1] - y * down[0]) / determinant,
            (y * right[0] - x * right[1]) / determinant)


def profile_controls(profile):
    sx = -profile["sx"] if profile["flip_x"] else profile["sx"]
    sy = -profile["sy"] if profile["flip_y"] else profile["sy"]
    angle = math.radians(profile["angle_z"])
    sine, cosine = math.sin(angle), math.cos(angle)
    direct = ((sx*cosine + profile["shear"]*sine, -sy*sine),
              (-sx*sine + profile["shear"]*cosine, -sy*cosine), -sx*sy)
    right = invert_axes(direct, (CURSOR_RADIUS, 0))
    down = invert_axes(direct, (0, CURSOR_RADIUS))
    return (right, down, right[0]*down[1] - right[1]*down[0]), (profile["x"]/CURSOR_RADIUS, profile["y"]/CURSOR_RADIUS)


def projection_vector(projection, displacement):
    x, y = invert_axes(projection["axes"], displacement)
    angle = projection.get("view_angle", 0.)
    scale = projection["radius"] * projection.get("view_scale", 1.)
    return ((x * math.cos(angle) - y * math.sin(angle)) * scale,
            (x * math.sin(angle) + y * math.cos(angle)) * scale)


def cursor_direction(axes, center, position, waypoint, correction=0):
    x, y = (b - a for a, b in zip(position, waypoint))
    cosine, sine = math.cos(correction), math.sin(correction)
    direction = invert_axes(axes, (x * cosine - y * sine, x * sine + y * cosine))
    scale = DRIVE_RADIUS / math.hypot(*direction)
    return tuple(round(value * scale + shift * CURSOR_RADIUS)
                 for value, shift in zip(direction, center))


def correct_heading(correction, before, after, target, gain=.6, max_step=math.pi / 8):
    dx, dy = (b - a for a, b in zip(before, after))
    if math.hypot(dx, dy) < .5 or math.dist(after, target) <= ARRIVAL_RADIUS:
        return correction
    x, y = (b - a for a, b in zip(before, target))
    error = math.atan2(dx * y - dy * x, dx * x + dy * y)
    step = max(-max_step, min(max_step, gain * error))
    return math.remainder(correction + step, 2 * math.pi)


class RouteFollower:
    def __init__(self, route):
        self.points = [route["approaches"][0][0], *route["points"], route["approaches"][1][-1]]
        self.index = 1

    @property
    def approaching_exit(self):
        return self.index == len(self.points) - 1

    def remaining(self, position):
        tail = self.points[self.index:]
        return math.dist(position, tail[0]) + sum(math.dist(a, b) for a, b in zip(tail, tail[1:]))

    def waypoint(self, position):
        while self.index < len(self.points):
            previous, target = self.points[self.index - 1:self.index + 1]
            distance = math.dist(position, target)
            if self.index == 1 and len(self.points) > 3:
                distance = math.dist(position, project_on_edge(position, target, self.points[2]))
                if distance <= ROAD_TOLERANCE:
                    self.index += 1
                    continue
            if distance > ARRIVAL_RADIUS:
                distance_to_segment = math.dist(position, project_on_edge(position, previous, target))
                on_road = 1 < self.index < len(self.points) - 1
                if on_road and distance_to_segment > ROAD_TOLERANCE:
                    raise RouteDeviation(f"Отклонение от дороги {distance_to_segment:.1f} ед.")
                return target
            self.index += 1
        return None


class RecordedFollower:
    def __init__(self, route):
        self.points = route["points"]
        self.width = route["width"]
        self.segment_widths = route.get("segment_widths") or [self.width] * (len(self.points) - 1)
        self.distances = [0.]
        for a, b in zip(self.points, self.points[1:]):
            self.distances.append(self.distances[-1] + math.dist(a, b))
        self.progress = 0.
        self.last_position = None
        self.index = 0

    def point_at(self, distance):
        index = bisect_right(self.distances, distance) - 1
        if index >= len(self.points) - 1:
            return self.points[-1]
        fraction = (distance - self.distances[index]) / (self.distances[index + 1] - self.distances[index])
        a, b = self.points[index:index + 2]
        return tuple(x + (y - x) * fraction for x, y in zip(a, b))

    def remaining(self, position):
        return self.distances[-1] - self.progress + math.dist(position, self.point_at(self.progress))

    def waypoint(self, position):
        length = self.distances[-1]
        moved = math.dist(self.last_position, position) if self.last_position is not None else 0.
        self.last_position = position
        # Match local progress only. A nearby bend or crossing farther down
        # the same recording must not pull the character off this section.
        high = min(length, self.progress + max(3., moved * 2 + 1))
        index = bisect_right(self.distances, self.progress) - 1
        closest = math.dist(position, self.point_at(self.progress))
        best_progress = self.progress
        for segment in range(index, len(self.points) - 1):
            lo = max(self.progress, self.distances[segment])
            if lo >= high:
                break
            hi = min(high, self.distances[segment + 1])
            a, b = self.point_at(lo), self.point_at(hi)
            projected = project_on_edge(position, a, b)
            offset = math.dist(position, projected)
            if offset < closest:
                closest = offset
                best_progress = lo + math.dist(a, projected)
        self.progress = best_progress
        self.index = min(bisect_right(self.distances, self.progress), len(self.points) - 1)
        width = self.segment_widths[self.index - 1] if self.index else self.width
        if length - self.progress <= 4 and math.dist(position, self.points[-1]) <= 1.5:
            return None
        if closest > max(14., width * 2):
            raise TestStopped("Персонаж слишком далеко от записанной дороги. Подойдите к ней и нажмите F2.")
        excess = max(0., closest - width / 2)
        lookahead = min(19., 6 + .4 * width + excess)
        return self.point_at(min(length, self.progress + lookahead))


class NavigationTest:
    def __init__(self, catalog, capture, hold=False, manual=False, combined=False, recordings=None,
                 atlas=None, profiles=None):
        self.catalog = catalog
        self.capture = capture
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.selection = None
        self.playback = None
        self.playing_route = None
        self.status = ("Ручной режим. F1 в игре — калибровка." if manual else
                       "Выберите один выход. F1 в игре — запуск/стоп.")
        self.route = None
        self.hold = hold
        self.manual = manual
        self.combined = combined
        self.recordings = recordings
        self.atlas = atlas
        self.profiles = profiles
        self.world_goal = ""
        self.world_running = False
        self.window_center = None
        self.calibration_enabled = profiles.get("__continuous__") is not False if profiles else True
        self.exit_pending = False
        self.route_key = "F2" if combined else "F1"
        self.manual_pending = False
        if combined:
            self.status = "F1 — ручная калибровка. F2 — движение к выбранному выходу."
        self.projection = None
        self.cursor = None
        self.view_samples = deque(maxlen=12)
        self.last_view_fit = 0.
        self.manual_click = None
        self.manual_button = False
        self.manual_target = None
        self.manual_zone = None
        self.manual_requested = False
        self.next_manual_claim = 0.
        self.manual_center = None
        self.manual_samples = deque(maxlen=12)
        self.log = logging.Logger("road-radar.navigation")
        self.log.addHandler(logging.NullHandler())

    def select(self, zone, destination):
        state = self.capture.snapshot()
        if zone != state["zone"]:
            raise ValueError("Зона изменилась, выберите выход заново")
        with self.lock:
            self.selection = None
            self.route = None
            self.status = "Выберите один выход."
        route = None
        if destination:
            if state["pos"] is None:
                raise ValueError("Ожидаем позицию персонажа")
            route = self.catalog.route_from_position(zone, state["pos"], destination)
        with self.lock:
            self.selection = (zone, destination) if destination else None
            self.route = route
            self.status = (f"Цель выбрана. Вернитесь в игру и нажмите {self.route_key}."
                           if route else "Выберите один выход.")
        return route

    def select_recorded(self, zone, source, destination, width, update_width=True):
        if zone != self.capture.snapshot()["zone"]:
            raise ValueError("Зона изменилась, выберите выходы заново.")
        if type(width) not in (int, float) or not 2 <= width <= 30:
            raise ValueError("Ширина коридора от 2 до 30 игровых единиц.")
        selection = None
        if source and destination and source != destination:
            exits = {entry["id"] for entry in self.catalog.load(zone)["exits"]}
            if source not in exits or destination not in exits:
                raise ValueError("Выберите два выхода текущей зоны.")
            selection = (zone, source, destination, width)
            saved, _, _ = self.recordings.snapshot(selection)
            if saved and not update_width:
                selection = (zone, source, destination, saved["width"])
            self.recordings.select(selection)
        elif self.recordings.snapshot(None)[1]:
            raise ValueError("Сначала завершите запись клавишей F4.")
        with self.lock:
            self.selection = selection
        return self.recordings.snapshot(selection)[0]

    def select_playback(self, zone, goal):
        if zone != self.capture.snapshot()["zone"]:
            raise ValueError("Зона изменилась, выберите цель заново.")
        if goal and goal not in {entry["id"] for entry in self.catalog.load(zone)["exits"]}:
            raise ValueError("Выберите выход текущей зоны.")
        with self.lock:
            self.world_goal = ""
            previous = self.playback
            self.playback = (zone, goal) if goal else None
            if self.playback != previous:
                self.playing_route = None

    def select_world(self, goal):
        learned = {link["to_zone"] for link in self.atlas.transitions.values()}
        if goal and goal not in self.catalog.zone_names and goal not in self.catalog.clusters and goal not in learned:
            raise ValueError("Выберите зону из списка мира.")
        with self.lock:
            if self.world_goal != goal:
                self.world_goal = goal
                self.playback = None
                self.playing_route = None

    def world_snapshot(self):
        state = self.capture.snapshot()
        with self.lock:
            goal, status, running = self.world_goal, self.status, self.world_running
        result = {"current": state["zone"], "goal": goal, "status": status,
                  "running": running, "itinerary": []}
        if goal:
            try:
                result["itinerary"] = self.atlas.plan(state["zone"], state["pos"], goal)
            except ValueError as error:
                result["error"] = str(error)
        return result

    def edit_road(self, zone, source, target, data):
        with self.lock:
            if self.playing_route or self.world_running:
                raise ValueError("Остановите воспроизведение перед редактированием.")
            self.recordings.edit(zone, source, target, width=data.get("width"), name=data.get("name"),
                                 delete=data.get("delete") is True)
            if self.selection and self.recordings.key(self.selection) == self.recordings.key((zone, source, target)):
                if data.get("delete") is True:
                    self.selection = None
                else:
                    self.selection = (*self.selection[:3], data["width"])

    def area_projection(self, zone):
        saved = self.projection if self.projection and self.projection["zone"] == zone else (
            self.profiles.get(zone) if self.profiles else None)
        if not saved:
            return None
        restored = {"zone": zone, **saved, "origin": self.window_center or saved.get("origin")}
        if "offset" in saved and self.window_center:
            restored["origin"] = [a + b for a, b in zip(self.window_center, saved["offset"])]
        return restored

    def toggle_recording(self, movement):
        movement.claim_game()
        with self.lock:
            selection = self.selection
        state = self.capture.snapshot()
        if not selection or state["zone"] != selection[0] or state["pos"] is None:
            raise ValueError("Выберите пару выходов текущей зоны.")
        exits = {entry["id"]: entry for entry in self.catalog.load(selection[0])["exits"]}
        self.recordings.toggle(selection, state["pos"], exits)

    def mark_exit(self, movement):
        movement.claim_game()
        state = self.capture.snapshot()
        if not state["zone"] or state["pos"] is None or time.time() - (state["updated"] or 0) > 10:
            raise TestStopped("Ожидаем свежую позицию. Сделайте шаг у выхода и нажмите F5.")
        entry = self.catalog.mark_exit(state["zone"], state["pos"])
        with self.capture.lock:
            if self.capture.state["zone"] == state["zone"]:
                self.capture.state["marked_exit"] = entry
        self.report("Выход отмечен. Пройдите через него, чтобы запомнить соседнюю зону.")

    def set_calibration_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("Некорректная настройка калибровки.")
        if self.profiles:
            self.profiles.put("__continuous__", enabled)
        self.calibration_enabled = enabled

    def snapshot(self, zone):
        if self.recordings is not None:
            return self.recorded_snapshot(zone)
        with self.lock:
            if not self.manual and not self.combined and (not self.selection or self.selection[0] != zone):
                return {"route": None, "status": self.status, "destination": ""}
            current_goal = self.selection and self.selection[0] == zone
            return {"route": self.route if current_goal else None, "status": self.status,
                    "key": self.route_key,
                    "destination": self.selection[1] if current_goal else "",
                    "projection": self.projection if self.projection and self.projection["zone"] == zone else None,
                    "cursor": self.cursor}

    def recorded_snapshot(self, zone):
        with self.lock:
            selection = self.selection if self.selection and self.selection[0] == zone else None
            goal = self.playback[1] if self.playback and self.playback[0] == zone else ""
            world_goal = self.world_goal
            projection = self.area_projection(zone)
            playing, status, cursor = self.playing_route, self.status, self.cursor
        route, recording, record_status = self.recordings.snapshot(selection)
        player = self.capture.snapshot()
        if world_goal and not goal and not recording and player["zone"] == zone:
            try:
                itinerary = self.atlas.plan(zone, player["pos"], world_goal)
                goal = itinerary[0]["exit"] if itinerary else ""
            except ValueError:
                pass
        if goal and not recording:
            route = playing or (self.recordings.plan(zone, player["pos"], goal)
                                if player["zone"] == zone and player["pos"] is not None else None)
        return {"recorded": True, "route": route, "recording": recording, "record_status": record_status,
                "roads_revision": self.recordings.revision,
                "calibration_enabled": self.calibration_enabled,
                "map_revision": (self.catalog.custom_exits.revision if getattr(self.catalog, "custom_exits", None) else 0,
                                 self.atlas.transitions.revision if self.atlas else 0),
                "status": status, "key": "F2", "goal": goal, "playing": bool(goal and playing),
                "source": selection[1] if selection else "", "destination": selection[2] if selection else "",
                "width": selection[3] if selection else None, "projection": projection, "cursor": cursor}

    def report(self, message, route=None):
        with self.lock:
            self.status = message
            if route is not None:
                self.route = route
        print(f"[test] {message}", flush=True)
        self.log.info("%s", message)

    def telemetry(self, selection, movement, latest=2):
        key = movement.hotkey_pressed()
        if self.combined and key == 1:
            self.manual_pending = True
        if self.recordings is not None and key == 5:
            self.exit_pending = True
        if self.stopped.is_set() or key:
            raise TestStopped("Остановлено.")
        movement.require_focus()
        with self.lock:
            current = self.playback if self.recordings is not None else self.selection
            if selection != current:
                raise TestStopped(f"Выбран другой выход. Нажмите {self.route_key} для нового запуска.")
        state = self.capture.snapshot()
        if state["zone"] != selection[0]:
            raise ZoneChanged("Зона сменилась. Выберите выход на новой карте.")
        if state["pos"] is None or not state["updated"] or time.time() - state["updated"] > latest:
            self.log.info("telemetry stale: pos=%s updated=%s now=%.3f max_age=%.2f",
                          state["pos"], state["updated"], time.time(), latest)
            raise TestStopped("Нет свежих координат. Пройдите немного вручную и запустите снова.")
        return state

    def refine_view(self, state, cursor):
        projection = self.projection
        target = state.get("target")
        if (not self.calibration_enabled or not projection or projection["zone"] != state["zone"]
                or not target or not projection.get("origin")):
            return
        displacement = tuple(t - p for p, t in zip(state["pos"], target))
        origin = projection["origin"]
        if "profile" in projection:
            settings = projection["profile"]
            axes, _ = profile_controls(settings)
            origin = origin[0] + settings["x"], origin[1] + settings["y"]
            radius = CURSOR_RADIUS
        else:
            axes, radius = projection["axes"], projection["radius"]
        dx, dy = invert_axes(axes, displacement)
        expected_x, expected_y = dx * radius, dy * radius
        actual_x, actual_y = (b - a for a, b in zip(origin, cursor))
        predicted = math.hypot(expected_x, expected_y)
        actual = math.hypot(actual_x, actual_y)
        if not (20 <= predicted <= 260 and 20 <= actual <= 260):
            return
        scale = actual / predicted
        angle = math.atan2(expected_x * actual_y - expected_y * actual_x,
                           expected_x * actual_x + expected_y * actual_y)
        if not (.65 <= scale <= 1.45 and abs(angle) <= math.radians(25)):
            return
        self.view_samples.append((scale, angle, expected_x / predicted, expected_y / predicted))
        now = time.monotonic()
        if len(self.view_samples) < 6 or now - self.last_view_fit < 2:
            return
        if not any(abs(x * v - y * u) > .5 for _, _, x, y in self.view_samples
                   for _, _, u, v in self.view_samples):
            return
        new_scale = median(item[0] for item in self.view_samples)
        new_angle = median(item[1] for item in self.view_samples)
        if (median(abs(item[0] - new_scale) for item in self.view_samples) > .12
                or median(abs(item[1] - new_angle) for item in self.view_samples) > math.radians(7)):
            return
        with self.lock:
            self.projection = {**projection,
                               "view_scale": .8 * projection.get("view_scale", 1.) + .2 * new_scale,
                               "view_angle": .8 * projection.get("view_angle", 0.) + .2 * new_angle}
        self.last_view_fit = now
        if self.profiles:
            try:
                self.profiles.put(state["zone"], {key: value for key, value in self.projection.items()
                                                 if key not in ("zone", "origin")})
            except OSError as error:
                self.log.warning("Could not save refined profile: %s", error)
        self.log.info("overlay refinement: scale=%.3f angle_deg=%.2f samples=%s",
                      self.projection["view_scale"], math.degrees(self.projection["view_angle"]),
                      len(self.view_samples))

    def start_manual_calibration(self, movement):
        state = self.capture.snapshot()
        if not state["zone"] or state["pos"] is None:
            raise TestStopped("Войдите в зону, затем нажмите F1 для калибровки.")
        movement.claim_game()
        self.prepare_manual_zone(state, movement)
        self.manual_requested = True
        self.report("Кликайте ПКМ в разные стороны. Нужно не менее 5 точек.")

    def prepare_manual_zone(self, state, movement):
        self.manual_center = movement.client_center()
        self.window_center = self.manual_center
        self.manual_zone = state["zone"]
        self.manual_samples.clear()
        self.manual_click = None
        self.manual_target = state.get("target")
        self.manual_button = False

    def observe_manual(self, movement):
        state = self.capture.snapshot()
        if self.manual_zone and self.manual_zone != state["zone"]:
            self.manual_zone = None
            self.manual_requested = False
        if not self.calibration_enabled and not self.manual_requested:
            self.manual_click = None
            self.manual_button = False
            return
        if (not self.manual_requested and self.profiles and self.profiles.get(state["zone"])
                and (self.manual_zone != state["zone"] or not movement.has_focus())
                and time.monotonic() >= self.next_manual_claim):
            self.next_manual_claim = time.monotonic() + .5
            try:
                movement.claim_game(require_released=False)
                self.prepare_manual_zone(state, movement)
            except TestStopped:
                pass
        if not self.manual_zone or not movement.has_focus():
            self.manual_click = None
            self.manual_button = False
            return
        cursor = movement.manual_cursor()
        if cursor and not self.manual_button:
            self.manual_click = (time.time(), cursor, self.manual_target, state["zone"])
        self.manual_button = cursor is not None
        self.manual_target = state.get("target")
        if self.manual_click:
            clicked, cursor, old_target, zone = self.manual_click
            updated = state.get("updated") or 0
            if zone != state["zone"] or time.time() - clicked > .30:
                self.manual_click = None
            elif (clicked - .032 <= updated <= clicked + .25 and state.get("target")
                  and state["target"] != old_target and state["pos"] is not None):
                self.manual_click = None
                self.add_manual_sample(state, cursor)

    def add_manual_sample(self, state, cursor):
        delta = tuple(t - p for p, t in zip(state["pos"], state["target"]))
        if math.hypot(*delta) < 1:
            return
        self.manual_samples.append((*delta, *cursor))
        count = len(self.manual_samples)
        if count < 5:
            self.report(f"Ручная калибровка: {count}/5. Кликайте в разные стороны.")
            return
        try:
            settings, error = fit_profile(self.manual_samples, self.manual_center)
        except ValueError:
            self.report("Калибровка: нужны согласованные клики в разных направлениях.")
            return
        with self.lock:
            self.projection = {"zone": self.manual_zone, "profile": settings, "origin": self.manual_center}
        if self.profiles:
            try:
                self.profiles.put(self.manual_zone, {"profile": settings})
            except OSError as error:
                self.report(f"Калибровка применена, но профиль не записан: {error}")
                return
        self.manual_requested = False
        self.report(f"Ручная калибровка: {count} точек, ошибка {error:.0f} px. F1 — новый замер.")

    def pulse(self, selection, movement, offset, *, distance=PROBE_DISTANCE,
              settle=.12, latest=10, label="calibration", wait_until_still=False, hold=False):
        start = self.telemetry(selection, movement, latest=latest)
        end = start
        view_sample = None
        began = time.monotonic()
        samples = [(start["updated"], start["pos"])]
        self.log.info("%s pulse requested: offset_px=%s start=%s distance_limit=%.2f",
                      label, offset, start["pos"], distance)

        def read_sample():
            nonlocal view_sample
            state = self.telemetry(selection, movement, latest=latest)
            sample = (state["updated"], state["pos"])
            if sample != samples[-1]:
                samples.append(sample)
            if (view_sample is None and state["updated"] > start["updated"]
                    and state["updated"] >= issued and state.get("target")
                    and state["target"] != start.get("target")):
                view_sample = state
            return state

        try:
            issued = time.time()
            movement.steer(*offset)
            cursor = movement.cursor
            pressed = time.monotonic()
            with self.lock:
                self.cursor = movement.cursor
            self.log.info("%s RMB %s: cursor_screen_px=%s", label,
                          "hold" if hold else "down", movement.cursor)
            deadline = pressed + PROBE_HOLD
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    self.stopped.wait(min(.025, remaining))
                    end = read_sample()
                    if math.dist(start["pos"], end["pos"]) >= distance:
                        break
            finally:
                if not hold:
                    movement.release()
                    self.log.info("%s RMB up: held_ms=%.0f", label, 1000 * (time.monotonic() - pressed))
            if wait_until_still:
                end = self.wait_for_still(read_sample, end, label)
            else:
                deadline = time.monotonic() + settle
                while (remaining := deadline - time.monotonic()) > 0:
                    self.stopped.wait(min(.025, remaining))
                    end = read_sample()
        finally:
            self.log.info("%s pulse result: end=%s displacement=%.3f elapsed_ms=%.0f "
                          "samples_(unix_time,pos)=%s",
                          label, end["pos"], math.dist(start["pos"], end["pos"]),
                          1000 * (time.monotonic() - began), samples)
        if view_sample and cursor and label.startswith("route"):
            self.refine_view(view_sample, cursor)
        return start["pos"], end["pos"]

    def wait_for_still(self, read_sample, end, label):
        began = last_motion = time.monotonic()
        anchor = end["pos"]
        while time.monotonic() - began < PROBE_SETTLE_LIMIT:
            self.stopped.wait(.025)
            end = read_sample()
            now = time.monotonic()
            if math.dist(anchor, end["pos"]) > STATIONARY_TOLERANCE:
                anchor = end["pos"]
                last_motion = now
            if now - last_motion >= PROBE_SETTLE:
                self.log.info("%s position stable: pos=%s settle_ms=%.0f",
                              label, end["pos"], 1000 * (now - began))
                return end
        self.log.info("%s position did not settle: pos=%s settle_limit=%.1f",
                      label, end["pos"], PROBE_SETTLE_LIMIT)
        raise TestStopped("Калибровка: координаты не стабилизировались за 2,5 с. "
                          f"Дождитесь остановки и нажмите {self.route_key}.")

    def probe_axis(self, selection, movement, offset, axis):
        displacements = []
        for sign in (1, -1):
            before, after = self.pulse(selection, movement, tuple(sign * value for value in offset),
                                       label=f"calibration {axis}{sign:+d}", wait_until_still=True)
            length = math.dist(before, after)
            delta = tuple(b - a for a, b in zip(before, after))
            self.log.info("calibration %s%+d: delta=%s length=%.3f", axis, sign, delta, length)
            displacements.append(delta)
        return displacements

    def drive(self, movement):
        if self.manual:
            raise TestStopped("Управление персонажем доступно в start_test.bat.")
        with self.lock:
            world_goal = self.world_goal
        if world_goal:
            self.drive_world(movement, world_goal)
            return
        with self.lock:
            selection = self.playback if self.recordings is not None else self.selection
            if self.recordings is None:
                self.projection = None
            self.cursor = None
        self.view_samples.clear()
        self.last_view_fit = 0.
        self.log.info("%s start: selection=%s", self.route_key, selection)
        if not selection:
            raise TestStopped("Сначала выберите выход в браузере.")
        movement.claim_game()
        self.window_center = movement.client_center()
        state = self.telemetry(selection, movement, latest=10)
        zone = selection[0]
        if self.recordings is not None:
            if self.recordings.snapshot(None)[1]:
                raise TestStopped("Сначала завершите запись клавишей F4.")
            route = self.recordings.plan(zone, state["pos"], selection[1])
            if not route:
                raise TestStopped("К выбранному выходу пока нет записанной дороги.")
            if not route["in_corridor"]:
                raise TestStopped("Подойдите к записанной дороге по пунктиру на карте, затем нажмите F2.")
            axes, center = self.area_controls(selection, movement, automatic=False)
            self.play_recorded(selection, movement, state, route, axes, center)
            return
        destination = selection[1]
        route = self.catalog.route_from_position(zone, state["pos"], destination)
        self.log.info("route before probes: zone=%s exit=%s route=%s", zone, destination, route)
        if math.dist(state["pos"], route["approaches"][1][-1]) <= ARRIVAL_RADIUS:
            self.report("Персонаж уже у выбранного выхода.", route)
            return
        self.report("Калибровка ПКМ: короткие пробы вправо, влево, вниз и вверх.", route)
        self.wait_for_still(lambda: self.telemetry(selection, movement, latest=10),
                            self.telemetry(selection, movement, latest=10), "before calibration")
        x_probes = self.probe_axis(selection, movement, (CURSOR_RADIUS, 0), "X")
        y_probes = self.probe_axis(selection, movement, (0, CURSOR_RADIUS), "Y")
        axes, center, disagreement = calibration_axes(*x_probes, *y_probes)
        client_x, client_y = movement.client_center()
        self.log.info("calibration basis: X=%s Y=%s det=%.4f aim_center_offset_px=%s disagreement=%.3f",
                      *axes, tuple(value * CURSOR_RADIUS for value in center), disagreement)
        state = self.telemetry(selection, movement)
        with self.lock:
            if selection != self.selection:
                raise TestStopped("Цель сменилась во время калибровки.")
            self.projection = {
                "zone": zone, "axes": axes, "radius": CURSOR_RADIUS,
                "origin": [client_x + center[0] * CURSOR_RADIUS, client_y + center[1] * CURSOR_RADIUS],
            }
        route = self.catalog.route_from_position(zone, state["pos"], destination)
        self.follow_route(selection, movement, state, route, axes, center)

    def area_controls(self, selection, movement, automatic):
        zone = selection[0]
        if self.projection and self.projection["zone"] != zone:
            self.view_samples.clear()
            self.last_view_fit = 0.
        projection = self.area_projection(zone)
        if projection:
            with self.lock:
                self.projection = projection
        if projection and "profile" in projection:
            axes, center = profile_controls(projection["profile"])
            return axes, center
        if projection and "axes" in projection:
            return projection["axes"], tuple(value / CURSOR_RADIUS for value in projection["offset"])
        if not automatic:
            raise TestStopped("В этой зоне ещё нет профиля. Нажмите F1 и завершите калибровку.")
        self.report(f"Калибровка для зоны {zone}.")
        read = lambda: self.telemetry(selection, movement, latest=10)
        self.wait_for_still(read, read(), f"before calibration {zone}")
        x = self.probe_axis(selection, movement, (CURSOR_RADIUS, 0), "X")
        y = self.probe_axis(selection, movement, (0, CURSOR_RADIUS), "Y")
        axes, center, _ = calibration_axes(*x, *y)
        offset = [value * CURSOR_RADIUS for value in center]
        data = {"axes": axes, "offset": offset, "radius": CURSOR_RADIUS}
        self.profiles.put(zone, data)
        with self.lock:
            self.projection = {"zone": zone, **data,
                               "origin": [a + b for a, b in zip(self.window_center, offset)]}
        self.view_samples.clear()
        self.last_view_fit = 0.
        return axes, center

    def play_recorded(self, selection, movement, state, route, axes, center):
        with self.lock:
            if self.playback != selection:
                raise TestStopped("Цель изменилась. Нажмите F2 для нового запуска.")
            self.playing_route = route
        try:
            self.follow_route(selection, movement, state, route, axes, center)
        finally:
            movement.release()
            with self.lock:
                self.playing_route = None

    def drive_world(self, movement, goal):
        if self.recordings.snapshot(None)[1]:
            raise TestStopped("Сначала завершите запись клавишей F4.")
        movement.claim_game()
        self.window_center = movement.client_center()
        with self.lock:
            self.world_running = True
        selection = None
        try:
            while True:
                state = self.capture.snapshot()
                zone = state["zone"]
                itinerary = self.atlas.plan(zone, state["pos"], goal)
                if not itinerary:
                    self.report(f"Целевая зона достигнута: {self.catalog.zone_names.get(goal, goal)}.")
                    return
                leg = itinerary[0]
                selection = zone, leg["exit"]
                with self.lock:
                    if self.world_goal != goal:
                        raise TestStopped("Мировая цель изменилась. Нажмите F2.")
                    self.playback = selection
                self.telemetry(selection, movement, latest=10)
                axes, center = self.area_controls(selection, movement, automatic=True)
                state = self.telemetry(selection, movement, latest=10)
                route = self.recordings.plan(zone, state["pos"], leg["exit"])
                if not route or route["entry_offset"] > 18:
                    raise TestStopped("Подойдите к записанной дороге и нажмите F2.")
                if not route["in_corridor"]:
                    route = {**route, "points": [state["pos"], *route["points"]], "approaches": [],
                             "segment_widths": [route["width"], *route["segment_widths"]]}
                try:
                    self.play_recorded(selection, movement, state, route, axes, center)
                    self.cross_portal(movement, selection, leg, axes, center)
                except ZoneChanged:
                    movement.release()
                arrived = self.capture.snapshot()["zone"]
                if arrived != leg["to_zone"]:
                    raise TestStopped(f"Ожидалась зона {leg['to_zone']}, получена {arrived}. Проверьте переход.")
                self.report(f"Переход подтверждён: {self.catalog.zone_names.get(arrived, arrived)}.")
        finally:
            movement.release()
            with self.lock:
                self.world_running = False
                if self.playback == selection:
                    self.playback = None

    def cross_portal(self, movement, selection, leg, axes, center):
        self.report(f"Ожидаем переход в {self.catalog.zone_names.get(leg['to_zone'], leg['to_zone'])}.")
        goal = next((entry["pos"] for entry in self.catalog.load(selection[0])["exits"]
                     if entry["id"] == leg["exit"]), None)
        if goal is None:
            raise TestStopped("Этот выход отсутствует в текущей версии дампа.")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            state = self.telemetry(selection, movement, latest=10)
            distance = math.dist(state["pos"], goal)
            if distance > 22:
                raise TestStopped("Выход вне записанного подхода. Пройдите переход вручную и нажмите F2.")
            if distance <= .8:
                self.stopped.wait(.10)
            else:
                self.pulse(selection, movement, cursor_direction(axes, center, state["pos"], goal),
                           distance=max(.3, min(1., distance - .4)), latest=10, label="portal approach")
        raise TestStopped("Join не пришёл. Пройдите переход вручную и нажмите F2.")

    def follow_route(self, selection, movement, state, route, axes, center):
        zone = selection[0]
        recorded = self.recordings is not None
        follower = RecordedFollower(route) if recorded else RouteFollower(route)
        self.log.info("route after probes: waypoints=%s", follower.points)
        mode = "удержание ПКМ" if self.hold else "клики ПКМ"
        self.report(f"Калибровка завершена. Движение к выходу: {mode}. {self.route_key} — стоп.", route)
        deadline = time.monotonic() + 240
        previous_target = None
        previous_index = None
        wrong_steps = 0
        still_steps = 0
        correction = 0.
        hold = self.hold
        next_plan = time.monotonic() + REPLAN_INTERVAL
        plan_position = state["pos"]
        best_remaining = math.inf
        last_progress = time.monotonic()
        recover = None
        while time.monotonic() < deadline:
            state = self.telemetry(selection, movement)
            position = state["pos"]
            now = time.monotonic()
            self.log.info("route check: position=%s index=%s", position, follower.index)
            try:
                target = follower.waypoint(position)
            except RouteDeviation as error:
                recover = recover or str(error)
            if recorded and recover:
                raise TestStopped(recover + " Воспроизведение остановлено.")
            if not recorded and (recover or (not follower.approaching_exit and now >= next_plan
                           and math.dist(position, plan_position) >= 1 and target is not None)):
                if recover:
                    movement.release()
                    if hold:
                        hold = False
                        correction = 0.
                    self.report(f"{recover} Перестраиваем путь. Дальше — отдельные клики ПКМ.")
                # Once the final off-road approach has started, replanning from
                # the road would send the character backwards to its exit anchor.
                if not follower.approaching_exit:
                    route = self.catalog.route_from_position(zone, position, selection[1])
                    follower = RouteFollower(route)
                    with self.lock:
                        if selection == self.selection:
                            self.route = route
                    self.log.info("route replanned: reason=%s position=%s join=%s",
                                  recover or "position update", position, route["points"][0])
                next_plan = now + REPLAN_INTERVAL
                plan_position = position
                recover = None
                target = follower.waypoint(position)
            if target is None:
                movement.release()
                self.report("Достигли координат выхода.")
                return
            remaining = follower.remaining(position)
            if remaining + .5 < best_remaining:
                best_remaining, last_progress = remaining, now
            elif now - last_progress >= RECOVERY_TIMEOUT:
                raise TestStopped("Продвижения по маршруту нет 10 с.")
            if (recorded and follower.index != previous_index) or (not recorded and target != previous_target):
                self.report(f"Точка {follower.index}/{len(follower.points)-1}: "
                            f"({target[0]:.1f}, {target[1]:.1f}). {self.route_key} — стоп.")
                previous_target = target
                previous_index = follower.index
                wrong_steps = 0
            before, after = self.pulse(
                selection, movement, cursor_direction(axes, center, position, target, correction),
                distance=max(.3, min(1.5, math.dist(position, target) - .3)),
                settle=0 if hold else .12, latest=2,
                label=f"route point {follower.index}", hold=hold)
            direction = sum((b - a) * (goal - a) for a, b, goal in zip(before, after, target))
            if recorded:
                correction = correct_heading(correction, before, after, target, gain=.22, max_step=math.pi / 20)
            else:
                correction = correct_heading(correction, before, after, target)
            self.log.info("route progress: target=%s remaining_before=%.3f remaining_after=%.3f "
                          "dot=%.3f heading_correction_deg=%+.1f", target, math.dist(before, target),
                          math.dist(after, target), direction, math.degrees(correction))
            still_steps = still_steps + 1 if math.dist(before, after) < .10 else 0
            if still_steps >= 2 and hold:
                recover = "Курсор сдвигается, но движение при удержании не подтверждено."
                still_steps = 0
            elif still_steps >= 3:
                raise TestStopped("Три команды ПКМ подряд без заметного смещения. Проверьте препятствие или захват Move.")
            if not recorded and direction < 0 and math.dist(before, after) >= .5 and math.dist(after, target) > ARRIVAL_RADIUS:
                wrong_steps += 1
                if wrong_steps >= 2:
                    recover = "Две команды подряд увели от точки маршрута."
                    wrong_steps = 0
            else:
                wrong_steps = 0
        raise TestStopped("Истекло отведённое время движения.")

    def run(self):
        from windows_movement import WindowsMovement

        try:
            handler = RotatingFileHandler(LOG_PATH, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        except OSError as error:
            self.report(f"Не удалось открыть журнал {LOG_PATH}: {error}")
            return
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.log.addHandler(handler)
        self.log.setLevel(logging.INFO)
        self.report(f"Журнал теста: {LOG_PATH}")
        try:
            with WindowsMovement(combined=self.combined, recording=self.recordings is not None) as movement:
                while not self.stopped.wait(.025):
                    key = 1 if self.manual_pending else 5 if self.exit_pending else movement.hotkey_pressed()
                    self.manual_pending = False
                    self.exit_pending = False
                    if key:
                        try:
                            if key == 5 and self.recordings is not None:
                                self.mark_exit(movement)
                            elif key == 4 and self.recordings is not None:
                                self.toggle_recording(movement)
                            elif self.manual or (self.combined and key == 1):
                                self.start_manual_calibration(movement)
                            else:
                                self.manual_zone = None
                                self.manual_requested = False
                                self.drive(movement)
                        except (OSError, ValueError, TestStopped) as error:
                            self.log.info("Movement stopped: %s: %s", type(error).__name__, error)
                            self.report(str(error))
                        finally:
                            movement.release()
                    elif self.manual or self.combined:
                        self.observe_manual(movement)
        except OSError as error:
            self.report(str(error))
        except Exception:
            self.log.exception("Unexpected failure in the movement test")
            self.report("Тест завершился с ошибкой. Подробности в navigation-test.log.")
        finally:
            self.log.info("Movement test closed")
            self.log.removeHandler(handler)
            handler.close()
