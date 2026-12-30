import {
  $, call, complain as complainAt, completed, join, notify, openSocket, percent, setText, timeLeft,
} from "./app.js";

const complain = (text) => complainAt(text, $("#subtitle-messages"));
let languages = {}; // code -> name

/* ---- Choosing what to translate ---- */

const download = $("#download");
const from = $("#from");
const into = $("#into");
let videos = []; // of the chosen download: { info, box, select, note }
let chosen = null; // the id of the download that is shown

function listDownloads() {
  const jobs = completed();
  $("#nothing-to-translate").hidden = jobs.length > 0;
  $("#pick").hidden = !jobs.length;
  const options = [["", "Choose a download…"], ...jobs.map((job) => [String(job.id), job.name])];
  const same = [...download.options].map((o) => `${o.value} ${o.text}`).join("\n");
  if (same === options.map((option) => option.join(" ")).join("\n")) return;
  const before = download.value;
  download.replaceChildren(...options.map(([value, name]) => new Option(name, value)));
  download.value = options.some(([value]) => value === before) ? before : "";
  if (download.value !== before) lookAt("");
}

async function lookAt(id) {
  chosen = id;
  $("#order").hidden = true;
  setText($("#looking"), id ? "Looking for subtitles…" : "");
  if (!id) return;
  let found;
  try {
    found = await call("GET", `api/jobs/${id}/subtitles`);
  } catch (error) {
    if (chosen === id) setText($("#looking"), error.message);
    return;
  }
  if (chosen !== id) return; // another one was chosen in the meantime
  setText($("#looking"), "");
  showVideos(found);
}

function describeTrack(track) {
  const name = languages[track.language] ?? "Unknown language";
  const details = [
    track.forced && "only signs",
    track.sdh && "for the hard of hearing",
    !track.is_text && "pictures, cannot be translated",
    track.title && track.title !== name && track.title,
  ].filter(Boolean);
  return [name, ...details].join(" · ");
}

function showVideos(found) {
  videos = found.map((info) => {
    const element = $("#video").content.cloneNode(true).firstElementChild;
    const video = {
      info,
      element,
      box: $("input", element),
      select: $("select", element),
      note: $(".note", element),
    };
    $(".name", element).textContent = info.name;
    for (const track of info.tracks) {
      const option = new Option(describeTrack(track), track.id);
      option.disabled = !track.is_text;
      video.select.add(option);
    }
    video.usable = info.tracks.some((track) => track.is_text);
    video.select.hidden = !info.tracks.length;
    video.box.disabled = !video.usable;
    setText(
      video.note,
      info.problem ??
        (video.usable
          ? ""
          : info.tracks.length
            ? "These subtitles are pictures, which cannot be translated."
            : "No subtitles found."),
    );
    video.box.addEventListener("change", countOrders);
    video.select.addEventListener("change", () => {
      video.box.checked = true;
      countOrders();
    });
    return video;
  });
  $("#videos").replaceChildren(...videos.map((video) => video.element));
  listSources();
  $("#order").hidden = !videos.some((video) => video.usable);
  if ($("#order").hidden) {
    const problem = videos.length === 1 && videos[0].note.textContent;
    setText($("#looking"), problem || "None of these videos has subtitles that can be translated.");
  }
}

// The languages in the files first, with English on top because small models know it best.
function listSources() {
  const counts = new Map();
  for (const { info } of videos) {
    const here = info.tracks.filter((track) => track.is_text && track.language);
    for (const code of new Set(here.map((track) => track.language))) {
      counts.set(code, (counts.get(code) ?? 0) + 1);
    }
  }
  const present = [...counts].sort(
    ([a, x], [b, y]) => y - x || (b === "en") - (a === "en") || a.localeCompare(b),
  );
  const inFiles = document.createElement("optgroup");
  inFiles.label = "In these files";
  for (const [code, count] of present) {
    const many = videos.length > 1 ? ` (${count} of ${videos.length})` : "";
    inFiles.append(new Option(languages[code] + many, code));
  }
  const others = document.createElement("optgroup");
  others.label = "If the files do not say it";
  others.append(new Option("Let the model find out", ""));
  for (const [code, name] of byName()) {
    if (!counts.has(code)) others.append(new Option(name, code));
  }
  from.replaceChildren(...(present.length ? [inFiles] : []), others);
  const best = present.map(([code]) => code).filter((code) => code !== into.value);
  from.value = best.includes("en") ? "en" : (best[0] ?? "");
  chooseTracks();
}

// Full subtitles before the ones that also describe sounds, and those before only signs.
const cost = (track) => (track.forced ? 2 : 0) + (track.sdh ? 1 : 0);

