// Фильтры-капсулы над таблицей реестра (Filters): капсула с текущим значением, панель вариантов
// под ней, кнопка сброса у заданного фильтра.

import { h } from "../dom.js";
import { icon } from "../icons.js";
import { togglePopover } from "./popover.js";

/**
 * createChip({ title, summary, active, panel, onClear }): элемент и update().
 * summary() и active() читают текущее состояние; update() перерисовывает подпись, не пересоздавая
 * кнопку, чтобы открытая панель не теряла опору.
 */
function createChip({ title, summary, active, panel, onClear }) {
  const value = h("span", { class: "ui-chip-v" });
  const button = h(
    "button",
    {
      class: "ui-chip",
      type: "button",
      "aria-haspopup": "true",
      "aria-expanded": "false",
      onclick: () => togglePopover(button, panel(), title),
    },
    h("span", { class: "ui-chip-k" }, `${title}:`),
    value,
    icon("chevron-down", "ui-i-sm"),
  );
  const clear = h(
    "button",
    { class: "ui-chip-clear", type: "button", "aria-label": `Сбросить фильтр «${title}»`, onclick: onClear },
    icon("x", "ui-i-sm"),
  );
  function update() {
    const isActive = active();
    value.textContent = summary();
    button.setAttribute("aria-pressed", String(isActive));
    clear.hidden = !isActive;
  }
  update();
  return { element: h("span", { class: "ui-chipset" }, button, clear), update };
}

function menuItem({ type, label, checked, onChange, name }) {
  const input = h("input", { type, checked, name, onchange: () => onChange(input.checked) });
  return h("label", { class: "ui-menu-item" }, input, label);
}

/** Выбор одного значения из списка: options = [{ value, label }], value = null это «все». */
export function singleChip({ title, options, get, set }) {
  const labelOf = (value) => options.find((option) => option.value === value)?.label;
  return createChip({
    title,
    summary: () => labelOf(get()) ?? "все",
    active: () => get() !== null,
    onClear: () => set(null),
    panel: () =>
      h(
        "div",
        { class: "ui-menu" },
        menuItem({ type: "radio", name: `chip-${title}`, label: "Все", checked: get() === null, onChange: () => set(null) }),
        ...options.map((option) =>
          menuItem({ type: "radio", name: `chip-${title}`, label: option.label, checked: get() === option.value, onChange: () => set(option.value) }),
        ),
      ),
  });
}

/** Выбор нескольких значений: get() возвращает массив значений. */
export function multiChip({ title, options, get, set }) {
  return createChip({
    title,
    summary: () => {
      const picked = options.filter((option) => get().includes(option.value));
      return picked.length ? picked.map((option) => option.label.toLowerCase()).join(", ") : "все";
    },
    active: () => get().length > 0,
    onClear: () => set([]),
    panel: () =>
      h(
        "div",
        { class: "ui-menu" },
        ...options.map((option) =>
          menuItem({
            type: "checkbox",
            label: option.label,
            checked: get().includes(option.value),
            onChange: (checked) =>
              set(checked ? [...get(), option.value] : get().filter((value) => value !== option.value)),
          }),
        ),
      ),
  });
}

/** Период по дате документа: два поля даты. get() и set() работают с { from, to }. */
export function periodChip({ title, get, set, format }) {
  return createChip({
    title,
    summary: () => {
      const { from, to } = get();
      if (from && to) return `${format(from)} – ${format(to)}`;
      if (from) return `с ${format(from)}`;
      if (to) return `по ${format(to)}`;
      return "любой";
    },
    active: () => Boolean(get().from || get().to),
    onClear: () => set({ from: null, to: null }),
    panel: () => {
      const from = h("input", { class: "ui-input", type: "date", value: get().from ?? "", "aria-label": "Дата документа с", onchange: () => set({ ...get(), from: from.value || null }) });
      const to = h("input", { class: "ui-input", type: "date", value: get().to ?? "", "aria-label": "Дата документа по", onchange: () => set({ ...get(), to: to.value || null }) });
      return h(
        "div",
        { class: "ui-popover-form" },
        h("label", {}, "С", from),
        h("label", {}, "По", to),
      );
    },
  });
}

/** Текстовый фильтр (контрагент): применяется через 300 мс после ввода. */
export function textChip({ title, placeholder, get, set }) {
  let timer = null;
  return createChip({
    title,
    summary: () => get() || "любой",
    active: () => get() !== "",
    onClear: () => set(""),
    panel: () => {
      const input = h("input", {
        class: "ui-input",
        type: "text",
        value: get(),
        placeholder,
        "aria-label": title,
        oninput: () => {
          clearTimeout(timer);
          timer = setTimeout(() => set(input.value.trim()), 300);
        },
      });
      queueMicrotask(() => input.focus());
      return h("div", { class: "ui-popover-form" }, input);
    },
  });
}
