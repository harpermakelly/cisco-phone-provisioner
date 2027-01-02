"use strict";
let state, tab = "Phones", editing = null, timer;
let dirty = false, bar = [], opened = new Set(), clicked = null, shown = "", title = "";

const $ = (id) => document.getElementById(id);
// Builds elements with text nodes only, so data from files and phones can never become markup.
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k in el && k !== "list" && k !== "form") el[k] = v;
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  el.append(...kids.flat(Infinity).filter((k) => k != null && k !== false));
  return el;
}

async function api(method, path, body) {
  const raw = body instanceof Blob;
  let res;
  try {
    res = await fetch(path, {
      method, headers: { "X-Requested-With": "phoneprov" },
      body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
    });
  } catch { throw Object.assign(new Error("Can't reach the server. If you were logged out, log in on this page in another tab, then try again here."), { fields: {} }); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.error || (res.status === 401 ? "You are logged out. Log in on this page in another tab, then try again here." : "Request failed.")), { fields: data.fields || {} });
  return data;
}

function say(text, kind = "good") {
  const b = $("banner");
  b.hidden = !text; b.textContent = text || ""; b.className = kind;
}
function touch(on = true) { dirty = on; $("unsaved").hidden = !on; }
const fail = (e) => say(e.message, "bad");
const macText = (m) => m.match(/../g).join(":");
function ago(seen) {
  if (!seen) return "Not yet";
  const s = Math.max(0, Date.now() / 1000 - seen.time);
  const t = s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago`
    : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
  return `${t}, ${seen.ip}`;
}

function field(label, input, { hint, error } = {}) {
  if (error) input.setAttribute("aria-invalid", "true");
  return h("label", { className: "f" }, label, input,
    error ? h("span", { className: "err" }, error) : hint && h("span", { className: "hint" }, hint));
}
const text = (obj, key, props) =>
  h("input", { type: "text", autocomplete: "off", spellcheck: false, value: obj[key] ?? "",
    oninput: (e) => { obj[key] = e.target.value; changed(); }, ...props });
const pick = (obj, key, options, after) =>
  h("select", { onchange: (e) => { obj[key] = e.target.value; changed(); after?.(); } },
    options.map((o) => { const [v, t] = Array.isArray(o) ? o : [o, o];
      return h("option", { value: v, selected: String(obj[key]) === String(v) }, t); }));

async function load() { state = await api("GET", "/api/overview"); }
async function go(name) {
  if (dirty && !confirm("Leave without saving your changes?")) return;
  editing = null; draft = null; clip = null; hush(); touch(false); opened = new Set(); settingsErrors = {}; tab = name; say("");
  try { await load(); } catch (e) { fail(e); }
  render();
}

const PAGES = { Phones: () => phones(), "Phone book": () => phonebook(), Wallpapers: () => wallpapers(), Ringtones: () => ringtones(),
  Settings: () => settings(), Firmware: () => firmware(), Activity: () => activity() };
function render() {
  if (!state) return drawMenu([]);
  const here = editing ? "phone " + editing.original : tab, y = here === shown ? scrollY : 0;
  bar = []; clicked = null; shown = here;
  const body = editing ? editor() : PAGES[tab]();
  $("title").textContent = title;
  $("view").replaceChildren(...body, h("p", { className: "soft" }, `Version ${state.version}`));
  $("actions").replaceChildren(...bar.filter(Boolean));
  const sections = [...document.querySelectorAll("details.sec")];
  for (const s of sections) if (s.querySelector(".err")) { s.open = true; opened.add(s.id); }
  drawMenu(sections);
  scrollTo(0, y); mark();
}
// The pages on the left, and under the open one a link to each of its sections.
function drawMenu(sections) {
  $("tabs").replaceChildren(...Object.keys(PAGES).flatMap((t) => [
    h("button", { type: "button", "aria-current": t === tab && "page", onclick: () => go(t) }, t),
    ...(t === tab ? sections.map((s) => h("a", { href: "#" + s.id, className: "sub", onclick: (e) => { e.preventDefault(); show(s); } }, s.dataset.title)) : [])]),
    ...(state?.versions_page ? [h("a", { href: "/versions/", className: "out" }, "Versions and updates")] : []),
    ...(state?.can_log_out ? [h("button", { type: "button", onclick: logout }, "Log out")] : []));
}
async function logout() {
  if (dirty && !confirm("Log out without saving?")) return;
  try { const { url } = await api("POST", "/logout"); touch(false); if (url) location.href = url; else location.reload(); } catch (e) { fail(e); }
}
function show(s) { s.open = true; s.scrollIntoView(); clicked = s; mark(); }
function mark() {
  const all = [...document.querySelectorAll("details.sec")], y = $("top").getBoundingClientRect().bottom + 40;
  const now = clicked || all.filter((s) => s.getBoundingClientRect().top < y).pop() || all[0];
  for (const a of document.querySelectorAll("nav a.sub")) a.toggleAttribute("aria-current", a.hash === "#" + now?.id);
}
// A framed part of a page that starts closed. The hint says what's inside while it is.
function section(id, title, hint, ...kids) {
  const note = h("span", { className: "note" }, hint());
  return h("details", { className: "sec", id, open: opened.has(id), "data-title": title, ontoggle: (e) => {
    e.target.open ? opened.add(id) : opened.delete(id); note.textContent = hint(); mark(); } },
    h("summary", null, title, note), kids);
}
const table = (heads, rows) => h("div", { className: "scroll" }, h("table", null,
  h("thead", null, h("tr", null, heads.map((x) => h("th", { scope: "col" }, x)))), h("tbody", null, rows)));

// --- Phones ---------------------------------------------------------------
const newLine = () => ({ type: "line", extension: "", password: "", auth_name: "", display_name: "", label: "", ring_idle: "ring", ring_busy: "beep" });
const RINGS = [["ring", "Ring"], ["once", "Ring once"], ["beep", "Beep only"], ["flash", "Flash the light only"], ["silent", "Do nothing"]];
function edit(phone, original, notes = []) {
  editing = { phone: structuredClone(phone), original, notes, errors: {}, xml: "" };
  touch(false); opened = new Set(original ? [] : ["phone", "button-1"]);
  if (!editing.phone.buttons.length) editing.phone.buttons.push(newLine());
  say(""); render(); preview();
}
const add = (mac = "") => edit({ mac: mac && macText(mac), model: "7942", label: "", load: "", custom_xml: null, extras: [], buttons: [] }, null);
async function importFile(mac, original) {
  try { const r = await api("GET", `/api/phones/${mac}/import`); edit(r.phone, original, r.notes); touch(); }
  catch (e) { fail(e); }
}

// Restarts phones one after the other. The phone does it on key presses, so it must not be on a call.
async function restart(list) {
  if (!confirm(list.length > 1 ? `Restart ${list.length} phones? Each is out for a minute or two.` : `Restart ${list[0].label || macText(list[0].mac)}? It's out for a minute or two.`)) return;
  const bad = [];
  for (const p of list) {
    const name = p.label || macText(p.mac), path = `/api/phones/${p.mac}/restart`;
    say(`Restarting ${name}…`);
    try {
      let r = await api("POST", path, {});
      if (r.unsure) {
        if (!confirm(`${name} may be on a call: its Settings menu didn't open. Restart it anyway? On a call, the other side hears a few tones and the call is cut off.`)) { bad.push(`${name} was left alone.`); continue; }
        r = await api("POST", path, { force: true });
      }
    } catch (e) { bad.push(`${name}: ${e.message}`); }
  }
  try { await load(); if (!editing) render(); } catch { /* the message below still counts */ }
  say(bad.length ? bad.join(" ") : `${list.length > 1 ? "They are" : "It is"} restarting. The Phones page shows when ${list.length > 1 ? "each one" : "it"} is back.`, bad.length ? "bad" : "good");
}
const accessHint = (on) => `${on ? "Background, ringtone and the Restart button reach the phone through it." : "Background, ringtone and the Restart button can't reach the phone while it's off."}`;
// A password box that hides its text unless it's being edited.
const hidden = (obj, key) => text(obj, key, { type: "password", autocomplete: "new-password", maxLength: 32,
  onfocus: (e) => { e.target.type = "text"; }, onblur: (e) => { e.target.type = "password"; } });
