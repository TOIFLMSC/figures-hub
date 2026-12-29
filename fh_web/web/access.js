"use strict";

const fullUI = typeof mountHub === "function";
const ui = id => document.getElementById(id);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
};
function button(label, action) {
  const node = element("button", label);
  node.type = "button";
  node.onclick = action;
  return node;
}

const loginWindow = Array.from(crypto.getRandomValues(new Uint8Array(32)),
  byte => byte.toString(16).padStart(2, "0")).join("");
let loginState = "";
let token = "", suspended = false, hiddenAt = 0, lastActive = 0;
let requests = new AbortController(), transitions = Promise.resolve(), heartbeat, leaving = false;
let offset = 0, scrollPosition = 0, selected = null, currentPhoto = 0;
let generation = 0, pendingSearch = null;
const urls = new Map();
const filters = ui("filters");

async function call(path, data, signal, keepalive = false) {
  const options = {
    cache: "no-store", redirect: "error", mode: "same-origin", credentials: "same-origin",
    headers: {"X-Figures": "1"}, signal, keepalive
  };
  if (token) options.headers["X-Window"] = token;
  if (path === "/access/state" || path === "/access/unlock") {
    options.headers["X-Login-Window"] = loginWindow;
    if (path === "/access/unlock") options.headers["X-Login-State"] = loginState;
  }
  if (data !== undefined) {
    options.method = "POST";
    if (path === "/hub" && data.action === "vk/import") options.headers["X-Figures-Import"] = "1";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const timeout = AbortSignal.timeout(path === "/access/check" ? 8000 : 45000);
  options.signal = signal ? AbortSignal.any([signal, timeout]) : timeout;
  const result = await fetch(path, options);
  if (!result.ok) throw Object.assign(new Error("Request failed"), {status: result.status, result});
  return result;
}

function access(action, data = {}, signal = requests.signal) {
  return call("/access/" + action, data, signal).then(response => response.json());
}

function cover() {
  if (fullUI) hideHub();
  else ui("app").hidden = true;
  ui("gate").hidden = false;
  requests.abort();
  requests = new AbortController();
  clearInterval(heartbeat);
  ++generation;
}

function clearPhotos() {
  for (const url of urls.values()) URL.revokeObjectURL(url);
  urls.clear();
}

function exit(action = "lock", message = "") {
  if (leaving) return;
  leaving = true;
  cover();
  if (fullUI) clearHub();
  selected = null;
  clearPhotos();
  for (const id of ["cards", "figure", "rows", "login", "total"]) ui(id)?.replaceChildren();
  filters.reset();
  ui("error").textContent = message;
  const done = token && call("/access/" + action, {}, undefined, true);
  if (action === "logout") {
    ui("login").textContent = "Завершаем сеанс…";
    done.then(() => restart()).catch(() => {
      ui("error").textContent = "Выход не подтверждён. Проверьте подключение.";
      ui("login").replaceChildren(button("Повторить выход", () => {
        leaving = false;
        exit("logout");
      }));
    });
    return;
  }
  token = "";
  if (done) done.catch(() => {});
  if (message) ui("login").append(button("Повторить подключение", () => location.reload()));
  else restart();
}

function restart() {
  if (fullUI) location.reload();
  else location.replace("/");
}

function field(form, name, label, type, autocomplete, length) {
  const row = element("label", label);
  const input = element("input");
  Object.assign(input, {name, type, autocomplete, required: true, maxLength: length,
    autocapitalize: "none", spellcheck: false});
  if (length === 6) {
    input.inputMode = "numeric";
    input.pattern = "[0-9]{6}";
  }
  row.append(input);
  form.append(row);
  return input;
}

function formFor(mode) {
  const form = element("form");
  if (mode === "full") {
    field(form, "login", "Логин", "text", "username", 96);
    field(form, "password", "Пароль", "password", "current-password", 512);
  }
  if (mode === "code") {
    const code = field(form, "code", "Код Google Authenticator", "text", "one-time-code", 6);
    const toggle = button("Использовать резервный код", () => {
      const backup = code.maxLength === 6;
      code.maxLength = backup ? 24 : 6;
      code.pattern = backup ? "[0-9a-f]{24}" : "[0-9]{6}";
      code.inputMode = backup ? "text" : "numeric";
      code.autocomplete = backup ? "off" : "one-time-code";
      code.value = "";
      code.parentNode.firstChild.textContent = backup ? "Резервный код" : "Код Google Authenticator";
      toggle.textContent = backup ? "Использовать Google Authenticator" : "Использовать резервный код";
      code.focus();
    });
    form.append(toggle);
  }
  if (mode === "pin") {
    const pin = field(form, "pin", "PIN-код · 6 цифр", "password", "off", 6);
    // Validate the entire paste instead of silently truncating it to six digits.
    pin.removeAttribute("maxlength");
    pin.oninput = pin.onchange = () => {
      if (form.isConnected && !submit.disabled && pin.validity.valid) form.requestSubmit();
    };
  }
  const submit = element("button", {full: "Войти", code: "Подтвердить", pin: "Разблокировать"}[mode]);
  submit.type = "submit";
  form.append(submit);
  form.onsubmit = async event => {
    event.preventDefault();
    if (!form.isConnected || submit.disabled || !form.checkValidity()) return;
    submit.disabled = true;
    const pin = form.elements.pin;
    if (pin) pin.readOnly = true;
    ui("error").textContent = "";
    try {
      const result = await access("unlock", Object.fromEntries(new FormData(form)));
      form.reset();
      if (!form.isConnected) return;
      if (result.state) {
        loginState = result.state;
        return formFor(result.mode);
      }
      loginState = "";
      token = result.window;
      ui("login").replaceChildren();
      if (document.hidden) {
        pendingSearch = false;
        return hide();
      }
      show();
      if (!fullUI) search();
    } catch (error) {
      if (!form.isConnected) return;
      if (pin) pin.value = "";
      if (error.status === 401) {
        const retry = await error.result.json().catch(() => null);
        if (!form.isConnected) return;
        if (!retry?.state || retry.mode !== mode) return disconnected();
        loginState = retry.state;
        const input = form.elements.password || form.elements.code || form.elements.pin;
        input.value = "";
        ui("error").textContent = "Проверьте введённые данные и повторите попытку.";
        input.focus();
      } else if (error.status === 409) {
        form.reset();
        ui("error").textContent = "Время входа истекло или доступ изменился. Начните заново.";
        return begin();
      } else if (error.status === 429) {
        ui("error").textContent = "Слишком много попыток. Подождите и повторите.";
      } else {
        ui("error").textContent = "Нет связи. Проверьте подключение и повторите попытку.";
      }
    } finally {
      if (pin) pin.readOnly = false;
      submit.disabled = false;
    }
  };
  ui("login").replaceChildren(form);
  form.querySelector("input").focus({preventScroll: true});
}

function disconnected() {
  exit("lock", "Нет связи. Проверьте подключение и повторите попытку.");
}

async function begin() {
  ui("login").replaceChildren();
  loginState = "";
  try {
    const result = await call("/access/state");
    const flow = await result.json();
    loginState = flow.state;
    formFor(flow.mode);
  } catch {
    disconnected();
  }
}

function failed(error, signal) {
  if (signal.aborted || leaving) return;
  if (error.status === 401) exit();
  else disconnected();
}

async function verify(action) {
  const signal = requests.signal;
  try {
    await access(action);
  } catch (error) {
    failed(error, signal);
  }
}

function show() {
  ui("gate").hidden = true;
  if (fullUI) mountHub();
  else ui("app").hidden = false;
  heartbeat = setInterval(() => verify("check"), 15000);
}

function transition(action) {
  transitions = transitions.then(() => {
    if (!leaving) return call("/access/" + action, {}, undefined, true);
  }).catch(error => {
    if (leaving) return;
    if (error.status === 401) exit();
    else disconnected();
  });
  return transitions;
}

function hide() {
  if (!token || suspended || leaving) return;
  suspended = true;
  hiddenAt = Date.now();
  cover();
  ui("login").textContent = "Проверяем доступ…";
  transition("sleep");
}

async function resume() {
  if (!suspended || document.hidden || leaving) return;
  suspended = false;
  if (Date.now() - hiddenAt >= 300000) return exit();
  const signal = requests.signal;
  await transition("resume");
  if (signal.aborted || document.hidden || leaving || suspended) return;
  ui("login").replaceChildren();
  show();
  if (fullUI) return;
  if (!ui("sessions").hidden) devices();
  if (pendingSearch !== null) search(pendingSearch);
  for (const img of ui("app").querySelectorAll("img[data-photo]")) {
    if (!img.src) photo(img, img.dataset.photo);
  }
}

document.addEventListener("visibilitychange", () => document.hidden ? hide() : resume());
window.addEventListener("pagehide", hide);
window.addEventListener("pageshow", resume);
for (const event of ["pointerdown", "keydown", "wheel", "touchmove", "scroll"]) {
  document.addEventListener(event, e => {
    if (!e.isTrusted || !token || !ui("gate").hidden || leaving || document.hidden) return;
    if (Date.now() - lastActive >= 12000) {
      lastActive = Date.now();
      verify("active");
    }
  }, {capture: true, passive: true});
}

async function photo(img, id) {
  img.dataset.photo = id;
  img.removeAttribute("src");
  const signal = requests.signal;
  try {
    if (!urls.has(id)) {
      const response = await call("/photo/" + id, undefined, signal);
      const blob = await response.blob();
      if (signal.aborted || !img.isConnected || img.dataset.photo !== id) return;
      if (!urls.has(id)) urls.set(id, URL.createObjectURL(blob));
    }
    img.src = urls.get(id);
  } catch (error) {
    if (error.status === 404) {
      img.alt = "Фото недоступно";
      return;
    }
    failed(error, signal);
  }
}

const money = (amount, currency = "RUB") => amount == null ? "Цена не указана" :
  amount.toLocaleString("ru", {style: "currency", currency, maximumFractionDigits: 2});
const statuses = {want: "К покупке", ordered: "Заказана", owned: "В коллекции"};
const sales = {stock: "В наличии", preorder: "Предзаказ", order: "Под заказ", archive: "Архив"};
function description(card) {
  return [card.favorite && "★ Избранное", statuses[card.collection], card.archived && "Архив"]
    .filter(Boolean).join(" · ");
}

function cardButton(card) {
  const node = button("", () => openCard(card, node));
  node.className = "card";
  if (card.photos.length) {
    const img = element("img");
    img.alt = "";
    node.append(img);
    photo(img, card.photos[0]);
  } else {
    node.append(element("span", "Без фото", "blank"));
  }
  node.append(element("span", card.title, "title"));
  if (description(card)) node.append(element("span", description(card)));
  const first = card.offers.find(offer => offer.price != null) || card.offers[0];
  node.append(element("span", money(first.price, first.currency), "price"));
  return node;
}

async function search(append = false) {
  pendingSearch = append;
  const turn = ++generation, signal = requests.signal;
  if (!append) {
    offset = 0;
    closeCard();
    ui("cards").replaceChildren();
    clearPhotos();
  }
  ui("more").hidden = true;
  ui("total").textContent = "Загружаем библиотеку…";
  try {
    const response = await call("/library", {
      query: filters.elements.query.value, favorite: filters.elements.favorite.checked,
      collection: filters.elements.collection.checked, offset
    }, signal);
    const result = await response.json();
    if (signal.aborted || turn !== generation) return;
    for (const card of result.cards) ui("cards").append(cardButton(card));
    pendingSearch = null;
    offset = result.next;
    ui("total").textContent = result.total ? "Фигурок: " + result.total : "Ничего не найдено";
    ui("more").hidden = offset >= result.total;
  } catch (error) {
    failed(error, signal);
  }
}

function openCard(card, source) {
  if (!selected) scrollPosition = window.scrollY;
  selected = source;
  const figure = ui("figure");
  figure.replaceChildren(element("h2", card.title));
  if (description(card)) figure.append(element("p", description(card)));
  const first = card.offers[0];
  const attributes = [first.character, first.franchise, first.maker, first.scale,
    first.height_cm && first.height_cm + " см"].filter(Boolean);
  if (attributes.length) figure.append(element("p", attributes.join(" · ")));
  ui("detail").hidden = false;
  currentPhoto = 0;
  if (card.photos.length) {
    const gallery = element("div", null, "gallery");
    const img = element("img");
    const counter = element("span");
    counter.setAttribute("aria-live", "polite");
    const showPhoto = delta => {
      currentPhoto = (currentPhoto + delta + card.photos.length) % card.photos.length;
      counter.textContent = (currentPhoto + 1) + " / " + card.photos.length;
      img.alt = card.title + " · " + counter.textContent;
      photo(img, card.photos[currentPhoto]);
    };
    gallery.append(img);
    if (card.photos.length > 1) {
      const nav = element("nav");
      nav.append(button("Назад", () => showPhoto(-1)), counter, button("Вперёд", () => showPhoto(1)));
      gallery.append(nav);
    }
    figure.append(gallery);
    showPhoto(0);
  }
  figure.append(element("h3", "Предложения"));
  for (const item of card.offers) {
    const offer = element("section", null, "offer");
    offer.append(element("strong", [item.vendor, item.variant].filter(Boolean).join(" · ") || item.name));
    offer.append(element("p", [money(item.price, item.currency), sales[item.status]].filter(Boolean).join(" · ")));
    if (item.total != null) offer.append(element("p", "С доставкой: " + money(item.total)));
    else if (item.total_range?.every(n => n != null)) {
      offer.append(element("p", "Оценка с доставкой: " + item.total_range.map(n => money(n)).join(" – ")));
    }
    if (item.deposit) offer.append(element("p", "Предоплата: " + money(item.deposit)));
    if (item.deadline) offer.append(element("small", "До " + item.deadline));
    if (item.photo_scope === "shared") offer.append(element("small", "Общий альбом публикации"));
    figure.append(offer);
  }
  ui("detail").scrollTop = 0;
  ui("back").focus({preventScroll: true});
  if (innerWidth < 800) window.scrollTo(0, 0);
}

function closeCard() {
  ui("detail").hidden = true;
  ui("figure").replaceChildren();
  if (selected) {
    selected.focus({preventScroll: true});
    window.scrollTo(0, scrollPosition);
    selected = null;
  }
}

async function devices(target) {
  const signal = requests.signal;
  if (fullUI) showSessions(true);
  else ui("views").hidden = true;
  ui("sessions").hidden = false;
  ui("rows").textContent = "Загружаем…";
  try {
    const result = target ? await access("revoke", {target}) : await access("devices");
    if (signal.aborted || ui("sessions").hidden) return;
    ui("rows").replaceChildren();
    for (const item of result.devices) {
      const row = element("div");
      row.append(element("strong", item.name + (item.current ? " · это устройство" : "")),
        element("small", new Date(item.used * 1000).toLocaleString("ru")));
      if (!item.current) row.append(button("Завершить", () => devices(item.id)));
      ui("rows").append(row);
    }
    if (result.devices.length > 1) {
      ui("rows").append(button("Завершить все остальные", () => devices("others")));
    }
  } catch (error) {
    failed(error, signal);
  }
}

filters.onsubmit = event => { event.preventDefault(); search(); };
filters.onchange = event => { if (event.target.type === "checkbox") search(); };
ui("more").onclick = () => search(true);
ui("back").onclick = closeCard;
ui("devices").onclick = () => devices();
ui("close").onclick = () => {
  if (fullUI) showSessions(false);
  else {
    ui("sessions").hidden = true;
    ui("views").hidden = false;
    ui("devices").focus();
  }
};
ui("logout").onclick = () => exit("logout");
ui("lock").onclick = () => exit();
begin();
