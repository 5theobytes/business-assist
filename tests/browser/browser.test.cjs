const { test } = require("node:test");
const assert = require("node:assert/strict");
const { open, json, origin } = require("./harness.cjs");

const bot = content => ({ role: "assistant", content });
const user = content => ({ role: "user", content });
const session = fields => json({ session_id: "s", ...fields });
const transcript = [bot("First"), user("One"), bot("Second"), user("Two"), bot("Third")];
const chat = "/chat?sid=s";
const journey = "/journey?sid=s";
const active = ".journey-step--active";
const field = ".journey-step__inline-text";
const undo = ".journey-step__undo";
const pay = "https://checkout.test/next";
const ready = "Ready for the next question.";
const done = "Conversation finished.";

async function expectText(page, selector, text) {
  await page.waitForFunction(([s, value]) => document.querySelector(s)?.textContent === value, [selector, text]);
}

test("Undo returns to the clicked question and accepts a replacement answer", async t => {
  const { page, calls } = await open(t, journey, {
    session: session({ transcript }),
    posts: [json({ success: true, reply: "First", suggested_options: [], phase_marker: "point_a" })],
  });
  const first = page.locator(undo).first();
  await first.locator("..").hover();
  assert.equal(await first.evaluate(el => el.style.opacity), "1");
  await page.mouse.move(0, 0);
  assert.equal(await first.evaluate(el => el.style.opacity), "0");
  await first.click();
  await expectText(page, active + " .journey-step__question", "First");
  assert.deepEqual(calls, [{ pathname: "/api/chat/undo", body: { session_id: "s", target_step: 1 } }]);
  assert.equal(await page.locator(".journey-step").count(), 1);
  assert.equal(await page.locator(field).isEditable(), true);
});

test("Initial chat placeholders never become message or comment values", async t => {
  const { page } = await open(t, chat);
  await expectText(page, "#status", ready);
  assert.equal(await page.inputValue("#input"), "");
  assert.equal(await page.inputValue("#comment"), "");
  assert.equal(await page.getAttribute("#input", "placeholder"), "Your answer…");
});

test("A finished chat ignores further submissions until a fresh session starts", async t => {
  const { page, calls } = await open(t, chat, {
    posts: [json({ done: true, reply: "Finished" }), json({ session_id: "new", greeting: "Hi" })],
  });
  await expectText(page, "#status", ready);
  await page.fill("#input", "Finish");
  await page.click("#send");
  await expectText(page, "#status", done);
  assert.equal(await page.isDisabled("#send"), true);
  assert.equal(await page.isDisabled("#payment-cta"), true);
  await page.fill("#input", "Duplicate");
  await page.press("#input", "Control+Enter");
  assert.equal(await page.inputValue("#input"), "Duplicate");
  await page.evaluate(() => startFreshSession());
  assert.deepEqual(calls, [
    { pathname: "/api/chat", body: { session_id: "s", message: "Finish" } },
    { pathname: "/api/session", body: { language: "en" } },
  ]);
  assert.equal(await page.isEnabled("#send"), true);
  assert.equal(await page.locator("#chat").textContent(), "Hi");
});

