"use strict";

const el = (id) => document.getElementById(id);
const compact = new Intl.NumberFormat("ru-RU", { notation: "compact", maximumFractionDigits: 1 });
const currency = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const dateLabel = (date) => date.split("-").reverse().join(".");
const briefDate = (date) => dateLabel(date).slice(0, 5);
const signed = (value) => (value > 0 ? "+" : "") + currency.format(value);
const valueLabel = (value, metric) => value === null ? "Нет данных" :
  currency.format(value) + (metric.unit ? " " + metric.unit : "");
const params = new URLSearchParams(location.search);
let metricKey = params.get("metric") || "revenue";
let fixedDay = false;
let cardPeriod = "day";
let report;
let request;
let point = -1;
function node(tag, text = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}

function metric() {
  return report.metrics.find((item) => item.key === metricKey) || report.metrics[0];
}

function updateAddress() {
  const url = new URL(location.href);
  url.searchParams.delete("date");
  if (fixedDay) url.searchParams.set("day", report.day);
  else url.searchParams.delete("day");
  if (metric().key === "revenue") url.searchParams.delete("metric");
  else url.searchParams.set("metric", metric().key);
  history.replaceState(null, "", url);
}

function fillCards(focus = false) {
  const weekly = cardPeriod === "week";
  const period = weekly ? "week_" : "";
  const weekStart = new Date(report.day);
  weekStart.setUTCDate(weekStart.getUTCDate() - 6);
  el("comparison-label").textContent = weekly ?
    briefDate(weekStart.toISOString().slice(0, 10)) + " – " + briefDate(report.day) + " / к предыдущим 7 дням" :
    dateLabel(report.day) + " / к предыдущему дню";
  el("metrics").replaceChildren(...report.metrics.map((item) => {
    const button = node("button", "", "metric");
    button.type = "button";
    button.dataset.key = item.key;
    button.setAttribute("aria-pressed", String(item.key === metricKey));
    const delta = item[period + "change"];
    const change = delta === null ? "" : signed(delta) + "%";
    button.append(node("span", item.name, "metric-name"), node("strong", valueLabel(item[period + "value"], item)),
      node("small", change));
    button.addEventListener("click", () => {
      metricKey = item.key;
      point = -1;
      fillCards(true);
      updateView();
      updateAddress();
    });
    return button;
  }));
  if (focus) el("metrics").querySelector("[aria-pressed=true]").focus();
  const issues = metric()[weekly ? "week_issues" : "issues"];
  const notes = issues.map((item) => (item.date ? briefDate(item.date) + " – " : "") + item.message);
  el("metric-note").hidden = metric()[period + "value"] !== null;
  el("metric-note").textContent = metric().name + ": " +
    ([...new Set(notes)].join(", ") || "за этот период нет рассчитанного значения.");
}

function rowsInRange() {
  const range = el("range-select").value;
  return range === "all" ? report.history : report.history.slice(-Number(range));
}

function eventCard(event) {
  const card = node("article", "", "event " + event.type);
  const dates = event.date === event.last_date ? dateLabel(event.date) :
    dateLabel(event.date) + " – " + dateLabel(event.last_date);
  card.append(node("small", dates + " / " + (event.type === "business" ? "Бизнес" : "Качество")),
    node("strong", event.title), node("p", event.detail, "subtle"), node("p", event.action, "subtle"));
  if (event.date !== report.day) {
    const link = node("a", "Открыть " + briefDate(event.date));
    const href = new URL(location.href);
    href.searchParams.set("day", event.date);
    href.searchParams.set("metric", metric().key);
    link.href = href.href;
    link.addEventListener("click", (click) => {
      if (click.metaKey || click.ctrlKey || click.shiftKey || click.altKey) return;
      click.preventDefault();
      loadReport(event.date).then(() => el("report-date").focus());
    });
    card.append(link);
  }
  return card;
}

function fillEvents() {
  const filter = el("event-filter").value;
  const last = report.day;
  const all = el("event-range").value === "all";
  const weekly = cardPeriod === "week";
  const first = all ? report.data_bounds.min : weekly ? report.week_checks[0].date : last;
  const days = all ? report.history.length : weekly ? 7 : 1;
  const events = report.events.filter((event) => (event.period_end || event.last_date) >= first && event.date <= last &&
    (filter === "all" || filter === event.type));
  const saved = report.saved_days.filter((day) => day >= first && day <= last).length;
  const coverage = saved < days ? " / отчёты за " + saved + " из " + days + " дней" : "";
  el("events-range").textContent = dateLabel(first) +
    (first === last ? "" : " – " + dateLabel(last)) + " (UTC)" + coverage;
  el("events").replaceChildren(...(events.length ? events.slice().reverse().map(eventCard) :
    [node("p", "В сохранённых отчётах за этот период " +
      (filter === "business" ? "нет бизнес-аномалий." :
        filter === "quality" ? "нет событий качества." : "нет аномалий и событий качества."), "subtle")]));
}

