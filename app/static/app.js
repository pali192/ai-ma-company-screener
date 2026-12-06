"use strict";

const byId = (id) => document.getElementById(id);

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    const message = Array.isArray(data.detail)
      ? data.detail.map((item) => item.loc.slice(1).join(" · ") + " — " + item.msg).join(". ")
      : data.detail;
    throw new Error(message || "The request could not be completed.");
  }
  return data;
}

function send(path, data, method = "POST") {
  return request(path, {
    method,
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
  });
}

function screeningPage() {
  let inputs = [];
  let validated = [];
  let busy = false;
  const provider = byId("provider");
  const paid = byId("confirm-paid");
  const error = byId("screening-error");
  const table = byId("preview-table");
  const start = byId("start-screening");
  const upload = byId("upload");

  function update() {
    const live = provider.value !== "demo";
    byId("paid-confirm").hidden = !live;
    byId("provider-limits").hidden = !live;
    byId("provider-hint").textContent = live
      ? "Retrieves public websites and sends company evidence and your mandate to the selected provider."
      : "Uses bundled fictional websites. Choose Load sample for companies with offline fixtures. No API key or provider charges.";
    start.disabled = busy || !validated.length || validated.some((row) => row.error) || (live && !paid.checked);
  }

  function showPreview() {
    table.hidden = !validated.length;
    const validCount = validated.filter((row) => !row.error).length;
    byId("preview-summary").textContent = validated.length
      ? validCount + " of " + validated.length + " rows ready."
        + (validCount < validated.length ? " Remove or replace invalid rows." : "")
      : "Add companies to see validation results.";
    table.tBodies[0].replaceChildren(...validated.map((row, index) => {
      const entry = element("tr");
      entry.append(element("td", row.name || "—"), element("td", row.website || "—"));
      const status = element("td");
      status.append(element("span", row.error || "Ready", row.error ? "error" : "pill fit"));
      const cell = element("td");
      const remove = element("button", "Remove", "link-button");
      remove.type = "button";
      remove.setAttribute("aria-label", "Remove " + (row.name || "row " + row.row));
      remove.addEventListener("click", () => doPreview(inputs.filter((_, position) => position !== index)));
      cell.append(remove);
      entry.append(status, cell);
      return entry;
    }));
    update();
  }

  async function doPreview(rows) {
    if (busy) return false;
    busy = true;
    update();
    error.textContent = "";
    try {
      validated = rows.length ? await send("/api/preview", rows) : [];
      inputs = rows;
      showPreview();
      return true;
    } catch (problem) {
      error.textContent = problem.message;
      return false;
    } finally {
      busy = false;
      update();
    }
  }

  async function importFile(file) {
    if (busy) return;
    busy = true;
    update();
    error.textContent = "";
    try {
      const form = new FormData();
      form.append("file", file);
      validated = await request("/api/import", {method: "POST", body: form});
      inputs = validated.map((row) => row.input);
      showPreview();
    } catch (problem) {
      error.textContent = problem.message;
    } finally {
      busy = false;
      update();
    }
  }

  async function sample() {
    try {
      const response = await fetch("/examples/longlist.csv");
      if (!response.ok) throw new Error("The sample longlist could not be loaded.");
      const source = await response.blob();
      provider.value = "demo";
      paid.checked = false;
      await importFile(new File([source], "sample.csv", {type: "text/csv"}));
    } catch (problem) {
      error.textContent = problem.message;
    }
  }

  byId("manual-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const rows = [...inputs, {name: byId("company").value, website: byId("website").value}];
    if (await doPreview(rows)) event.target.reset();
  });
  byId("upload-button").addEventListener("click", () => upload.click());
  upload.addEventListener("change", async () => {
    if (upload.files.length) await importFile(upload.files[0]);
    upload.value = "";
  });
  byId("load-sample").addEventListener("click", sample);
  provider.addEventListener("change", () => { paid.checked = false; update(); });
  paid.addEventListener("change", update);
  start.addEventListener("click", async () => {
    busy = true;
    update();
    error.textContent = "";
    try {
      const run = await send("/api/runs", {
        mandate_id: Number(byId("mandate").value),
        provider: provider.value,
        confirm_paid: paid.checked,
        companies: validated.map(({name, website}) => ({name, website})),
      });
      window.location.assign("/results?run=" + run.id);
    } catch (problem) {
      error.textContent = problem.message;
      busy = false;
      update();
    }
  });
  update();
  if (new URLSearchParams(location.search).has("sample")) sample();
}