test("Chat escapes markup and sends a comment, choice and confirmation once", async t => {
  const options = [{ index: 1, shape: " Form " }, { index: 2 }];
  const { page, calls } = await open(t, chat, {
    session: session({ language: "en", transcript: [
      { role: "system", content: "internal" },
      bot("**Summary**\n\x60inline\x60 \x60\x60\x60 <script> \x60\x60\x60"),
      user("<img>\n&"),
    ] }),
    posts: [
      json({ reply: "Choose", analysis_options: options }),
      json({ reply: "Repeat", analysis_options: options }),
      json({ reply: "Confirm", awaiting_confirm: true }),
      json({ reply: "Check", awaiting_confirm: true }),
      json({ reply: "Done", done: true, payment_cta_url: pay }),
    ],
  });
  await expectText(page, "#status", ready);
  assert.equal(await page.locator(".bubble").count(), 2);
  assert.equal(await page.textContent(".bot strong"), "Summary");
  assert.equal(await page.textContent(".bot code"), "inline");
  assert.equal(await page.textContent(".bot pre"), "<script>");
  assert.equal(await page.locator("#chat img, #chat script").count(), 0);
  assert.equal(await page.locator(".user br").count(), 1);
  await page.fill("#input", "  ");
  await page.click("#send");
  assert.equal(calls.length, 0);
  await page.click("summary");
  await page.fill("#comment", "  More context ");
  await page.fill("#input", "Hello");
  await page.press("#input", "End");
  await page.press("#input", "Control+Enter");
  await expectText(page, ".analysis-option-btn", "Option 1: Form");
  assert.equal(await page.textContent(".user-comment"), "💬 More context");
  assert.equal(await page.inputValue("#comment"), "");
  await page.fill("#input", "Please repeat");
  await page.press("#input", "Meta+Enter");
  await page.getByText("Repeat", { exact: true }).waitFor();
  assert.equal(await page.locator("#analysis-options").count(), 1);
  await page.getByText("Option 2: option 2").click();
  await page.waitForSelector("#confirm-btn");
  assert.equal(await page.locator("#analysis-options").count(), 0);
  await page.fill("#input", "Check again");
  await page.click("#send");
  await page.getByText("Check", { exact: true }).waitFor();
  assert.equal(await page.locator("#confirm-btn").count(), 1);
  await page.click("#confirm-btn");
  await expectText(page, "#status", done);
  assert.equal(await page.getAttribute("#payment-cta", "href"), pay);
  assert.equal(await page.getAttribute("#payment-cta", "rel"), "noopener");
  assert.equal(await page.locator(".typing, #confirm-btn").count(), 0);
  assert.deepEqual(calls.map(c => c.body), [
    { session_id: "s", message: "Hello", comment: "More context" },
    { session_id: "s", message: "Please repeat" },
    { session_id: "s", message: "I choose option 2" },
    { session_id: "s", message: "Check again" },
    { session_id: "s", message: "no questions, I confirm" },
  ]);
});

test("Chat retries after HTTP and network errors without a comment field", async t => {
  const { page } = await open(t, chat, {
    html: body => body.replace('id="comment"', ""),
    posts: [json({ detail: "Invalid" }, 400), json({}, 503), "abort"],
  });
  await expectText(page, "#status", ready);
  for (const message of ["⚠ Error: Invalid", "⚠ Error: Service Unavailable", "⚠ Connection lost: Failed to fetch"]) {
    await page.fill("#input", "Check");
    await page.click("#send");
    await page.getByText(message, { exact: true }).waitFor();
    assert.equal(await page.locator(".error #status").count(), 1);
    assert.equal(await page.locator(".typing").count(), 0);
    assert.equal(await page.isEnabled("#send"), true);
  }
});

test("Returning to completed chat restores link or disabled placeholder", async t => {
  for (const url of [pay, null]) {
    const { page } = await open(t, chat, { session: session({ done: true, payment_cta_url: url }) });
    await expectText(page, "#status", done);
    assert.equal(await page.isDisabled("#send"), true);
    assert.equal(await page.getAttribute("#payment-cta", "href"), url);
    await page.evaluate(() => renderPaymentCta(null));
    assert.equal(await page.locator("#payment-cta").count(), 1);
    assert.equal(await page.isDisabled("#payment-cta"), true);
  }
});

test("Chat handles missing translations, failed start and missing optional DOM", async t => {
  const { page, calls } = await open(t, chat, { i18n: false, posts: [json({}, 500)] });
  await expectText(page, "#status", "chat.status.ready");
  await page.evaluate(() => startFreshSession());
  await expectText(page, "#status", "chat.error.connectHTTP 500");
  assert.deepEqual(calls, [{ pathname: "/api/session", body: { language: "ru" } }]);
  await page.evaluate(() => {
    renderAnalysisOptions(null);
    renderAnalysisOptions([]);
    document.querySelector("#chat").remove();
    renderConfirmButton();
    renderAnalysisOptions([{ index: 1 }]);
    renderPaymentCta("https://checkout.test");
  });
  assert.equal(await page.locator("#confirm-btn, #analysis-options, #payment-cta").count(), 0);
});

