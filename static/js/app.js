// Точка входа веб-интерфейса: описание полей, сессия, маршрутизация экранов (задача 5.1).
//
// Контракт экрана: mount({ container, route, shell }) рисует каркас сразу, данные догружает сам
// и перед записью в страницу проверяет, что экран ещё открыт. Возвращает функцию очистки
// (остановить опросы, освободить blob:-адреса) или ничего.

import { setReauthHandler } from "./api.js";
import { showReloginDialog } from "./components/relogin.js";
import { createShell } from "./components/shell.js";
import { h, replaceContent } from "./dom.js";
import { loadMeta } from "./meta.js";
import { matchRoute, navigate, onRouteChange, rememberReturnTo, takeReturnTo } from "./router.js";
import * as cardScreen from "./screens/card.js";
import * as loginScreen from "./screens/login.js";
import * as manualScreen from "./screens/manual.js";
import * as registerScreen from "./screens/register.js";
import * as registryScreen from "./screens/registry.js";
import * as statsScreen from "./screens/stats.js";
import * as telegramScreen from "./screens/telegram.js";
import * as uploadScreen from "./screens/upload.js";
import { logout, onSessionEnd, session, startSession } from "./session.js";
import { startPolling } from "./poll.js";
import { onSummary, refreshSummary } from "./summary.js";

const SCREENS = {
  login: loginScreen,
  register: registerScreen,
  upload: uploadScreen,
  manual: manualScreen,
  registry: registryScreen,
  document: cardScreen,
  stats: statsScreen,
  telegram: telegramScreen,
};

const TITLES = {
  login: "Вход",
  register: "Регистрация",
  upload: "Загрузка",
  manual: "Ввод вручную",
  registry: "Реестр",
  document: "Документ",
  stats: "Расходы",
  telegram: "Telegram",
};

const root = document.getElementById("root");
let shell = null;
let cleanup = null;
let renderCount = 0;
// Экран с несохранёнными данными (ручной ввод) просит спросить, прежде чем уйти с него.
let leaveGuard = null;
let currentHash = null;

async function render() {
  if (leaveGuard !== null && session.user !== null && currentHash !== null && location.hash !== currentHash) {
    // Уходим с экрана, на котором есть несохранённое: спрашиваем. Отказ возвращает адрес.
    const allowed = await leaveGuard();
    if (!allowed) {
      history.replaceState(null, "", currentHash);
      return;
    }
  }
  const current = ++renderCount;
  if (location.hash === "" || location.hash === "#") {
    navigate("#/documents", { replace: true });
    return;
  }
  const route = matchRoute();

  if (route === null) {
    navigate("#/documents", { replace: true });
    return;
  }
  if (!route.public && session.user === null) {
    // Ссылка без входа (например, из бота): после входа вернёмся на неё.
    rememberReturnTo(location.hash);
    navigate("#/login", { replace: true });
    return;
  }
  if (route.public && session.user !== null) {
    navigate("#/documents", { replace: true });
    return;
  }

  cleanup?.();
  cleanup = null;
  leaveGuard = null;
  document.title = `${TITLES[route.name]} · Чеки и накладные`;

  let container = root;
  if (route.public) {
    shell?.destroy();
    shell = null;
    replaceContent(root);
  } else {
    if (shell === null) {
      shell = createShell({
        user: session.user,
        onLogout: async () => {
          await logout();
          // Выход намеренный: следующий вход не должен вернуть на этот адрес.
          takeReturnTo();
        },
      });
      replaceContent(root, shell.element);
    }
    shell.setActive(route.name);
    container = shell.main;
    refreshSummary().catch(() => {});
  }

  const result = await SCREENS[route.name].mount({ container, route, shell, setLeaveGuard: (guard) => (leaveGuard = guard) });
  currentHash = location.hash;
  const stale = current !== renderCount;
  if (typeof result === "function") {
    if (stale) result();
    else cleanup = result;
  }
}

function showFailure(error) {
  replaceContent(
    root,
    h(
      "div",
      { class: "ui-auth" },
      h(
        "div",
        { class: "ui-auth-card ui-card ui-auth-failure" },
        h(
          "div",
          { class: "ui-auth-form" },
          h("h1", { class: "ui-auth-heading" }, "Сервер недоступен"),
          h("div", { class: "ui-muted" }, error?.message ?? "Не удалось загрузить приложение"),
          h("button", { class: "ui-btn ui-btn-primary", type: "button", onclick: () => location.reload() }, "Повторить"),
        ),
      ),
    ),
  );
}

async function main() {
  try {
    await loadMeta();
    await startSession();
  } catch (error) {
    showFailure(error);
    return;
  }

  setReauthHandler(showReloginDialog);
  // Число документов, ждущих проверки, рядом с пунктом «Реестр»: обновляется на любом экране.
  onSummary((summary) => shell?.setRegistryCount(summary.by_status.needs_review));
  startPolling(async () => {
    if (session.user !== null) await refreshSummary();
  }, 15000);
  // Вход потерян (выход здесь или в другой вкладке): экран входа.
  onSessionEnd(() => render());
  onRouteChange(render);
  await render();
}

main();