function fillQuality() {
  if (cardPeriod === "week") {
    const days = report.week_checks;
    const covered = days.filter((day) => day.total > 0).length;
    el("check-date").textContent = dateLabel(days[0].date) + " – " + dateLabel(report.day) + " (UTC)";
    el("check-count").textContent = covered + " из 7 дней с проверками";
    el("quality-summary").textContent = "";
    el("passed-details").hidden = true;
    el("failed-checks").replaceChildren(...days.map((day) => {
      const row = node("li");
      const result = day.failed.length ? day.failed.join(", ") :
        day.total ? "Все проверки пройдены" : "Результатов проверок нет";
      row.append(node("strong", briefDate(day.date)), node("span", result, day.failed.length ? "failed" : "subtle"));
      return row;
    }));
    return;
  }
  el("check-date").textContent = dateLabel(report.day) + " (UTC)";
  const passed = report.checks.filter((check) => check.ok);
  const failed = report.checks.filter((check) => !check.ok);
  el("check-count").textContent = report.checks.length ? passed.length + " из " + report.checks.length + " пройдено" : "";
  el("quality-summary").textContent = report.checks.length ?
    (failed.length ? "" : "Все проверки пройдены.") : "В отчёте за этот день нет результатов проверок.";
  el("passed-details").hidden = passed.length === 0;
  el("passed-details").open = false;
  el("passed-summary").textContent = "Пройденные проверки (" + passed.length + ")";
  function checkRow(check) {
    const row = node("li");
    const body = node("div", check.name);
    body.append(node("p", check.detail, "subtle"));
    row.append(body, node("strong", check.ok ? "Пройдена" : "Не пройдена", check.ok ? "ok" : "failed"));
    return row;
  }
  el("failed-checks").replaceChildren(...failed.map(checkRow));
  el("checks").replaceChildren(...passed.map(checkRow));
}

function tableRow(...values) {
  const row = node("tr");
  row.append(...values.map((value) => node("td", value)));
  return row;
}

function setupCanvas(canvas) {
  const { width, height } = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  ctx.font = "12px system-ui";
  return { ctx, width, height };
}

function line(ctx, x1, y1, x2, y2, color, width = 1) {
  ctx.strokeStyle = color;
  ctx.lineWidth = width;
  ctx.beginPath();
  ctx.moveTo(x1, y1);
  ctx.lineTo(x2, y2);
  ctx.stroke();
}

function coordinates(width, length) {
  const left = 58;
  const span = Math.max(1, width - left - 20);
  return { left, span, x: (index) => left + span * (length > 1 ? index / (length - 1) : .5) };
}

function drawTrend(rows = rowsInRange()) {
  const canvas = el("trend-chart");
  const selected = metric();
  const values = rows.map((row) => row[selected.key]);
  const data = values.filter((value) => value !== null);
  const { ctx, width, height } = setupCanvas(canvas);
  el("point-detail").textContent = "";
  canvas.setAttribute("aria-label", selected.name + " по дням. Стрелки меняют выбранную дату.");
  if (data.length === 0) {
    ctx.fillStyle = "#4f655b";
    ctx.fillText("Нет значений за выбранный период.", 8, 23);
    return;
  }
  const min = Math.min(...data);
  const max = Math.max(...data);
  const margin = Math.max((max - min) * .09, Math.abs(max) * .002, .01);
  const top = max + margin;
  const bottom = min - margin;
  const baseline = height - 24;
  const { left, x } = coordinates(width, rows.length);
  const y = (value) => baseline - (baseline - 13) * (value - bottom) / (top - bottom);
  for (let step = 0; step < 5; step++) {
    const value = bottom + (top - bottom) * step / 4;
    line(ctx, left, y(value), width - 10, y(value), "#dfe7e1");
    ctx.fillStyle = "#4f655b";
    ctx.fillText(compact.format(value), 2, y(value) + 4, left - 6);
  }
  values.forEach((value, index) => {
    if (value === null) return;
    if (index > 0 && values[index - 1] !== null) {
      line(ctx, x(index - 1), y(values[index - 1]), x(index), y(value), "#17644f", 1.8);
    }
    if (rows.length < 50 || values[index - 1] == null && values[index + 1] == null) {
      ctx.beginPath();
      ctx.arc(x(index), y(value), 2.4, 0, 2 * Math.PI);
      ctx.fillStyle = "#17644f";
      ctx.fill();
    }
  });
  const intervals = Math.min(rows.length - 1, Math.max(2, Math.floor((width - left) / 62)));
  ctx.textAlign = "center";
  ctx.fillStyle = "#4f655b";
  for (let step = 0; step <= intervals; step++) {
    const index = intervals ? Math.round((rows.length - 1) * step / intervals) : 0;
    ctx.fillText(briefDate(rows[index].date), x(index), height - 5);
  }
  if (point >= 0 && point < rows.length) {
    line(ctx, x(point), 10, x(point), baseline, "#456d60", 1.2);
    el("point-detail").textContent = dateLabel(rows[point].date) + " / " + valueLabel(values[point], selected);
  }
}

