"use strict";
const {chromium} = require("playwright");
const fs = require("node:fs");
const http = require("node:http");
const assert = require("node:assert/strict");
const {join} = require("node:path");
const origin = "https://anime-figures.toinex.com";
const local = "http://127.0.0.1:8787";
const port = Number(process.env.FH_TEST_PORT);
const credentials = JSON.parse(process.env.FH_TEST_AUTH || "null");
const output = process.env.FH_REPORT;
assert.ok(credentials && output && port > 0 && port <= 65535);
const errors = [];

async function pageFor(browser, width, height, host) {
  const ctx = await browser.newContext({viewport: {width, height}, hasTouch: width < 1000,
    serviceWorkers: "block", reducedMotion: "reduce"});
  await ctx.route("**/*", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== host) return route.abort();
    const headers = await request.allHeaders();
    headers.host = url.host;
    headers["x-figures-ip"] = "192.0.2.1";
    const body = request.postDataBuffer();
    if (body) headers["content-length"] = String(body.length);
    const reply = await new Promise((resolve, reject) => {
      const req = http.request({host: "127.0.0.1", port, path: url.pathname + url.search,
        method: request.method(), headers}, res => {
        const parts = [];
        res.on("data", part => parts.push(part));
        res.on("end", () => resolve({status: res.statusCode, headers: res.headers,
          body: Buffer.concat(parts)}));
      });
      req.on("error", reject);
      req.end(body);
    });
    await route.fulfill(reply);
  });
  const page = await ctx.newPage();
  page.setDefaultTimeout(9000);
  page.on("pageerror", err => errors.push(err.message));
  page.on("console", msg => {
    if (msg.type() === "error" && !msg.text().includes("Failed to load resource")) errors.push(msg.text().slice(0, 160));
  });
  await page.goto(host);
  return page;
}

async function login(page, code) {
  for (const [name, value] of [["login", credentials.login], ["password", credentials.password],
      ["code", code], ["pin", credentials.pin]]) {
    if (name === "code" && value === credentials.backup)
      await page.getByText("Использовать резервный код").click();
    const input = page.locator("[name=" + name + "]");
    await input.fill(value);
    if (name === "password" || name === "code") await input.press("Enter");
  }
}

async function shot(page, name) {
  await page.locator("nav a").first().waitFor();
  await page.waitForFunction(() => [...document.querySelectorAll("img")].every(img => img.hidden || img.naturalWidth));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.screenshot({path: join(output, name + ".png"), animations: "disabled"});
}

async function confirm(page) {
  const pin = page.locator("dialog[open] [name=pin]");
  await pin.fill(credentials.pin);
  await pin.press("Enter");
  await pin.waitFor({state: "detached"});
}

