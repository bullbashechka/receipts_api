// Очередь загрузки файлов (PRD §6.1). Живёт в модуле, а не в экране: переход на другие экраны
// передачу не прерывает, а при возвращении на «Загрузку» список на месте.
//
// Каждый файл уходит отдельным запросом, по три одновременно: так прогресс честный по каждому
// файлу, а ограничения «20 файлов за запрос» интерфейс не знает. Прогресс отправки даёт только
// XMLHttpRequest, у fetch его нет.
//
// Отказ по лимиту (PRD §7.10) не отклоняет файлы: очередь ждёт указанное сервером время и
// продолжает сама. Пока она ждёт, ничего не передаётся.

import { api } from "./api.js";
import { getMeta } from "./meta.js";
import { onSessionEnd } from "./session.js";

const CONCURRENCY = 3;
// Как часто проверять, не открылся ли лимит: после сна компьютера таймер на весь срок опоздал бы.
const CHECK_EVERY_MS = 15_000;
const DEFAULT_WAIT_SECONDS = 60;
const STORAGE_ERROR = "Хранилище временно недоступно";
const PENDING = new Set(["queued", "waiting", "sending"]);

/** Элемент очереди: { id, file, status, progress, result, error, resumeAt }.
 *  status: queued | waiting | sending | done | rejected | failed (failed можно повторить).
 *  waiting: сервер отказал по лимиту (error), файл уйдёт сам после resumeAt. */
const items = [];
const listeners = new Set();
let nextId = 1;
let active = 0;
/** Ожидание открытия лимита: { until, reason } или null. */
let pause = null;
let timer = null;
// После паузы сначала идёт один файл: если лимит ещё закрыт, незачем передавать три.
let probing = false;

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

/** Файл ещё не получил итога: в очереди, ждёт лимита или передаётся. */
export function isPending(item) {
  return PENDING.has(item.status);
}

export function hasActiveUploads() {
  return items.some(isPending);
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

/** Убирает из очереди файл, который ждёт лимита. */
export function remove(id) {
  const index = items.findIndex((item) => item.id === id && item.status === "waiting");
  if (index < 0) return;
  items.splice(index, 1);
  emit(null, "cleared");
}

/** Убирает из списка всё, что уже получило итог. */
export function clearFinished() {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    if (!isPending(items[index])) items.splice(index, 1);
  }
  emit(null, "cleared");
}

function holdQueued() {
  for (const item of items) {
    const held = item.status === "waiting" && item.resumeAt === pause.until;
    if (held || (item.status !== "queued" && item.status !== "waiting")) continue;
    item.status = "waiting";
    item.error = pause.reason;
    item.resumeAt = pause.until;
    item.progress = 0;
    emit(item, "changed");
  }
}

function pauseFor(seconds, reason) {
  const until = Date.now() + seconds * 1000;
  if (pause === null || until > pause.until) pause = { until, reason };
  if (timer === null) wake();
}

function wake() {
  const left = pause.until - Date.now();
  if (left > 0) {
    timer = setTimeout(wake, Math.min(left, CHECK_EVERY_MS));
    return;
  }
  timer = null;
  pause = null;
  probing = true;
  for (const item of items) {
    if (item.status !== "waiting") continue;
    item.status = "queued";
    item.error = null;
    emit(item, "changed");
  }
  pump();
}

// Вышли из аккаунта: файлы из этой очереди не должны уйти под следующим входом.
onSessionEnd(() => {
  clearTimeout(timer);
  timer = null;
  pause = null;
  probing = false;
  items.splice(0);
  emit(null, "cleared");
});

function pump() {
  if (pause !== null) {
    holdQueued();
    return;
  }
  while (active < (probing ? 1 : CONCURRENCY)) {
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
    request.onload = () =>
      resolve({
        status: request.status,
        text: request.responseText,
        retryAfter: Number(request.getResponseHeader("Retry-After")) || null,
      });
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

function apply(item, { status, text, retryAfter }) {
  const body = parse(text);
  const result = Array.isArray(body) ? body[0] : null;

  // Файла уже нет в очереди: пока он передавался, из аккаунта вышли.
  if (!items.includes(item)) return;

  const wait = result?.retry_after ?? (status === 429 ? (retryAfter ?? DEFAULT_WAIT_SECONDS) : null);
  if (wait) {
    item.status = "queued";
    pauseFor(wait, result?.error ?? body?.detail ?? "Слишком много запросов");
    return;
  }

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
    item.status = status >= 500 ? "failed" : "rejected";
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
    if (pause === null) probing = false;
    emit(item, "changed");
    pump();
  }
}
