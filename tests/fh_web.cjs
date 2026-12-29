"use strict";
// Run only through the isolated Python fixture. Every request is intercepted.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const origin = "https://anime-figures.toinex.com";
const port = Number(process.env.FH_TEST_PORT);
const credentials = JSON.parse(process.env.FH_TEST_AUTH || "null");
assert.ok(credentials && port > 0 && port <= 65535);

async function context(browser, width, height, dark = false) {
  const ctx = await browser.newContext({
    viewport: {width, height}, isMobile: true, hasTouch: true,
    colorScheme: dark ? "dark" : "light", serviceWorkers: "block"
  });
  await ctx.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort();
    const headers = await request.allHeaders();
    headers.host = url.host;
    headers["x-figures-ip"] = "192.0.2.1";
    const body = request.postDataBuffer();
    if (body) headers["content-length"] = String(body.length);
    const reply = await new Promise((resolve, reject) => {
      const req = http.request({host: "127.0.0.1", port, path: url.pathname,
        method: request.method(), headers}, res => {
        const parts = [];
        res.on("data", part => parts.push(part));
        res.on("error", reject);
        res.on("end", () => resolve({status: res.statusCode, headers: res.headers,
          body: Buffer.concat(parts)}));
      });
      req.on("error", reject);
      req.end(body);
    });
    await route.fulfill(reply);
  });
  return ctx;
}

async function fit(page) {
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
}

async function login(page, backup) {
  await page.goto(origin);
  await page.fill("[name=login]", credentials.login);
  await page.fill("[name=password]", credentials.password);
  assert.equal(await page.locator("[name=pin], [name=code]").count(), 0);
  await page.press("[name=password]", "Enter");
  const code = page.locator("[name=code]");
  assert.equal(await code.getAttribute("inputmode"), "numeric");
  assert.equal(await code.getAttribute("autocomplete"), "one-time-code");
  assert.equal(await page.locator("[name=login], [name=pin]").count(), 0);
  if (backup) {
    await page.getByText("Использовать резервный код").click();
    assert.equal(await code.getAttribute("maxlength"), "24");
  }
  await code.fill(backup || credentials.code);
  await fit(page);
  await code.press("Enter");
  const pin = page.locator("[name=pin]");
  assert.equal(await pin.getAttribute("type"), "password");
  assert.equal(await page.locator("[name=login], [name=code]").count(), 0);
  if (backup) {
    await pin.fill(credentials.pin);
  } else {
    let requests = 0;
    const count = request => {
      if (request.url().endsWith("/access/unlock")) requests++;
    };
    page.on("request", count);
    await pin.fill("1234567");
    await pin.fill("12345a");
    await pin.press("Enter");
    assert.equal(requests, 0);
    await pin.fill("");
    for (const digit of credentials.pin.slice(0, 5)) {
      await pin.press(digit);
      assert.equal(requests, 0);
    }
    await pin.press(credentials.pin.at(-1));
    await page.locator(".card").first().waitFor();
    assert.equal(requests, 1);
    page.off("request", count);
  }
  await page.locator(".card").first().waitFor();
}

