// Автосохранение правок карточки (PRD §6.11). Правки уходят строго по одной очереди: каждому
// PATCH нужна свежая version, а параллельные запросы разошлись бы по версиям. Пока идёт один
// запрос, новые правки копятся и уходят следующим.

import { ApiError, api, fieldErrors } from "./api.js";

const RETRY_MS = 3000;

/**
 * createAutosave({ documentId, getVersion, onState, onSaved, onConflict }).
 * queue({ fields, lines, onSent, onRejected }): fields сливаются по коду, lines заменяются
 * последним значением (в нём уже все накопленные правки). onSent вызывается после успешного
 * сохранения, onRejected(errors) при отказе проверки значений (422).
 */
export function createAutosave({ documentId, getVersion, onState, onSaved, onConflict }) {
  let pending = null;
  let inFlight = false;
  let halted = false;
  let retryTimer = null;
  let waiters = [];

  const empty = () => pending === null || (!pending.fields && !pending.lines);

  function settle() {
    if (inFlight || !empty()) return;
    for (const resolve of waiters) resolve();
    waiters = [];
  }

  function merge(into, change) {
    const base = into ?? { fields: null, lines: null, sent: [], rejected: [] };
    if (change.fields) base.fields = { ...base.fields, ...change.fields };
    if (change.lines) base.lines = change.lines;
    if (change.onSent) base.sent.push(change.onSent);
    if (change.onRejected) base.rejected.push(change.onRejected);
    return base;
  }

  async function send() {
    if (inFlight || halted || empty()) return;
    const batch = pending;
    pending = null;
    inFlight = true;
    onState("saving");
    const body = { version: getVersion() };
    if (batch.fields) body.fields = batch.fields;
    if (batch.lines) body.lines = batch.lines;

    try {
      const document = await api.patch(`/documents/${documentId}`, body);
      inFlight = false;
      for (const callback of batch.sent) callback(document);
      onSaved(document);
      if (empty()) onState("saved");
    } catch (error) {
      inFlight = false;
      if (error instanceof ApiError && error.status === 409) {
        // Документ изменили в другом окне или он уже не на проверке: дальше сохранять нельзя.
        halted = true;
        onConflict(error.message);
        settle();
        return;
      }
      if (error instanceof ApiError && error.status === 422) {
        // Сервер отклонил правку целиком. Значения остаются в полях, сообщения под ними.
        const errors = fieldErrors(error);
        for (const callback of batch.rejected) callback(errors);
        onState("rejected");
      } else {
        // Нет связи или сбой сервера: правка не потеряна, повторяем с паузой.
        // Старая правка возвращается в очередь под более новыми: новые значения полей выигрывают.
        pending = {
          fields: batch.fields || pending?.fields ? { ...batch.fields, ...pending?.fields } : null,
          lines: pending?.lines ?? batch.lines,
          sent: [...batch.sent, ...(pending?.sent ?? [])],
          rejected: [...batch.rejected, ...(pending?.rejected ?? [])],
        };
        onState("failed", error instanceof ApiError ? error.message : "Не удалось сохранить");
        clearTimeout(retryTimer);
        retryTimer = setTimeout(send, RETRY_MS);
        return;
      }
    }
    if (!empty()) send();
    else settle();
  }

  return {
    queue(change) {
      pending = merge(pending, change);
      if (!inFlight) setTimeout(send, 0);
    },
    /** Есть несохранённое (в очереди, в пути или ждёт повтора). */
    hasPending: () => inFlight || !empty(),
    /** Решается, когда всё сохранено; сразу, если сохранять нечего. */
    idle() {
      if (!inFlight && empty()) return Promise.resolve();
      return new Promise((resolve) => waiters.push(resolve));
    },
    /** После «Обновить» на сообщении о конфликте: забыть очередь и снова принимать правки. */
    reset() {
      pending = null;
      halted = false;
      clearTimeout(retryTimer);
      onState("idle");
      settle();
    },
    stop() {
      clearTimeout(retryTimer);
    },
  };
}