for (const url of [chat, journey]) {
  test(url + " redirects when expired or missing an ID", async t => {
    for (const address of [url, url.split("?")[0]]) {
      const { page } = await open(t, address, { session: json({}, 404) });
      await page.waitForURL(origin + "/intake");
      await page.waitForSelector("#intake-form");
    }
  });

  test(url + " displays failed session fetch and blocks unbound messages", async t => {
    const { page } = await open(t, url, { session: json({}, 503) });
    await expectText(page, ".error span", "Connection error: HTTP 503");
    if (url === chat) {
      await page.evaluate(() => sendMessage("orphan", null));
      assert.equal(await page.locator(".bubble").count(), 0);
    }
  });

  test(url + " mode change with lost URL parameters leads to intake", async t => {
    const { page } = await open(t, url);
    await expectText(page, "#status, #status-text", ready);
    await page.evaluate(() => {
      document.dispatchEvent(new CustomEvent("modechange"));
      history.replaceState({}, "", location.pathname);
    });
    await page.click(url === chat ? '[data-mode="journey"]' : '[data-mode="chat"]');
    await page.waitForURL(origin + "/intake");
  });
}

test("Language and mode persist across navigation", async t => {
  const { page } = await open(t, chat, { locale: "ru-RU" });
  await expectText(page, "#status", "Готов к следующему вопросу.");
  await page.click('[data-lang="en"]');
  assert.equal(await page.getAttribute("html", "lang"), "en");
  assert.equal(await page.getAttribute('[data-lang="en"]', "aria-pressed"), "true");
  await page.click('[data-mode="chat"]');
  await page.click('[data-mode="journey"]');
  await page.waitForURL(origin + journey);
  await expectText(page, "#status-text", ready);
  assert.equal(await page.getAttribute('[data-mode="journey"]', "aria-pressed"), "true");
  await page.click('[data-mode="journey"]');
  await page.click('[data-mode="chat"]');
  await page.waitForURL(origin + chat);
  await expectText(page, "#status", ready);
  assert.equal(await page.getAttribute('[data-mode="chat"]', "aria-pressed"), "true");
});

test("Translation API handles missing keys, fallback languages and optional hero DOM", async t => {
  const { page } = await open(t, "/intake");
  await page.waitForSelector(".lang-toggle");
  const state = await page.evaluate(() => {
    i18n.mountModeToggle(null);
    i18n.mountLangToggle(null);
    i18n.setLang("fr");
    i18n.setMode("grid");
    const mode = i18n.getMode();
    Object.defineProperty(navigator, "language", { value: "" });
    const defaultLang = i18n.getLang();
    Object.defineProperty(navigator, "userLanguage", { value: "en-GB" });
    const userLang = i18n.getLang();
    const hero = document.createElement("div");
    hero.className = "hero__rotator-line";
    hero.innerHTML = '<span class="rotator__word" data-i18n="chat.send_button"></span>' +
      '<input class="rotator__word" data-i18n="unknown" data-i18n-placeholder="missing" placeholder="Keep">';
    document.body.appendChild(hero);
    i18n.applyLang("invalid");
    hero.append("Prefix ");
    i18n.STRINGS.en["hero.rotator.prefix"] = "Translated";
    i18n.applyLang("en");
    const prefix = hero.lastChild.textContent;
    const unknown = i18n.t("missing");
    delete i18n.STRINGS.en;
    i18n.applyLang("en");
    return {
      mode, defaultLang, userLang, unknown, prefix,
      fallback: i18n.t("chat.send_button"),
      word: hero.firstChild.textContent,
      placeholder: hero.querySelector("input").placeholder,
    };
  });
  assert.deepEqual(state, {
    mode: "chat", defaultLang: "ru", userLang: "en", unknown: "missing", prefix: "Translated",
    fallback: "Отправить", word: "Отправить", placeholder: "Keep",
  });
});

const person = {
  name: "Alex", email: "alex@example.test", age_range: "25-35", gender: "female",
  sector: "services", time_eater: "admin",
};

