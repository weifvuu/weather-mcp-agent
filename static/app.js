"use strict";

const byId = (id) => document.getElementById(id);
const question = byId("question");
const transcript = byId("transcript");
const pending = new Map();
let active = null;
let summaries = [];
let selectedTrace = null;
let selection = 0;
let listRequest = 0;
let creating = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, method = "GET", data) {
  const response = await fetch("/api/dialogs" + path, {
    method,
    headers: data ? { "Content-Type": "application/json" } : {},
    body: data ? JSON.stringify(data) : undefined,
  });
  if (response.status === 204) return;
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(typeof payload.detail === "string" ? payload.detail : "Проверьте текст вопроса.");
  }
  return payload;
}

function notice(text = "") {
  byId("notice").textContent = text;
  byId("notice").hidden = !text;
}

function drawDialogs() {
  const rows = summaries.map(({ id, title }) => {
    const row = element("li", undefined, "dialog-row");
    const open = element("button", title, "dialog-link");
    open.title = title;
    if (active?.id === id) open.setAttribute("aria-current", "true");
    open.addEventListener("click", () => selectDialog(id).catch(showError));
    const remove = element("button", "×", "delete");
    remove.title = "Удалить диалог";
    remove.setAttribute("aria-label", "Удалить диалог «" + title + "»");
    remove.addEventListener("click", () => removeDialog(id, title).catch(showError));
    row.append(open, remove);
    return row;
  });
  byId("dialogs").replaceChildren(...rows);
}

function showError(error) {
  notice(error.message || "Не удалось выполнить действие.");
}

async function refreshList() {
  const request = ++listRequest;
  const list = await api("");
  if (request === listRequest) {
    summaries = list;
    drawDialogs();
  }
}

async function selectDialog(id) {
  const request = ++selection;
  const dialog = id ? await api("/" + id) : null;
  if (request === selection) openDialog(dialog);
}

function openDialog(dialog) {
  active = dialog;
  selectedTrace = [...(dialog?.messages || [])].reverse()
    .find((message) => message.diagnostics)?.id ?? null;
  notice();
  draw();
  scrollToLatest();
}

function scrollToLatest() {
  transcript.scrollTop = transcript.scrollHeight;
}

function draw() {
  drawDialogs();
  byId("dialog-title").textContent = active?.title || "Новый диалог";
  const inFlight = pending.get(active?.id);
  const messages = [...(active?.messages || [])];
  if (inFlight && !messages.slice(inFlight.start).some((item) => item.role === "user")) {
    messages.push({ role: "user", content: inFlight.content });
  }
  byId("welcome").hidden = messages.length > 0;
  byId("messages").replaceChildren(...messages.map(drawMessage));
  byId("send").disabled = !!inFlight || creating;
  byId("send").textContent = inFlight ? "Запрос…" : "Отправить";
  byId("composer").setAttribute("aria-busy", String(!!inFlight));
  drawTrace(messages.find(({ id }) => id === selectedTrace)?.diagnostics);
}

function drawMessage(message) {
  const node = element("article", undefined, "message " + message.role);
  node.append(element("p", message.role === "user" ? "Вы" : "Метеодиалог", "message-label"));
  node.append(element("p", message.content, "bubble"));
  if (message.diagnostics) {
    const button = element("button", "Вызовы MCP", "open-trace");
    button.setAttribute("aria-pressed", String(message.id === selectedTrace));
    button.addEventListener("click", () => {
      selectedTrace = message.id;
      for (const other of document.querySelectorAll(".open-trace")) {
        other.setAttribute("aria-pressed", String(other === button));
      }
      drawTrace(message.diagnostics);
      if (window.matchMedia("(max-width: 880px)").matches) {
        byId("diagnostic-title").scrollIntoView({ block: "start" });
      }
    });
    node.append(button);
  }
  return node;
}

function details(label, data) {
  const node = element("details");
  node.append(element("summary", label), element("pre", JSON.stringify(data, null, 2)));
  return node;
}

