const ACTIONS = { none: "Do nothing", move: "Move", copy: "Copy" };
const LOG_LINES = 1000;

export const $ = (selector, parent = document) => parent.querySelector(selector);

/* ---- Words and numbers ---- */

function size(bytes) {
  for (const [unit, name] of [[1e12, "TB"], [1e9, "GB"], [1e6, "MB"], [1e3, "kB"]]) {
    if (bytes >= unit) return `${(bytes / unit).toFixed(unit === 1e3 ? 0 : 1)}\u00a0${name}`;
  }
  return `${bytes}\u00a0B`;
}

export const percent = (fraction) => `${Math.floor((fraction ?? 0) * 100)}%`;

export function timeLeft(seconds) {
  if (seconds === null) return "";
  if (seconds < 60) return "less than a minute left";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min left`;
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours} h ${minutes % 60} min left` : `${Math.round(hours / 24)} days left`;
}

// Lines only break between the parts, so a number stays with its unit.
export const join = (first, ...rest) =>
  [first, ...rest.filter(Boolean).map((part) => part.replaceAll(" ", "\u00a0"))].join(" · ");

function describe(job) {
  const speed = job.speed ? `${size(job.speed)}/s` : "";
  if (job.state === "downloading") {
    switch (job.phase) {
      case "metadata":
        return "Getting the details of this magnet link from other peers";
      case "checking":
        return `Checking the files on the disk, ${percent(job.fraction)}`;
      case "downloading":
        if (!job.peers) return `Waiting for peers, ${percent(job.fraction)} done`;
        return join(
          `Downloading ${percent(job.fraction)}`,
          speed,
          timeLeft(job.seconds_left),
          `${job.peers} ${job.peers === 1 ? "peer" : "peers"}`,
        );
      case "finishing":
        return "Writing the last parts to the disk";
      default:
        return "Starting";
    }
  }
  if (job.state === "transferring") {
    const doing = `${job.action === "move" ? "Moving" : "Copying"} to ${job.destination}`;
    if (job.phase === "waiting") return `${doing}: waiting for its turn`;
    if (job.phase !== "copying") return doing;
    return join(`${doing} ${percent(job.fraction)}`, speed, timeLeft(job.seconds_left));
  }
  return outcome(job);
}

function outcome(job) {
  if (job.state === "failed") return `Failed: ${job.error}`;
  if (job.action === "none") return "Downloaded";
  const done = `${job.action === "move" ? "Moved" : "Copied"} to ${job.destination}`;
  return job.result ? `${done} · ${job.result}` : done;
}

/* ---- Talking to the server ---- */

// Relative addresses, so that the page also works behind a proxy and in a subfolder.
export async function call(method, path, body) {
  const options = { method };
  if (body instanceof FormData) options.body = body;
  else if (body) {
    options.body = JSON.stringify(body);
    options.headers = { "Content-Type": "application/json" };
  }
  let reply;
  try {
    reply = await fetch(path, options);
  } catch {
    throw new Error("The server cannot be reached");
  }
  if (reply.status === 204) return null;
  const answer = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(answer.error ?? `The server answered with error ${reply.status}`);
  return answer;
}

export function openSocket(path, onMessage, onChange) {
  let socket;
  let closed = false;
  let retry;
  const open = () => {
    socket = new WebSocket(new URL(path, location.href).href.replace(/^http/, "ws"));
    socket.onopen = () => onChange?.(true);
    socket.onmessage = (event) => onMessage(JSON.parse(event.data));
    socket.onclose = () => {
      if (closed) return;
      onChange?.(false);
      retry = setTimeout(open, 2000);
    };
  };
  open();
  return () => {
    closed = true;
    clearTimeout(retry);
    socket.close();
  };
}

export function complain(text, place = $("#messages")) {
  const line = document.createElement("p");
  const close = document.createElement("button");
  close.type = "button";
  close.textContent = "OK";
  close.onclick = () => line.remove();
  line.append(document.createTextNode(text), close);
  place.append(line);
}

/* ---- The two pickers: what to do, and where ---- */

let destinations = [];

