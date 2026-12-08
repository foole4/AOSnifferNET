const byId = (id) => document.getElementById(id);
const canvas = byId("map");
const ctx = canvas.getContext("2d");
const [from, to] = [byId("from"), byId("to")];
const playback = byId("playback-goal");
let map = null;
let zone = null;
let player = null;
let walked = [];
let savedRoads = [];
let roadsVersion = "";
let mapRevision = "";
let settingsPending = false;
let route = null;
let routeVersion = 0;
let routeUpdates = Promise.resolve();
let testWalk = false;
let recorded = false;
let pendingSelection = false;
let pendingGoal = false;
let scale = 1;
let offset = [0, 0];
let drag = null;

async function api(path, params = {}) {
  const response = await fetch(path + "?" + new URLSearchParams(params));
  const body = await response.json();
  if (!response.ok) throw new Error(body.error ?? response.statusText);
  return body;
}

function project([x, z]) {
  return [offset[0] + x * scale, offset[1] - z * scale];
}

function line(points, color, width = 1, dash = []) {
  if (points.length < 2) return;
  ctx.beginPath();
  ctx.moveTo(...project(points[0]));
  for (const point of points.slice(1)) ctx.lineTo(...project(point));
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.setLineDash(dash);
  ctx.stroke();
  ctx.setLineDash([]);
}

function draw() {
  const { clientWidth: width, clientHeight: height } = canvas;
  const pixelRatio = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * pixelRatio) || canvas.height !== Math.round(height * pixelRatio)) {
    canvas.width = Math.round(width * pixelRatio);
    canvas.height = Math.round(height * pixelRatio);
  }
  ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  const step = 32;
  ctx.beginPath();
  for (let x = ((offset[0] % step) + step) % step; x < width; x += step) {
    ctx.moveTo(x, 0); ctx.lineTo(x, height);
  }
  for (let y = ((offset[1] % step) + step) % step; y < height; y += step) {
    ctx.moveTo(0, y); ctx.lineTo(width, y);
  }
  ctx.strokeStyle = "#293931";
  ctx.lineWidth = 1;
  ctx.stroke();
  if (!map) return;
  for (const [a, b] of map.edges) line([map.nodes[a], map.nodes[b]], "#b4a17b", 2);
  for (const [a, b] of map.joins) line([map.nodes[a], map.nodes[b]], "#b4a17b", 2, [2, 2]);
  for (const segment of walked) line(segment, "#4bdccd", 4);
  for (const road of savedRoads) line(road.points, "#8ccdc955", Math.max(1, road.width * scale));
  for (const exit of map.exits) {
    if (exit.approach) line([exit.pos, exit.approach.point], "#ffd796", 1.5, [4, 4]);
  }
  if (route) {
    if (recorded) {
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      let start = 0;
      for (let i = 1; i < route.points.length; i++) {
        const width = route.segment_widths?.[i - 1] ?? route.width;
        if (i === route.points.length - 1 || route.segment_widths && route.segment_widths[i] !== width) {
          line(route.points.slice(start, i + 1), "#7ded9b55", Math.max(1, width * scale));
          start = i;
        }
      }
      line(route.points, "#7ded9b", 2);
      for (const approach of route.approaches || []) line(approach, "#56ebff", 2, [4, 4]);
      ctx.lineCap = "butt";
      ctx.lineJoin = "miter";
    } else {
      line(route.points, "#7ded9b", 4);
      for (const approach of route.approaches) line(approach, testWalk ? "#56ebff" : "#7ded9b", 2, [4, 4]);
    }
  }
  map.exits.forEach((exit, index) => {
    const [x, y] = project(exit.pos);
    ctx.fillStyle = playback.value === exit.id ? "#56ebff" :
      [from.value, to.value].includes(exit.id) ? "#7ded9b" : "#ffd796";
    ctx.beginPath();
    ctx.moveTo(x, y - 7); ctx.lineTo(x + 7, y);
    ctx.lineTo(x, y + 7); ctx.lineTo(x - 7, y);
    ctx.fill();
    ctx.font = "12px system-ui";
    ctx.fillText(String(index + 1) + (exit.to_name ? " · " + exit.to_name : ""), x + 10, y - 7);
  });
  if (player) {
    ctx.beginPath();
    ctx.arc(...project(player), 7, 0, Math.PI * 2);
    ctx.fillStyle = "#50e0ff";
    ctx.fill();
    ctx.strokeStyle = "#0e222c";
    ctx.lineWidth = 2;
    ctx.stroke();
  }
}

function fit() {
  const points = map ? [...map.bounds, ...map.nodes, ...map.exits.map((exit) => exit.pos)] : [];
  if (!points.length && player) points.push(player);
  if (points.length) {
    const xs = points.map((point) => point[0]);
    const zs = points.map((point) => point[1]);
    const [left, right] = [Math.min(...xs), Math.max(...xs)];
    const [bottom, top] = [Math.min(...zs), Math.max(...zs)];
    scale = Math.max(0.02, Math.min((canvas.clientWidth - 64) / Math.max(right - left, 20),
      (canvas.clientHeight - 64) / Math.max(top - bottom, 20)));
    offset = [(canvas.clientWidth - (left + right) * scale) / 2,
      (canvas.clientHeight + (bottom + top) * scale) / 2];
  }
  draw();
}

