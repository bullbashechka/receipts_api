// Общие подписи документа для реестра и карточки.

import { h } from "./dom.js";

export const TYPE_LABELS = { receipt: "Чек", z2: "З-2", unknown: "Документ" };

export const BADGES = {
  uploaded: "ui-badge",
  processing: "ui-badge ui-badge-processing",
  needs_review: "ui-badge ui-badge-review",
  verified: "ui-badge ui-badge-verified",
  failed: "ui-badge ui-badge-failed",
};

export const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** «Чек № 0412», «З-2 № 117», а без типа «Документ № 57». */
export function documentTitle(item) {
  if (item.type === "unknown") return `Документ № ${item.id}`;
  return `${TYPE_LABELS[item.type] ?? "Документ"} № ${item.registry.doc_number ?? "—"}`;
}

/** Капсула статуса с названием из /meta. */
export function statusBadge(meta, status) {
  return h("span", { class: BADGES[status] }, capitalize(meta.statuses[status] ?? status));
}

/** Пометки резервного режима: «OCR» и «Разбор». */
export function fallbackMarks(item, { long = false } = {}) {
  const marks = [];
  if (item.fallback_ocr) {
    marks.push(h("span", { class: "ui-mark", title: "Текст прочитан запасным распознаванием (Tesseract)" }, long ? "Резервный OCR" : "OCR"));
  }
  if (item.fallback_parse) {
    marks.push(h("span", { class: "ui-mark", title: "Поля разобраны правилами, без языковой модели" }, long ? "Резервный разбор" : "Разбор"));
  }
  return marks;
}