function chooseTracks() {
  for (const { info, box, select } of videos) {
    const usable = info.tracks.filter((track) => track.is_text).sort((a, b) => cost(a) - cost(b));
    const fitting =
      (from.value && usable.find((track) => track.language === from.value)) ||
      usable.find((track) => !track.language);
    box.checked = Boolean(fitting);
    if (fitting ?? usable[0]) select.value = (fitting ?? usable[0]).id;
  }
  countOrders();
}

function orders() {
  return videos
    .filter((video) => video.box.checked)
    .map(({ info, select }) => {
      const track = info.tracks.find((track) => track.id === select.value);
      // What the file says about itself wins, for a track that was chosen by hand.
      return { video: info.video, track: track.id, source: track.language ?? (from.value || null) };
    });
}

function countOrders() {
  const count = orders().length;
  $("#order button[type=submit]").disabled = !count;
  setText(
    $("#order-note"),
    videos.length > 1 ? `${count} of ${videos.length} videos chosen` : count ? "" : "Nothing chosen",
  );
}

download.addEventListener("change", () => lookAt(download.value));
from.addEventListener("change", chooseTracks);
addEventListener("jobs", listDownloads);

$("#order").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#order button[type=submit]");
  button.disabled = true;
  try {
    const { added } = await call("POST", "api/translations", {
      job_id: Number(chosen),
      target: into.value,
      orders: orders(),
    });
    setText($("#order-note"), added ? "Added to the list below" : "Already in the list below");
  } catch (error) {
    complain(error.message);
  }
  button.disabled = false;
});

/* ---- The queue ---- */

const PHASES = {
  reading: "Reading the subtitle out of the video",
  studying: "Reading everything once, for the names and terms",
  translating: "Translating",
  checking: "Checking and correcting",
};
const items = new Map(); // id -> { item, element }
let received = false;

const about = (seconds) => {
  const left = timeLeft(seconds);
  return left && !left.startsWith("less") ? `about ${left}` : left;
};

function took(seconds) {
  const minutes = Math.round(seconds / 60);
  return minutes < 1 ? `${seconds} s` : timeLeft(seconds).replace(" left", "");
}

function describe(item) {
  switch (item.state) {
    case "running":
      return join(
        item.fraction === null
          ? PHASES[item.phase]
          : `${PHASES[item.phase]}, ${percent(item.fraction)}`,
        about(item.seconds_left),
      );
    case "waiting": {
      const left = about(item.seconds_left);
      return join("Waiting for its turn", left && `ready in ${left.replace(" left", "")}`);
    }
    case "failed":
      return `Failed: ${item.error}`;
    default:
      return join(`Saved as ${item.output}`, `took ${took(item.seconds)}`, item.model);
  }
}

function addItem(item) {
  const element = $("#translation").content.cloneNode(true).firstElementChild;
  $(".name", element).textContent = item.name;
  $(".size", element).textContent = `${item.source ?? "Unknown language"} → ${item.target}`;
  $(".retry", element).onclick = () => act("POST", item.id, "/retry");
  $(".remove", element).onclick = () => act("DELETE", item.id);
  $("progress", element).setAttribute("aria-label", `Progress of ${item.name}`);
  const row = { element };
  items.set(item.id, row);
  return row;
}

async function act(method, id, what = "") {
  try {
    await call(method, `api/translations/${id}${what}`);
  } catch (error) {
    complain(error.message);
  }
}

function receive(message) {
  const listed = new Set(message.items.map((item) => item.id));
  for (const [id, { element }] of items) {
    if (listed.has(id)) continue;
    element.remove();
    items.delete(id);
  }
  for (const item of message.items) {
    const row = items.get(item.id) ?? addItem(item);
    const { element } = row;
    const running = item.state === "running";
    const over = item.state === "done" || item.state === "failed";
    if (received && over && row.item && row.item.state !== item.state) {
      notify(item.name, describe(item), `translation-${item.id}`);
    }
    row.item = item;
    element.dataset.state = item.state;
    const progress = $("progress", element);
    progress.hidden = !running;
    if (item.fraction === null) progress.removeAttribute("value");
    else progress.value = item.fraction;
    setText($(".status", element), describe(item));
    setText($(".note", element), item.remark ?? "");
    $(".retry", element).hidden = item.state !== "failed";
    setText($(".remove", element), over ? "Remove from list" : "Cancel");
  }
  received = true;

  // Running, waiting in their order, failed, and then the finished ones with the newest first.
  const order = ["running", "waiting", "failed", "done"];
  const sorted = [...items.values()].sort(
    ({ item: a }, { item: b }) =>
      order.indexOf(a.state) - order.indexOf(b.state) ||
      (a.state === "done" ? b.finished_at - a.finished_at : a.id - b.id),
  );
  const list = $("#queue ul");
  sorted.forEach(({ element }, index) => {
    if (list.children[index] !== element) list.insertBefore(element, list.children[index] ?? null);
  });

  const open = having("running", "waiting");
  setText($("#translating"), open.length ? `(${open.length})` : "");
  $("#cancel-all").hidden = open.length < 2;
  $("#retry-failed").hidden = having("failed").length < 2;
  $("#clear-done").hidden = !having("done").length;
}