async function selectRoute(event) {
  const request = ++routeVersion;
  if (!recorded || !playback.value) route = null;
  byId("route-status").textContent = "";
  draw();
  if (!zone) return;
  pendingSelection = true;
  const selection = { zone, from: from.value, to: to.value, width: Number(byId("route-width").value),
    update_width: event?.target === byId("route-width") };
  const update = routeUpdates.then(async () => {
    if (request !== routeVersion) return null;
    const response = await fetch(testWalk || recorded ? "/api/test/route" : "/api/overlay/route", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(selection),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error ?? response.statusText);
    return result;
  });
  routeUpdates = update.catch(() => {});
  try {
    const result = await update;
    if (!result) return;
    if (request !== routeVersion) return;
    if (!recorded || !playback.value) route = result;
    if (recorded && result.width) byId("route-width").value = result.width;
    byId("route-status").textContent = recorded ? `Записанный путь: ${route.distance} ед.` :
      `По дорогам: ${route.distance} ед. Пунктир у выходов — подходы без проверки проходимости.`;
    draw();
  } catch (error) {
    if (request === routeVersion) byId("route-status").textContent = error.message;
  } finally {
    if (request === routeVersion) pendingSelection = false;
  }
}

async function selectPlayback() {
  if (!zone || pendingGoal) return;
  pendingGoal = true;
  playback.disabled = true;
  try {
    const response = await fetch("/api/recorded/goal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ zone, to: playback.value }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error ?? response.statusText);
    route = result;
    draw();
  } catch (error) {
    byId("playback-status").textContent = error.message;
  } finally {
    pendingGoal = false;
    playback.disabled = false;
  }
}

async function refreshRoads() {
  const requestZone = zone;
  const roads = await api("/api/recorded/list");
  if (zone !== requestZone) return;
  savedRoads = roads;
  const list = byId("roads-list");
  list.replaceChildren();
  if (!roads.length) list.textContent = "В этой зоне пока нет записей.";
  const exitNumber = (id) => (map?.exits.findIndex((exit) => exit.id === id) ?? -1) + 1 || id;
  for (const road of roads) {
    const row = document.createElement("form");
    row.className = "road-row";
    const title = document.createElement("strong");
    title.textContent = "Выход " + exitNumber(road.from) + " ↔ " + exitNumber(road.to) + " · " + road.distance + " ед.";
    const name = document.createElement("input");
    name.value = road.name;
    name.placeholder = "Название дороги";
    name.maxLength = 64;
    name.setAttribute("aria-label", "Название дороги");
    const width = document.createElement("input");
    width.type = "number";
    width.min = 2;
    width.max = 30;
    width.value = road.width;
    width.setAttribute("aria-label", "Ширина дороги");
    const save = document.createElement("button");
    save.textContent = "Сохранить";
    const erase = document.createElement("button");
    erase.type = "button";
    erase.textContent = "Удалить";
    async function edit(deleting) {
      if (deleting && !confirm("Удалить эту записанную дорогу?")) return;
      try {
        const response = await fetch("/api/recorded/edit", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ zone: road.zone, from: road.from, to: road.to,
            width: Number(width.value), name: name.value, delete: deleting }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error ?? response.statusText);
        byId("roads-status").textContent = deleting ? "Дорога удалена." : "Дорога обновлена.";
        await refreshRoads();
        draw();
      } catch (error) {
        byId("roads-status").textContent = error.message;
      }
    }
    row.addEventListener("submit", (event) => { event.preventDefault(); edit(false); });
    erase.addEventListener("click", () => edit(true));
    row.append(title, name, width, save, erase);
    list.append(row);
  }
}