function mandatePage() {
  const form = byId("mandate-form");
  const criteria = byId("criteria");
  const message = byId("mandate-message");
  const saved = Array.from(document.querySelectorAll("[data-mandate]"));
  let selection = 0;

  function addCriterion(values = {}) {
    const row = byId("criterion-template").content.firstElementChild.cloneNode(true);
    const field = (name) => row.querySelector('[name="' + name + '"]');
    for (const key of ["label", "field", "mode", "minimum", "maximum", "currency"]) {
      if (values[key] != null) field(key).value = values[key];
    }
    field("terms").value = (values.terms || []).join(", ");
    function refresh() {
      const numeric = ["revenue", "employees"].includes(field("field").value);
      row.querySelector(".criterion-terms").hidden = numeric;
      row.querySelector(".criterion-numeric").hidden = !numeric;
      row.querySelector(".criterion-currency").hidden = field("field").value !== "revenue";
      field("terms").required = !numeric;
      field("currency").required = field("field").value === "revenue";
    }
    field("field").addEventListener("change", refresh);
    row.querySelector(".remove-criterion").addEventListener("click", () => row.remove());
    refresh();
    criteria.append(row);
  }

  function show(id, values = {}) {
    for (const button of saved) button.setAttribute("aria-pressed", String(button.dataset.mandate === String(id)));
    byId("mandate-id").value = id || "";
    byId("editor-title").textContent = id ? "Edit mandate" : "New mandate";
    byId("mandate-name").value = values.name || "";
    byId("mandate-description").value = values.description || "";
    byId("mandate-instructions").value = values.instructions || "";
    criteria.replaceChildren();
    for (const criterion of values.criteria || [{}]) addCriterion(criterion);
    message.textContent = "";
  }

  async function load(id) {
    const position = ++selection;
    try {
      const data = await request("/api/mandates/" + id);
      if (position === selection) show(id, data);
    } catch (problem) {
      message.textContent = problem.message;
    }
  }
  for (const button of saved) button.addEventListener("click", () => load(button.dataset.mandate));
  byId("new-mandate").addEventListener("click", () => { selection += 1; show(); byId("mandate-name").focus(); });
  byId("add-criterion").addEventListener("click", () => {
    if (criteria.children.length < 30) addCriterion();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const id = byId("mandate-id").value;
    const data = {
      name: byId("mandate-name").value,
      description: byId("mandate-description").value,
      instructions: byId("mandate-instructions").value,
      criteria: Array.from(criteria.children, (row) => {
        const get = (name) => row.querySelector('[name="' + name + '"]').value;
        const field = get("field");
        const numeric = ["revenue", "employees"].includes(field);
        return {
          label: get("label"),
          field,
          mode: get("mode"),
          terms: numeric ? [] : get("terms").split(",").map((term) => term.trim()).filter(Boolean),
          minimum: numeric && get("minimum") !== "" ? Number(get("minimum")) : null,
          maximum: numeric && get("maximum") !== "" ? Number(get("maximum")) : null,
          currency: field === "revenue" ? get("currency").trim().toUpperCase() : null,
        };
      }),
    };
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    try {
      const response = await send(id ? "/api/mandates/" + id : "/api/mandates", data, id ? "PUT" : "POST");
      window.location.assign("/mandates?selected=" + response.id);
    } catch (problem) {
      message.textContent = problem.message;
      submit.disabled = false;
    }
  });
  show();
  const id = new URLSearchParams(location.search).get("selected") || saved[0]?.dataset.mandate;
  if (id) load(id);
}