function drawFactors() {
  if (!report.factors) return;
  const [previous, count, price, current] = report.factors;
  const { ctx, width, height } = setupCanvas(el("factor-chart"));
  const intermediate = previous + count;
  const ceiling = Math.max(previous, intermediate, current, 1) * 1.17;
  const y = (value) => (height - 22) * (1 - value / ceiling);
  const slot = width / 4;
  const barWidth = Math.min(slot * .68, 90);
  const bars = [[0, previous], [previous, intermediate], [intermediate, current], [0, current]];
  const colors = ["#356956", count < 0 ? "#a34f20" : "#51a58a", price < 0 ? "#a34f20" : "#51a58a", "#356956"];
  const connectors = [previous, intermediate, current];
  ctx.textAlign = "center";
  bars.forEach(([start, end], index) => {
    const center = (index + .5) * slot;
    const top = Math.min(y(start), y(end));
    ctx.fillStyle = colors[index];
    if (start === end) {
      line(ctx, center - barWidth / 2, top, center + barWidth / 2, top, "#80958a");
    } else {
      ctx.fillRect(center - barWidth / 2, top, barWidth, Math.abs(y(end) - y(start)));
    }
    if (index < 3) line(ctx, center + barWidth / 2, y(connectors[index]),
      center + slot - barWidth / 2, y(connectors[index]), "#80958a");
    ctx.fillStyle = "#4f655b";
    ctx.fillText(compact.format(report.factors[index]), center, Math.max(10, top - 5), slot - 5);
    ctx.fillText(["Было", "Платежи", "Средний платёж", "Стало"][index], center, height - 5, slot - 3);
  });
}

function fillFactors() {
  const previousWeek = new Date(report.week_checks[0].date);
  previousWeek.setUTCDate(previousWeek.getUTCDate() - 7);
  const previousStart = previousWeek.toISOString().slice(0, 10);
  previousWeek.setUTCDate(previousWeek.getUTCDate() + 6);
  const previousEnd = previousWeek.toISOString().slice(0, 10);
  el("factor-period").textContent = briefDate(report.week_checks[0].date) + " – " +
    briefDate(report.day) + " / к " + briefDate(previousStart) + " – " + briefDate(previousEnd) + " (UTC)";
  el("factor-wrap").hidden = !report.factors;
  el("factor-values").hidden = !report.factors;
  const leading = report.factors && report.leading_channel;
  el("leading-channel").hidden = !leading;
  el("leading-channel").textContent = leading ?
    "Ведущий канал по изменению выручки: " + leading.name + " / " + signed(leading.delta) + " ₽" : "";
  if (!report.factors) {
    const reasons = [...new Set(report.factor_issues.map((item) => item.message))];
    el("factor-detail").textContent = reasons.join(" ") || "Разложение выручки за этот период отсутствует.";
    return;
  }
  const names = ["Выручка предыдущей недели", "Вклад числа платежей", "Вклад среднего платежа", "Выручка текущей недели"];
  const [previous, , , current] = report.factors;
  el("factor-values").tBodies[0].replaceChildren(...report.factors.map((value, index) =>
    tableRow(names[index], (index === 1 || index === 2 ? signed(value) : currency.format(value)) + " ₽")));
  el("factor-detail").textContent = "Изменение выручки: " + signed(current - previous) + " ₽";
  el("factor-chart").setAttribute("aria-label", "Каскад изменения выручки. Точные значения в таблице.");
  drawFactors();
}

function updateView() {
  if (!report) return;
  const rows = rowsInRange();
  const selected = metric();
  el("trend-title").textContent = "Динамика / " + selected.name;
  el("trend-range").textContent = rows.length ?
    dateLabel(rows[0].date) + " – " + dateLabel(rows.at(-1).date) + " (UTC)" : "Укажите диапазон дат";
  el("chart-caption").textContent = rows.some((row) => row[selected.key] === null) ?
    "Пропуски на графике соответствуют дням без надёжных данных." : "";
  drawTrend(rows);
}

