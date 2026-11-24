// Окна на <dialog>: фокус остаётся внутри, остальная страница недоступна, Esc закрывает.

import { h } from "../dom.js";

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
