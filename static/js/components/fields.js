// Поля шапки документа (Field): подпись, элемент ввода по виду поля, пометки источника,
// подсветка сомнительного (жёлтым) и непройденных проверок (красным), текст под полем.

import { h, uniqueId } from "../dom.js";
import { formatDateTime, formatMoney, formatQuantity, parseMoney, toDateTimeInput } from "../format.js";
import { icon } from "../icons.js";

export const NUMBER_HINT = "Введите число, например 1 234,56";
const INTEGER_HINT = "Введите целое число";

// Виды, которые выбираются из списка: перечисление, категория (id из справочника), ставка НДС (код).
const SELECT_KINDS = new Set(["enum", "category", "vat_rate"]);

function inputFor(kind, attributes) {
  switch (kind) {
    case "long_text":
      return h("textarea", { class: "ui-textarea", rows: 2, maxlength: 1000, ...attributes });
    case "enum":
    case "category":
    case "vat_rate":
      return h("select", { class: "ui-select", ...attributes });
    case "bool":
      return h("input", { type: "checkbox", ...attributes });
    case "date":
      return h("input", { class: "ui-input ui-num", type: "date", ...attributes });
    case "datetime":
      return h("input", { class: "ui-input ui-num", type: "datetime-local", ...attributes });
    case "money":
    case "quantity":
      return h("input", { class: "ui-input ui-num", type: "text", inputmode: "decimal", autocomplete: "off", ...attributes });
    case "integer":
      return h("input", { class: "ui-input ui-num", type: "text", inputmode: "numeric", autocomplete: "off", ...attributes });
    case "bin":
      return h("input", { class: "ui-input ui-num", type: "text", inputmode: "numeric", autocomplete: "off", maxlength: 20, ...attributes });
    default:
      return h("input", { class: "ui-input", type: "text", autocomplete: "off", maxlength: 500, ...attributes });
  }
}

/**
 * Элемент ввода для вида поля: { input, read(), write(value) }.
 * read() возвращает { value } для отправки на сервер или { error } с текстом для человека.
 */
export function createControl(kind, { id, options = [], readOnly = false, timeZone, ariaLabel, cell = false }) {
  const input = inputFor(kind, { id, "aria-label": ariaLabel });
  const isSelect = SELECT_KINDS.has(kind);

  /** Заменяет варианты списка, сохраняя выбранное значение. */
  function setOptions(next, current) {
    const wanted = current ?? (input.value === "" ? null : input.value);
    input.replaceChildren(h("option", { value: "" }, "—"), ...next.map((option) => h("option", { value: String(option.value) }, option.label)));
    input.value = wanted === null || wanted === undefined ? "" : String(wanted);
  }
  if (isSelect) setOptions(options, null);
  if (cell) input.className = `ui-cell${kind === "money" || kind === "quantity" || kind === "integer" ? " ui-num" : ""}`;
  if (readOnly) {
    if (isSelect || kind === "bool" || kind === "date" || kind === "datetime") input.disabled = true;
    else input.readOnly = true;
  }
  if (!readOnly && (kind === "money" || kind === "quantity")) {
    // При входе в поле выделяем всё: число проще переписать, чем править среди пробелов.
    input.addEventListener("focus", () => queueMicrotask(() => input.select()));
  }

  return {
    input,
    setOptions,
    read() {
      switch (kind) {
        case "bool":
          return { value: input.checked };
        case "category":
          return { value: input.value === "" ? null : Number(input.value) };
        case "money":
        case "quantity": {
          const text = input.value.trim();
          if (text === "") return { value: null };
          const parsed = parseMoney(text);
          return parsed === null ? { error: NUMBER_HINT } : { value: parsed };
        }
        case "integer": {
          const text = input.value.trim();
          if (text === "") return { value: null };
          return /^\d+$/.test(text) ? { value: Number(text) } : { error: INTEGER_HINT };
        }
        default: {
          const text = input.value.trim();
          return { value: text === "" ? null : text };
        }
      }
    },
    write(value) {
      switch (kind) {
        case "bool":
          input.checked = value === true;
          break;
        case "money":
          input.value = value === null || value === undefined ? "" : formatMoney(value);
          break;
        case "quantity":
          input.value = value === null || value === undefined ? "" : formatQuantity(value);
          break;
        case "datetime":
          input.value = value ? toDateTimeInput(value, timeZone) : "";
          break;
        case "category":
        case "vat_rate":
        case "enum": {
          const wanted = value === null || value === undefined ? "" : String(value);
          // Значения, которого нет в списке (закрытая ставка), в списке появляется само.
          if (wanted !== "" && ![...input.options].some((option) => option.value === wanted)) {
            input.append(h("option", { value: wanted }, wanted));
          }
          input.value = wanted;
          break;
        }
        default:
          input.value = value === null || value === undefined ? "" : String(value);
      }
    },
  };
}

