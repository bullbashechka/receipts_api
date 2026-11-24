// Очередь загрузки файлов (PRD §6.1). Живёт в модуле, а не в экране: переход на другие экраны
// передачу не прерывает, а при возвращении на «Загрузку» список на месте.
//
// Каждый файл уходит отдельным запросом, по три одновременно: так прогресс честный по каждому
// файлу, а ограничения «20 файлов за запрос» интерфейс не знает. Прогресс отправки даёт только
// XMLHttpRequest, у fetch его нет.

import { api } from "./api.js";
import { getMeta } from "./meta.js";

const CONCURRENCY = 3;
const STORAGE_ERROR = "Хранилище временно недоступно";

/** Элемент очереди: { id, file, status, progress, result, error }.
 *  status: queued | sending | done | rejected | failed (failed можно повторить). */
const items = [];
const listeners = new Set();
let nextId = 1;
let active = 0;

export function getItems() {
  return items;
}

/** Подписка: listener(item, kind), kind: added | changed | progress | cleared. */
export function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function emit(item, kind) {
  for (const listener of listeners) listener(item, kind);
}

export function hasActiveUploads() {
  return items.some((item) => item.status === "queued" || item.status === "sending");
}

// Закрытие вкладки во время передачи: браузер спрашивает подтверждение.
window.addEventListener("beforeunload", (event) => {
  if (!hasActiveUploads()) return;
  event.preventDefault();
  event.returnValue = "";
});

export function addFiles(files) {
  const limit = getMeta().max_file_bytes;
  for (const file of files) {
    const item = { id: nextId++, file, status: "queued", progress: 0, result: null, error: null };
    if (file.size > limit) {
      // Слишком большой файл не передаётся: сервер всё равно отклонил бы его.
      item.status = "rejected";
      item.error = `Файл больше ${Math.round(limit / (1024 * 1024))} МБ`;
    }
    items.push(item);
    emit(item, "added");
  }
  pump();
}

export function retry(id) {
  const item = items.find((candidate) => candidate.id === id);
  if (!item || item.status !== "failed") return;
  item.status = "queued";
  item.error = null;
  item.progress = 0;
  emit(item, "changed");
  pump();
}

/** Убирает из списка всё, что уже не передаётся. */
export function clearFinished() {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (items[index].status !== "queued" && items[index].status !== "sending") items.splice(index, 1);
  }
  emit(null, "cleared");
}

function pump() {
  while (active < CONCURRENCY) {
    const next = items.find((item) => item.status === "queued");
    if (!next) return;
    transfer(next);
  }
}

function xhrUpload(item, token) {
  return new Promise((resolve) => {
    const request = new XMLHttpRequest();
    request.open("POST", "/documents/upload");
    if (token) request.setRequestHeader("Authorization", `Bearer ${token}`);
    request.upload.onprogress = (event) => {
      if (!event.lengthComputable) return;
      item.progress = event.loaded / event.total;
      emit(item, "progress");
    };
    request.onload = () => resolve({ status: request.status, text: request.responseText });
    request.onerror = () => resolve({ status: 0, text: "" });
    request.onabort = () => resolve({ status: 0, text: "" });
    const form = new FormData();
    form.append("files", item.file, item.file.name);
    request.send(form);
  });
}

function parse(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function apply(item, { status, text }) {
  const body = parse(text);
  const result = Array.isArray(body) ? body[0] : null;

  if (status === 202 && result) {
    item.result = result;
    if (result.result === "rejected") {
      item.status = result.error === STORAGE_ERROR ? "failed" : "rejected";
      item.error = result.error;
    } else {
      item.status = "done";
      item.progress = 1;
    }
  } else if (status === 503) {
    item.status = "failed";
    item.error = result?.error ?? STORAGE_ERROR;
  } else if (status === 0) {
    item.status = "failed";
    item.error = "Нет связи с сервером";
  } else if (status === 413) {
    item.status = "rejected";
    item.error = "Файл слишком большой";
  } else {
    const detail = typeof body?.detail === "string" ? body.detail : Array.isArray(body?.detail) ? body.detail[0]?.msg : null;
    item.status = status === 429 || status >= 500 ? "failed" : "rejected";
    item.error = detail ?? `Ошибка загрузки (код ${status})`;
  }
}

async function transfer(item) {
  item.status = "sending";
  item.progress = 0;
  active += 1;
  emit(item, "changed");
  try {
    apply(item, await api.withAuth((token) => xhrUpload(item, token)));
  } catch (error) {
    item.status = "failed";
    item.error = error?.message ?? "Не удалось загрузить файл";
  } finally {
    active -= 1;
    emit(item, "changed");
    pump();
  }
}
