// Настройки и описание полей документов (GET /meta): один запрос на всё время работы.

import { api } from "./api.js";

let loading = null;
let loaded = null;

/** Загружает описание один раз. После сбоя следующий вызов пробует снова. */
export function loadMeta() {
  loading ??= api
    .get("/meta", undefined, { auth: false })
    .then((meta) => {
      loaded = meta;
      return meta;
    })
    .catch((error) => {
      loading = null;
      throw error;
    });
  return loading;
}

export function getMeta() {
  if (loaded === null) throw new Error("описание полей ещё не загружено");
  return loaded;
}
