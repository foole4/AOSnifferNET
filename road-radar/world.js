const id = (name) => document.getElementById(name);
const canvas = id("world-map");
const ctx = canvas.getContext("2d");
let state = { zones: [], links: [], roads: [], itinerary: [] };
let names = new Map();
let positions = new Map();
let scale = 1, offset = [28, 46], drag = null, pending = false;
let layoutKey = "";
const label = (zone) => names.get(zone) || zone;

function layout(data) {
  const relevant = new Set([
    ...data.links.flatMap((link) => [link.zone, link.to_zone]),
    ...data.roads.map((road) => road.zone), data.current, data.goal,
  ].filter(Boolean));
  const key = [...relevant].sort().join("|");
  if (key === layoutKey) return;
  layoutKey = key;
  positions = new Map();
  const graph = new Map([...relevant].map((zone) => [zone, new Set()]));
  for (const link of data.links) {
    graph.get(link.zone).add(link.to_zone);
    graph.get(link.to_zone).add(link.zone);
  }
  let row = 0;
  for (const root of [data.current, ...relevant].filter(Boolean)) {
    if (positions.has(root)) continue;
    const seen = new Set([root]);
    let level = [root], column = 0, height = 1;
    while (level.length) {
      const next = [];
      level.sort((a, b) => label(a).localeCompare(label(b)));
      level.forEach((zone, index) => {
        positions.set(zone, [column * 170 + 14, (row + index) * 61]);
        for (const neighbor of graph.get(zone)) {
          if (!seen.has(neighbor)) { seen.add(neighbor); next.push(neighbor); }
        }
      });
      height = Math.max(height, level.length);
      level = next;
      column++;
    }
    row += height + 1;
  }
}

const project = ([x, y]) => [x * scale + offset[0], y * scale + offset[1]];

function draw() {
  const width = canvas.clientWidth, height = canvas.clientHeight;
  const dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width*dpr) || canvas.height !== Math.round(height*dpr)) {
    canvas.width = Math.round(width*dpr);
    canvas.height = Math.round(height*dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);
  const legs = new Set(state.itinerary.map((leg) => JSON.stringify([leg.zone, leg.exit, leg.to_zone])));
  for (const link of state.links) {
    const [ax, ay] = project(positions.get(link.zone));
    const [bx, by] = project(positions.get(link.to_zone));
    const angle = Math.atan2(by - ay, bx - ax);
    const endX = bx - 9 * Math.cos(angle), endY = by - 9 * Math.sin(angle);
    const active = legs.has(JSON.stringify([link.zone, link.exit, link.to_zone]));
    ctx.strokeStyle = active ? "#7ded9b" : "#719994";
    ctx.lineWidth = active ? 3 : 1;
    ctx.beginPath();
    ctx.moveTo(ax, ay);
    ctx.lineTo(endX, endY);
    ctx.lineTo(endX - 7*Math.cos(angle - .5), endY - 7*Math.sin(angle - .5));
    ctx.moveTo(endX, endY);
    ctx.lineTo(endX - 7*Math.cos(angle + .5), endY - 7*Math.sin(angle + .5));
    ctx.stroke();
  }
  const recorded = new Set(state.roads.map((road) => road.zone));
  ctx.font = "13px system-ui";
  for (const [zone, point] of positions) {
    const [x, y] = project(point);
    ctx.fillStyle = zone === state.current ? "#50e0ff" : zone === state.goal ? "#7ded9b" :
      recorded.has(zone) ? "#ffd796" : "#a2b5b1";
    ctx.beginPath();
    ctx.arc(x, y, zone === state.current ? 7 : 5, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillText(label(zone), x + 10, y - 8);
  }
  if (!state.links.length) {
    ctx.fillStyle = "#b9c9c6";
    ctx.fillText("Пройдите через выход в игре, чтобы на схеме появился переход.", 24, height - 52);
  }
}

function fit() {
  if (positions.size) {
    const points = [...positions.values()];
    const xs = points.map(([x]) => x), ys = points.map(([,y]) => y);
    const left = Math.min(...xs), right = Math.max(...xs), top = Math.min(...ys), bottom = Math.max(...ys);
    scale = Math.max(.15, Math.min(1, (canvas.clientWidth - 165) / Math.max(1, right-left),
      (canvas.clientHeight - 90) / Math.max(1, bottom-top)));
    offset = [38 - left * scale, 44 - top * scale];
  }
  draw();
}

function fillOptions() {
  const query = id("world-goal").value.toLowerCase().trim();
  const options = id("world-options");
  options.replaceChildren();
  const matches = state.zones.filter((zone) => (zone.name + " " + zone.id).toLowerCase().includes(query));
  for (const zone of matches) options.add(new Option(zone.name + " · " + zone.id, zone.id));
  options.value = state.goal;
}

async function choose(zone) {
  if (pending) return;
  pending = true;
  try {
    const response = await fetch("/api/world/goal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ zone: state.current || "", to: zone }),
    });
    if (!response.ok) throw new Error((await response.json()).error || response.statusText);
    await update();
  } catch (error) {
    id("world-status").textContent = error.message;
  } finally {
    pending = false;
  }
}