class Choice {
  constructor(action, destination, to) {
    Object.assign(this, { action, destination, to });
    for (const [value, name] of Object.entries(ACTIONS)) action.add(new Option(name, value));
    action.addEventListener("change", () => this.#refresh());
  }

  setDestinations(chosen) {
    // A job can still name a destination that is no longer in the config.
    const names = chosen && !destinations.includes(chosen) ? [...destinations, chosen] : destinations;
    if (names.join("\n") !== [...this.destination.options].map((o) => o.value).join("\n")) {
      const before = this.destination.value;
      this.destination.replaceChildren(...names.map((name) => new Option(name, name)));
      if (names.includes(before)) this.destination.value = before;
    }
    for (const option of this.action.options) {
      option.disabled = option.value !== "none" && !names.length;
    }
  }

  // Only touches what differs: setting a value can close a list that is open right now.
  set({ action, destination }) {
    this.setDestinations(destination);
    if (this.action.value !== action) this.action.value = action;
    if (destination && this.destination.value !== destination) this.destination.value = destination;
    this.#refresh();
  }

  get() {
    const action = this.action.value;
    return { action, destination: action === "none" ? null : this.destination.value };
  }

  #refresh() {
    this.to.hidden = this.action.value === "none";
  }
}

/* ---- One job ---- */

class Row {
  constructor(job) {
    this.element = $("#job").content.cloneNode(true).firstElementChild;
    const part = (name) => $(`.${name}`, this.element);
    this.parts = Object.fromEntries(
      ["name", "size", "status", "seeding", "retry", "stop", "remove"].map((n) => [n, part(n)]),
    );
    this.progress = $("progress", this.element);
    this.choices = $(".choice", this.element);
    this.choice = new Choice(part("action"), part("destination"), part("to"));
    this.choice.setDestinations();
    this.choice.destination.value = newChoice.destination.value;
    this.saving = 0;

    for (const picker of [this.choice.action, this.choice.destination]) {
      picker.addEventListener("change", () => this.#change());
    }
    this.series = $(".series", this.element);
    this.show = part("show");
    this.season = part("season");
    this.note = part("note");
    this.show.addEventListener("change", () => this.#change({ show: this.show.value || null }));
    this.season.addEventListener("change", () =>
      this.#change({ season: this.season.value === "" ? null : Number(this.season.value) }),
    );
    this.parts.retry.onclick = () => this.#act("POST", `api/jobs/${job.id}/retry`);
    this.parts.stop.onclick = () => this.#act("POST", `api/jobs/${job.id}/stop-seeding`);
    this.parts.remove.onclick = () => this.#remove();
    this.update(job);
  }

  update(job) {
    this.job = job;
    const { name, size: sizeText, status, seeding, retry, stop, remove } = this.parts;
    const active = job.state === "downloading" || job.state === "transferring";

    setText(name, job.name);
    setText(sizeText, job.size === null ? "" : size(job.size));
    const finished = job.state === "done" && new Date(job.finished_at * 1000);
    const when = finished && finished.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    setText(status, join(describe(job), when));

    this.progress.hidden = !active;
    if (job.fraction === null) this.progress.removeAttribute("value");
    else this.progress.value = job.fraction;
    this.progress.setAttribute("aria-label", `Progress of ${job.name}`);

    seeding.hidden = !job.seeding;
    const speed = job.upload_speed && `${size(job.upload_speed)}/s`;
    const ratio = job.size && (job.uploaded / job.size).toFixed(2);
    setText(
      seeding,
      job.uploaded ? join("Seeding", speed, `${size(job.uploaded)} sent`, `ratio ${ratio}`) : "Seeding",
    );

    this.choices.hidden = !job.can_change;
    if (!this.saving) {
      this.choice.set(job);
      this.#showSeries(job.series);
    }
    retry.hidden = job.state !== "failed";
    stop.hidden = !job.seeding;
    remove.hidden = job.state === "transferring";
    setText(remove, job.state === "done" ? "Remove from list" : "Remove");
  }

  async #act(method, path, body) {
    try {
      const job = await call(method, path, body);
      if (job) show(job);
      return true;
    } catch (error) {
      complain(`${this.job.name}: ${error.message}`);
      return false;
    }
  }

  #showSeries(series) {
    this.series.hidden = !series;
    if (!series) return;
    const { show, season } = this;
    // Not while somebody is typing in it.
    if (document.activeElement !== show) show.value = series.show;
    if (document.activeElement !== season) season.value = series.season ?? "";
    season.placeholder = series.seasons;
    setText(
      this.note,
      series.problem ??
        `${series.added} new${series.skipped ? `, ${series.skipped} already there` : ""}`,
    );
    this.note.classList.toggle("problem", Boolean(series.problem));
  }

