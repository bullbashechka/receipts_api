// Сводка реестра (GET /documents/summary): плитки, счётчик в меню, кнопка резервного режима.

import { api } from "./api.js";

let latest = null;
const listeners = new Set();

/** Запрашивает свежую сводку и сообщает подписчикам. */
export async function refreshSummary() {
  latest = await api.get("/documents/summary");
  for (const listener of listeners) listener(latest);
  return latest;
}

export function getSummary() {
  return latest;
}

/** Подписка на обновления сводки. Возвращает отписку. */
export function onSummary(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
