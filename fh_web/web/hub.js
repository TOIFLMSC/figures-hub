
// Loaded with access.js. The window key stays inside the gate closure.
const scriptNonce = document.currentScript.nonce;
const gateStyles = document.querySelector('link[href="/access.css"]');
const shell = ui("app");
const hub = element("div");
const sheet = element("style");
const images = new Map();
let media = {}, mounted = false, prompt = null, watching, revision, initial;
let photoObserver, visibleImages;
hub.hidden = true;
document.body.append(hub);
document.head.append(sheet);
shell.id = "sessionControls";
shell.hidden = true;
const account = ui("devices");
shell.replaceChildren(shell.querySelector("header"), ui("sessions"));
shell.querySelector("header").replaceChildren(ui("lock"));
ui("sessions").hidden = false;

function showSessions(open) {
  gateStyles.disabled = !open;
  sheet.disabled = open;
  shell.hidden = !open;
  hub.hidden = open;
  if (open) ui("close").focus();
  else account.focus();
}

function hideHub() {
  initial = null;
  gateStyles.disabled = false;
  sheet.disabled = true;
  hub.hidden = true;
  shell.hidden = true;
  if (prompt) prompt.close();
  if (ui("status")) ui("status").textContent = "";
  for (const dialog of hub.querySelectorAll("dialog[open]")) dialog.close();
  for (const img of hub.querySelectorAll("img[data-photo]")) img.removeAttribute("src");
  for (const pending of images.values()) pending.then(url => URL.revokeObjectURL(url)).catch(() => {});
  images.clear();
}

function clearHub() {
  photoObserver?.disconnect();
  visibleImages?.disconnect();
  watching?.abort();
  window.figuresHub?.dispose?.();
  hub.replaceChildren();
  revision = undefined;
  initial = null;
  media = {};
  delete window.figuresHub;
  document.title = "Figures Hub";
}

async function mountHub() {
  const signal = requests.signal;
  try {
    if (mounted) {
      sheet.disabled = false;
      showSessions(false);
      for (const img of hub.querySelectorAll("img[data-photo]")) visibleImages.observe(img);
      window.figuresHub.reload();
      return;
    }
    // Start the protected state request while the original client is in transit.
    initial = hubRequest("state").then(data => ({data}), error => ({error}));
    const source = await call("/hub", {}, signal).then(res => res.json());
    if (signal.aborted) return;
    const template = document.createElement("template");
    template.innerHTML = source.html;
    template.content.querySelectorAll("script,link,title,meta").forEach(node => node.remove());
    hub.replaceChildren(template.content);
    hub.querySelector(".top").append(account);
    account.className = "demo";
    sheet.textContent = source.styles.join("\n") + "\n[hidden]{display:none!important}";
    sheet.disabled = false;
    gateStyles.disabled = true;
    hub.hidden = false;
    watching = new AbortController();
    window.figuresHub = {api: hubRequest, devices, photo: switchImage, acceptState,
      active: () => ui("gate").hidden && !suspended && !leaving,
      hasPhoto: path => Object.hasOwn(media, path)};
    visibleImages = new IntersectionObserver(entries => {
      for (const entry of entries) if (entry.isIntersecting) loadImage(entry.target);
    }, {rootMargin: "250px"});
    photoObserver = new MutationObserver(() => {
      for (const img of hub.querySelectorAll("img[data-photo]:not([src])")) visibleImages.observe(img);
    });
    photoObserver.observe(hub, {childList: true, subtree: true});
    for (const code of source.scripts) {
      const script = element("script", code);
      script.nonce = scriptNonce;
      document.head.append(script);
      script.remove();
    }
    mounted = true;
    if (!window.figuresHub.ready) throw new Error("Missing app");
    hub.addEventListener("click", event => {
      if (event.target.closest("#bot,#login,#vkConnect,#vkPair,#reconcileNotices")) {
        event.preventDefault();
        event.stopImmediatePropagation();
        tell("Это действие доступно только на домашнем ПК.");
        return;
      }
      const link = event.target.closest("a[href]");
      if (!link || link.getAttribute("href").startsWith("#")) return;
      if (!["https:", "http:"].includes(link.protocol) || link.origin === location.origin) {
        event.preventDefault();
      }
    }, {capture: true, signal: watching.signal});
  } catch (error) {
    failed(error, signal);
  }
}