const KEYLOCK = "With a password set, the Restart button may stop working, as the phone may ask for it.";
const NO_LOGIN = "The phone's web page can't have a password on these models. It shows details such as the phone's address and call statistics, and nothing can be changed there. Commands sent to the phone do need a sign-in, which this app handles.";

function phones() {
  const FILE = { ok: ["Ready", "good"], restart: ["Restart phone to apply", "warn"], toolong: ["A field is too long, edit to fix", "bad"], changed: ["Edited outside this app", "warn"], missing: ["File missing", "bad"] };
  const rows = state.phones.map((p) => h("tr", null,
    h("td", null, h("strong", null, p.label || "Unnamed"), h("br"), h("code", { className: "soft" }, macText(p.mac))),
    h("td", null, p.model),
    h("td", null, p.custom_xml ? "Hand-edited XML" : p.buttons.filter((b) => b.type === "line").map((b) => b.extension).join(", ")),
    p.restart === "busy" ? h("td", { className: "warn" }, "Restarting…")
      : p.restart ? h("td", { className: "bad" }, "It didn't restart, unplug it")
      : h("td", { className: FILE[p.file][1] }, FILE[p.file][0]),
    state.tftp_on && h("td", { className: p.seen ? "" : "soft" }, ago(p.seen)),
    h("td", { className: "act" },
      p.file === "changed" && h("button", { type: "button", onclick: () => importFile(p.mac, p.mac) }, "Load file"), " ",
      h("button", { type: "button", disabled: p.restart === "busy", "aria-label": `Restart ${p.label || macText(p.mac)}`, onclick: () => restart([p]) }, "Restart"), " ",
      h("button", { type: "button", onclick: () => edit(p, p.mac) }, "Edit"))));
  const out = [];
  const waiting = state.phones.filter((p) => p.file === "restart" && p.restart !== "busy");
  bar = [waiting.length > 1 && h("button", { type: "button", onclick: () => restart(waiting) }, `Restart the ${waiting.length} that need it`),
    h("button", { type: "button", className: "main", onclick: () => add() }, "Add phone")];
  title = "Phones";
  out.push(rows.length
    ? table(["Phone", "Model", "Extensions", "Config file", ...(state.tftp_on ? ["Last contact"] : []), ""], rows)
    : h("div", { className: "empty" }, h("p", null, state.found.length ? "Set up one of the phones found below, or add one by MAC address."
      : state.tftp_on ? "Add a phone by MAC address, or plug one in and it will show up here." : "Add a phone by MAC address.")));
  if (state.found.length) out.push(h("h3", null, "Found, not set up"),
    table(["MAC address", "What was found", ...(state.tftp_on ? ["Last contact"] : []), ""], state.found.map((f) => h("tr", null,
      h("td", null, h("code", null, macText(f.mac))),
      h("td", null, f.has_file ? "Existing config file" : "Phone asked for a config"),
      state.tftp_on && h("td", null, ago(f.seen)),
      h("td", { className: "act" }, h("button", { type: "button", onclick: () => f.has_file ? importFile(f.mac, null) : add(f.mac) },
        f.has_file ? "Import" : "Set up"))))));
  return out;
}

function changed() {
  if (!editing) return touch();
  touch();
  clearTimeout(timer); timer = setTimeout(preview, 300);
}
async function preview() {
  const e = editing;
  if (!e || e.phone.custom_xml != null) return;
  try { e.xml = (await api("POST", "/api/preview", { phone: e.phone })).xml; }
  catch (err) { e.xml = Object.keys(err.fields).length ? "" : err.message; }
  const box = $("preview");
  if (box && e === editing) box.textContent = e.xml || "The file appears here once the required fields are filled in.";
}

