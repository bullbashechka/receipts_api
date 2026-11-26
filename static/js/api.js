// Клиент REST API (PRD §6.17, §8).
//
// Access-токен живёт только в памяти страницы, refresh-токен в localStorage: вход действует во
// всех вкладках, и ссылка из Telegram-бота открывается без пароля. Refresh-токен одноразовый
// (сервер удаляет его при обмене), поэтому обновление идёт одним запросом на вкладку и под
// блокировкой между вкладками (Web Locks): иначе две вкладки обменяли бы один токен, и вторая
// потеряла бы вход.

export const REFRESH_KEY = "receipts.refresh_token";
const LOCK_NAME = "receipts.refresh";

let accessToken = null;
let refreshInFlight = null;
let reauthInFlight = null;
let reauthHandler = null;

/** Ошибка запроса. detail: строка, объект (409 с замечаниями) или список (422). */
export class ApiError extends Error {
  constructor(status, detail, extra = {}) {
    super(messageOf(status, detail));
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    Object.assign(this, extra);
  }
}

/** Вход потерян: refresh-токена нет или сервер его не принял. */
class SessionLostError extends Error {}

function messageOf(status, detail) {
  if (typeof detail === "string" && detail) return detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail) && detail.message) {
    return detail.message;
  }
  if (Array.isArray(detail) && detail[0]?.msg) return validationText(detail[0]);
  if (status === 0) return "Нет связи с сервером";
  if (status === 429) return "Слишком много запросов, попробуйте позже";
  if (status === 503) return "Сервис временно недоступен, попробуйте позже";
  return `Ошибка запроса (код ${status})`;
}

// Встроенные ошибки проверки значений приходят с сервера по-английски: переводим известные.
const VALIDATION_TEXTS = {
  decimal_parsing: "Введите число, например 1 234,56",
  decimal_type: "Введите число, например 1 234,56",
  greater_than_equal: "Значение не может быть отрицательным",
  greater_than: "Значение должно быть больше нуля",
  decimal_max_places: "Слишком много знаков после запятой",
  decimal_max_digits: "Слишком большое число",
  date_parsing: "Введите дату в формате ГГГГ-ММ-ДД",
  date_from_datetime_parsing: "Введите дату в формате ГГГГ-ММ-ДД",
  datetime_parsing: "Введите дату и время",
  datetime_from_date_parsing: "Введите дату и время",
  int_parsing: "Введите целое число",
  string_too_long: "Слишком длинный текст",
  missing: "Поле обязательно",
};

function validationText(item) {
  const text = String(item.msg ?? "").replace(/^Value error, /, "");
  // Тексты проекта уже по-русски («Поле обязательно для подтверждения: Итог»): их не трогаем.
  if (/[А-Яа-яЁё]/.test(text)) return text;
  return VALIDATION_TEXTS[item.type] ?? text;
}

/** Ошибки 422 по полям: { "fields.total": "текст", "lines.0.name": "текст" }. */
export function fieldErrors(error) {
  const result = {};
  if (!(error instanceof ApiError) || !Array.isArray(error.detail)) return result;
  for (const item of error.detail) {
    const path = (item.loc ?? []).filter((part, index) => !(index === 0 && part === "body"));
    // У создания документа тело это объединение по типу: в пути ошибки есть метка типа
    // («receipt.fields.total»), для интерфейса она лишняя.
    if ((path[0] === "receipt" || path[0] === "z2") && (path[1] === "fields" || path[1] === "lines")) path.shift();
    result[path.join(".")] = validationText(item);
  }
  return result;
}

async function toApiError(response) {
  let detail = null;
  try {
    const data = await response.json();
    detail = data?.detail ?? null;
  } catch {
    // Тело не JSON (прокси, обрыв): остаётся только код ответа.
  }
  const retryAfter = Number(response.headers.get("Retry-After")) || null;
  return new ApiError(response.status, detail, { retryAfter });
}

function toQuery(query) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value === null || value === undefined || value === "") continue;
    for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item));
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

async function send(method, path, { query, json, body, headers, signal, auth = true } = {}) {
  const options = { method, headers: { ...headers }, signal };
  if (json !== undefined) {
    options.body = JSON.stringify(json);
    options.headers["Content-Type"] = "application/json";
  } else if (body !== undefined) {
    options.body = body;
  }
  if (auth && accessToken) options.headers.Authorization = `Bearer ${accessToken}`;
  try {
    return await fetch(`${path}${toQuery(query)}`, options);
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new ApiError(0, null);
  }
}

// ---------------------------------------------------------------- сессия