async function edit(page, remote) {
  if (!remote) {
    await page.click('nav [href="#favorites"]');
    await page.locator(".item").first().click();
  }
  await page.click(".parcelDetails summary");
  await page.fill(".parcelSave [name=weight_kg]", "2");
  await page.fill(".parcelSave [name=evidence]", "Размеры коробки");
  await page.click(".parcelSave button");
  if (remote) await confirm(page);
  await page.locator("#panel").waitFor({state:"hidden"});
  await page.locator(".item").first().click();
  await page.click(".parcelDetails summary");
  assert.equal(await page.inputValue(".parcelSave [name=weight_kg]"),"2");
  await page.fill("#notes textarea", "Синтетическая заметка");
  await page.click("#notes button");
  if (remote) await confirm(page);
  await page.locator("#panel").waitFor({state: "hidden"});
  await page.locator(".item").first().click();
  await page.waitForFunction(() => document.querySelector("#notes textarea")?.value === "Синтетическая заметка");
  if (remote) {
    await page.selectOption("#detailCollectionStatus", "ordered");
    await page.locator("dialog[open] button").filter({hasText:"Отмена"}).click();
    await page.waitForFunction(() => document.querySelector("#detailCollectionStatus").value === "owned");
  }
  await page.selectOption("#detailCollectionStatus", "ordered");
  if (remote) await confirm(page);
  await page.locator("#panel").waitFor({state: "hidden"});
  await page.click('nav [href="#collection"]');
  await page.waitForSelector(".collection-card-status");
  assert.equal(await page.inputValue(".collection-card-status"), "ordered");
  await page.click('nav [href="#search"]');
  await page.click("#new");
  await page.fill("#query", "Марин");
  await page.click("#settings .primary");
  if (remote) await confirm(page);
  await page.locator(".item").first().waitFor();
  await page.locator("#manual a").first().waitFor({state: "attached"});
  console.log("Parcel, note, collection, search and market links");
  await page.click('nav [href="#shops"]');
  await page.click("#addShop");
  await page.fill("#storeName", "Тестовый продавец");
  await page.fill("#net0", "@store_sample");
  await page.click("#storeForm .primary");
  await page.click("#reviewLinks .primary");
  if (remote) await confirm(page);
  await page.locator('[data-shop]').filter({hasText: "Тестовый продавец"}).click();
  await page.click("#addTariff");
  await page.selectOption("#tariffForm [name=currency]", "CNY");
  await page.fill("#tariffForm [name=rate]", "13");
  await page.fill("#tariffForm [name=evidence]", "Тестовый тариф");
  await page.click("#tariffForm .primary");
  if (remote) await confirm(page);
  await page.locator("#panel").waitFor({state: "hidden"});
  await page.locator('[data-shop]').filter({hasText: "Тестовый продавец"}).click();
  await page.click("[data-edit-tariff]");
  assert.equal(await page.inputValue("#tariffForm [name=rate]"), "13");
  await page.click("#deleteTariff");
  await page.click("#confirmTariffDelete");
  if (remote) await confirm(page);
  await page.locator("#panel").waitFor({state: "hidden"});
  await page.locator('[data-shop]').filter({hasText: "Тестовый продавец"}).click();
  await page.waitForSelector("#ruleHistory");
  await page.click(".close");
  console.log("Shop, tariff, deletion and history");
  await page.click('nav [href="#jobs"]');
  if (process.env.FH_TEST_OPTIONAL === "1") {
    await page.click("#schedule");
    await page.fill("#hours [name=hour]", "17");
    await page.fill("#hours [name=interval]", "120");
    await page.uncheck("#hours [name=active]");
    await page.click("#hours .primary");
    if (remote) await confirm(page);
    await page.locator("#panel").waitFor({state: "hidden"});
    await page.click("#schedule");
    assert.equal(await page.inputValue("#hours [name=hour]"), "17");
    await page.click(".close");
    await page.click("#jrRail summary");
    await page.click("#notifySettings");
    await page.check("#notificationForm [name=hold]");
    await page.fill("#notificationForm [name=price_rub]", "123");
    await page.click("#notificationForm .primary");
    if (remote) await confirm(page);
    await page.locator("#panel").waitFor({state: "hidden"});
    await page.click("#notifySettings");
    assert.equal(await page.inputValue("#notificationForm [name=price_rub]"), "123");
    assert.ok(await page.isChecked("#notificationForm [name=hold]"));
    if (remote) {
      await page.click("#reconcileNotices");
      await page.locator("#status").filter({hasText:"домашнем ПК"}).waitFor();
    }
    await page.click(".close");
  }
}