async function fillIntake(page) {
  await page.fill("#name", " Alex ");
  await page.fill("#email", person.email);
  for (const field of ["age_range", "gender", "sector", "time_eater"]) {
    await page.click('input[name="' + field + '"][value="' + person[field] + '"] + span');
  }
}

async function rejectIntake(page, message) {
  await page.click("#submit-btn");
  await expectText(page, "#form-error.visible", message);
  assert.equal(await page.isEnabled("#submit-btn"), true);
}

test("Intake validates required fields, handles errors and redirects with an encoded ID", async t => {
  const { page, calls } = await open(t, "/intake", {
    posts: [
      { body: "unavailable", status: 503 }, "abort", json({ session_id: "s &+" }),
    ],
  });
  await rejectIntake(page, "Please enter your name.");
  await page.fill("#name", "Alex");
  await page.fill("#email", "no@domain");
  await rejectIntake(page, "That email doesn't look right — check the format.");
  await page.fill("#email", person.email);
  await rejectIntake(page, "Please choose an answer for every question.");
  assert.equal(calls.length, 0);
  await fillIntake(page);
  await rejectIntake(page, "Error 503. Please try again.");
  await rejectIntake(page, "Connection lost. Please try again.");
  await page.click("#submit-btn");
  await page.waitForURL(origin + "/journey?sid=s%20%26%2B");
  assert.deepEqual(calls[2], {
    pathname: "/api/intake", body: { ...person, turnstile_token: "", language: "en" },
  });
  assert.equal(await page.evaluate(() => localStorage.getItem("bizware.lang")), "en");
});

function turnstileMock() {
  window.turnstile = {
    render(el, options) {
      el.textContent = [options.sitekey, options.language, options.theme].join("/");
      this.handlers = options;
      return "widget-id";
    },
    reset(id) { this.resetId = id; },
  };
}

for (const i18n of [true, false]) {
  test("Intake expires, resets and replaces tokens with i18n=" + i18n, async t => {
    const { page, calls } = await open(t, "/intake", {
      i18n, init: turnstileMock, config: json({ turnstile_site_key: "public" }),
      posts: [json({ detail: "Retry" }, 400), json({ session_id: "s" })],
    });
    await expectText(page, "#turnstile-widget", i18n ? "public/en/light" : "public/auto/light");
    await fillIntake(page);
    const message = i18n ? "Security check still in progress — try again in a moment." : "intake.error.captcha";
    for (const name of ["expired-callback", "error-callback"]) {
      await page.evaluate(event => {
        turnstile.handlers.callback("old");
        turnstile.handlers[event]();
      }, name);
      await rejectIntake(page, message);
    }
    await page.evaluate(() => turnstile.handlers.callback("rejected"));
    await rejectIntake(page, "Retry");
    assert.equal(await page.evaluate(() => turnstile.resetId), "widget-id");
    await rejectIntake(page, message);
    await page.evaluate(() => turnstile.handlers.callback("accepted"));
    await page.click("#submit-btn");
    await page.waitForURL(origin + journey);
    assert.deepEqual(calls.map(c => c.body.turnstile_token), ["rejected", "accepted"]);
    assert.equal(calls[1].body.language, i18n ? "en" : "ru");
  });
}

test("Intake stops waiting for an unavailable widget after five seconds", async t => {
  const { page } = await open(t, "/intake", {
    clock: true, config: json({ turnstile_site_key: "public" }),
  });
  await page.waitForLoadState("networkidle");
  await page.clock.runFor(5200);
  await page.evaluate(turnstileMock);
  await page.clock.runFor(250);
  assert.equal(await page.textContent("#turnstile-widget"), "");
  await fillIntake(page);
  await rejectIntake(page, "Security check still in progress — try again in a moment.");
});

test("Unavailable config leaves client-side validation working", async t => {
  for (const config of ["abort", json({}, 500)]) {
    const { page } = await open(t, "/intake", { config });
    await page.waitForLoadState("networkidle");
    await rejectIntake(page, "Please enter your name.");
  }
});