// What to set in FreePBX for this phone.
function guide() {
  const e = editing, b = e.phone.buttons.find((x) => x.type === "line"), ext = b?.extension || "the extension number";
  const step = (title, ...text) => h("li", null, h("strong", null, title), " ", text);
  return section("freepbx", "FreePBX settings for the 7942", () => "What to change there",
    h("ol", null,
      step("Add the extension.", "In FreePBX, open Extensions and add a SIP [chan_pjsip] extension. Use the number you'll type here."),
      step("Shorten the secret.", "On the General tab, replace the long secret with 12 or fewer letters and digits."),
      step("Turn off two settings.", "On the Advanced tab, set Force rport to No and Rewrite Contact to No. Without this the 7942 may not register."),
      step("Submit, then Apply Config.", "The phone can't register until the red Apply Config button is pressed."),
      step("Fill in this form.", `Use ${ext} and the same secret. Keep the name to ${limit("phoneLabel") || 11} characters or fewer.`),
      step("Restart the phone.", "Press Restart on the Phones page, or unplug it and plug it back in.")),
    h("p", { className: "soft" }, "After a factory reset the phone shows “Upgrading” while it loads its firmware, and restarts on its own. Give it 10 minutes before you unplug it."));
}

// Length limits depend on the model picked in the form.
const limit = (tag) => state.limits[editing.phone.model]?.[tag];
const cap = (tag) => limit(tag) ? { maxLength: limit(tag) } : {};
const tooLong = (v, tag) => (v || "").length > limit(tag) ? `This has ${v.length} characters. Use ${limit(tag)} or fewer, or the phone rejects its config.` : "";
function buttonFields(b, i) {
  const err = (k) => editing.errors[`buttons.${i}.${k}`];
  if (b.type === "line") { b.ring_idle ??= "ring"; b.ring_busy ??= "beep"; }  // phones saved by 1.0
  const kinds = i === 0 ? null : h("div", { className: "kind" }, field("Type", pick(b, "type",
    [["empty", "Not used"], ["line", "Line"], ["speeddial", "Speed dial"]], () => {
      editing.phone.buttons[i] = b.type === "line" ? newLine() : b.type === "speeddial" ? { type: "speeddial", number: "", label: "" } : { type: "empty" };
      render(); preview(); })));
  const body = b.type === "line" ? [
    field("Extension", text(b, "extension", { inputMode: "numeric" }), { error: err("extension"), hint: "The number in FreePBX" }),
    secret(b, err("password")),
    field("Caller name", text(b, "display_name", cap("displayName")), { error: err("display_name") || tooLong(b.display_name, "displayName"), hint: "Optional" }),
    field("Button label", text(b, "label", cap("featureLabel")), { error: err("label") || tooLong(b.label, "featureLabel"), hint: "Defaults to the extension" }),
    field("On an incoming call", pick(b, "ring_idle", RINGS)),
    field("When already on a call", pick(b, "ring_busy", RINGS)),
    field("Auth name", text(b, "auth_name"), { error: err("auth_name"), hint: "Only if it differs from the extension" }),
  ] : b.type === "speeddial" ? [
    field("Number", h("input", { type: "text", list: "known", autocomplete: "off", value: b.number, oninput: (e) => {
      b.number = e.target.value.trim(); changed();
      const hit = state.directory.find((d) => d.number === b.number), label = e.target.closest("details").querySelector("[data-label]");
      if (hit && !b.label) { b.label = hit.name; label.value = hit.name; } } }), { error: err("number"), hint: "Pick another phone or type a number" }),
    field("Label", text(b, "label", { "data-label": "", ...cap("featureLabel") }), { error: err("label") || tooLong(b.label, "featureLabel"), hint: "Defaults to the number" })] : [];
  return section(`button-${i + 1}`, `Button ${i + 1}`, () => b.type === "line" ? `Line ${b.extension}` : b.type === "speeddial" ? `Speed dial ${b.label || b.number}` : "Not used",
    kinds, h("div", { className: "grid" }, body));
}
function secret(b, error) {
  const input = text(b, "password", { type: "password", autocomplete: "new-password",
    onfocus: (e) => { e.target.type = "text"; }, onblur: (e) => { e.target.type = "password"; } });
  const long = b.password.length > 12;
  return field("Secret", input, { error: error || tooLong(b.password, "authPassword"), hint: long
    ? `${b.password.length} characters. Some 7942s fail above 12, so shorten it in FreePBX if it won't register.`
    : "Same as in FreePBX. Keep it to 12 characters or fewer." });
}