function drawTrace(diagnostics) {
  const trace = byId("trace");
  trace.replaceChildren();
  if (!diagnostics) {
    trace.append(element("p", "Выберите ответ, чтобы увидеть вызовы MCP.", "muted"));
    return;
  }
  const stats = element("div", undefined, "stats");
  for (const [label, value] of [["Вызовы MCP", diagnostics.calls.length], ["Запросы к модели", diagnostics.llm_count]]) {
    const stat = element("div", label, "stat");
    stat.append(element("b", value));
    stats.append(stat);
  }
  trace.append(stats);
  const selection = diagnostics.tool_selection;
  const sourceNames = {
    model: "Инструмент выбрала модель",
    context: "Запрос продолжен по контексту диалога",
    corrected: "Приложение скорректировало выбор модели",
    dependency: "Служебный поиск координат перед прогнозом",
    none: "Выбор инструмента не выполнен",
  };
  if (selection) {
    const decision = element("article", undefined, "call");
    decision.append(element("h3", "Выбор инструмента"));
    decision.append(element("p", sourceNames[selection.source]));
    if (selection.model) decision.append(element("p", selection.model, "muted"));
    if (selection.proposed?.length) {
      decision.append(element("p", selection.proposed.map(({ tool }) => tool).join(", ")));
      decision.append(details("Исходные вызовы модели", selection.proposed));
    }
    trace.append(decision);
  }
  if (diagnostics.error) trace.append(element("p", diagnostics.error, "muted"));
  if (!diagnostics.calls.length) trace.append(element("p", "В этом ответе MCP-инструменты не вызывались.", "muted"));
  for (const call of diagnostics.calls) {
    const card = element("article", undefined, "call");
    card.append(element("h3", call.tool), element("p", call.city));
    if (call.source) card.append(element("p", sourceNames[call.source], "muted"));
    const label = call.status === "ok" ? "Результат получен" : "Ошибка обработки";
    card.append(element("p", label + " · " + call.duration_ms + " мс", call.status === "ok" ? "muted" : "bad"));
    if (call.error) card.append(element("p", call.error, "bad"));
    card.append(details("Параметры запроса", call.arguments));
    if (call.result !== undefined) card.append(details("Ответ MCP", call.result));
    trace.append(card);
  }
}

async function addDialog() {
  const request = ++selection;
  creating = true;
  byId("new-dialog").disabled = true;
  draw();
  try {
    const dialog = await api("", "POST");
    if (request === selection) openDialog(dialog);
    await refreshList();
    return dialog;
  } finally {
    creating = false;
    byId("new-dialog").disabled = false;
    draw();
  }
}

async function removeDialog(id, title) {
  if (!window.confirm("Удалить диалог «" + title + "»?")) return;
  await api("/" + id, "DELETE");
  if (active?.id === id) {
    ++selection;
    openDialog(null);
  }
  await refreshList();
}

byId("new-dialog").addEventListener("click", () => addDialog().then(() => question.focus()).catch(showError));

byId("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const content = question.value.trim();
  if (!content || creating || pending.has(active?.id)) return;
  let dialog = active;
  try {
    if (!dialog) dialog = await addDialog();
    question.value = "";
    pending.set(dialog.id, { content, start: dialog.messages.length });
    if (active?.id === dialog.id) {
      notice("Агент обрабатывает запрос…");
      draw();
      scrollToLatest();
    }
    const updated = await api("/" + dialog.id + "/messages", "POST", { content });
    pending.delete(dialog.id);
    if (active?.id === dialog.id) openDialog(updated);
    await refreshList();
  } catch (error) {
    if (dialog) pending.delete(dialog.id);
    if (active?.id === dialog?.id) {
      question.value ||= content;
      if (dialog) await selectDialog(dialog.id).catch(() => {});
      showError(error);
    }
  } finally {
    draw();
  }
});

question.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    byId("composer").requestSubmit();
  }
});

document.querySelector(".examples").addEventListener("click", (event) => {
  if (event.target.tagName !== "BUTTON") return;
  question.value = event.target.textContent;
  question.focus();
});

refreshList().then(() => {
  if (summaries.length && selection === 0) return selectDialog(summaries[0].id);
}).catch(showError);
