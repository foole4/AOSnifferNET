import math
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import time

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


def cursor_direction(axes, center, position, waypoint, correction=0):
    x, y = (b - a for a, b in zip(position, waypoint))
    cosine, sine = math.cos(correction), math.sin(correction)
    direction = invert_axes(axes, (x * cosine - y * sine, x * sine + y * cosine))
    scale = DRIVE_RADIUS / math.hypot(*direction)
    return tuple(round(value * scale + shift * CURSOR_RADIUS)
                 for value, shift in zip(direction, center))


def correct_heading(correction, before, after, target):
    dx, dy = (b - a for a, b in zip(before, after))
    if math.hypot(dx, dy) < .5 or math.dist(after, target) <= ARRIVAL_RADIUS:
        return correction
    x, y = (b - a for a, b in zip(before, target))
    error = math.atan2(dx * y - dy * x, dx * x + dy * y)
    step = max(-math.pi / 8, min(math.pi / 8, .6 * error))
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


class NavigationTest:
    def __init__(self, catalog, capture, hold=False):
        self.catalog = catalog
        self.capture = capture
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.selection = None
        self.status = "Выберите один выход. F1 в игре — запуск/стоп."
        self.route = None
        self.hold = hold
        self.projection = None
        self.cursor = None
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
            self.status = "Цель выбрана. Вернитесь в игру и нажмите F1." if route else "Выберите один выход."
        return route

    def snapshot(self, zone):
        with self.lock:
            if not self.selection or self.selection[0] != zone:
                return {"route": None, "status": self.status, "destination": ""}
            return {"route": self.route, "status": self.status, "destination": self.selection[1],
                    "projection": self.projection if self.projection and self.projection["zone"] == zone else None,
                    "cursor": self.cursor}

    def report(self, message, route=None):
        with self.lock:
            self.status = message
            if route is not None:
                self.route = route
        print(f"[test] {message}", flush=True)
        self.log.info("%s", message)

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
            self.log.info("telemetry stale: pos=%s updated=%s now=%.3f max_age=%.2f",
                          state["pos"], state["updated"], time.time(), latest)
            raise TestStopped("Нет свежих координат. Пройдите немного вручную и запустите снова.")
        return state

    def pulse(self, selection, movement, offset, *, distance=PROBE_DISTANCE,
              settle=.12, latest=10, label="calibration", wait_until_still=False, hold=False):
        start = self.telemetry(selection, movement, latest=latest)
        end = start
        began = time.monotonic()
        samples = [(start["updated"], start["pos"])]
        self.log.info("%s pulse requested: offset_px=%s start=%s distance_limit=%.2f",
                      label, offset, start["pos"], distance)

        def read_sample():
            state = self.telemetry(selection, movement, latest=latest)
            sample = (state["updated"], state["pos"])
            if sample != samples[-1]:
                samples.append(sample)
            return state

        try:
            movement.steer(*offset)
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
        raise TestStopped("Калибровка: координаты не стабилизировались за 2,5 с. Дождитесь остановки и нажмите F1.")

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
        with self.lock:
            selection = self.selection
            self.projection = None
            self.cursor = None
        self.log.info("F1 start: selection=%s", selection)
        if not selection:
            raise TestStopped("Сначала выберите выход в браузере.")
        movement.claim_game()
        state = self.telemetry(selection, movement, latest=10)
        zone, destination = selection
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
        follower = RouteFollower(route)
        self.log.info("route after probes: waypoints=%s", follower.points)
        mode = "удержание ПКМ" if self.hold else "клики ПКМ"
        self.report(f"Калибровка завершена. Движение к выходу: {mode}. F1 — стоп.", route)
        deadline = time.monotonic() + 240
        previous_target = None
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
            if recover or (not follower.approaching_exit and now >= next_plan
                           and math.dist(position, plan_position) >= 1 and target is not None):
                if recover:
                    movement.release()
                    if hold:
                        hold = False
                        correction = 0.
                    self.report(f"{recover} Перестраиваем путь. Дальше — отдельные клики ПКМ.")
                # Once the final off-road approach has started, replanning from
                # the road would send the character backwards to its exit anchor.
                if not follower.approaching_exit:
                    route = self.catalog.route_from_position(zone, position, destination)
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
                raise TestStopped("Маршрут перестраивается, но продвижения к выходу нет 10 с.")
            if target != previous_target:
                self.report(f"Точка {follower.index}/{len(follower.points)-1}: "
                            f"({target[0]:.1f}, {target[1]:.1f}). F1 — стоп.")
                previous_target = target
                wrong_steps = 0
            before, after = self.pulse(
                selection, movement, cursor_direction(axes, center, position, target, correction),
                distance=min(1.5, math.dist(position, target) - .5),
                settle=0 if hold else .12, latest=2,
                label=f"route point {follower.index}", hold=hold)
            direction = sum((b - a) * (goal - a) for a, b, goal in zip(before, after, target))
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
            if direction < 0 and math.dist(before, after) >= .5 and math.dist(after, target) > ARRIVAL_RADIUS:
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
            with WindowsMovement() as movement:
                while not self.stopped.wait(.025):
                    if movement.hotkey_pressed():
                        try:
                            self.drive(movement)
                        except (OSError, ValueError, TestStopped) as error:
                            self.log.info("F1 run stopped: %s: %s", type(error).__name__, error)
                            self.report(str(error))
                        finally:
                            movement.release()
        except OSError as error:
            self.report(str(error))
        except Exception:
            self.log.exception("Unexpected failure in the movement test")
            self.report("Тест завершился с ошибкой. Подробности в navigation-test.log.")
        finally:
            self.log.info("Movement test closed")
            self.log.removeHandler(handler)
            handler.close()