function editor() {
  const e = editing, p = e.phone, n = state.models[p.model];
  while (p.buttons.length < n) p.buttons.push({ type: "empty" });
  const loads = state.firmware.filter((f) => !f.boot).map((f) => f.name);
  if (p.load && !loads.includes(p.load)) loads.push(p.load);
  const raw = p.custom_xml != null;
  bar = [h("button", { type: "button", onclick: () => go("Phones") }, "Cancel"),
    e.original && h("button", { type: "button", onclick: () => dirty ? say("Save the phone first, then restart it.", "bad") : restart([p]) }, "Restart"), h("button", { className: "main", form: "form" }, "Save phone")];
  const form = h("form", { id: "form", onsubmit: save, noValidate: true },
    p.model === "7942" && guide(),
    section("phone", "Phone", () => [p.model, p.mac].filter(Boolean).join(", "), h("div", { className: "grid" },
      field("MAC address", text(p, "mac"), { error: e.errors.mac, hint: "On the back of the phone" }),
      field("Model", pick(p, "model", Object.keys(state.models), () => { p.buttons.length = Math.min(p.buttons.length, state.models[p.model]); e.errors = {}; render(); preview(); })),
      field("Name", text(p, "label", cap("phoneLabel")), { error: e.errors.label || tooLong(p.label, "phoneLabel"), hint: `Shown on the phone's screen.${limit("phoneLabel") ? ` ${limit("phoneLabel")} characters at most.` : ""}` }),
      field("Firmware", pick(p, "load", [["", `Default (${state.settings.default_load || "leave as is"})`], ...loads]), { error: e.errors.load }),
      !raw && field("Do Not Disturb", pick(p, "dnd", [["user", "Can be turned on at the phone"], ["off", "Always off"]]), { error: e.errors.dnd, hint: "Always off takes the DND button off this phone's screen" }))),
    !raw && [e.errors.buttons && h("p", { className: "err" }, e.errors.buttons),
      h("datalist", { id: "known" }, state.directory.filter((d) => d.number !== p.buttons[0].extension).map((d) => h("option", { value: d.number }, d.name))),
      p.buttons.slice(0, Math.max(n, p.buttons.length)).map(buttonFields),
      access(p, e.errors),
      extras(p.extras ??= [], e.errors)],
    section("file", "Config file", () => raw ? "Edited by hand" : "What the phone downloads",
      raw ? [h("p", { className: "soft" }, "This phone uses the XML below as is. Changes in Settings don't reach it."),
        e.errors.custom_xml && h("p", { className: "err" }, e.errors.custom_xml),
        h("textarea", { "aria-label": "Config XML", spellcheck: false, value: p.custom_xml, oninput: (ev) => { p.custom_xml = ev.target.value; touch(); } }),
        h("div", { className: "row" }, h("button", { type: "button", onclick: () => { if (confirm("Drop the hand-edited XML and use the form?")) { p.custom_xml = null; changed(); render(); preview(); } } }, "Use the form"))]
        : [h("pre", { id: "preview", tabIndex: 0 }, e.xml || "The file appears here once the required fields are filled in."),
          h("div", { className: "row" }, h("button", { type: "button", onclick: byHand }, "Edit XML by hand"))]),
    !raw && h("p", { className: "soft" }, `Time zone is ${state.settings.timezone}. It's the same for all phones, and you change it in `,
      h("button", { type: "button", className: "link", onclick: () => go("Settings") }, "Settings"), "."),
    e.original && h("div", { className: "row" }, h("button", { type: "button", className: "danger", onclick: remove }, "Delete phone")));
  title = e.original ? p.label || "Edit phone" : "Add phone";
  return [e.notes.length ? h("ul", { className: "notes" }, e.notes.map((x) => h("li", null, x))) : null, form].filter(Boolean);
}
// Settings has the same choices for all phones, this is one phone's exception.
function access(p, errors) {
  const s = state.settings, on = () => p.web_page === "default" ? s.web_access : p.web_page === "on";
  p.password_mode ||= "default"; p.web_page ||= "default"; p.admin_password ??= "";
  return section("access", "Passwords and access", () => p.password_mode === "default" && p.web_page === "default" ? "Same as in Settings" : "Set for this phone",
    h("div", { className: "grid" },
      field("Settings menu password", pick(p, "password_mode", [["default", `Same as in Settings (${s.admin_password ? "set" : "none"})`], ["own", "Its own password"], ["none", "No password"]], () => render()), { error: errors.password_mode, hint: "Locks the settings menu on the phone itself" }),
      p.password_mode === "own" && field("This phone's password", hidden(p, "admin_password"), { error: errors.admin_password, hint: `Typed on the phone's keypad. ${KEYLOCK}` }),
      field("Phone's web page", pick(p, "web_page", [["default", `Same as in Settings (${s.web_access ? "on" : "off"})`], ["on", "On"], ["off", "Off"]], () => render()), { error: errors.web_page, hint: accessHint(on()) })),
    h("p", { className: "soft" }, NO_LOGIN));
}
async function byHand() {
  try { editing.phone.custom_xml = (await api("POST", "/api/preview", { phone: editing.phone, reveal: true })).xml; editing.errors = {}; touch(); render(); }
  catch (e) { editing.errors = e.fields; render(); fail(e); }
}
async function save(ev) {
  ev.preventDefault();
  const e = editing;
  try {
    const p = await api(e.original ? "PUT" : "POST", e.original ? `/api/phones/${e.original}` : "/api/phones", e.phone);
    editing = null; touch(false); opened = new Set(); await load(); render();
    say(`Saved SEP${p.mac}.cnf.xml. Restart the phone to load it.`);
  } catch (err) { e.errors = err.fields || {}; render(); fail(err); document.querySelector("[aria-invalid=true]")?.focus(); }
}
async function remove() {
  if (!confirm("Delete this phone and its config file? A backup copy is kept.")) return;
  try { await api("DELETE", `/api/phones/${editing.original}`); editing = null; touch(false); await load(); render(); say("Phone deleted."); } catch (e) { fail(e); }
}

// Rows of config elements the form has no field for.
function extras(list, errors) {
  return section("extra", "Extra settings", () => list.length ? `${list.length} added` : "For anything not listed here",
    h("p", { className: "soft" }, "For anything the form doesn't cover. Give the element's path in the config file and its value, such as sipProfile/enableVad and true."),
    list.map((x, i) => h("div", { className: "row pair" },
      h("input", { type: "text", value: x.path, placeholder: "sipProfile/enableVad", "aria-label": "Element path", spellcheck: false, oninput: (e) => { x.path = e.target.value; changed(); } }),
      h("input", { type: "text", value: x.value, placeholder: "Value", "aria-label": "Value", spellcheck: false, oninput: (e) => { x.value = e.target.value; changed(); } }),
      h("button", { type: "button", onclick: () => { list.splice(i, 1); changed(); render(); } }, "Remove"),
      errors[`extras.${i}`] && h("span", { className: "err" }, errors[`extras.${i}`]))),
    h("div", { className: "row" }, h("button", { type: "button", onclick: () => { list.push({ path: "", value: "" }); touch(); render(); } }, "Add setting")));
}

