// Экран «Telegram» (задача 6.10, PRD §6.2): подключить бота по ссылке или QR-коду, увидеть
// привязку и отключить её. Пока ссылка действует, экран сам замечает привязку.

import { ApiError, api } from "../api.js";
import { confirmDialog } from "../components/dialogs.js";
import { showToast } from "../components/notices.js";
import { h, replaceContent } from "../dom.js";
import { formatDateTime } from "../format.js";
import { icon } from "../icons.js";
import { getMeta } from "../meta.js";
import { startPolling } from "../poll.js";

const POLL_MS = 3000;

function errorText(error) {
  return error instanceof ApiError ? error.message : "Нет связи с сервером";
}

function clockText(seconds) {
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function mount({ container, shell }) {
  shell.setCrumbs([{ label: "Telegram" }]);
  const meta = getMeta();
  let destroyed = false;
  let poll = null;
  let timer = null;

  const card = h("div", { class: "ui-card" });

  function stopWaiting() {
    poll?.stop();
    poll = null;
    clearInterval(timer);
    timer = null;
  }

  function show(...children) {
    replaceContent(card, h("div", { class: "ui-tg" }, ...children));
  }

  async function load() {
    stopWaiting();
    show(h("p", { class: "ui-muted" }, "Загрузка…"));
    try {
      const link = await api.get("/telegram/link");
      if (!destroyed) render(link);
    } catch (error) {
      if (destroyed) return;
      show(
        h("div", { class: "ui-empty-title" }, "Не удалось загрузить состояние Telegram"),
        h("p", { class: "ui-muted" }, errorText(error)),
        h("button", { class: "ui-btn", type: "button", onclick: load }, "Повторить"),
      );
    }
  }

  function render(link) {
    stopWaiting();
    if (link.linked) showLinked(link);
    else if (meta.telegram_enabled) showOffer();
    else showNotConfigured();
  }

  function showLinked(link) {
    const name = link.telegram_username ? `@${link.telegram_username}` : "Без имени пользователя";
    show(
      icon("check-circle", "ui-tg-ok"),
      h("div", { class: "ui-empty-title" }, "Telegram подключён"),
      h("div", {}, h("strong", {}, name)),
      h("div", { class: "ui-caption" }, `Подключён ${formatDateTime(link.linked_at, meta.timezone)}`),
      h("p", { class: "ui-muted" }, "Отправляйте боту фото или файлы чеков и накладных: он пришлёт результат распознавания."),
      h("button", { class: "ui-btn ui-btn-danger", type: "button", onclick: disconnect }, "Отключить Telegram"),
    );
  }

  function showNotConfigured() {
    show(
      h("div", { class: "ui-empty-title" }, "Telegram-бот не настроен"),
      h("p", { class: "ui-muted" }, "Попросите администратора настроить бота. Пока документы можно загружать на экране «Загрузка»."),
      h("a", { class: "ui-btn", href: "#/upload" }, "Перейти к загрузке"),
    );
  }

  function showOffer(error) {
    const button = h("button", { class: "ui-btn ui-btn-primary", type: "button" }, icon("send", "ui-i-sm"), "Подключить Telegram");
    button.addEventListener("click", () => requestLink(button));
    show(
      h("p", { class: "ui-muted" }, "Отправляйте боту фото и файлы документов прямо с телефона. Бот пришлёт тип, контрагента, суммы и ссылку на проверку."),
      error ? h("div", { class: "ui-field-msg is-fail", role: "alert" }, error) : null,
      button,
    );
  }

  async function requestLink(button) {
    button.disabled = true;
    try {
      const code = await api.post("/telegram/link-code");
      if (!destroyed) showLink(code);
    } catch (error) {
      if (!destroyed) showOffer(errorText(error));
    }
  }

  function showExpired() {
    stopWaiting();
    const button = h("button", { class: "ui-btn ui-btn-primary", type: "button" }, icon("refresh", "ui-i-sm"), "Получить новую ссылку");
    button.addEventListener("click", () => requestLink(button));
    show(
      h("div", { class: "ui-empty-title" }, "Ссылка устарела"),
      h("p", { class: "ui-muted" }, "Ссылка действует 15 минут и срабатывает один раз."),
      button,
    );
  }

  function showLink(code) {
    stopWaiting();
    // Отсчёт по монотонным часам страницы: часы компьютера могут отличаться от серверных.
    const deadline = performance.now() + code.expires_in * 1000;
    const remaining = () => Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
    if (remaining() === 0) {
      showExpired();
      return;
    }
    const countdown = h("span", { class: "ui-tg-timer" }, clockText(remaining()));
    show(
      h("p", {}, "Откройте бота и нажмите «Старт»."),
      h("a", { class: "ui-btn ui-btn-primary", href: code.deep_link, target: "_blank", rel: "noopener noreferrer" }, icon("send", "ui-i-sm"), "Открыть Telegram"),
      h("p", { class: "ui-muted" }, "Или отсканируйте QR-код камерой телефона:"),
      h("img", { class: "ui-tg-qr", src: code.qr, alt: "QR-код ссылки на бота" }),
      h("div", { class: "ui-caption" }, "Ссылка действует ещё ", countdown),
    );
    timer = setInterval(() => {
      const left = remaining();
      countdown.textContent = clockText(left);
      if (left === 0) showExpired();
    }, 1000);
    poll = startPolling(async () => {
      const link = await api.get("/telegram/link");
      if (destroyed || !link.linked || poll === null) return;
      render(link);
      showToast("Telegram подключён");
    }, POLL_MS);
  }

  async function disconnect() {
    const confirmed = await confirmDialog({
      title: "Отключить Telegram?",
      text: "Бот перестанет принимать документы и присылать результаты. Уже отправленные документы останутся в аккаунте.",
      confirmLabel: "Отключить",
      danger: true,
    });
    if (!confirmed || destroyed) return;
    try {
      await api.delete("/telegram/link");
    } catch (error) {
      showToast(errorText(error));
      return;
    }
    if (destroyed) return;
    showToast("Telegram отключён");
    load();
  }

  replaceContent(
    container,
    h("section", { class: "ui-hero" }, h("h1", {}, "Telegram"), h("p", {}, "Приём документов через бота")),
    h(
      "div",
      { class: "ui-page" },
      h(
        "section",
        { class: "ui-tray ui-overlap" },
        h("div", { class: "ui-tray-head" }, h("span", { class: "ui-tray-title" }, "Подключение")),
        card,
      ),
    ),
  );
  load();

  return () => {
    destroyed = true;
    stopWaiting();
  };
}