function resultsPage() {
  const run = byId("results-run");
  run.addEventListener("change", () => window.location.assign(run.value ? "/results?run=" + run.value : "/results"));
  const table = byId("result-table");
  if (!table) return;
  const search = byId("results-search");
  const filter = byId("results-filter");
  const review = byId("review-filter");
  const rows = Array.from(table.tBodies[0].rows);
  const texts = new Map(rows.map((row) => [row, Array.from(row.cells).slice(0, 4)
    .map((cell) => cell.textContent.toLowerCase()).join(" ")]));
  const buttons = Array.from(table.querySelectorAll("[data-sort]"));

  function apply() {
    const term = search.value.trim().toLowerCase();
    let count = 0;
    for (const row of rows) {
      row.hidden = !(texts.get(row).includes(term)
        && (!filter.value || row.dataset.outcome === filter.value)
        && (!review.value || row.dataset.review === review.value));
      if (!row.hidden) count += 1;
    }
    byId("visible-count").textContent = count + " of " + rows.length + " screening records";
    byId("filtered-empty").hidden = count !== 0;
  }
  search.addEventListener("input", apply);
  filter.addEventListener("change", apply);
  review.addEventListener("change", apply);
  for (const button of buttons) {
    button.addEventListener("click", () => {
      const column = Number(button.dataset.sort);
      const descending = button.parentElement.getAttribute("aria-sort") === "ascending";
      for (const other of buttons) {
        other.parentElement.removeAttribute("aria-sort");
        other.querySelector("span").textContent = "↕";
      }
      button.parentElement.setAttribute("aria-sort", descending ? "descending" : "ascending");
      button.querySelector("span").textContent = descending ? "↓" : "↑";
      rows.sort((a, b) => {
        const left = a.cells[column];
        const right = b.cells[column];
        const order = left.dataset.value !== undefined
          ? Number(left.dataset.value) - Number(right.dataset.value)
          : left.textContent.trim().localeCompare(right.textContent.trim());
        return descending ? -order : order;
      });
      table.tBodies[0].append(...rows);
    });
  }
}

async function pollRun() {
  const section = byId("run-progress");
  try {
    const data = await request("/api/runs/" + section.dataset.run);
    const processed = data.completed + data.failed;
    byId("progress-label").textContent = processed + " of " + data.total + " processed"
      + " · " + data.processing + " processing · " + data.failed + " failed";
    byId("progress-bar").value = processed;
    byId("progress-results").replaceChildren(...data.results.map((row) => element(
      "li", row.name + " — " + row.status + (row.error ? " · " + row.error : ""))));
    if (data.done) {
      window.location.reload();
      return;
    }
  } catch (problem) {
    byId("progress-label").textContent = problem.message + " Retrying.";
  }
  setTimeout(pollRun, 1200);
}

function reviewPage() {
  const form = byId("review-form");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector("button");
    submit.disabled = true;
    try {
      await send("/api/results/" + form.dataset.result + "/reviews", {
        classification: byId("review-class").value,
        notes: byId("review-notes").value,
      });
      window.location.reload();
    } catch (problem) {
      byId("review-error").textContent = problem.message;
      submit.disabled = false;
    }
  });
}

function evaluationPage() {
  const button = byId("run-evaluation");
  const error = byId("evaluation-error");
  async function poll() {
    try {
      const progress = await request("/api/evaluation/status");
      if (!progress.running) {
        window.location.reload();
        return;
      }
    } catch (problem) {
      error.textContent = problem.message + " Retrying.";
    }
    setTimeout(poll, 800);
  }
  button.addEventListener("click", async () => {
    button.disabled = true;
    button.textContent = "Evaluating…";
    error.textContent = "";
    try {
      await send("/api/evaluation", {});
      poll();
    } catch (problem) {
      error.textContent = problem.message;
      button.disabled = false;
      button.textContent = "Run offline evaluation";
    }
  });
  if (button.dataset.running === "true") poll();
}

if (byId("screening")) screeningPage();
if (byId("mandate-page")) mandatePage();
if (byId("results-panel")) resultsPage();
if (byId("run-progress")) pollRun();
if (byId("review-form")) reviewPage();
if (byId("run-evaluation")) evaluationPage();