async function run() {
  console.log("Opening Chrome");
  const browser = await chromium.launch({channel: "chrome", headless: true, timeout: 90000,
    args: ["--disable-background-networking", "--disable-sync", "--no-first-run"]});
  const errors = [];
  try {
    console.log("Creating mobile context");
    const mobile = await context(browser, 360, 740);
    const phone = await mobile.newPage();
    phone.setDefaultTimeout(8000);
    phone.on("pageerror", err => errors.push(err.message));
    console.log("Testing mobile login");
    await login(phone);
    let releasePage;
    const pendingPage = new Promise(resolve => { releasePage = resolve; });
    let moreRequests = 0;
    await phone.route("**/library", async route => {
      if (++moreRequests === 1) await pendingPage;
      await route.fallback();
    });
    await phone.locator("#more").click();
    await phone.waitForFunction(() => document.querySelector("#total").textContent.includes("Загружаем"));
    await phone.evaluate(() => {
      Object.defineProperty(document, "hidden", {value: true, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
      Object.defineProperty(document, "hidden", {value: false, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    releasePage();
    await phone.waitForFunction(() => document.querySelectorAll(".card").length === 26);
    await phone.unroute("**/library");
    await phone.locator("[name=query]").fill("Китагава");
    await phone.locator("[name=query]").press("Enter");
    await phone.locator("[name=favorite]").check();
    await phone.locator("[name=collection]").check();
    await phone.waitForFunction(() => document.querySelectorAll(".card").length === 1);
    await phone.locator(".card").click();
    await phone.waitForFunction(() => document.querySelector(".gallery img")?.naturalWidth === 200);
    await fit(phone);
    assert.equal(await phone.locator("#catalog").isVisible(), false);
    assert.match(await phone.locator(".offer").innerText(), /Предоплата: 3\s000.*₽/);
    await phone.getByText("Вперёд").click();
    await phone.getByText("2 / 2").waitFor();
    await phone.locator("#back").click();
    assert.equal(await phone.inputValue("[name=query]"), "Китагава");
    await phone.setViewportSize({width: 390, height: 844});
    await fit(phone);
    let resumeCount = 0, release;
    const pending = new Promise(resolve => { release = resolve; });
    await phone.route("**/access/resume", async route => {
      if (++resumeCount === 1) await pending;
      await route.fallback();
    });
    await phone.evaluate(() => {
      Object.defineProperty(document, "hidden", {value: true, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    assert.equal(await phone.locator("#app").isVisible(), false);
    await phone.evaluate(() => {
      Object.defineProperty(document, "hidden", {value: false, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await phone.evaluate(() => {
      window.dispatchEvent(new Event("pageshow"));
      Object.defineProperty(document, "hidden", {value: true, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
      Object.defineProperty(document, "hidden", {value: false, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    assert.equal(await phone.locator("#app").isVisible(), false);
    release();
    await phone.locator(".card").waitFor();
    assert.equal(resumeCount, 2);
    await phone.unroute("**/access/resume");
    await phone.reload();
    await phone.locator("[name=pin]").waitFor();
    assert.equal(await phone.locator("[name=login]").count(), 0);
    let releaseUnlock;
    let unlocks = 0;
    const pendingUnlock = new Promise(resolve => { releaseUnlock = resolve; });
    await phone.route("**/access/unlock", async route => {
      unlocks++;
      await pendingUnlock;
      await route.fallback();
    });
    const pin = phone.locator("[name=pin]");
    await pin.focus();
    await phone.keyboard.insertText(credentials.pin);
    await phone.press("[name=pin]", "Enter");
    await phone.evaluate(() => {
      const submit = document.querySelector("#login button");
      submit.click();
      submit.click();
    });
    await phone.evaluate(() => {
      Object.defineProperty(document, "hidden", {value: true, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    releaseUnlock();
    await phone.getByText("Проверяем доступ…").waitFor();
    assert.equal(await phone.locator("#app").isVisible(), false);
    await phone.evaluate(() => {
      Object.defineProperty(document, "hidden", {value: false, configurable: true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await phone.locator(".card").first().waitFor();
    assert.equal(unlocks, 1);
    await phone.unroute("**/access/unlock");
    await phone.reload();
    await phone.locator("[name=pin]").waitFor();
    let attempts = 0;
    await phone.route("**/access/unlock", route => {
      attempts++;
      return attempts === 1 ? route.abort() : route.fallback();
    });
    await pin.fill(credentials.pin);
    await phone.getByRole("alert").filter({hasText: "Нет связи"}).waitFor();
    assert.equal(attempts, 1);
    assert.equal(await pin.inputValue(), "");
    await pin.fill("999999");
    await phone.getByRole("alert").filter({hasText: "Проверьте введённые данные"}).waitFor();
    assert.equal(attempts, 2);
    assert.equal(await pin.inputValue(), "");
    await phone.waitForTimeout(1100);
    assert.equal(attempts, 2);
    await pin.evaluate((input, value) => {
      input.value = value;
      input.dispatchEvent(new Event("change", {bubbles: true}));
    }, credentials.pin);
    await phone.locator(".card").first().waitFor();
    assert.equal(attempts, 3);
    await phone.unroute("**/access/unlock");
    console.log("Chrome: PIN retry after offline and invalid input, change event, 3 attempts");

    const tablet = await context(browser, 820, 1180, true);
    const pad = await tablet.newPage();
    pad.setDefaultTimeout(8000);
    pad.on("pageerror", err => errors.push(err.message));
    await login(pad, credentials.backup);
    await pad.locator("[name=collection]").check();
    await pad.waitForFunction(() => document.querySelectorAll(".card").length === 1);
    await pad.locator(".card").click();
    assert.equal(await pad.locator("#catalog").isVisible(), true);
    await fit(pad);
    await pad.setViewportSize({width: 1180, height: 820});
    await fit(pad);
    await pad.setViewportSize({width: 420, height: 820});
    await fit(pad);
    await pad.locator("#devices").click();
    await pad.getByText("Завершить все остальные").click();
    await pad.waitForFunction(() => document.querySelectorAll("#rows > div").length === 1);
    await phone.locator("#devices").click();
    await phone.locator("[name=login]").waitFor();
    await pad.locator("#logout").click();
    await pad.locator("[name=login]").waitFor();
    console.log("Chrome 820/1180/420: recovery, dark mode, split layout, revoke, logout");

    await pad.route("**/access/state", route => route.abort());
    await pad.reload();
    await pad.getByText("Повторить подключение").waitFor();
    await pad.unroute("**/access/state");
    await pad.getByText("Повторить подключение").click();
    await pad.locator("[name=login]").waitFor();
    await pad.fill("[name=login]", credentials.login);
    await pad.fill("[name=password]", credentials.password);
    await pad.press("[name=password]", "Enter");
    await pad.fill("[name=code]", credentials.code);
    await pad.press("[name=code]", "Enter");
    await pad.getByRole("alert").filter({hasText: "Проверьте введённые данные"}).waitFor();
    assert.deepEqual(errors, []);
    console.log("Chrome: offline retry, reused code error, no JS errors");
  } finally {
    await browser.close();
  }
}
run().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