// --- Phone book -------------------------------------------------------------
async function saveSettings(ev, s, done) {
  ev.preventDefault();
  try { const r = await api("PUT", "/api/settings", s); draft = null; settingsErrors = {}; touch(false); await load(); render();
    say(r.changed ? `${done} ${r.changed} phone file${r.changed > 1 ? "s" : ""} updated. Restart ${r.changed > 1 ? "those phones" : "that phone"} to apply.` : done); }
  catch (e) { settingsErrors = e.fields || {}; render(); fail(e); }
}
function phonebook() {
  const s = draft ??= structuredClone(state.settings), mine = state.directory.length - state.settings.phonebook.length;
  bar = [h("button", { className: "main", form: "form" }, "Save phone book")];
  title = "Phone book";
  return [h("p", { className: "soft" }, "Shows under the Directories button on every phone. "
      + (mine ? `Your ${mine} phone${mine > 1 ? "s are" : " is"} already in it.` : "Phones you set up are added by themselves.") + " New contacts appear without a restart."),
    h("form", { id: "form", className: "panel", noValidate: true, oninput: () => touch(), onsubmit: (ev) => saveSettings(ev, s, "Phone book saved.") },
      h("label", { className: "check" }, h("input", { type: "checkbox", checked: s.phonebook_on, onchange: (e) => { s.phonebook_on = e.target.checked; } }), "Show the phone book on the phones"),
      h("h3", null, "Other contacts"),
      s.phonebook.map((x, i) => h("div", { className: "row pair" },
        h("input", { type: "text", value: x.name, placeholder: "Name", "aria-label": "Name", oninput: (e) => { x.name = e.target.value; } }),
        h("input", { type: "text", value: x.number, placeholder: "Number", "aria-label": "Number", inputMode: "tel", oninput: (e) => { x.number = e.target.value; } }),
        h("button", { type: "button", onclick: () => { s.phonebook.splice(i, 1); touch(); render(); } }, "Remove"),
        settingsErrors[`phonebook.${i}`] && h("span", { className: "err" }, settingsErrors[`phonebook.${i}`]))),
      h("div", { className: "row" }, h("button", { type: "button", onclick: () => { s.phonebook.push({ name: "", number: "" }); touch(); render(); } }, "Add contact")))];
}

// --- Wallpapers ---------------------------------------------------------------
async function toGray(file) {
  const img = await createImageBitmap(file), W = 320, H = 196;
  const c = h("canvas", { width: W, height: H }), g = c.getContext("2d"), k = Math.max(W / img.width, H / img.height);
  g.fillStyle = "#fff"; g.fillRect(0, 0, W, H); g.imageSmoothingQuality = "high";
  g.drawImage(img, (W - img.width * k) / 2, (H - img.height * k) / 2, img.width * k, img.height * k);
  const d = g.getImageData(0, 0, W, H).data, out = new Uint8Array(W * H);
  for (let i = 0; i < out.length; i++) out[i] = 0.299 * d[4 * i] + 0.587 * d[4 * i + 1] + 0.114 * d[4 * i + 2];
  return new Blob([out]);
}
function wallpapers() {
  const input = h("input", { type: "file", accept: "image/*", onchange: async () => {
    const f = input.files[0]; if (!f) return;
    let pixels; try { pixels = await toGray(f); } catch { return say("That picture can't be opened.", "bad"); }
    try { await api("POST", `/api/wallpaper?name=${encodeURIComponent(f.name.replace(/\.[^.]*$/, ""))}`, pixels); await load(); render(); say("Picture added."); } catch (e) { fail(e); } } });
  bar = [h("label", { className: "file main" }, "Add picture", input)];
  title = "Wallpapers";
  return [h("p", { className: "soft" }, "For the 7941, 7942, 7961 and 7962. Pictures are cropped to 320 by 196 and turned gray to suit the screen. To use one, press Settings on the phone, then User Preferences, then Background Images. To set one on every phone, open Settings, then Background and ringtone."),
    state.wallpapers.length ? h("div", { className: "tiles" }, state.wallpapers.map((n) => h("figure", null,
      h("img", { src: `/api/wallpaper?name=${encodeURIComponent(n)}`, alt: "", width: 320, height: 196 }),
      h("figcaption", null, n, h("button", { type: "button", className: "danger", "aria-label": `Delete ${n}`, onclick: async () => {
        if (!confirm(`Delete ${n}?`)) return;
        try { await api("DELETE", `/api/wallpaper?name=${encodeURIComponent(n)}`); await load(); render(); say("Picture deleted."); } catch (e) { fail(e); } } }, "Delete")))))
      : h("div", { className: "empty" }, "No pictures yet. Add one and it appears in each phone's menu.")];
}