const question = active + " .journey-step__question";
const send = ".journey-step__inline-send";
test("Journey accepts quick replies, analysis choices, keyboard and button input", async t => {
  const { page, calls } = await open(t, journey, {
    session: session({
      language: "en", phase_marker: "point_a", transcript: [bot("Start")],
      last_suggested_options: ["Retail"],
    }),
    posts: [
      json({ reply: "Solution?", phase_marker: "analysis", is_checkpoint: true,
        analysis_options: [{ index: 1, shape: "Form" }, { index: 2 }], allow_custom_input: false }),
      json({ reply: "Budget?", allow_custom_input: true }),
      json({ reply: "Anything else?", allow_custom_input: true }),
      json({ reply: "Complete", done: true, payment_cta_url: pay, phase_marker: "done" }),
    ],
  });
  await expectText(page, question, "Start");
  assert.equal(await page.isVisible("#point-b"), false);
  await page.click(".journey-step__option");
  await expectText(page, question, "Solution?");
  assert.equal(await page.isVisible("#point-b"), true);
  assert.equal(await page.getAttribute(".journey-phase--active", "data-phase"), "analysis");
  assert.equal(await page.textContent(".journey-step__checkpoint-badge"), "Confirmation");
  assert.deepEqual(await page.locator(".journey-step__option").allTextContents(),
    ["Option 1: Form", "Option 2: option 2"]);
  await page.getByText("Option 2: option 2").click();
  await expectText(page, question, "Budget?");
  await page.fill(field, "  ");
  await page.press(field, "Enter");
  await page.click(send);
  assert.equal(calls.length, 2);
  await page.fill(field, " 120 ");
  await page.press(field, "End");
  await page.press(field, "Enter");
  await expectText(page, question, "Anything else?");
  await page.fill(field, "<b>None</b>");
  await page.click(send);
  await expectText(page, "#status-text", done);
  assert.equal(await page.locator(active + ", .journey-step__answer b").count(), 0);
  assert.equal(await page.locator(".journey-phase--completed").count(), 6);
  assert.equal(await page.getAttribute("#journey-payment-cta", "href"), pay);
  const answers = ["Retail", "I choose option 2", "120", "<b>None</b>"];
  assert.deepEqual(await page.locator(".journey-step__answer").allTextContents(), answers);
  assert.deepEqual(calls, answers.map(message => ({ pathname: "/api/chat", body: { session_id: "s", message } })));
});

test("Journey handles failed sends and completion without payment", async t => {
  for (const [reply, status] of [
    [json({}, 400), "Server error"], ["abort", "Network error"], [json({ done: true }), done],
  ]) {
    const { page } = await open(t, journey, { session: session({ transcript }), posts: [reply] });
    await page.fill(field, "ok");
    await page.click(send);
    await expectText(page, "#status-text", status);
    assert.equal(await page.locator("#journey-payment-cta").count(), 0);
    assert.equal(await page.locator("#journey-status.error").count(), Number(status !== done));
  }
});

test("Undo preserves earlier answers across errors and a missing connector", async t => {
  const { page, calls } = await open(t, journey, {
    session: session({ transcript }),
    posts: [json({ success: false }, 400), "abort", json({ success: true, reply: "Restored", done: true })],
  });
  const second = page.locator(undo).nth(1);
  await second.click();
  await expectText(page, "#status-text", "Server error");
  await second.click();
  await expectText(page, "#status-text", "Network error");
  assert.equal(await page.locator(".journey-step").count(), 3);
  await page.locator(active).evaluate(el => el.previousElementSibling.remove());
  await second.click();
  await expectText(page, "#status-text", done);
  assert.deepEqual(calls.map(request => request.body.target_step), [2, 2, 2]);
  assert.deepEqual(await page.locator(".journey-step__question").allTextContents(), ["First", "Restored"]);
  assert.equal(await page.textContent(".journey-step__answer"), "One");
  assert.equal(await page.isDisabled(field), true);
  assert.equal(await page.isDisabled(send), true);
});

test("Completed Journey restores the transcript and ignores undo", async t => {
  for (const url of [null, pay]) {
    const { page } = await open(t, journey, {
      i18n: false, session: session({ transcript: [user("intro"), ...transcript], done: true, payment_cta_url: url }),
    });
    await expectText(page, "#status-text", "chat.status.done");
    await page.locator(undo).first().click();
    assert.equal(await page.locator(".journey-step").count(), 3);
    assert.equal(await page.locator(active).count(), 0);
    assert.deepEqual(await page.locator("#journey-payment-cta").evaluateAll(els => els.map(e => e.href)),
      url ? [url] : []);
  }
});

