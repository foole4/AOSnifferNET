import math
import threading
import time

from maps import project_on_edge

ROAD_TOLERANCE = 5
ARRIVAL_RADIUS = 2
CURSOR_RADIUS = 40
PROBE_HOLD = .35
PROBE_SETTLE = .30
PROBE_DISTANCE = .6


class TestStopped(Exception):
    pass


def calibration_axes(right, down):
    right_length, down_length = math.hypot(*right), math.hypot(*down)
    determinant = right[0] * down[1] - right[1] * down[0]
    if min(right_length, down_length) < PROBE_DISTANCE or abs(determinant) < .35 * right_length * down_length:
        raise TestStopped("Калибровка: движение слабое или направления совпали. Выберите открытое место.")
    return right, down, determinant


def cursor_direction(axes, position, waypoint):
    right, down, determinant = axes
    x, y = waypoint[0] - position[0], waypoint[1] - position[1]
    cursor_x = (x * down[1] - y * down[0]) / determinant
    cursor_y = (y * right[0] - x * right[1]) / determinant
    scale = CURSOR_RADIUS / math.hypot(cursor_x, cursor_y)
    return round(cursor_x * scale), round(cursor_y * scale)


class RouteFollower:
    def __init__(self, route):
        self.points = [route["approaches"][0][0], *route["points"], route["approaches"][1][-1]]
        self.index = 1
        self.best = math.inf
        self.last_progress = None

    def waypoint(self, position, now):
        while self.index < len(self.points):
            previous, target = self.points[self.index - 1:self.index + 1]
            distance = math.dist(position, target)
            if distance > ARRIVAL_RADIUS:
                distance_to_segment = math.dist(position, project_on_edge(position, previous, target))
                on_road = 1 < self.index < len(self.points) - 1
                if on_road and distance_to_segment > ROAD_TOLERANCE:
                    raise TestStopped("Персонаж отошёл от маршрута больше чем на 5 ед.")
                if distance + .3 < self.best:
                    self.best = distance
                    self.last_progress = now
                elif now - self.last_progress > 3:
                    raise TestStopped("Нет продвижения к следующей точке. Возможно, на пути препятствие.")
                return target
            self.index += 1
            self.best = math.inf
        return None


class NavigationTest:
    def __init__(self, catalog, capture):
        self.catalog = catalog
        self.capture = capture
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.selection = None
        self.status = "Выберите один выход. F1 в игре — запуск/стоп."
        self.route = None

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
            self.status = "Цель выбрана. Вернитесь в игру и нажмите F1." if route else "Выберите один выход."
        return route

    def snapshot(self, zone):
        with self.lock:
            if not self.selection or self.selection[0] != zone:
                return {"route": None, "status": self.status, "destination": ""}
            return {"route": self.route, "status": self.status, "destination": self.selection[1]}

    def report(self, message, route=None):
        with self.lock:
            self.status = message
            if route is not None:
                self.route = route
        print(f"[test] {message}", flush=True)

    def telemetry(self, selection, movement, latest=2):
        if self.stopped.is_set() or movement.hotkey_pressed():
            raise TestStopped("Остановлено.")
        movement.require_focus()
        with self.lock:
            if selection != self.selection:
                raise TestStopped("Выбран другой выход. Нажмите F1 для нового запуска.")
        state = self.capture.snapshot()
        if state["zone"] != selection[0]:
            raise TestStopped("Зона сменилась. Выберите выход на новой карте.")
        if state["pos"] is None or not state["updated"] or time.time() - state["updated"] > latest:
            raise TestStopped("Нет свежих координат. Пройдите немного вручную и запустите снова.")
        return state

    def probe(self, selection, movement, offset):
        start = self.telemetry(selection, movement, latest=10)
        movement.steer(*offset)
        end = start
        deadline = time.monotonic() + PROBE_HOLD
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                self.stopped.wait(min(.025, remaining))
                end = self.telemetry(selection, movement, latest=10)
                if math.dist(start["pos"], end["pos"]) >= PROBE_DISTANCE:
                    break
        finally:
            movement.release()
        deadline = time.monotonic() + PROBE_SETTLE
        while (remaining := deadline - time.monotonic()) > 0:
            self.stopped.wait(min(.025, remaining))
            end = self.telemetry(selection, movement, latest=10)
        return tuple(b - a for a, b in zip(start["pos"], end["pos"]))

    def probe_axis(self, selection, movement, offset, axis):
        displacement = self.probe(selection, movement, offset)
        if math.hypot(*displacement) >= PROBE_DISTANCE:
            return displacement
        self.report(f"Калибровка: по оси {axis} нет движения, короткая проба в обратную сторону.")
        reverse = self.probe(selection, movement, tuple(-value for value in offset))
        if math.hypot(*reverse) < PROBE_DISTANCE:
            raise TestStopped(f"Калибровка остановлена: по оси {axis} нет движения в обе стороны.")
        return tuple(-value for value in reverse)

    def drive(self, movement):
        with self.lock:
            selection = self.selection
        if not selection:
            raise TestStopped("Сначала выберите выход в браузере.")
        movement.claim_game()
        state = self.telemetry(selection, movement, latest=10)
        zone, destination = selection
        route = self.catalog.route_from_position(zone, state["pos"], destination)
        if math.dist(state["pos"], route["approaches"][1][-1]) <= ARRIVAL_RADIUS:
            self.report("Персонаж уже у выбранного выхода.", route)
            return
        self.report("Калибровка ПКМ: пробное движение вправо и вниз от центра.", route)
        right = self.probe_axis(selection, movement, (CURSOR_RADIUS, 0), "X")
        down = self.probe_axis(selection, movement, (0, CURSOR_RADIUS), "Y")
        axes = calibration_axes(right, down)
        state = self.telemetry(selection, movement)
        with self.lock:
            if selection != self.selection:
                raise TestStopped("Цель сменилась во время калибровки.")
        route = self.catalog.route_from_position(zone, state["pos"], destination)
        follower = RouteFollower(route)
        self.report("Движение к выходу. F1 — стоп.", route)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            state = self.telemetry(selection, movement)
            target = follower.waypoint(state["pos"], time.monotonic())
            if target is None:
                movement.release()
                self.report("Достигли координат выхода.")
                return
            movement.steer(*cursor_direction(axes, state["pos"], target))
            self.stopped.wait(.025)
        raise TestStopped("Истекло отведённое время движения.")

    def run(self):
        from windows_movement import WindowsMovement

        try:
            with WindowsMovement() as movement:
                while not self.stopped.wait(.025):
                    if movement.hotkey_pressed():
                        try:
                            self.drive(movement)
                        except (OSError, ValueError, TestStopped) as error:
                            self.report(str(error))
                        finally:
                            movement.release()
        except OSError as error:
            self.report(str(error))
