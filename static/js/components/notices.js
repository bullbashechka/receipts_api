// Короткие сообщения внизу слева (Notices): результат действия, отмена удаления.

import { h } from "../dom.js";

let host = null;

function ensureHost() {
  if (host === null || !host.isConnected) {
    host = h("div", { class: "ui-toasts", role: "status", "aria-live": "polite" });
    document.body.append(host);
  }
  return host;
}

/**
 * showToast("Удалено 2 из 2", { actionLabel: "Вернуть", onAction, duration: 5000 }).
 * Полоска внизу показывает, сколько осталось до исчезновения. Возвращает { dismiss }.
 */
export function showToast(text, { actionLabel, onAction, duration = 5000 } = {}) {
  const timer = h("span", { class: "ui-toast-timer" });
  let closed = false;
  const dismiss = () => {
    if (closed) return;
    closed = true;
    clearTimeout(timeout);
    toast.remove();
  };
  const children = [h("span", {}, text)];
  if (actionLabel) {
    children.push(
      h(
        "button",
        {
          type: "button",
          onclick: () => {
            dismiss();
            onAction?.();
          },
        },
        actionLabel,
      ),
    );
  }
  const toast = h("div", { class: "ui-toast" }, ...children, timer);
  ensureHost().append(toast);
  timer.style.width = "100%";
  timer.style.transition = `width ${duration}ms linear`;
  requestAnimationFrame(() => requestAnimationFrame(() => (timer.style.width = "0%")));
  const timeout = setTimeout(dismiss, duration);
  return { dismiss };
}