async function withLock(task) {
  // Web Locks есть только в защищённом контексте (https и localhost). Без них остаётся одно
  // обновление на вкладку и повтор при чужом обновлении (см. exchangeRefreshToken).
  if (navigator.locks) return navigator.locks.request(LOCK_NAME, task);
  return task();
}

async function exchangeRefreshToken(attempt = 0) {
  const token = localStorage.getItem(REFRESH_KEY);
  if (!token) throw new SessionLostError();

  let response;
  try {
    response = await fetch("/auth/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: token }),
    });
  } catch {
    throw new ApiError(0, null);
  }

  if (response.status === 401) {
    // Другая вкладка могла обменять токен раньше нас: в хранилище уже новый, пробуем его.
    const current = localStorage.getItem(REFRESH_KEY);
    if (current && current !== token && attempt === 0) return exchangeRefreshToken(1);
    localStorage.removeItem(REFRESH_KEY);
    throw new SessionLostError();
  }
  if (!response.ok) throw await toApiError(response);

  const pair = await response.json();
  accessToken = pair.access_token;
  localStorage.setItem(REFRESH_KEY, pair.refresh_token);
}

function refreshTokens() {
  refreshInFlight ??= withLock(() => exchangeRefreshToken()).finally(() => {
    refreshInFlight = null;
  });
  return refreshInFlight;
}

/** Окно входа поверх экрана подключает интерфейс (components/relogin.js). */
export function setReauthHandler(handler) {
  reauthHandler = handler;
}

function askToSignIn() {
  reauthInFlight ??= (
    reauthHandler ? reauthHandler() : Promise.reject(new ApiError(401, "Нужно войти заново"))
  ).finally(() => {
    reauthInFlight = null;
  });
  return reauthInFlight;
}

async function restoreAfter401(failedToken) {
  // Токен уже обновил другой запрос этой вкладки: достаточно повторить.
  if (accessToken !== null && accessToken !== failedToken) return;
  try {
    await refreshTokens();
  } catch (error) {
    if (!(error instanceof SessionLostError)) throw error;
    await askToSignIn();
  }
}

/** Принимает пару токенов после входа. */
export function signIn(pair) {
  accessToken = pair.access_token;
  localStorage.setItem(REFRESH_KEY, pair.refresh_token);
}

/** Забывает вход в этой вкладке и во всех остальных (они слушают событие storage). */
export function signOutLocal() {
  accessToken = null;
  localStorage.removeItem(REFRESH_KEY);
}

/** При открытии страницы: есть ли сохранённый вход. false, если его нет или он недействителен. */
export async function restoreSession() {
  if (!localStorage.getItem(REFRESH_KEY)) return false;
  try {
    await refreshTokens();
    return true;
  } catch (error) {
    if (error instanceof SessionLostError) return false;
    throw error;
  }
}

// ---------------------------------------------------------------- запросы

async function call(method, path, options = {}) {
  const failedToken = accessToken;
  let response = await send(method, path, options);
  if (response.status === 401 && options.auth !== false) {
    await restoreAfter401(failedToken);
    response = await send(method, path, options);
  }
  if (!response.ok) throw await toApiError(response);
  return response;
}

async function callJson(method, path, options) {
  const response = await call(method, path, options);
  if (response.status === 204) return null;
  return response.json();
}

function fileNameOf(response) {
  const header = response.headers.get("Content-Disposition") ?? "";
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch {
      // Битая запись: берём обычное имя.
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  return plain ? plain[1] : null;
}

export const api = {
  get: (path, query, options) => callJson("GET", path, { ...options, query }),
  post: (path, json, options) => callJson("POST", path, { ...options, json }),
  patch: (path, json, options) => callJson("PATCH", path, { ...options, json }),
  delete: (path, options) => callJson("DELETE", path, options),

  /** Файл с токеном: { blob, fileName }. <img src> не передаёт заголовок авторизации. */
  async blob(path, query, options) {
    const response = await call("GET", path, { ...options, query });
    return { blob: await response.blob(), fileName: fileNameOf(response) };
  },

  /** Сохраняет файл ответа на диск через временную ссылку blob:. */
  async download(path, query, fallbackName = "file") {
    const { blob, fileName } = await api.blob(path, query);
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName ?? fallbackName;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);
  },

  /** Запрос с передачей через XMLHttpRequest нужен для прогресса: см. upload.js. */
  withAuth: async (xhrSender) => {
    const failedToken = accessToken;
    let result = await xhrSender(accessToken);
    if (result.status === 401) {
      await restoreAfter401(failedToken);
      result = await xhrSender(accessToken);
    }
    return result;
  },
};
