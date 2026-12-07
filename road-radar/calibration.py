import math


def fit_profile(samples, center):
    """Fit screenshot pixels from player-relative ground coordinates."""
    count = len(samples)
    mx, my, mu, mv = (sum(row[i] for row in samples) / count for i in range(4))
    centered = [(x-mx, y-my, u-mu, v-mv) for x, y, u, v in samples]
    xx = sum(x*x for x, _, _, _ in centered)
    yy = sum(y*y for _, y, _, _ in centered)
    xy = sum(x*y for x, y, _, _ in centered)
    determinant = xx*yy - xy*xy
    if determinant <= .01 * (xx + yy)**2:
        raise ValueError("Точки лежат почти на одной линии. Попробуйте разные направления.")

    def fit(column):
        x_sum = sum(row[0] * row[column] for row in centered)
        y_sum = sum(row[1] * row[column] for row in centered)
        return ((yy*x_sum - xy*y_sum) / determinant, (xx*y_sum - xy*x_sum) / determinant)

    a, b = fit(2)
    c, d = fit(3)
    origin_x, origin_y = mu - a*mx - b*my, mv - c*mx - d*my
    error = math.sqrt(sum((a*x + b*y - u)**2 + (c*x + d*y - v)**2
                          for x, y, u, v in centered) / count)
    angle = math.atan2(-c, -d)
    sy = math.hypot(c, d)
    sx = a*math.cos(angle) - b*math.sin(angle)
    shear = a*math.sin(angle) + b*math.cos(angle)
    if (error > 35 or not .25 <= abs(sx) <= 80 or not .25 <= sy <= 80
            or abs(shear) > 40 or abs(origin_x-center[0]) > center[0]
            or abs(origin_y-center[1]) > center[1]):
        raise ValueError("Не удалось согласовать точки. Повторите на ровном открытом месте.")
    return {"x": origin_x-center[0], "y": origin_y-center[1], "sx": abs(sx), "sy": sy,
            "angle_x": 0, "angle_y": 0, "angle_z": math.degrees(angle),
            "shear": shear, "flip_x": sx < 0, "flip_y": False}, error


class GuidedCalibration:
    def __init__(self, zone, center):
        self.zone = zone
        self.center = center
        self.index = 0
        self.click = None
        self.previous = None
        self.samples = []

    @property
    def guide(self):
        x, y = self.center
        dx, dy = ((.17, -.14), (.15, .19), (-.18, .17), (-.16, -.21), (.08, .25))[self.index]
        return x + dx*x, y + dy*y

    def record_click(self, timestamp, point):
        if self.click is None and math.dist(point, self.guide) <= 38:
            self.click = timestamp, point

    def advance(self, moves, now):
        if self.click is None:
            return None
        clicked, point = self.click
        move = next((move for move in moves if clicked <= move["time"] <= clicked + 1.2), None)
        if move is None:
            if now > clicked + 1.2:
                self.click = None
                return "Нет Move после клика. Нажмите в круг ещё раз.", None
            return None
        self.click = None
        start, target = move["pos"], move["target"]
        if self.previous:
            old_start, old_target, old_point = self.previous
            if math.dist(start, old_target) > max(1.5, .12 * math.dist(old_start, old_target)):
                raise ValueError("Персонаж не дошёл до прошлой цели. Повторите и дождитесь остановки.")
            self.samples.append((old_target[0]-old_start[0], old_target[1]-old_start[1], *old_point))
        if self.index == 4:
            return "done", fit_profile(self.samples, self.center)
        if target is None or math.dist(start, target) < 1:
            raise ValueError("В Move нет подходящей цели. Попробуйте на открытом участке.")
        self.previous = start, target, point
        self.index += 1
        return "Дождитесь остановки, затем нажмите в новый круг.", None