test("Journey DOM helpers tolerate partially removed cards and loading state", async t => {
  const { page } = await open(t, journey, { unit: true });
  await expectText(page, "#status-text", ready);
  const result = await page.evaluate(() => {
    const api = window.journey;
    const path = document.querySelector("#journey-path");
    api.disableActiveCardInputs();
    api.showAnswerInActiveCard("no active step");
    const step = api.createStepNode(null, null, [], true, { isLoading: true });
    path.append(step);
    const card = step.querySelector(".journey-step__card");
    const loading = card.textContent;
    card.remove();
    api.showAnswerInActiveCard("no card");
    step.append(card);
    step.querySelector(".journey-step__node").remove();
    api.showAnswerInActiveCard("Finished");
    const next = api.createStepNode("Continue?", null, [], true, {});
    next.querySelector(".journey-step__node").remove();
    path.append(next);
    api.markDone();
    api.updateClarityScores({ score: 0.5 });
    api.showPaymentCta("/original");
    api.showPaymentCta("/duplicate");
    return {
      loading, answer: card.textContent, escaped: api.escapeHtml('<b>&"\''),
      active: path.querySelectorAll(".journey-step--active").length,
      links: Array.from(document.querySelectorAll("#journey-payment-cta"), el => el.getAttribute("href")),
    };
  });
  assert.deepEqual(result, {
    loading: "Working on it, one moment…", answer: "Finished",
    escaped: "&lt;b&gt;&amp;&quot;&#039;", active: 0, links: ["/original"],
  });
});

test("Journey refuses stale interactions after completion", async t => {
  const { page, calls } = await open(t, journey, {
    unit: true, session: session({ done: true }),
  });
  await expectText(page, "#status-text", done);
  await page.evaluate(() => {
    const api = window.journey;
    api.handleOptionClick("Stale");
    api.handleAnalysisOptionClick(1);
    api.handleCustomInput("Stale");
    api.handleUndo(0);
    api.sendMessage("Stale");
  });
  assert.equal(await page.textContent("#status-text"), done);
  assert.deepEqual(calls, []);
});

test("Phase indicators tolerate an incomplete template without an end anchor", async t => {
  const { page } = await open(t, journey, {
    unit: true,
    html: body => body.replace('id="point-b"', "").replace('id="point-b-node"', ""),
  });
  // The initial session load reports a connection error for this broken template.
  await page.waitForSelector("#journey-status.error");
  await page.evaluate(() => {
    window.journey.updatePhaseBar("analysis");
    window.journey.markDone();
  });
  assert.equal(await page.getAttribute(".journey-phase--active", "data-phase"), "analysis");
});

test("Journey rebuilds the active question if its placeholder or connector was removed", async t => {
  for (const missing of ["step", "connector"]) {
    const { page } = await open(t, journey, {
      session: session({ transcript: [bot("Continue?")] }),
      // A host component with stale content that removes an inactive placeholder
      // during hydration. Only this fixture's path is customized.
      html: body => body.replace('id="journey-path"',
        'is="test-path" id="journey-path" data-remove="' + missing + '"><div id="stale"></div'),
      init: () => {
        customElements.define("test-path", class extends HTMLDivElement {
          insertBefore(child, reference) {
            const result = super.insertBefore(child, reference);
            if (child.matches(".journey-step:not(.journey-step--active)")) {
              if (this.dataset.remove === "step") {
                child.remove();
              } else {
                while (child.previousElementSibling?.matches(".journey-connector")) {
                  child.previousElementSibling.remove();
                }
              }
            }
            return result;
          }
        }, { extends: "div" });
      },
    });
    await expectText(page, question, "Continue?");
    assert.equal(await page.locator("#stale").count(), 0);
    assert.equal(await page.locator(".journey-step").count(), 1);
    assert.equal(await page.isEditable(field), true);
  }
});