const having = (...states) =>
  [...items.values()].map((row) => row.item).filter((item) => states.includes(item.state));

$("#cancel-all").addEventListener("click", async () => {
  // The last ones first, so that no new one starts in between.
  for (const item of having("running", "waiting").reverse()) await act("DELETE", item.id);
});
$("#retry-failed").addEventListener("click", async () => {
  for (const item of having("failed")) await act("POST", item.id, "/retry");
});
$("#clear-done").addEventListener("click", async () => {
  for (const item of having("done")) await act("DELETE", item.id);
});

/* ---- The language model ---- */

const form = $("#llm form");
const field = form.elements;
const byName = () => Object.entries(languages).sort(([, a], [, b]) => a.localeCompare(b));
let saved = {};

function setModels(names, current) {
  const all = current && !names.includes(current) ? [current, ...names] : names;
  field.model.replaceChildren(
    ...(all.length ? [] : [new Option("Find the models first", "")]),
    ...all.map((name) => new Option(name, name)),
  );
  if (current) field.model.value = current;
}

function showSettings(settings) {
  saved = settings;
  for (const name of ["address", "reasoning", "batch", "target"]) field[name].value = settings[name];
  field.temperature.value = settings.temperature ?? "";
  field.extra.value = Object.keys(settings.extra).length ? JSON.stringify(settings.extra) : "";
  field.study.checked = settings.study;
  field.api_key.value = "";
  field.api_key.placeholder = settings.has_key ? "Saved. Leave empty to keep it" : "";
  field.forget_key.checked = false;
  $("#forget").hidden = !settings.has_key;
  setModels([...field.model.options].map((o) => o.value).filter(Boolean), settings.model);
  const ready = settings.address && settings.model;
  setText($("#llm-summary"), ready ? `${settings.model} at ${settings.address}` : "not set up yet");
  if (!ready) $("#llm").open = true;
}

function filledIn() {
  let extra = {};
  if (field.extra.value.trim()) {
    try {
      extra = JSON.parse(field.extra.value);
    } catch {
      throw new Error('The other parameters are not valid JSON. Example: {"top_p": 0.8}');
    }
  }
  return {
    address: field.address.value,
    api_key: field.api_key.value,
    forget_key: field.forget_key.checked,
    model: field.model.value,
    reasoning: field.reasoning.value,
    temperature: field.temperature.value === "" ? null : Number(field.temperature.value),
    extra,
    batch: Number(field.batch.value),
    study: field.study.checked,
    target: field.target.value,
  };
}

async function findModels() {
  const note = $("#models-note");
  setText(note, "Asking the server…");
  try {
    const { address, models } = await call("POST", "api/llm/models", filledIn());
    field.address.value = address;
    setModels(models, models.includes(field.model.value) ? field.model.value : models[0]);
    setText(
      note,
      models.length ? `${models.length} found` : "The server answers, but has no models yet",
    );
  } catch (error) {
    setText(note, error.message);
  }
}

$("#find-models").addEventListener("click", findModels);
for (const name of ["address", "api_key"]) {
  field[name].addEventListener("change", () => field.address.value.trim() && findModels());
}
$("#llm").addEventListener("toggle", (event) => {
  if (event.target.open && saved.address) findModels();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    showSettings(await call("PUT", "api/llm", filledIn()));
    into.value = saved.target;
    setText($("#llm-note"), "Saved");
  } catch (error) {
    setText($("#llm-note"), error.message);
  }
});

$("#test-llm").addEventListener("click", async (event) => {
  const result = $("#llm-test");
  result.replaceChildren();
  event.target.disabled = true;
  setText($("#llm-note"), "Translating three lines. The first time, the model may have to load…");
  try {
    const { before, after, seconds } = await call("POST", "api/llm/test", filledIn());
    setText($("#llm-note"), `It works, and took ${seconds} s`);
    result.append(
      ...before.map((line, index) => {
        const text = document.createElement("p");
        text.textContent = `${line} → ${after[index]}`;
        return text;
      }),
    );
  } catch (error) {
    setText($("#llm-note"), error.message);
  }
  event.target.disabled = false;
});

/* ---- Start ---- */

try {
  const { languages: known, ...settings } = await call("GET", "api/llm");
  languages = known;
  for (const select of [into, field.target]) {
    select.replaceChildren(...byName().map(([code, name]) => new Option(name, code)));
  }
  showSettings(settings);
  into.value = settings.target;
} catch (error) {
  complain(error.message);
}
openSocket("ws/translations", receive);
listDownloads();
