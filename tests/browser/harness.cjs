const { before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { createInstrumenter } = require("istanbul-lib-instrument");
const { createCoverageMap } = require("istanbul-lib-coverage");

const origin = "https://assist.test";
const root = path.resolve(__dirname, "../../static");
const coverage = createCoverageMap({});
const files = new Map();

function instrument(source, name) {
  const instrumenter = createInstrumenter({ compact: false });
  const code = instrumenter.instrumentSync(source, name);
  // Even files that never load must contribute zeroes to the denominator.
  coverage.addFileCoverage(instrumenter.lastFileCoverage());
  return code;
}

for (const file of fs.readdirSync(root, { recursive: true })) {
  const key = file.split(path.sep).join("/");
  if (!/\.(js|html|css)$/.test(key)) continue;
  const source = fs.readFileSync(path.join(root, file), "utf8");
  if (key.endsWith(".html")) {
    let count = 0;
    const body = source.replace(/(<script\b[^>]*>)([\s\S]*?)<\/script>/gi,
      (match, start, script, offset) => {
        if (!script.trim()) return match;
        // Preserve HTML line numbers for diagnostics.
        const padding = "\n".repeat(source.slice(0, offset).split("\n").length - 1);
        return start + instrument(padding + script, key + "#" + ++count) + "</script>";
      });
    files.set("/" + key.slice(0, -5), { contentType: "text/html", body });
  } else {
    const js = key.endsWith(".js");
    files.set("/static/" + key, {
      contentType: js ? "application/javascript" : "text/css",
      body: js ? instrument(source, key) : source,
    });
  }
}

let browser;
before(async () => {
  browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH,
    args: ["--host-resolver-rules=MAP * ~NOTFOUND"],
  });
});

after(async () => {
  await browser?.close();
  const keys = ["lines", "branches", "functions", "statements"];
  function report(name, summary) {
    console.log(name, ...keys.map(key => key + " " + summary[key].covered + "/" + summary[key].total));
  }
  for (const file of coverage.files()) {
    const stat = coverage.fileCoverageFor(file);
    report(file, stat.toSummary());
    const uncovered = [];
    for (const [index, values] of Object.entries(stat.b)) {
      values.forEach((n, i) => {
        if (!n) uncovered.push(stat.branchMap[index].loc.start.line + ":" + i);
      });
    }
    if (uncovered.length) console.error("Missed branches (line:path)", uncovered.join(", "));
    if (stat.getUncoveredLines().length) console.error("Missed lines", stat.getUncoveredLines().join(", "));
  }
  const total = coverage.getCoverageSummary();
  report("Total", total);
  for (const key of keys) assert.equal(total[key].covered, total[key].total, key + " below 100%");
});

const json = (data, status = 200) => ({ json: data, status });

async function open(t, url, {
  clock = false, locale = "en-US", i18n = true, init, unit = false, html = s => s,
  session = json({ session_id: "s" }), config = json({}), posts = [],
} = {}) {
  const page = await browser.newPage({ locale, serviceWorkers: "block" });
  const calls = [];
  const errors = [];
  page.setDefaultTimeout(4000);
  page.on("pageerror", e => errors.push(e.message));
  t.after(async () => {
    try {
      const documents = await page.evaluate(() => [
        ...JSON.parse(sessionStorage.getItem("previous") || "[]"),
        window.__coverage__,
      ]);
      for (const doc of documents) coverage.merge(doc);
      assert.deepEqual(errors, []);
      assert.equal(posts.length, 0, "Unconsumed mock API responses");
    } finally {
      await page.close();
    }
  });
  // A redirect discards the old document and its counters.
  await page.addInitScript(() => {
    window.addEventListener("pagehide", () => {
      const previous = JSON.parse(sessionStorage.getItem("previous") || "[]");
      previous.push(window.__coverage__);
      sessionStorage.setItem("previous", JSON.stringify(previous));
    });
  });
  if (init) await page.addInitScript(init);
  if (clock) await page.clock.install();
  await page.route("**/*", async route => {
    const request = route.request();
    const { origin: host, pathname } = new URL(request.url());
    if (host !== origin) return route.abort();
    if (pathname === "/static/i18n.js" && !i18n) return route.abort();
    const asset = files.get(pathname);
    if (asset) {
      let { body } = asset;
      if (request.isNavigationRequest()) body = html(body);
      if (unit && pathname === "/static/journey.js") {
        // Only isolated DOM tests need access to private functions. Add an
        // export to the instrumented IIFE without replacing any of its code.
        const end = body.lastIndexOf("})();");
        assert.ok(end > 0);
        body = body.slice(0, end) +
          "window.journey = {escapeHtml, updateClarityScores, createStepNode, " +
          "showAnswerInActiveCard, disableActiveCardInputs, sendMessage, markDone, " +
          "handleOptionClick, handleAnalysisOptionClick, handleCustomInput, handleUndo, " +
          "showPaymentCta, updatePhaseBar};" + body.slice(end);
      }
      return route.fulfill({ ...asset, body });
    }
    let response;
    if (request.method() === "GET" && pathname === "/api/config") response = config;
    if (request.method() === "GET" && pathname.startsWith("/api/session/")) response = session;
    if (request.method() === "POST") {
      calls.push({ pathname, body: request.postDataJSON() });
      response = posts.shift();
    }
    if (!response) errors.push("Unexpected request " + request.url());
    if (!response || response === "abort") return route.abort();
    return route.fulfill(response);
  });
  await page.goto(origin + url, { waitUntil: "commit" });
  return { page, calls };
}

module.exports = { open, json, origin };
