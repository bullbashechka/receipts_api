// Граница между изображением и полями: тянется мышью, двигается стрелками, положение
// запоминается (PRD §6.11).

import { h } from "../dom.js";

const KEY = "receipts.viewer_width";
const MIN = 0.2;
const MAX = 0.75;

const clamp = (value) => Math.min(MAX, Math.max(MIN, value));

/** createSplitter(split): split это сетка, у которой ширина левой части в --viewer-w. */
export function createSplitter(split) {
  const apply = (fraction) => split.style.setProperty("--viewer-w", `${(fraction * 100).toFixed(2)}%`);
  let fraction = clamp(Number(localStorage.getItem(KEY)) || 0.46);
  apply(fraction);

  const save = () => localStorage.setItem(KEY, String(fraction));

  const element = h("div", {
    class: "ui-splitter",
    role: "separator",
    "aria-orientation": "vertical",
    "aria-label": "Граница между изображением и полями",
    tabindex: "0",
  });

  element.addEventListener("pointerdown", (event) => {
    element.setPointerCapture(event.pointerId);
    const move = (moveEvent) => {
      const rect = split.getBoundingClientRect();
      fraction = clamp((moveEvent.clientX - rect.left) / rect.width);
      apply(fraction);
    };
    const stop = () => {
      element.removeEventListener("pointermove", move);
      element.removeEventListener("pointerup", stop);
      element.removeEventListener("pointercancel", stop);
      save();
    };
    element.addEventListener("pointermove", move);
    element.addEventListener("pointerup", stop);
    element.addEventListener("pointercancel", stop);
    event.preventDefault();
  });

  element.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    fraction = clamp(fraction + (event.key === "ArrowLeft" ? -0.02 : 0.02));
    apply(fraction);
    save();
    event.preventDefault();
  });

  return element;
}
