// Кто вошёл: вход, регистрация, выход и реакция на выход в другой вкладке.

import { REFRESH_KEY, api, restoreSession, signIn, signOutLocal } from "./api.js";

/** session.user = { id, email } или null. */
export const session = { user: null };

const listeners = new Set();

/** Подписка на потерю входа (выход здесь или в другой вкладке). Возвращает отписку. */
export function onSessionEnd(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function notifyEnd() {
  for (const listener of listeners) listener();
}

/** При открытии страницы: подхватывает сохранённый вход. */
export async function startSession() {
  if (await restoreSession()) session.user = await api.get("/me");

  // Refresh-токен удалён: пользователь вышел в другой вкладке (или вход перестал действовать).
  window.addEventListener("storage", (event) => {
    if (event.key !== REFRESH_KEY || event.newValue !== null || session.user === null) return;
    session.user = null;
    notifyEnd();
  });
}

export async function login(email, password) {
  const pair = await api.post("/auth/login", { email, password }, { auth: false });
  signIn(pair);
  session.user = await api.get("/me");
  return session.user;
}

/** Регистрация сразу входит: отдельный шаг входа пользователю не нужен. */
export async function register(email, password) {
  await api.post("/auth/register", { email, password }, { auth: false });
  return login(email, password);
}

export async function logout() {
  const token = localStorage.getItem(REFRESH_KEY);
  // Сначала локально: другие вкладки сразу увидят выход. Сервер уведомляется по возможности.
  signOutLocal();
  session.user = null;
  notifyEnd();
  if (token) {
    try {
      await api.post("/auth/logout", { refresh_token: token }, { auth: false });
    } catch {
      // Токен всё равно забыт; на сервере он истечёт сам.
    }
  }
}
