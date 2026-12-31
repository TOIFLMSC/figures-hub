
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
  revision = undefined;
  media = {};
  visibleImages?.disconnect();
  gateStyles.disabled = false;
  sheet.disabled = true;
  hub.hidden = true;
  shell.hidden = true;
  if (prompt) prompt.close();
  if (ui("status")) ui("status").textContent = "";
  for (const dialog of hub.querySelectorAll("dialog[open]")) dialog.close();
  for (const img of hub.querySelectorAll("img[data-photo]")) img.removeAttribute("src");
  for (const image of images.values()) if (image.url) URL.revokeObjectURL(image.url);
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
    photoObserver = new MutationObserver(records => {
      for (const record of records) {
        for (const node of record.removedNodes) trackPhotos(node, false);
        for (const node of record.addedNodes) trackPhotos(node, true);
      }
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

function trackPhotos(node, added) {
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  function track(img) {
    if (!added && !img.isConnected) visibleImages.unobserve(img);
    else if (added && img.isConnected && !img.hasAttribute("src")) switchImage(img, img.dataset.photo);
  }
  if (node.matches("img[data-photo]")) track(node);
  else for (const img of node.querySelectorAll("img[data-photo]")) track(img);
}

function switchImage(img, path) {
  if (img.dataset.photo !== path) {
    img.removeAttribute("src");
    img.dataset.photo = path;
  }
  if (img.hasAttribute("src")) return;
  const cached = images.get(path);
  if (cached?.url) {
    img.hidden = false;
    img.src = cached.url;
  } else if (img.isConnected) visibleImages.observe(img);
}

async function fetchPhoto(path, image, signal) {
  const read = async () => (await call("/photo/" + image.id, undefined, signal)).blob();
  const current = () => !signal.aborted && images.get(path) === image && media[path] === image.id;
  let blob;
  try {
    blob = await read();
  } catch (error) {
    const temporary = error.status === 408 || error.status >= 500 ||
      error instanceof TypeError || error.name === "TimeoutError";
    if (!temporary || !current()) throw error;
    // Retry once for all cards sharing the photo, only while a frame still needs it.
    await new Promise(resolve => setTimeout(resolve, 250));
    if (!current()) return;
    if (![...image.targets].some(img => img.isConnected && img.dataset.photo === path)) {
      images.delete(path);
      return;
    }
    blob = await read();
  }
  if (current()) image.url = URL.createObjectURL(blob);
}

async function loadImage(img) {
  const signal = requests.signal;
  const path = img.dataset.photo;
  const id = Object.hasOwn(media, path) && media[path];
  if (!img.isConnected || !id || signal.aborted || leaving || suspended) {
    if (!id) img.hidden = true;
    return;
  }
  visibleImages.unobserve(img);
  let image = images.get(path);
  if (!image) {
    image = {id, targets: new Set()};
    images.set(path, image);
    image.pending = fetchPhoto(path, image, signal).catch(error => {
      if (images.get(path) === image) images.delete(path);
      throw error;
    }).finally(() => { delete image.targets; });
  }
  image.targets?.add(img);
  try {
    await image.pending;
    if (!signal.aborted && images.get(path) === image && img.dataset.photo === path && img.isConnected) {
      img.hidden = false;
      img.src = image.url;
    }
  } catch (error) {
    if (signal.aborted) return;
    if (error.status === 401) exit();
    else if (media[path] === id && img.isConnected && img.dataset.photo === path) img.dispatchEvent(new Event("error"));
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

function expandMedia(result) {
  // Match the server projection: only values under photo fields have grants.
  const fields = new Set(["photos", "shared_photos", "gallery_cache", "portrait", "family_cover"]);
  const paths = new Set();
  function collect(value, image) {
    if (typeof value === "string") {
      if (image && /^\/api\/media\/[a-f0-9]{64}\.(?:jpg|png|webp)$/.test(value)) paths.add(value);
    } else if (Array.isArray(value)) {
      for (const item of value) collect(item, image);
    } else if (value && typeof value === "object") {
      for (const key of Object.keys(value)) collect(value[key], image || fields.has(key));
    }
  }

  const {library, mediaIds, media} = result;
  const invalid = new Error("Не удалось загрузить фотографии. Повторите загрузку.");
  if (!Array.isArray(library) || !Array.isArray(mediaIds) || !media || typeof media !== "object" ||
      Array.isArray(media) || result.reuseLibrary || result.reuseMedia) throw invalid;
  collect(library, false);
  if (paths.size !== mediaIds.length || mediaIds.some(id => typeof id !== "string" || !id)) throw invalid;
  const sorted = [...paths].sort();
  if (sorted.some(path => Object.hasOwn(media, path))) throw invalid;
  sorted.forEach((path, index) => { media[path] = mediaIds[index]; });
  delete result.mediaIds;
}

async function hubRequest(action, body = {}) {
  const signal = requests.signal;
  const background = action === "state" && body.background;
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
  if (background) body = revision === undefined ? {} : {revision, reuseLibrary: true};
  if (action === "state") body = {...body, compactMedia: true};
  const params = {action, body};
  const limit = action === "vk/import" ? 7999800 : 262000;
  if (new TextEncoder().encode(JSON.stringify(params)).length > limit) throw new Error("Слишком большой запрос. Сократите данные.");
  let result = await send(params);
  while (action === "state" && result.pending && !signal.aborted) {
    if (!background && ui("status")) ui("status").textContent = "Загружаем библиотеку…";
    await new Promise(resolve => setTimeout(resolve, 900));
    if (signal.aborted) break;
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
    if (Object.hasOwn(result, "mediaIds")) expandMedia(result);
  }
  return result;
}

function acceptState(result) {
  revision = result.revision;
  delete result.revision;
  if (result.reuseMedia === true) {
    delete result.reuseMedia;
    return false;
  }
  const previous = media;
  media = result.media;
  delete result.media;
  for (const [path, image] of images) {
    if (media[path] === image.id) continue;
    images.delete(path);
    if (image.url) URL.revokeObjectURL(image.url);
  }
  const changed = Object.keys(previous).some(path => media[path] !== previous[path]) ||
    Object.keys(media).some(path => !Object.hasOwn(previous, path));
  if (changed) {
    for (const img of hub.querySelectorAll("img[data-photo]")) {
      const path = img.dataset.photo;
      if (media[path] !== previous[path]) img.removeAttribute("src");
      if (!img.hasAttribute("src")) switchImage(img, path);
    }
  }
  return changed;
}