async function run() {
  const browser = await chromium.launch({channel: "chrome", headless: true,
    args: ["--disable-background-networking", "--disable-sync", "--no-first-run"]});
  try {
    for (const [name, width, height] of [["desktop", 1440, 900], ["tablet", 820, 1180]]) {
      const localPage = await pageFor(browser, width, height, local);
      const page = await pageFor(browser, width, height, origin);
      await login(page, name === "desktop" ? credentials.code : credentials.backup);
      for (const [kind, p] of [["original", localPage], ["protected", page]]) {
        const click = selector => p.locator(selector).first().click();
        await p.locator(".item").first().waitFor();
        assert.equal(await p.locator("nav a").count(), 7);
        await shot(p, name + "-" + kind + "-library");
        await click('nav [href="#favorites"]');
        await click(".item");
        await p.locator("#notes").waitFor();
        await shot(p, name + "-" + kind + "-detail");
        await click("#panel .photo-next");
        await p.getByText("2 / 2", {exact: true}).first().waitFor();
        await click("#panel .photo-expand");
        await click(".photo-close");
        await click(".close");
        for (const section of ["collection", "interests", "search", "shops", "jobs", "library"]) {

          await click('nav [href="#' + section + '"]');
          await p.waitForFunction(section => document.querySelector("nav [aria-current]").hash === "#" + section, section);
          assert.ok(await p.locator("#app h1").first().isVisible());
          if (section === "shops") {
            await click("[data-shop]");
            await p.locator("#editShop").waitFor();
            await click(".close");
          }
          if (section === "jobs") {
            await click("#view-tasks");
            await click("#view-usage");
            await click("#view-sent");
          }
        }
        await click('[href="#archive"]');
        await p.waitForSelector('a[href="#library"].btn');
        await click('[href="#library"]');
        await p.waitForSelector('a[href="#archive"].btn');
        await p.fill("#phrase", "Марин 0");

        await p.waitForFunction(() => document.querySelectorAll(".item").length === 1);
        await p.fill("#phrase", "");
        console.log(name, kind, "7 tabs, archive, gallery, filter, shop, journal");
      }
      if (name !== "tablet" || process.env.FH_TEST_WRITE === "0") await localPage.context().close();
      if (name === "tablet") {
        await page.locator('nav [href="#favorites"]').click();
        await page.locator(".item").first().click();
        await page.click(".costDetails summary");
        await page.fill(".costEstimate [name=rate]", "13");
        await page.fill(".costEstimate [name=fee]", "100");
        await page.fill(".costEstimate [name=linehaul]", "500");
        await page.fill(".costEstimate [name=local_shipping]", "200");
        await page.click(".costEstimate button");
        await page.waitForFunction(() => document.querySelector(".costEstimate [role=status]").textContent.includes("₽"));
        if (process.env.FH_TEST_WRITE === "0") {
          await page.fill("#notes textarea", "Попытка изменения");
          await page.click("#notes button");
          await page.locator("#status").filter({hasText: "только для чтения"}).waitFor();
          assert.equal(await page.locator("dialog[open] [name=pin]").count(), 0);
          assert.ok(await page.locator("#status").evaluate(node => {
            const rect = node.getBoundingClientRect();
            return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2) === node;
          }));
          await page.click(".close");
          await page.locator(".item").first().click();
          assert.notEqual(await page.inputValue("#notes textarea"), "Попытка изменения");
          await page.click(".close");
          console.log("Estimate, denied note, original value retained");
        } else {
          await edit(localPage, false);
          await localPage.context().close();
          await edit(page, true);
          if (process.env.FH_TEST_OPTIONAL === "1") {
            await page.click("#watchStop");
            await confirm(page);
            await page.waitForSelector("#watchStop", {state:"detached"});
            await page.click('nav [href="#shops"]');
            await page.click("#bot");
            await page.locator("#status").filter({hasText:"домашнем ПК"}).waitFor();
            assert.equal(await page.locator("#botKey").count(), 0);
            await page.click("#vkImport");
            await page.waitForSelector("#vkImportForm");
            await page.setInputFiles("#vkFile", {name:"test.json", mimeType:"application/json",
              buffer: Buffer.from(JSON.stringify([{url:"https://vk.ru/wall-321_42", text:"Марин",
                  date:"2026-01-02T10:00:00Z"}]))});
            await page.click("#vkImportForm .primary");
            await confirm(page);
            await page.locator("#vkImportForm [role=status]").filter({hasText:"Публикаций 1"}).waitFor();
            await page.click(".close");
            await page.click("#vkHistory");
            await page.waitForSelector("#historyRun");
            await page.click(".close");
            await page.click('nav [href="#jobs"]');
            await page.click("#view-tasks");
            await page.locator("#jrList").filter({hasText:"Готово"}).waitFor();
            console.log("Schedule, preferences, monitoring, VK import and job refresh");
          } else {
            await page.waitForSelector("#schedule");
            await page.click("#schedule");
            await page.fill("#hours [name=hour]", "17");
            await page.click("#hours .primary");
            await page.locator("#hours [role=alert]").filter({hasText:"домашнем ПК"}).waitFor();
            await page.click(".close");
          }
        }
      }
      await page.click('a.demo');
      await page.waitForSelector("#view-tasks");
      await page.click("#devices");
      await page.waitForSelector("#rows > div");
      await page.click("#close");
      await page.click("#devices");
      await page.click("#lock");
      await page.waitForSelector("[name=pin]");
      assert.equal(await page.locator("nav").count(), 0);
      await page.context().close();
    }
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

run().catch(err => {
  console.error(err.stack.slice(-800), errors);
  process.exitCode = 1;
});
