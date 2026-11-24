// Всплывающая панель под кнопкой: варианты фильтра. Закрывается щелчком снаружи и клавишей Esc.

import { h } from "../dom.js";

let current = null;

export function closePopover() {
  if (current === null) return;
  const { panel, anchor, cleanup } = current;
  current = null;
  cleanup();
  panel.remove();
  anchor.setAttribute("aria-expanded", "false");
}

/** Открывает панель под anchor; повторный вызов для той же кнопки закрывает её. */
export function togglePopover(anchor, content, label) {
  const wasOpen = current?.anchor === anchor;
  closePopover();
  if (wasOpen) return;

  const panel = h("div", { class: "ui-popover", role: "group", "aria-label": label }, content);
  document.body.append(panel);
  const rect = anchor.getBoundingClientRect();
  panel.style.top = `${rect.bottom + 6}px`;
  panel.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - panel.offsetWidth - 16))}px`;
  anchor.setAttribute("aria-expanded", "true");

  const onPointerDown = (event) => {
    if (!panel.contains(event.target) && !anchor.contains(event.target)) closePopover();
  };
  const onKeyDown = (event) => {
    if (event.key === "Escape") {
      closePopover();
      anchor.focus();
    }
  };
  document.addEventListener("pointerdown", onPointerDown);
  document.addEventListener("keydown", onKeyDown);
  current = {
    panel,
    anchor,
    cleanup() {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    },
  };
}