const trimZeros = (text) => (String(text).includes(".") ? String(text).replace(/0+$/, "").replace(/\.$/, "") : String(text));

/** Значение для показа рядом с полем (QR, прочитанное с фото). */
export function showForKind(kind, value, timeZone) {
  if (value === null || value === undefined || value === "") return "—";
  if (kind === "money") return formatMoney(value);
  if (kind === "quantity") return formatQuantity(value);
  if (kind === "datetime") return formatDateTime(value, timeZone);
  return String(value);
}

/** Одно и то же значение с точки зрения человека: «10959.8» и «10959.80», время до минуты. */
export function sameValue(kind, a, b) {
  if (a === null || a === undefined || b === null || b === undefined) return (a ?? null) === (b ?? null);
  if (kind === "money" || kind === "quantity") return trimZeros(a) === trimZeros(b);
  if (kind === "datetime") return Math.floor(Date.parse(a) / 60000) === Math.floor(Date.parse(b) / 60000);
  return String(a).replace(/\s+/g, "") === String(b).replace(/\s+/g, "");
}

/** Описание пометки справа в поле по источнику и уверенности: { text, title, doubt } или null. */
export function describeMark(cell, threshold) {
  if (!cell || cell.value === null || cell.value === undefined) return null;
  if (cell.source === "qr") return { text: "QR", title: "Взято из QR-кода ОФД", doubt: false };
  if (cell.source === "computed") return { text: "выч.", title: "Посчитано системой по другим значениям", doubt: false };
  if (cell.source === "user") return null;
  if (cell.confidence !== null && cell.confidence !== undefined && cell.confidence < threshold) {
    const percent = Math.round(cell.confidence * 100);
    return { text: `${percent}%`, title: `Уверенность распознавания ${percent}%`, doubt: true };
  }
  return null;
}

/**
 * Строка поля: createFieldRow(definition, control, { id }) ->
 * { element, setState({ mark, failMessage, errorMessage }) }.
 * Ошибка ввода и непройденная проверка красные, сомнительное жёлтое; в поле показывается
 * одно сообщение, самое важное (ошибка ввода, затем проверка, затем «сверьте с фото»).
 */
export function createFieldRow(definition, control, { id }) {
  const label = h("label", { class: `ui-field-label${definition.required ? " is-required" : ""}`, for: id }, definition.label);
  const tag = h("span", { class: "ui-tag", hidden: true });
  const message = h("div", { class: "ui-field-msg", hidden: true });
  const extra = h("div", { class: "ui-field-extra", hidden: true });
  const element = h("div", { class: "ui-field", dataset: { code: definition.code } }, label, h("div", { class: "ui-control" }, control.input, tag), message, extra);

  return {
    element,
    extra,
    setState({ mark = null, failMessage = null, errorMessage = null } = {}) {
      element.classList.toggle("is-doubt", Boolean(mark?.doubt));
      element.classList.toggle("is-fail", Boolean(failMessage || errorMessage));
      tag.hidden = !mark;
      tag.textContent = mark?.text ?? "";
      tag.title = mark?.title ?? "";

      const text = errorMessage ?? failMessage ?? (mark?.doubt ? "Сверьте с фото: значение распознано неуверенно" : null);
      message.hidden = text === null;
      message.replaceChildren();
      if (text !== null) {
        message.className = `ui-field-msg ${errorMessage || failMessage ? "is-fail" : "is-doubt"}`;
        message.append(icon(errorMessage ? "x-circle" : failMessage ? "alert" : "eye"), text);
      }
    },
  };
}

/**
 * Форма шапки: группы полей по /meta. createFieldsForm({ definitions, meta, readOnly, onChange })
 * -> { element, rows, update(doc, failedChecks), markSent, setError, clearErrors, focus }.
 * onChange(code, result) вызывается при выходе из изменённого поля, result это { value } или { error }.
 */