canvas.addEventListener("wheel", (event) => {
  event.preventDefault();
  const next = Math.min(30, Math.max(0.02, scale * Math.exp(-event.deltaY * 0.001)));
  const cursor = [event.offsetX, event.offsetY];
  offset = offset.map((value, axis) => cursor[axis] + (value - cursor[axis]) * next / scale);
  scale = next;
  draw();
}, { passive: false });
canvas.addEventListener("pointerdown", (event) => {
  drag = { start: [event.offsetX, event.offsetY], offset: [...offset] };
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener("pointermove", (event) => {
  if (!drag) return;
  offset = [drag.offset[0] + event.offsetX - drag.start[0], drag.offset[1] + event.offsetY - drag.start[1]];
  draw();
});
canvas.addEventListener("pointercancel", () => { drag = null; });
canvas.addEventListener("pointerup", (event) => {
  const point = [event.offsetX, event.offsetY];
  if (drag && Math.hypot(point[0] - drag.start[0], point[1] - drag.start[1]) < 5) {
    const hit = map?.exits.find((exit) => {
      const [x, y] = project(exit.pos);
      return Math.hypot(x - point[0], y - point[1]) < 13;
    });
    if (hit && !to.disabled) {
      if (testWalk) { to.value = hit.id; }
      else if (!from.value || to.value) { from.value = hit.id; to.value = ""; }
      else { to.value = hit.id; }
      selectRoute();
    }
  }
  drag = null;
});
byId("fit").addEventListener("click", fit);
from.addEventListener("change", selectRoute);
to.addEventListener("change", selectRoute);
byId("route-width").addEventListener("change", selectRoute);
playback.addEventListener("change", selectPlayback);
byId("continuous-calibration").addEventListener("change", async (event) => {
  const checkbox = event.target;
  settingsPending = true;
  checkbox.disabled = true;
  try {
    const response = await fetch("/api/settings/calibration", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: checkbox.checked }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    byId("settings-status").textContent = data.enabled ? "Подстройка включена." : "Подстройка выключена.";
  } catch (error) {
    byId("settings-status").textContent = error.message;
  } finally {
    settingsPending = false;
    checkbox.disabled = false;
  }
});
new ResizeObserver(draw).observe(canvas);

async function poll() {
  try {
    const state = await api("/api/state");
    const test = state.navigation_test;
    if (test?.recorded && !recorded) {
      recorded = true;
      byId("width-label").hidden = false;
      byId("record-status").hidden = false;
      byId("playback-label").hidden = false;
      byId("playback-status").hidden = false;
      byId("saved-roads").hidden = false;
      byId("controls-panel").hidden = false;
      byId("test-status").hidden = false;
      byId("route-instructions").textContent =
        "Для записи выберите «Откуда» и «Куда», затем нажмите F4. Для забега выберите отдельную цель и нажмите F2.";
    } else if (test && !testWalk && !recorded) {
      testWalk = true;
      byId("from-label").hidden = true;
      byId("test-status").hidden = false;
      byId("route-instructions").textContent =
        `Выберите один выход. В игре нажмите ${test.key || "F1"} для запуска или остановки.`;
    }
    player = state.pos;
    walked = recorded ? [] : state.walked || [];
    byId("capture").textContent = state.status;
    byId("position").textContent = player
      ? player.map((coordinate) => coordinate.toFixed(1)).join(", ") +
        (state.updated ? ` · ${new Date(state.updated * 1000).toLocaleTimeString()}` : "")
      : "—";
    const changedZone = zone !== state.zone;
    const currentRevision = JSON.stringify(test?.map_revision ?? []);
    if (state.zone && (changedZone || !map || mapRevision !== currentRevision)) {
      if (changedZone) {
        zone = state.zone;
        map = null;
        savedRoads = [];
        route = null;
        byId("route-status").textContent = "";
      }
      try {
        const values = [from.value, to.value, playback.value];
        const firstMap = !map;
        map = await api("/api/map", { zone });
        mapRevision = currentRevision;
        byId("zone").textContent = `${zone} · ${map.name}`;
        const controls = [from, to, ...(recorded ? [playback] : [])];
        controls.forEach((select, i) => {
          select.replaceChildren(new Option("Выход", ""));
          map.exits.forEach((exit, index) => {
            const label = exit.custom ? "Своя отметка" : exit.dungeon ? "Вход в подземелье" : "Выход";
            select.add(new Option(`${label} ${index + 1}` + (exit.to_name ? " → " + exit.to_name : ""), exit.id));
          });
          if (!changedZone) select.value = values[i];
        });
        if (recorded) {
          if (firstMap) {
            from.value = test.source;
            to.value = test.destination;
            if (test.width) byId("route-width").value = test.width;
          }
          const count = map.variant_count;
          byId("map-source").textContent = (count > 1 ? `Вариантов карты: ${count}. Показаны общие выходы.` :
            count === 0 ? "Карта зоны отсутствует в дампе. Можно добавить выходы через F5." :
            "Карта зоны найдена в дампе.") + " Выходов: " + map.exits.length + ".";
        }
        if (firstMap || changedZone) fit();
      } catch (error) {
        byId("zone").textContent = error.message;
      }
    }
    if (test && !pendingSelection && !pendingGoal) {
      route = test.route;
      if (map && !recorded) to.value = test.destination;
      byId("test-status").textContent = test.status;
      if (recorded) {
        if (!settingsPending) byId("continuous-calibration").checked = test.calibration_enabled;
        if (map) playback.value = test.goal;
        byId("record-status").textContent = test.record_status ||
          (!test.goal && test.route ? "Записанная дорога готова." : "");
        byId("playback-status").textContent = test.goal && !test.recording ?
          (!test.route ? "До цели пока нет записанной дороги." :
          test.route.in_corridor === false ? "Подойдите к записанной дороге по голубому пунктиру." :
          "До цели по записи: " + test.route.distance + " ед.") : "";
        playback.disabled = test.recording;
        for (const control of [from, to, byId("route-width")]) control.disabled = test.recording;
        const revision = zone + "/" + test.roads_revision;
        if (zone && map && roadsVersion !== revision && !test.recording) {
          await refreshRoads();
          roadsVersion = revision;
        }
      }
    }
    draw();
  } catch {
    byId("capture").textContent = "Связь с локальным сервером потеряна";
  } finally {
    setTimeout(poll, 300);
  }
}
poll();