function setReport(result, selectedDay) {
  report = result;
  fixedDay = Boolean(selectedDay);
  metricKey = metric().key;
  point = -1;
  const field = el("report-date");
  field.replaceChildren(...report.saved_days.slice().reverse().map((day) => new Option(dateLabel(day), day)));
  field.value = report.day;
  field.disabled = false;
  const latest = report.latest_complete_day || report.data_bounds.max;
  el("latest").disabled = !fixedDay && report.day === latest;
  const latestTitle = report.latest_complete_day ? "Последний полный день" : "Последний отчёт";
  el("latest").textContent = el("latest").disabled ? "Открыт " + latestTitle.toLowerCase() : latestTitle;
  el("latest-status").hidden = !!report.latest_complete_day;
  el("latest-status").textContent = "В витрине пока нет полного дня. Последний сохранённый отчёт за " +
    dateLabel(report.data_bounds.max) + ".";
  const dates = report.data_bounds;
  el("period-label").textContent = (report.mode === "demo" ? "Демо / " : "Учебная база / ") +
    dateLabel(dates.min) + " – " + dateLabel(dates.max) + " (UTC)";
  const cbr = el("cbr-rate");
  cbr.hidden = report.mode !== "database";
  if (report.cbr) {
    const rate = report.cbr.rate.toLocaleString("ru-RU", { maximumFractionDigits: 4 });
    cbr.textContent = "Курс ЦБ за 1 USD: " + rate + " ₽ (" + dateLabel(report.cbr.effective_date) + ")";
  } else {
    cbr.textContent = "Курс ЦБ за этот день недоступен.";
  }
  if (report.imoex) {
    const index = report.imoex.latest;
    cbr.textContent += " / IMOEX: " + currency.format(index.value) + " п. (" + dateLabel(index.trade_date) + ")";
  }
  el("dashboard").hidden = false;
  fillCards();
  fillQuality();
  fillFactors();
  fillEvents();
  updateView();
  updateAddress();
}

async function loadReport(day, legacy = false) {
  if (request) request.abort();
  request = new AbortController();
  const signal = request.signal;
  el("loading").hidden = false;
  el("error").hidden = true;
  try {
    const query = legacy ? "?date=" : "?day=";
    const path = "/report.json" + (day ? query + encodeURIComponent(day) : "");
    const response = await fetch(path, { signal });
    if (!response.ok) throw new Error(await response.text());
    const result = await response.json();
    if (!signal.aborted) setReport(result, day);
  } catch (error) {
    if (signal.aborted) return;
    el("error").textContent = error.message;
    el("error").hidden = false;
    if (report) el("report-date").value = report.day;
    else el("latest").disabled = false;
  } finally {
    if (!signal.aborted) el("loading").hidden = true;
  }
}

el("latest").addEventListener("click", () => loadReport());
el("report-date").addEventListener("change", (event) => {
  loadReport(event.target.value);
});
el("card-period").addEventListener("click", (event) => {
  const period = event.target.dataset.period;
  if (!period || period === cardPeriod) return;
  cardPeriod = period;
  for (const button of el("card-period").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.period === cardPeriod));
  }
  fillCards();
  fillQuality();
  fillEvents();
});
el("range-select").addEventListener("change", () => {
  point = -1;
  updateView();
});
el("event-filter").addEventListener("change", fillEvents);
el("event-range").addEventListener("change", fillEvents);
const chart = el("trend-chart");
function selectChartPoint(event) {
  const rows = rowsInRange();
  if (!rows.length) return;
  const bounds = chart.getBoundingClientRect();
  const { left, span } = coordinates(bounds.width, rows.length);
  point = Math.max(0, Math.min(rows.length - 1, Math.round((event.clientX - bounds.left - left) / span * (rows.length - 1))));
  drawTrend(rows);
}
chart.addEventListener("pointermove", (event) => {
  if (event.pointerType === "mouse") selectChartPoint(event);
});
chart.addEventListener("click", selectChartPoint);
chart.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  const rows = rowsInRange();
  if (!rows.length) return;
  event.preventDefault();
  point = Math.max(0, Math.min(rows.length - 1, point + (event.key === "ArrowLeft" ? -1 : 1)));
  drawTrend(rows);
});
const observer = new ResizeObserver(() => { if (report) { drawTrend(); drawFactors(); } });
observer.observe(el("trend-wrap"));
observer.observe(el("factor-wrap"));
loadReport(params.get("day") || params.get("date"), !params.has("day") && params.has("date"));