function switchImage(img, path) {
  if (img.dataset.photo !== path) {
    img.removeAttribute("src");
    img.dataset.photo = path;
  }
  if (!img.hasAttribute("src")) visibleImages.observe(img);
}

async function loadImage(img) {
  const signal = requests.signal;
  const path = img.dataset.photo;
  const id = Object.hasOwn(media, path) && media[path];
  if (!id || signal.aborted || leaving || suspended) {
    if (!id) img.hidden = true;
    return;
  }
  visibleImages.unobserve(img);
  if (!images.has(id)) {
    images.set(id, call("/photo/" + id, undefined, signal)
      .then(res => res.blob()).then(blob => URL.createObjectURL(blob)));
  }
  try {
    const url = await images.get(id);
    if (!signal.aborted && img.dataset.photo === path && img.isConnected) {
      img.hidden = false;
      img.src = url;
    }
  } catch (error) {
    if (signal.aborted) return;
    if (error.status === 401) exit();
    else if (img.dataset.photo === path) img.dispatchEvent(new Event("error"));
  }
}

function confirmAction(label, signal) {
  return new Promise((resolve, reject) => {
    if (signal.aborted || prompt) return reject(new Error("Подтверждение отменено."));
    const dialog = element("dialog");
    const form = element("form", null, "panel stack");
    form.append(element("h2", label));
    const pin = field(form, "pin", "Подтвердите действие шестизначным PIN", "password", "off", 6);
    const submit = element("button", "Подтвердить", "btn primary");
    submit.type = "submit";
    form.append(submit, button("Отмена", () => dialog.close()));
    dialog.append(form);
    hub.append(dialog);
    prompt = dialog;
    dialog.onclose = () => {
      form.reset();
      dialog.remove();
      prompt = null;
      reject(new Error("Подтверждение отменено."));
    };
    form.onsubmit = event => {
      event.preventDefault();
      resolve(pin.value);
      dialog.close();
    };
    dialog.showModal();
    pin.focus();
  });
}

async function hubRequest(action, body = {}) {
  const signal = requests.signal;
  async function send(data) {
    try {
      const response = await call("/hub", data, signal);
      if (response.headers.get("content-type") === "application/gzip") {
        const stream = response.body.pipeThrough(new DecompressionStream("gzip"));
        return new Response(stream).json();
      }
      return await response.json();
    } catch (error) {
      if (error.status === 401) failed(error, signal);
      const info = await error.result?.json().catch(() => null);
      throw new Error(info?.detail || "Действие не выполнено. Проверьте связь и обновите страницу.");
    }
  }
  if (action === "state" && initial && !body.background) {
    const first = initial;
    initial = null;
    const {data, error} = await first;
    if (error) throw error;
    if (signal.aborted) throw new Error("Сеанс приостановлен.");
    return data;
  }
  if (action === "state" && body.background) body = revision === undefined ? {} : {revision};
  const params = {action, body};
  const limit = action === "vk/import" ? 7999800 : 262000;
  if (new TextEncoder().encode(JSON.stringify(params)).length > limit) throw new Error("Слишком большой запрос. Сократите данные.");
  let result = await send(params);
  while (action === "state" && result.pending && !signal.aborted) {
    if (ui("status")) ui("status").textContent = "Загружаем библиотеку…";
    await new Promise(resolve => setTimeout(resolve, 900));
    result = await send(params);
  }
  if (signal.aborted) throw new Error("Сеанс приостановлен.");
  if (result.challenge) {
    const pin = await confirmAction(result.label, signal);
    if (signal.aborted) throw new Error("Сеанс приостановлен.");
    return send({...params, challenge: result.challenge, pin});
  }
  if (action === "state") {
    if (result.unchanged) return null;
    // Until the renderer accepts the result a later poll must request the full state.
    revision = undefined;
  }
  return result;
}

function acceptState(result) {
  revision = result.revision;
  delete result.revision;
  media = result.media;
  delete result.media;
  for (const pending of images.values()) pending.then(url => URL.revokeObjectURL(url)).catch(() => {});
  images.clear();
}
