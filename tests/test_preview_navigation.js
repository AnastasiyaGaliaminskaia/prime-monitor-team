"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../src/prime/preview_assets/preview.js"), "utf8");

// Test the real navigation and factor rendering functions using a small DOM stub.
// Fetch is intentionally isolated from the working dashboard and its database.
async function dashboard(initialUrl = "http://localhost:8765/") {
  const elements = new Map();
  const requests = [];
  let latest = "2026-08-24";
  const location = new URL(initialUrl);
  function element() {
    return { hidden: false, textContent: "", addEventListener() {}, setAttribute() {},
      replaceChildren() {}, append() {}, tBodies: [{ replaceChildren() {} }] };
  }
  function el(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const context = vm.createContext({
    URL, URLSearchParams, Intl, AbortController, location,
    history: { replaceState(_state, _title, url) { location.href = url.href; } },
    document: { getElementById: el, createElement: element },
    ResizeObserver: class { observe() {} }, Option: class {},
    async fetch(input) {
      requests.push(input);
      const query = new URL(input, location).searchParams;
      const legacy = query.get("date");
      const day = query.get("day") || (legacy ? "2026-08-22" : latest);
      return { ok: true, async json() {
        return { day, mode: "database", metrics: [{ key: "revenue" }], saved_days: ["2026-08-22", day],
          latest_complete_day: latest, data_bounds: { min: "2026-08-22", max: latest },
          week_checks: [{ date: "2026-08-16" }], factors: [100, -10, 5, 95],
          leading_channel: { name: "partner_telecom", delta: -5 }, factor_issues: [] };
      } };
    },
  });
  vm.runInContext(source, context);
  // The initial asynchronous fetch has not completed yet. Only unrelated chart
  // and list rendering is stubbed; setReport, fillFactors and updateAddress are real.
  vm.runInContext("fillCards = fillQuality = fillEvents = updateView = drawFactors = () => {};", context);
  await new Promise(setImmediate);
  return { location, requests, el, next(day) { latest = day; },
    run(code) { return vm.runInContext(code, context); } };
}

test("latest remains a live URL, explicit dates stay fixed, and latest button clears them", async () => {
  const page = await dashboard();
  assert.equal(page.requests[0], "/report.json");
  assert.equal(page.location.search, "");
  assert.equal(page.el("latest").disabled, true);
  page.next("2026-08-25");
  await page.run("loadReport()");
  assert.equal(page.el("report-date").value, "2026-08-25");
  assert.equal(page.location.search, "");
  await page.run("loadReport('2026-08-25')");
  assert.equal(page.location.searchParams.get("day"), "2026-08-25");
  assert.equal(page.el("latest").disabled, false);
  page.next("2026-08-26");
  await page.run("loadReport()");
  assert.equal(page.el("report-date").value, "2026-08-26");
  assert.equal(page.location.search, "");
});

test("explicit and legacy links open the same historical day", async () => {
  for (const [query, request] of [["?day=2026-08-22", "?day=2026-08-22"],
    ["?date=2026-08-23", "?date=2026-08-23"]]) {
    const page = await dashboard("http://localhost:8765/" + query);
    assert.equal(page.requests[0], "/report.json" + request);
    assert.equal(page.location.search, "?day=2026-08-22");
    assert.equal(page.el("report-date").value, "2026-08-22");
    assert.equal(page.el("latest").disabled, false);
  }
});

test("leading revenue channel is displayed and hidden when unavailable", async () => {
  const page = await dashboard();
  assert.equal(page.el("leading-channel").hidden, false);
  assert.match(page.el("leading-channel").textContent, /partner_telecom.*-5/);
  page.run("report.leading_channel = null; fillFactors();");
  assert.equal(page.el("leading-channel").hidden, true);
  assert.equal(page.el("leading-channel").textContent, "");
  page.run("report.leading_channel = {name: 'partner_telecom', delta: -5}; report.factors = null; fillFactors();");
  assert.equal(page.el("leading-channel").hidden, true);
});