  async #change(series = {}) {
    this.saving += 1; // updates that arrive now still have the old choice
    await this.#act("PATCH", `api/jobs/${this.job.id}`, { ...this.choice.get(), ...series });
    this.saving -= 1;
    this.update(this.job);
  }

  async #remove() {
    let deleteFiles = false;
    if (this.job.state !== "done") {
      const dialog = $("#confirm");
      const checkbox = $("input", dialog);
      $(".name", dialog).textContent = this.job.name;
      checkbox.checked = false;
      dialog.returnValue = "cancel";
      dialog.showModal();
      await new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
      if (dialog.returnValue !== "remove") return;
      deleteFiles = checkbox.checked;
    }
    const removed = await this.#act("DELETE", `api/jobs/${this.job.id}?delete_files=${deleteFiles}`);
    if (removed) drop(this.job.id);
  }
}

export function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

/* ---- The lists ---- */

const rows = new Map();
const LIST = { downloading: "#active", transferring: "#active", failed: "#failed", done: "#done" };

function show(job) {
  const known = rows.get(job.id);
  const before = known?.job;
  const row = known ?? new Row(job);
  if (known) known.update(job);
  else rows.set(job.id, row);
  if (!before || LIST[before.state] !== LIST[job.state]) place(row);
  return before;
}

// In progress and failed in the order they were added, completed with the newest first.
function place(row) {
  const list = $(`${LIST[row.job.state]} ul`);
  const goesBefore = (other) =>
    row.job.state === "done" ? row.job.finished_at > other.finished_at : row.job.id < other.id;
  const next = [...rows.values()]
    .filter((other) => other !== row && other.element.parentNode === list && goesBefore(other.job))
    .map((other) => other.element);
  const first = [...list.children].find((element) => next.includes(element));
  list.insertBefore(row.element, first ?? null);
}

function drop(id) {
  rows.get(id)?.element.remove();
  rows.delete(id);
  dispatchEvent(new Event("jobs"));
}

// The completed downloads, the newest first.
export const completed = () =>
  [...rows.values()]
    .map((row) => row.job)
    .filter((job) => job.state === "done")
    .sort((a, b) => b.finished_at - a.finished_at);

let started = false; // whether the first full list has arrived

function receive(message) {
  if (message.type === "removed") return drop(message.id);
  if (message.type === "snapshot") {
    destinations = message.destinations;
    newChoice.setDestinations();
    if (!started) restoreChoice();
    const listed = new Set(message.jobs.map((job) => job.id));
    for (const id of [...rows.keys()]) if (!listed.has(id)) drop(id);
  }
  for (const job of message.jobs) {
    const before = show(job);
    const isOver = job.state === "done" || job.state === "failed";
    // A small torrent can be finished before the page has seen it at all.
    const wasOpen = before ? before.state !== job.state && LIST[before.state] === "#active" : started;
    if (isOver && wasOpen) notify(job.name, outcome(job), `job-${job.id}`);
  }
  started = true;
  dispatchEvent(new Event("jobs"));
}

/* ---- Adding ---- */

const newChoice = new Choice($("#action"), $("#destination"), $("#to"));

function restoreChoice() {
  const saved = JSON.parse(localStorage.getItem("choice") ?? "null");
  const usable = saved && (saved.action === "none" || destinations.includes(saved.destination));
  newChoice.set(usable ? saved : { action: "none", destination: destinations[0] });
}

for (const picker of [newChoice.action, newChoice.destination]) {
  picker.addEventListener("change", () =>
    localStorage.setItem("choice", JSON.stringify(newChoice.get())),
  );
}

async function addFiles(files) {
  const { action, destination } = newChoice.get(); // as it is now, not after the first upload
  for (const file of files) {
    const body = new FormData();
    body.append("file", file);
    body.append("action", action);
    if (destination) body.append("destination", destination);
    try {
      show(await call("POST", "api/torrents", body));
    } catch (error) {
      complain(`${file.name}: ${error.message}`);
    }
  }
}

$("#files").addEventListener("change", async (event) => {
  const files = [...event.target.files];
  event.target.value = ""; // so that the same file can be chosen again
  await addFiles(files);
});

$("#magnet").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    show(await call("POST", "api/magnets", { link: $("#link").value, ...newChoice.get() }));
    $("#link").value = "";
  } catch (error) {
    complain(error.message);
  }
});

// Files can be dropped anywhere. Without this, the browser would open them instead.
const hasFiles = (event) => event.dataTransfer?.types.includes("Files");
let dragDepth = 0; // enter and leave also fire for every element inside the page