export function createFieldsForm({ definitions, meta, readOnly, onChange, onTakeQr, onFocus }) {
  const rows = new Map();
  const dirty = new Set();
  const groups = new Map();
  for (const definition of definitions) {
    if (!groups.has(definition.group)) groups.set(definition.group, []);
    groups.get(definition.group).push(definition);
  }
  const optionsFor = (definition) => definition.options ?? [];

  /** Значение из QR-кода рядом с полем: расходится с введённым, то кнопка «Взять из QR»;
   *  QR победил распознанное, то показывается, что было прочитано с фото. */
  function renderQr(entry, doc) {
    const { definition, row } = entry;
    const extra = row.extra;
    extra.replaceChildren();
    extra.hidden = true;
    if (!doc.qr) return;
    const code = definition.code;
    const fromQr = doc.qr.data?.[code];
    const current = doc.fields[code]?.value ?? null;
    const shown = (value) => h("span", { class: "ui-num" }, showForKind(definition.kind, value, meta.timezone));
    if (fromQr !== undefined && !sameValue(definition.kind, current, fromQr)) {
      extra.className = "ui-field-qr";
      extra.append(icon("qr", "ui-i-sm"), "В QR-коде: ", shown(fromQr));
      if (!readOnly) extra.append(h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: () => onTakeQr(code, fromQr) }, "Взять из QR"));
      extra.hidden = false;
    } else if (doc.qr.replaced?.[code] !== undefined) {
      extra.className = "ui-field-qr";
      extra.append(icon("eye", "ui-i-sm"), "На фото прочитано: ", shown(doc.qr.replaced[code]));
      extra.hidden = false;
    }
  }

  const element = h(
    "div",
    {},
    ...[...groups.entries()].map(([group, items]) =>
      h(
        "div",
        { class: "ui-group" },
        h("div", { class: "ui-group-title ui-label-mono" }, group),
        ...items.map((definition) => {
          const id = uniqueId("field");
          const control = createControl(definition.kind, { id, options: optionsFor(definition), readOnly, timeZone: meta.timezone });
          const row = createFieldRow(definition, control, { id });
          const entry = { definition, control, row, error: null };
          rows.set(definition.code, entry);
          control.input.addEventListener("focus", () => onFocus?.(definition.code));
          control.input.addEventListener("input", () => {
            dirty.add(definition.code);
            if (entry.error) {
              entry.error = null;
              row.setState({ mark: entry.mark, failMessage: entry.failMessage, errorMessage: null });
            }
          });
          control.input.addEventListener("change", () => {
            const result = control.read();
            if (result.error) {
              entry.error = result.error;
              row.setState({ mark: entry.mark, failMessage: entry.failMessage, errorMessage: result.error });
              return;
            }
            onChange(definition.code, result);
          });
          return row.element;
        }),
      ),
    ),
  );

  return {
    element,
    rows,

    update(doc, failedChecks) {
      for (const [code, entry] of rows) {
        const cell = doc.fields[code];
        const focused = entry.control.input.matches(":focus");
        if (!focused && !dirty.has(code)) entry.control.write(cell?.value ?? null);
        entry.mark = describeMark(cell, meta.confidence_threshold);
        entry.failMessage = failedChecks.get(`fields.${code}`) ?? null;
        entry.row.setState({ mark: entry.mark, failMessage: entry.failMessage, errorMessage: entry.error });
        renderQr(entry, doc);
      }
    },

    /** После сохранения: поле больше не «грязное», если его не меняли с момента отправки. */
    markSent(code, sentValue) {
      const entry = rows.get(code);
      if (!entry) return;
      const result = entry.control.read();
      if (!result.error && JSON.stringify(result.value) === JSON.stringify(sentValue)) dirty.delete(code);
    },

    setError(code, text) {
      const entry = rows.get(code);
      if (!entry) return;
      entry.error = text;
      entry.row.setState({ mark: entry.mark, failMessage: entry.failMessage, errorMessage: text });
    },

    clearErrors() {
      for (const entry of rows.values()) {
        if (entry.error) {
          entry.error = null;
          entry.row.setState({ mark: entry.mark, failMessage: entry.failMessage, errorMessage: null });
        }
      }
    },

    focus(code) {
      rows.get(code)?.control.input.focus();
    },

    /** Значение поля из формы (для зависимых справочников). */
    read(code) {
      return rows.get(code)?.control.read().value ?? null;
    },

    /**
     * Форма целиком для создания документа: { ok, fields }. Пустые поля не передаются.
     * Значение, которое не разобрать, отмечается под полем, и ok будет false.
     */
    collect() {
      const fields = {};
      let ok = true;
      for (const [code, entry] of rows) {
        const result = entry.control.read();
        if (result.error) {
          entry.error = result.error;
          entry.row.setState({ errorMessage: result.error });
          ok = false;
        } else if (result.value !== null && result.value !== false) {
          fields[code] = result.value;
        }
      }
      return { ok, fields };
    },
  };
}