async function update() {
  const response = await fetch("/api/world");
  if (!response.ok) throw new Error("Мировая карта доступна в start_recorded.bat.");
  const next = await response.json();
  const zonesChanged = JSON.stringify(next.zones) !== JSON.stringify(state.zones);
  const oldKey = layoutKey;
  state = next;
  names = new Map(state.zones.map((zone) => [zone.id, zone.name]));
  layout(state);
  if (oldKey !== layoutKey) fit();
  id("current-zone").textContent = state.current ? "Текущая зона: " + label(state.current) : "Ожидаем данные зоны";
  id("world-status").textContent = state.error || (state.goal
    ? (state.itinerary.length ? "Цель: " + label(state.goal) + ". F2 — начать или остановить забег." : "Вы уже в целевой зоне.")
    : "Зон в справочнике: " + state.zones.length + ". Выберите цель.");
  id("world-run").textContent = state.goal ? state.status : "";
  const itinerary = id("world-itinerary");
  itinerary.replaceChildren(...state.itinerary.map((leg) => {
    const item = document.createElement("li");
    item.textContent = label(leg.zone) + " → " + label(leg.to_zone) + " · " + leg.distance + " ед.";
    return item;
  }));
  if (zonesChanged) fillOptions();
  else id("world-options").value = state.goal;
  draw();
}

id("world-goal").addEventListener("input", fillOptions);
id("world-options").addEventListener("change", (event) => choose(event.target.value));
id("world-clear").addEventListener("click", () => choose(""));
id("reset-world").addEventListener("click", fit);
canvas.addEventListener("wheel", (event) => {
  event.preventDefault();
  const next = Math.min(3, Math.max(.12, scale * Math.exp(-event.deltaY * .001)));
  const cursor = [event.offsetX, event.offsetY];
  offset = offset.map((value, axis) => cursor[axis] + (value - cursor[axis]) * next / scale);
  scale = next;
  draw();
}, { passive: false });
canvas.addEventListener("pointerdown", (event) => {
  drag = { x: event.offsetX, y: event.offsetY, offset: [...offset] };
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener("pointermove", (event) => {
  if (!drag) return;
  offset = [drag.offset[0] + event.offsetX - drag.x, drag.offset[1] + event.offsetY - drag.y];
  draw();
});
canvas.addEventListener("pointerup", (event) => {
  if (drag && Math.hypot(event.offsetX-drag.x, event.offsetY-drag.y) < 5) {
    for (const [zone, point] of positions) {
      const [x, y] = project(point);
      if (Math.hypot(x-event.offsetX, y-event.offsetY) < 12) { choose(zone); break; }
    }
  }
  drag = null;
});
canvas.addEventListener("pointercancel", () => { drag = null; });
new ResizeObserver(draw).observe(canvas);
async function poll() {
  try {
    if (!pending) await update();
  } catch (error) {
    id("world-status").textContent = error.message;
  } finally {
    setTimeout(poll, 1000);
  }
}
poll();
