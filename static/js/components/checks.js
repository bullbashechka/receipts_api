// Список проверок документа (CheckList): непройденные сверху, пройденные с галочкой.

import { h } from "../dom.js";
import { icon } from "../icons.js";

const ORDER = { failed: 0, passed: 1, skipped: 2 };

/** Непройденные проверки как карта «путь поля -> текст», по ней подсвечиваются поля. */
export function failedChecksMap(checks) {
  const map = new Map();
  for (const check of checks) {
    if (check.result !== "failed") continue;
    for (const path of check.fields) if (!map.has(path)) map.set(path, check.message ?? "Проверка не пройдена");
  }
  return map;
}

/** renderChecks(checks, names, onFocus) -> элемент; onFocus(path) переводит фокус на поле. */
export function renderChecks(checks, names, onFocus) {
  const sorted = [...checks].sort((a, b) => ORDER[a.result] - ORDER[b.result]);
  return h(
    "div",
    { class: "ui-checks", role: "list", "aria-label": "Проверки документа" },
    ...sorted.map((check) => {
      const name = names[check.code] ?? check.code;
      const text = check.result === "passed" ? name : (check.message ?? name);
      const iconName = check.result === "failed" ? "alert" : check.result === "passed" ? "check-circle" : "minus-circle";
      const clickable = check.result === "failed" && check.fields.length > 0;
      return h(
        "div",
        {
          class: `ui-checks-item is-${check.result}`,
          role: "listitem",
          tabindex: clickable ? "0" : null,
          onclick: clickable ? () => onFocus(check.fields[0]) : null,
          onkeydown: clickable ? (event) => { if (event.key === "Enter") onFocus(check.fields[0]); } : null,
        },
        icon(iconName),
        h("span", {}, text),
        h("span", { class: "ui-checks-code" }, check.code),
      );
    }),
  );
}
