// Окна на <dialog>: фокус остаётся внутри, остальная страница недоступна, Esc закрывает.

import { h, uniqueId } from "../dom.js";

/**
 * openModal(content, { labelledBy, closable }): content это содержимое окна (обычно form с
 * блоками ui-dialog-body и ui-dialog-foot). closable: false не даёт закрыть окно клавишей Esc
 * (окно входа, пока вход не восстановлен). Возвращает { dialog, close }.
 */
export function openModal(content, { labelledBy, closable = true } = {}) {
  const dialog = h(
    "dialog",
    { class: "ui-modal", "aria-labelledby": labelledBy },
    h("div", { class: "ui-dialog" }, content),
  );
  if (!closable) dialog.addEventListener("cancel", (event) => event.preventDefault());
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  return { dialog, close: () => dialog.close() };
}

/**
 * confirmDialog({ title, text, confirmLabel, danger }): окно с вопросом. Возвращает Promise,
 * который решается true после подтверждения и false после отмены или Esc.
 */
export function confirmDialog({ title, text, content = null, confirmLabel = "Подтвердить", cancelLabel = "Отмена", danger = false }) {
  return new Promise((resolve) => {
    const titleId = uniqueId("confirm");
    const form = h(
      "form",
      { method: "dialog" },
      h(
        "div",
        { class: "ui-dialog-body" },
        h("h2", { class: "ui-dialog-title", id: titleId }, title),
        text ? h("div", { class: "ui-muted" }, text) : null,
        content,
      ),
      h(
        "div",
        { class: "ui-dialog-foot" },
        h("button", { class: "ui-btn ui-btn-ghost", type: "submit", value: "cancel" }, cancelLabel),
        h("button", { class: danger ? "ui-btn ui-btn-primary ui-btn-alert" : "ui-btn ui-btn-primary", type: "submit", value: "confirm" }, confirmLabel),
      ),
    );
    const { dialog } = openModal(form, { labelledBy: titleId });
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"));
  });
}

/**
 * chooseDialog({ title, text, options: [{ value, label }] }): окно с выбором одного варианта
 * кнопкой. Возвращает выбранное value или null после отмены.
 */
export function chooseDialog({ title, text, options, cancelLabel = "Отмена" }) {
  return new Promise((resolve) => {
    const titleId = uniqueId("choose");
    const form = h(
      "form",
      { method: "dialog" },
      h("div", { class: "ui-dialog-body" }, h("h2", { class: "ui-dialog-title", id: titleId }, title), text ? h("div", { class: "ui-muted" }, text) : null),
      h(
        "div",
        { class: "ui-dialog-foot" },
        h("button", { class: "ui-btn ui-btn-ghost", type: "submit", value: "" }, cancelLabel),
        ...options.map((option) => h("button", { class: "ui-btn ui-btn-primary", type: "submit", value: option.value }, option.label)),
      ),
    );
    const { dialog } = openModal(form, { labelledBy: titleId });
    dialog.addEventListener("close", () => resolve(dialog.returnValue || null));
  });
}