// --- Ringtones ------------------------------------------------------------------
const RATE = 8000, LONGEST = 16080;
let clip = null, playing = null, audio = null;
function hush() { try { playing?.stop(); } catch { /* it ended */ } playing = null; }
function play(samples) {
  hush(); audio ??= new AudioContext(); audio.resume();
  const b = audio.createBuffer(1, samples.length, RATE), s = audio.createBufferSource();
  b.copyToChannel(samples, 0); s.buffer = b; s.connect(audio.destination); s.start(); playing = s;
}
// Any audio file the browser can open, as mono samples at the phone's rate.
async function toMono(file) {
  const src = await new OfflineAudioContext(1, 1, 44100).decodeAudioData(await file.arrayBuffer());
  const ctx = new OfflineAudioContext(1, Math.max(1, Math.min(Math.ceil(src.duration * RATE), RATE * 600)), RATE), node = ctx.createBufferSource();
  node.buffer = src; node.connect(ctx.destination); node.start();
  return (await ctx.startRendering()).getChannelData(0);
}
// The chosen part, made loud enough for the phone and faded at both ends so it doesn't click.
function cut({ samples, start, length }) {
  const out = samples.slice(start, start + length), n = out.length, edge = Math.min(400, n >> 2);
  let mean = 0, peak = 0;
  for (const v of out) mean += v / n;
  for (let i = 0; i < n; i++) peak = Math.max(peak, Math.abs(out[i] -= mean));
  for (let i = 0; i < n; i++) out[i] *= (peak > 0.001 ? 0.9 / peak : 1) * Math.min(1, i / 40, (n - 1 - i) / edge);
  return out;
}
async function addRing(name, samples) {
  const pcm = new DataView(new ArrayBuffer(samples.length * 2));
  samples.forEach((v, i) => pcm.setInt16(2 * i, Math.round(Math.max(-1, Math.min(1, v)) * 32767), true));
  return api("POST", `/api/ringtone?name=${encodeURIComponent(name)}`, new Blob([pcm]));
}
// Sounds made here, to have something to pick from right away.
const tones = (list) => { const out = new Float32Array(LONGEST);
  for (const [at, freq, fall, level = 1] of list) for (let i = Math.floor(at * RATE), t = 0; i < LONGEST; i++, t += 1 / RATE)
    out[i] += level * Math.exp(-t / fall) * (Math.sin(2 * Math.PI * freq * t) + 0.35 * Math.sin(4 * Math.PI * freq * t));
  return out; };