function dragging(change) {
  dragDepth = Math.max(0, change ? dragDepth + change : 0);
  document.body.classList.toggle("dragging", dragDepth > 0);
}

addEventListener("dragenter", (event) => hasFiles(event) && dragging(1));
addEventListener("dragleave", (event) => hasFiles(event) && dragging(-1));
addEventListener("dragover", (event) => hasFiles(event) && event.preventDefault());
addEventListener("drop", (event) => {
  if (!hasFiles(event)) return;
  event.preventDefault();
  dragging(0);
  location.hash = "#torrents";
  addFiles([...event.dataTransfer.files]);
});

/* ---- Notifications ---- */

// Browsers only allow them on https pages and on localhost.
const canNotify = isSecureContext && "Notification" in window && "serviceWorker" in navigator;
const notifyButton = $("#notify");
const notifying = () =>
  canNotify && Notification.permission === "granted" && localStorage.getItem("notify") === "on";

function showNotifyButton() {
  const blocked = canNotify && Notification.permission === "denied";
  notifyButton.disabled = !canNotify || blocked;
  notifyButton.textContent = !canNotify
    ? "Notifications need https"
    : blocked
      ? "Notifications are blocked in the browser"
      : notifying()
        ? "Turn off notifications"
        : "Turn on notifications";
}

notifyButton.addEventListener("click", async () => {
  if (notifying()) localStorage.setItem("notify", "off");
  else if ((await Notification.requestPermission()) === "granted") {
    localStorage.setItem("notify", "on");
  }
  showNotifyButton();
});

// Phones only show notifications that come from a service worker. Browsers refuse to run one
// behind a self-signed certificate, but there the simple way works, at least on a computer.
const worker = canNotify
  ? navigator.serviceWorker.register("sw.js").then(
      () => navigator.serviceWorker.ready,
      () => null,
    )
  : null;

export async function notify(title, body, tag) {
  if (!notifying()) return;
  // The tag makes several open tabs show it only once.
  const options = { body, tag, icon: "icon.svg" };
  const registration = await worker;
  if (registration) await registration.showNotification(title, options);
  else new Notification(title, options).onclick = () => focus();
}

showNotifyButton();

/* ---- The log ---- */

const lines = $("#lines");
let closeLog = null;

function addLines(entries) {
  const atEnd = lines.scrollHeight - lines.scrollTop - lines.clientHeight < 40;
  for (const { time, level, text } of entries) {
    const line = document.createElement("div");
    const stamp = document.createElement("time");
    line.className = level;
    stamp.textContent = time;
    line.append(stamp, ` ${level.padEnd(7)} ${text}`);
    lines.append(line);
  }
  while (lines.childElementCount > LOG_LINES) lines.firstElementChild.remove();
  if (atEnd) lines.scrollTop = lines.scrollHeight; // stays put while reading further up
}

function toggleLog(open) {
  $("#log").hidden = !open;
  $("#log-toggle").setAttribute("aria-expanded", open);
  document.body.classList.toggle("with-log", open);
  closeLog?.();
  closeLog = null;
  lines.replaceChildren();
  if (open) {
    closeLog = openSocket(
      "ws/log",
      (message) => addLines(message.lines),
      (connected) => connected && lines.replaceChildren(), // the history comes again
    );
  }
}

$("#log-toggle").addEventListener("click", () => toggleLog($("#log").hidden));
$("#log-close").addEventListener("click", () => toggleLog(false));
$("#only-problems").addEventListener("change", (event) => {
  lines.classList.toggle("only-problems", event.target.checked);
  lines.scrollTop = lines.scrollHeight;
});

/* ---- The pages ---- */

function showPage() {
  const subtitles = location.hash === "#subtitles";
  $("#torrents-page").hidden = subtitles;
  $("#subtitles-page").hidden = !subtitles;
  $("h1").textContent = document.title = subtitles ? "Subtitles" : "Torrents";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === (subtitles ? "#subtitles" : "#torrents")) {
      link.setAttribute("aria-current", "page");
    } else link.removeAttribute("aria-current");
  }
}

addEventListener("hashchange", showPage);
showPage();

/* ---- Start ---- */

openSocket("ws", receive, (connected) => {
  $("#connection").textContent = connected ? "" : "Connection lost. Trying again…";
  $("#connection").classList.toggle("lost", !connected);
});
