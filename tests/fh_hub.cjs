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

async function pageFor(browser, width, height, host, intercept = null) {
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
    if (intercept) await intercept(request, reply);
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

async function compactMedia(page) {
  const path = (hash, extension) => "/api/media/" + hash.repeat(64) + "." + extension;
  const first = path("0", "jpg"), second = path("a", "webp"), third = path("f", "png");
  const extra = path("1", "jpg");
  const payload = {
    library: [{
      offers: [{photos: [third, first, third, first + "\n", path("A", "jpg"), path("b", "gif")]}],
      shared_photos: [first],
      gallery_cache: {[path("2", "png")]: {nested: [second]}},
      portrait: third,
      family_cover: first,
      note: path("3", "png")
    }],
    mediaIds: ["one", "two", "three"],
    media: {[extra]: "extra"}
  };
  const respond = route => route.request().postDataJSON()?.action === "state"
    ? route.fulfill({json: payload}) : route.fallback();
  await page.route("**/hub", respond);
  try {
    const result = await page.evaluate(() => figuresHub.api("state"));
    assert.deepEqual(result.media, {[first]: "one", [second]: "two", [third]: "three", [extra]: "extra"});
    assert.ok(!Object.hasOwn(result, "mediaIds"));
    payload.mediaIds.pop();
    await assert.rejects(page.evaluate(() => reload()), /Не удалось загрузить фотографии/);
    assert.ok(await page.evaluate(() => figuresHub.hasPhoto(document.querySelector(".item img").dataset.photo)));
  } finally {
    await page.unroute("**/hub", respond);
  }
}

async function backgroundGallery(browser) {
  let data, photos = 0, reuse = false, fail = false, lastBody, failPhoto = false;
  const page = await pageFor(browser, 1280, 850, origin, (request, reply) => {
    const path = new URL(request.url()).pathname;
    if (path.startsWith("/photo/")) {
      photos++;
      if (failPhoto) {
        failPhoto = false;
        reply.status = 503;
      }
    }
    if (path !== "/hub" || request.postDataJSON().action !== "state") return;
    lastBody = request.postDataJSON().body;
    if (fail) {
      reply.status = 503;
      return;
    }
    if (!data) {
      assert.equal(reply.status, 200);
      data = JSON.parse(reply.body);
      const sample = data.library.find(g => g.offers[0].photos.length);
      if (failPhoto) {
        const offer = sample.offers[0];
        sample.offers = [{...offer, photos: offer.photos.slice(0, 1), gallery_urls: [], gallery_cache: {}}];
      }
      data.library = Array.from({length: 1000}, (_, i) => {
        const key = "edition-" + i, family_id = "family-" + i;
        const offers = sample.offers.map(d => ({...d, key, family_id, name: "Марин " + i}));
        return {...sample, key, family_id, family_name: "Марин " + i, offers, archived: false};
      });
    }
    reply.status = 200;
    reply.headers["content-type"] = "application/json";
    const payload = {...data};
    if (reuse) {
      delete payload.library;
      delete payload.media;
      payload.reuseLibrary = payload.reuseMedia = true;
    }
    reply.body = Buffer.from(JSON.stringify(payload));
    reply.headers["content-length"] = String(reply.body.length);
  });
  await page.addInitScript(() => {
    const interval = window.setInterval;
    window.setInterval = (callback, delay, ...args) => delay === 2500 ? 0 : interval(callback, delay, ...args);
    const create = URL.createObjectURL, revoke = URL.revokeObjectURL;
    window.liveUrls = new Set();
    URL.createObjectURL = blob => {
      const url = create(blob);
      liveUrls.add(url);
      return url;
    };
    URL.revokeObjectURL = url => {
      liveUrls.delete(url);
      revoke(url);
    };
  });
  await page.reload();
  await login(page, credentials.code);
  await page.waitForFunction(() => document.querySelector(".item img")?.naturalWidth);
  const timings = await page.evaluate(() => {
    let grouped = 0;
    const original = modelOptions;
    window.modelOptions = rows => {
      grouped += rows.length;
      return original(rows);
    };
    const input = document.querySelector("#phrase");
    const times = [];
    for (const value of ["М", "Ма", "Мар", "Мари", "Марин"]) {
      input.value = value;
      const start = performance.now();
      input.dispatchEvent(new Event("input"));
      times.push(Math.round(performance.now() - start));
    }
    window.modelOptions = original;
    return {grouped, times};
  });
  assert.equal(timings.grouped, 5000);
  console.log("Five filters on 1000 entries, ms", timings.times, "grouped rows", timings.grouped);
  await page.fill("#phrase", "Марин");
  await page.selectOption("#availability", "stock");
  await page.locator("#phrase").blur();
  await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
  await page.waitForFunction(() => document.querySelectorAll(".item").length >= 40);
  await page.evaluate(() => window.scrollTo(0, 1300));
  await page.waitForFunction(() => [...document.querySelectorAll(".item img")].some(img =>
    img.naturalWidth && img.getBoundingClientRect().top > 0 && img.getBoundingClientRect().top < 500));
  const before = await page.evaluate(() => {
    window.firstCard = document.querySelector(".item");
    return {count: document.querySelectorAll(".item").length, scroll: scrollY, urls: [...liveUrls]};
  });
  const requests = photos;
  reuse = true;
  data.revision++;
  data.shops[0].name = "Новый магазин";
  await page.evaluate(() => reload(true));
  assert.deepEqual(lastBody, {revision: data.revision - 1, reuseLibrary: true, compactMedia: true});
  assert.equal(await page.evaluate(() => state.shops[0].name), "Новый магазин");
  assert.ok(await page.evaluate(() => firstCard === document.querySelector(".item")), "Unrelated update replaced cards");
  data.revision++;
  data.jobs = [{state: "В работе"}];
  await page.evaluate(() => reload(true));
  assert.ok(await page.evaluate(() => firstCard === document.querySelector(".item")));
  assert.match(await page.locator("#pendingJobs").textContent(), /· 1/);
  before.scroll = await page.evaluate(() => scrollY);
  reuse = false;
  fail = true;
  await assert.rejects(page.evaluate(() => reload(true)));
  assert.ok(await page.evaluate(() => firstCard === document.querySelector(".item")));
  fail = false;
  data.revision++;
  data.library[0].family_name = "Марин обновлена";
  await page.evaluate(() => reload(true));
  assert.equal(await page.locator(".item .name").first().textContent(), "Марин обновлена");
  assert.equal(await page.inputValue("#phrase"), "Марин");
  assert.equal(await page.inputValue("#availability"), "stock");
  assert.equal(await page.locator(".item").count(), before.count);
  assert.equal(await page.evaluate(() => scrollY), before.scroll);
  assert.deepEqual(await page.evaluate(() => [...liveUrls]), before.urls);
  assert.equal(photos, requests);
  assert.ok(await page.evaluate(() => [...document.querySelectorAll(".item img")].filter(img => {
    const rect = img.getBoundingClientRect();
    return rect.bottom > 0 && rect.top < innerHeight;
  }).every(img => img.naturalWidth && liveUrls.has(img.src))));
  await page.evaluate(() => {
    const api = figuresHub.api;
    figuresHub.api = async (...args) => {
      const response = await api(...args);
      if (args[1]?.background) {
        figuresHub.api = api;
        await new Promise(resolve => { window.release = resolve; });
      }
      return response;
    };
    window.older = reload(true);
  });
  await page.waitForFunction(() => window.release);
  data.revision++;
  data.library[0].family_name = "Марин · свежая версия";
  await page.evaluate(async () => {
    await reload();
    release();
    await older;
  });
  assert.equal(await page.locator(".item .name").first().textContent(), "Марин · свежая версия");
  assert.equal(photos, requests);
  await page.evaluate(() => scrollTo(0, 0));
  const path = await page.locator(".item img").first().getAttribute("data-photo");
  data.revision++;
  delete data.media[path];
  await page.evaluate(() => reload(true));
  assert.ok(await page.evaluate(url => !liveUrls.has(url), before.urls[0]));
  assert.equal(await page.locator('img[data-photo="' + path + '"][src]').count(), 0);
  await page.waitForFunction(() => document.querySelector(".item img")?.naturalWidth);
  const beforeRestore = photos;
  data.revision++;
  data.media[path] = Object.values(data.media)[0];
  await page.evaluate(() => reload(true));
  if (await page.locator(".item img").first().getAttribute("data-photo") !== path)
    await page.locator(".item").first().press("ArrowRight");
  await page.waitForFunction(() => document.querySelector(".item img")?.naturalWidth);
  assert.equal(photos, beforeRestore + 1);
  await page.click("#devices");
  await page.click("#lock");
  await page.waitForSelector("[name=pin]");
  assert.equal(await page.evaluate(() => liveUrls.size), 0);
  data = undefined;
  failPhoto = true;
  const beforeRetry = photos;
  await page.fill("[name=pin]", credentials.pin);
  await page.waitForFunction(() => document.querySelector(".item img")?.naturalWidth, null, {timeout: 3000});
  assert.deepEqual(lastBody, {compactMedia: true});
  assert.equal(await page.locator(".photo-next").count(), 0);
  assert.equal(photos, beforeRetry + 2);
  reuse = true;
  for (let i = 0; i < 2; i++) {
    data.revision++;
    await page.evaluate(() => reload(true));
  }
  assert.ok(await page.evaluate(() => document.querySelector(".item img")?.naturalWidth));
  assert.equal(photos, beforeRetry + 2);
  await compactMedia(page);
  await page.click("#devices");
  await page.click("#logout");
  await page.waitForSelector("[name=login]");
  assert.equal(await page.evaluate(() => liveUrls.size), 0);
  assert.equal(await page.locator(".item").count(), 0);
  console.log("Background gallery: unrelated changes, stale replies, failures, filters, scroll, grants and lock");
  await page.context().close();
}

async function run() {
  const browser = await chromium.launch({channel: "chrome", headless: true,
    args: ["--disable-background-networking", "--disable-sync", "--no-first-run"]});
  try {
    if (process.env.FH_TEST_GALLERY === "1") {
      await backgroundGallery(browser);
      assert.deepEqual(errors, []);
      return;
    }
    for (const [name, width, height] of [["desktop", 1440, 900], ["tablet", 820, 1180]]) {
      const localPage = await pageFor(browser, width, height, local);
      const page = await pageFor(browser, width, height, origin);
      await login(page, name === "desktop" ? credentials.code : credentials.backup);
      for (const [kind, p] of [["original", localPage], ["protected", page]]) {
        const click = selector => p.locator(selector).first().click();
        await p.locator(".item").first().waitFor();
        if (kind === "original") {
          assert.ok(await p.evaluate(async () => {
            const library = state.library;
            await reload(true);
            return library === state.library && !Object.hasOwn(state, "libraryToken");
          }));
        }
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