const SAMPLES = {
  "Old telephone": () => Float32Array.from({ length: LONGEST }, (_, i) => { const t = i / RATE;
    return (Math.sin(2 * Math.PI * 1320 * t) + Math.sin(2 * Math.PI * 1610 * t)) * (0.55 + 0.45 * Math.sin(2 * Math.PI * 20 * t)) * Math.min(1, (2 - t) * 4); }),
  "Marimba": () => tones([[0, 523, .18], [.18, 659, .18], [.36, 784, .18], [.54, 1047, .25], [.9, 784, .18], [1.08, 1047, .4]]),
  "Door chime": () => tones([[0, 784, .5], [.65, 622, .8]]),
  "Digital": () => tones([0, .12, .24, .36, .9, 1.02, 1.14, 1.26].map((t, i) => [t, i % 2 ? 1568 : 1175, .05])),
};
function wave(c) {
  const g = c.getContext("2d"), s = clip.samples, W = c.width, H = c.height, k = W / s.length;
  const color = (v) => { c.style.color = `var(${v})`; return getComputedStyle(c).color; };
  g.clearRect(0, 0, W, H);
  const soft = color("--line"), on = color("--accent");
  for (let x = 0; x < W; x++) {
    let top = 0; const a = Math.floor(x / k), b = Math.max(a + 1, Math.floor((x + 1) / k)), step = Math.max(1, (b - a) >> 6);
    for (let i = a; i < b && i < s.length; i += step) top = Math.max(top, Math.abs(s[i]));
    g.fillStyle = a >= clip.start && a < clip.start + clip.length ? on : soft;
    g.fillRect(x, H / 2 - top * H / 2, 1, Math.max(1, top * H));
  }
}
function ringEditor() {
  const canvas = h("canvas", { width: 900, height: 90, className: "wave", "aria-hidden": "true" });
  const room = clip.samples.length - clip.length, note = h("span", { className: "soft" });
  const where = () => { note.textContent = `${(clip.start / RATE).toFixed(1)} to ${((clip.start + clip.length) / RATE).toFixed(1)} seconds`; };
  where(); requestAnimationFrame(() => wave(canvas));
  return h("form", { className: "panel", noValidate: true, onsubmit: async (ev) => {
      ev.preventDefault(); hush();
      if (state.ringtones.includes(clip.name.trim()) && !confirm(`Replace ${clip.name.trim()}?`)) return;
      try { const r = await addRing(clip.name, cut(clip)); clip = null; await load(); render(); say(`${r.name} is ready to pick on the phones.`); } catch (e) { fail(e); } } },
    canvas,
    room > 0 && h("label", { className: "f" }, "Pick the 2 seconds to use", h("input", { type: "range", min: 0, max: room, step: 80, value: clip.start,
      oninput: (e) => { clip.start = Number(e.target.value); where(); wave(canvas); }, onchange: () => play(cut(clip)) })),
    note,
    h("div", { className: "row" }, field("Name on the phone", h("input", { type: "text", value: clip.name, maxLength: 25, autocomplete: "off", oninput: (e) => { clip.name = e.target.value; } }))),
    h("div", { className: "row" }, h("button", { className: "main" }, "Save ringtone"),
      h("button", { type: "button", onclick: () => play(cut(clip)) }, "Play"),
      h("button", { type: "button", onclick: () => { clip = null; hush(); render(); } }, "Cancel")));
}
function ringtones() {
  const input = h("input", { type: "file", accept: "audio/*,.mp3,.wav,.m4a,.ogg,.flac", onchange: async () => {
    const f = input.files[0]; if (!f) return;
    hush(); say(`Opening ${f.name}…`);
    try { const samples = await toMono(f);
      clip = { samples, start: 0, length: Math.min(LONGEST, samples.length), name: f.name.replace(/\.[^.]*$/, "").replace(/[^A-Za-z0-9 '&().+-]+/g, " ").trim().slice(0, 25) };
      say(""); render(); } catch { say("That file can't be opened as audio. Try an MP3 or WAV.", "bad"); } } });
  const missing = Object.keys(SAMPLES).filter((n) => !state.ringtones.includes(n));
  bar = [h("label", { className: "file main" }, "Add audio file", input)];
  title = "Ringtones";
  return [h("p", { className: "soft" }, "Upload a song or sound and pick the 2 seconds to ring with, which is the longest these phones take. It repeats while the phone rings. To use one, press Settings on the phone, then User Preferences, then Rings. No restart is needed. To set one on every phone, open Settings, then Background and ringtone."),
    clip && ringEditor(),
    state.ringtones.length ? table(["Ringtone", ""], state.ringtones.map((n) => h("tr", null, h("td", null, n), h("td", { className: "act" },
      h("button", { type: "button", "aria-label": `Play ${n}`, onclick: async () => {
        try { const r = await fetch(`/api/ringtone?name=${encodeURIComponent(n)}`); if (!r.ok) throw new Error("That ringtone can't be played."); play(await toMono(await r.blob())); } catch (e) { fail(e); } } }, "Play"), " ",
      h("button", { type: "button", className: "danger", "aria-label": `Delete ${n}`, onclick: async () => {
        if (!confirm(`Delete ${n}? Phones that use it need another ring picked.`)) return;
        try { await api("DELETE", `/api/ringtone?name=${encodeURIComponent(n)}`); await load(); render(); say("Ringtone deleted."); } catch (e) { fail(e); } } }, "Delete")))))
      : h("div", { className: "empty" }, "No ringtones yet, so the phones say there is no list."),
    missing.length ? h("div", { className: "row" }, h("button", { type: "button", onclick: async () => {
      try { for (const n of missing) { const samples = SAMPLES[n](); await addRing(n, cut({ samples, start: 0, length: LONGEST })); } await load(); render(); say("Sample ringtones added."); } catch (e) { fail(e); } } }, "Add sample ringtones")) : null].filter(Boolean);
}

// --- Settings -------------------------------------------------------------
let settingsErrors = {}, draft = null;
const IANA = { Newfoundland: "America/St_Johns", Atlantic: "America/Halifax", Eastern: "America/New_York", Central: "America/Chicago",
  "Canada Central": "America/Regina", Mountain: "America/Denver", "US Mountain": "America/Phoenix", Pacific: "America/Los_Angeles",
  Alaskan: "America/Anchorage", Hawaiian: "Pacific/Honolulu", GMT: "Europe/London", "W. Europe": "Europe/Berlin",
  "E. Europe": "Europe/Bucharest", "AUS Eastern": "Australia/Sydney", "New Zealand": "Pacific/Auckland" };
function clockHint(zone) {
  const tz = IANA[zone.replace(/ Standard.*/, "")];
  return tz ? `Phones will show ${new Date().toLocaleTimeString([], { timeZone: tz, hour: "numeric", minute: "2-digit" })} now` : "";
}
// How far each phone is with the background and ringtone that were saved.
function given() {
  const { default_wallpaper: w, default_ring: r } = state.settings;
  if (!w && !r) return null;
  const cell = (t) => h("td", { className: t === "Set" ? "good" : /^(Waiting|Sending)/.test(t || "") ? "warn" : t ? "bad" : "soft" }, t || "Doesn't fit");
  return h("div", { id: "given" }, h("div", { style: "margin-top:14px" }, table(["Phone", ...(w ? ["Background"] : []), ...(r ? ["Ringtone"] : [])],
    state.phones.map((p) => h("tr", null, h("td", null, p.label || macText(p.mac)), w && cell(p.given.wallpaper), r && cell(p.given.ring))))),
    h("div", { className: "row" }, h("button", { type: "button", onclick: async () => {
      if (!confirm("Send both again? This replaces what was picked on the phones.")) return;
      try { await api("POST", "/api/defaults"); await load(); $("given")?.replaceWith(given() || ""); say("They are sent again within a few seconds."); } catch (e) { fail(e); } } }, "Send to all phones again")));
}
function settings() {
  const s = draft ??= structuredClone(state.settings), er = settingsErrors;
  const loads = state.firmware.filter((f) => !f.boot).map((f) => f.name);
  if (s.default_load && !loads.includes(s.default_load)) loads.push(s.default_load);
  const zones = state.timezones.includes(s.timezone) ? state.timezones : [s.timezone, ...state.timezones];
  const rules = s.dial_rules.map((r, i) => h("div", { className: "row", style: "margin-top:8px" },
    h("input", { type: "text", value: r.match, "aria-label": "Pattern", oninput: (e) => { r.match = e.target.value; } }),
    "wait", h("input", { type: "number", min: 0, max: 60, value: r.timeout, style: "width:5em", "aria-label": "Seconds to wait", oninput: (e) => { r.timeout = e.target.value; } }), "seconds",
    h("button", { type: "button", onclick: () => { s.dial_rules.splice(i, 1); touch(); render(); } }, "Remove"),
    er[`dial_rules.${i}`] && h("span", { className: "err" }, er[`dial_rules.${i}`])));
  bar = [h("button", { className: "main", form: "form" }, "Save settings")];
  title = "Settings";
  return [h("p", { className: "soft" }, "These apply to every phone. Saving rewrites their config files, and each phone picks up the change when it restarts."),
    h("form", { id: "form", noValidate: true, oninput: () => touch(), onsubmit: (ev) => saveSettings(ev, s, "Settings saved.") },
      section("pbx", "PBX", () => s.pbx_address, h("div", { className: "grid" },
        field("PBX address", text(s, "pbx_address"), { error: er.pbx_address }),
        field("SIP port", text(s, "sip_port", { inputMode: "numeric" }), { error: er.sip_port, hint: "5060 for PJSIP in FreePBX 17" }),
        field("Transport", pick(s, "transport", [["udp", "UDP"], ["tcp", "TCP"]])),
        field("Voicemail number", text(s, "voicemail_number"), { error: er.voicemail_number }),
        field("Codec", pick(s, "codec", state.codecs)))),
      section("clock", "Clock", () => s.timezone, h("div", { className: "grid" },
        field("Time server", text(s, "ntp_server"), { error: er.ntp_server }),
        field("Time zone", pick(s, "timezone", zones, () => render()), { hint: clockHint(s.timezone) }),
        field("Date format", pick(s, "date_format", state.date_formats), { hint: "A means a 12-hour clock" }))),
      section("defaults", "Phone defaults", () => "Firmware, transfers", h("div", { className: "grid" },
        field("Default firmware", pick(s, "default_load", [["", "Leave as is"], ...loads]), { error: er.default_load }),
        field("This app's address", text(s, "app_address"), { error: er.app_address, hint: "Where phones load the phone book. Empty means the PBX address." })),
      h("label", { className: "check", style: "margin-top:14px" }, h("input", { type: "checkbox", checked: s.transfer_on_hangup, onchange: (e) => { s.transfer_on_hangup = e.target.checked; } }),
        "Hanging up completes a transfer")),
      section("access", "Passwords and access", () => `Settings menu password ${s.admin_password ? "set" : "not set"}, web page ${s.web_access ? "on" : "off"}`,
        h("p", { className: "soft" }, "For all phones. Each phone's own form has the same choices for an exception."),
        h("div", { className: "grid" },
          field("Settings menu password", hidden(s, "admin_password"), { hint: `Locks the settings menu on the phone itself. Empty means none. ${KEYLOCK}` }),
          field("Each phone's web page", pick(s, "web_access", [[true, "On"], [false, "Off"]], () => { s.web_access = String(s.web_access) === "true"; render(); }), { hint: accessHint(s.web_access) })),
        h("p", { className: "soft" }, NO_LOGIN)),
      section("defaults-look", "Background and ringtone", () => [s.default_wallpaper, s.default_ring].filter(Boolean).join(", ") || "Each phone's own choice",
        h("p", { className: "soft" }, "Sent to every phone about a minute after it starts, replacing what was picked on it. If someone then picks another one on the phone, that stays."),
        h("div", { className: "grid" },
          field("Background", pick(s, "default_wallpaper", [["", "Each phone's own choice"], ...state.wallpapers]), { error: er.default_wallpaper, hint: "For the 7941, 7942, 7961 and 7962. Add pictures under Wallpapers." }),
          field("Ringtone", pick(s, "default_ring", [["", "Each phone's own choice"], ...state.ringtones]), { error: er.default_ring, hint: "Add sounds under Ringtones." })),
        given()),
      section("dialing", "Dialing", () => `${s.dial_rules.length} rule${s.dial_rules.length === 1 ? "" : "s"}`,
        h("p", { className: "soft" }, "How long the phone waits before it dials. A dot is any digit and * is any number of digits. For example, ... with 0 seconds dials a 3-digit extension at once."),
        rules, h("div", { className: "row" }, h("button", { type: "button", onclick: () => { s.dial_rules.unshift({ match: "", timeout: 0 }); touch(); render(); } }, "Add rule"))),
      extras(s.extras, er))];
}

// --- Firmware and activity --------------------------------------------------
function firmware() {
  const input = h("input", { type: "file", accept: ".zip,.loads,.sbn,.sb2,.jar", onchange: async () => {
    const f = input.files[0]; if (!f) return;
    say(`Uploading ${f.name}…`);
    try { const r = await api("POST", `/api/firmware?name=${encodeURIComponent(f.name)}`, f); await load(); render(); say(`Added ${r.files.length} file${r.files.length > 1 ? "s" : ""}.`); } catch (e) { fail(e); } } });
  bar = [h("label", { className: "file main" }, "Upload Cisco zip", input)];
  title = "Firmware";
  return [state.firmware.length ? table(["Load", "Used for", "Files"], state.firmware.map((f) => h("tr", null,
      h("td", null, h("code", null, f.name)),
      h("td", null, f.boot ? "First boot after a reset" : f.name === state.settings.default_load ? "Default for all phones" : "Available"),
      h("td", { className: f.missing.length ? "bad" : f.files.length ? "good" : "soft" },
        f.missing.length ? `Missing ${f.missing.join(", ")}` : f.files.length ? `All ${f.files.length} present` : "No file list inside"))))
      : h("div", { className: "empty" }, "No firmware in the TFTP folder. Upload the zip from Cisco to add it.")];
}
function activity() {
  bar = [h("button", { type: "button", onclick: () => go("Activity") }, "Refresh")];
  const RES = { sent: ["Sent", "good"], missing: ["Not found", "warn"], interrupted: ["Interrupted", "bad"] };
  const OTHER = (r) => r === "set on the phone" || r === "keys pressed" ? [r[0].toUpperCase() + r.slice(1), "good"] : [r, "bad"];
  title = "Activity";
  return [h("p", { className: "soft" }, "Files the phones asked for, newest first. “Not found” is normal for CTL, ITL and language files."),
    !state.tftp_on ? h("div", { className: "empty" }, "The built-in TFTP server is off, so there is nothing to show here.")
      : state.events.length ? table(["Time", "Phone", "File", "Result"], state.events.map((e) => h("tr", null,
        h("td", null, new Date(e.time * 1000).toLocaleTimeString()), h("td", null, e.ip),
        h("td", null, h("code", null, e.file)), h("td", { className: (RES[e.result] || OTHER(e.result))[1] }, (RES[e.result] || OTHER(e.result))[0]))))
        : h("div", { className: "empty" }, "No phone has asked for a file yet. Check that DHCP option 150 points to this server.")];
}

// Keep the lists current, but never redraw while someone is filling in a form.
setInterval(async () => {
  if (document.hidden || editing || !["Phones", "Activity"].includes(tab)) return;
  try { await load(); if (!editing && (tab === "Phones" || tab === "Activity")) render(); } catch { /* next tick */ }
}, 10000);
setInterval(async () => {
  if (document.hidden || editing || tab !== "Settings" || !$("given")) return;
  try { await load(); $("given")?.replaceWith(given() || ""); } catch { /* next tick */ }
}, 5000);
addEventListener("beforeunload", (e) => { if (dirty) e.preventDefault(); });
addEventListener("scroll", mark, { passive: true });
for (const k of ["wheel", "touchmove"]) addEventListener(k, () => { clicked = null; }, { passive: true });
new ResizeObserver(([e]) => document.documentElement.style.setProperty("--head", `${e.target.offsetHeight}px`)).observe($("top"));
go("Phones");
