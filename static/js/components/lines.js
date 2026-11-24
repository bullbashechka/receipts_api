// Таблица строк документа (LinesTable): ячейки это поля ввода, наименование закреплено,
// правка сохраняется при выходе из ячейки, удаление можно отменить 5 секунд.

import { h, uniqueId } from "../dom.js";
import { formatMoney, parseMoney } from "../format.js";
import { icon } from "../icons.js";
import { getCategories, ratesFor } from "../refs.js";
import { showToast } from "./notices.js";
import { createControl, describeMark } from "./fields.js";

const UNDO_MS = 5000;
const STICKY_NAME_OFFSET = { z2: 56 };

function toCents(text) {
  const parsed = parseMoney(text);
  if (parsed === null) return 0n;
  const [whole, fraction = ""] = parsed.split(".");
  return BigInt(whole) * 100n + BigInt((fraction + "00").slice(0, 2));
}

function centsToMoney(cents) {
  const whole = cents / 100n;
  const fraction = String(cents % 100n).padStart(2, "0");
  return `${whole}.${fraction}`;
}

/**
 * createLines({ docType, definitions, meta, readOnly, getDocDate, onChange, onFocus }) ->
 * { element, update(doc, failedChecks), buildPatch(), flushDeletes(), focusCell(position, code) }.
 */
export function createLines({ docType, definitions, meta, readOnly, getDocDate, onChange, onFocus }) {
  const rows = [];
  const totalCode = docType === "z2" ? "amount_with_vat" : "amount";
  const nameOffset = STICKY_NAME_OFFSET[docType] ?? 0;
  const errorsBox = h("div", { class: "ui-field-msg is-fail", role: "alert", hidden: true });
  const tbody = h("tbody", {});
  const totalCell = h("td", { class: "ui-col-num" });
  let lastDocDate = null;

  const categoryOptions = () => getCategories().map((category) => ({ value: category.id, label: category.name }));
  const rateOptions = (current) =>
    ratesFor(lastDocDate ?? getDocDate(), current).map((rate) => ({ value: rate.code, label: rate.name }));

  // ---- итог по колонке сумм
  function recomputeTotal() {
    let sum = 0n;
    for (const row of rows) if (!row.pendingDelete) sum += toCents(row.controls.get(totalCode)?.input.value ?? "");
    totalCell.textContent = formatMoney(centsToMoney(sum));
  }

  // ---- ошибки ячеек
  function renderErrors() {
    const items = [];
    rows.forEach((row, index) => {
      for (const [code, text] of row.errors) {
        const definition = definitions.find((candidate) => candidate.code === code);
        items.push(`Строка ${index + 1}, ${definition?.label ?? code}: ${text}`);
      }
    });
    errorsBox.hidden = items.length === 0;
    errorsBox.replaceChildren(...items.map((text) => h("div", {}, text)));
  }

  function setCellError(row, code, text) {
    if (text) row.errors.set(code, text);
    else row.errors.delete(code);
    row.controls.get(code).input.classList.toggle("is-fail", Boolean(text) || Boolean(row.failed.get(code)));
    renderErrors();
  }

  function renumber() {
    const visible = rows.filter((row) => !row.pendingDelete);
    visible.forEach((row, index) => {
      const number = index + 1;
      for (const definition of definitions) {
        row.controls.get(definition.code).input.setAttribute("aria-label", `${definition.label}, строка ${number}`);
      }
      row.deleteButton?.setAttribute("aria-label", `Удалить строку ${number}`);
    });
    renderErrors();
  }

  // ---- строка
  function createRow(id) {
    const row = { id, dirty: new Set(), saved: new Map(), controls: new Map(), errors: new Map(), failed: new Map(), pendingDelete: false, element: null, deleteButton: null, timer: null };
    const cells = definitions.map((definition, index) => {
      const control = createControl(definition.kind, {
        id: uniqueId("cell"),
        readOnly,
        timeZone: meta.timezone,
        cell: true,
        options: definition.kind === "category" ? categoryOptions() : definition.kind === "vat_rate" ? rateOptions(null) : [],
      });
      row.controls.set(definition.code, control);
      control.input.addEventListener("focus", () => onFocus?.(row.id, definition.code));
      control.input.addEventListener("input", () => {
        row.dirty.add(definition.code);
        if (row.errors.has(definition.code)) setCellError(row, definition.code, null);
        if (definition.code === totalCode) recomputeTotal();
      });
      control.input.addEventListener("change", () => {
        const result = control.read();
        if (result.error) {
          setCellError(row, definition.code, result.error);
          return;
        }
        row.dirty.add(definition.code);
        setCellError(row, definition.code, null);
        if (definition.code === totalCode) recomputeTotal();
        onChange();
      });
      const sticky = definition.code === "name";
      const cellElement = h("td", { class: sticky ? "ui-sticky" : "ui-col-cell" }, control.input);
      if (sticky && nameOffset) cellElement.style.left = `${nameOffset}px`;
      if (definition.code === "line_no") {
        cellElement.classList.add("ui-sticky");
        cellElement.style.left = "0px";
      }
      return cellElement;
    });

    if (!readOnly) {
      row.deleteButton = h("button", { class: "ui-icon-btn ui-row-del", type: "button", onclick: () => deleteRow(row) }, icon("trash", "ui-i-sm"));
      cells.push(h("td", {}, row.deleteButton));
    }
    row.element = h("tr", {}, ...cells);
    return row;
  }

  function deleteRow(row) {
    row.pendingDelete = true;
    row.element.hidden = true;
    renumber();
    recomputeTotal();
    row.timer = setTimeout(() => finalize(row), UNDO_MS);
    showToast("Строка удалена", {
      actionLabel: "Вернуть",
      duration: UNDO_MS,
      onAction: () => {
        clearTimeout(row.timer);
        row.pendingDelete = false;
        row.element.hidden = false;
        renumber();
        recomputeTotal();
      },
    });
  }

  function finalize(row) {
    clearTimeout(row.timer);
    const index = rows.indexOf(row);
    if (index < 0) return;
    rows.splice(index, 1);
    row.element.remove();
    renumber();
    recomputeTotal();
    // Строка, которой не было на сервере, удалять там нечего.
    if (row.id !== null) onChange();
  }

  function addRow(focus = true) {
    const row = createRow(null);
    rows.push(row);
    tbody.append(row.element);
    renumber();
    if (focus) row.controls.get("name")?.input.focus();
  }

  // ---- синхронизация с ответом сервера
  function syncRow(row, line) {
    for (const definition of definitions) {
      const control = row.controls.get(definition.code);
      const cell = line.fields[definition.code];
      row.saved.set(definition.code, cell?.value ?? null);
      if (definition.kind === "vat_rate") control.setOptions(rateOptions(cell?.value ?? null), cell?.value ?? null);
      if (definition.kind === "category") control.setOptions(categoryOptions(), cell?.value ?? null);
      if (!control.input.matches(":focus") && !row.dirty.has(definition.code)) control.write(cell?.value ?? null);
      const failMessage = row.failed.get(definition.code);
      const mark = describeMark(cell, meta.confidence_threshold);
      const input = control.input;
      input.classList.toggle("is-doubt", Boolean(mark?.doubt));
      input.classList.toggle("is-fail", Boolean(failMessage) || row.errors.has(definition.code));
      input.title = failMessage ?? (mark ? mark.title : "");
    }
  }

  const totalIndex = definitions.findIndex((definition) => definition.code === totalCode);
  // Подвал: по ячейке на колонку. Кнопка «Добавить строку» в закреплённой колонке наименования,
  // «Итого» перед суммой, сама сумма под своей колонкой.
  const footCells = definitions.map((definition, index) => {
    if (definition.code === "name") {
      const cell = h("td", { class: "ui-sticky" }, readOnly ? null : h("button", { class: "ui-btn ui-btn-sm ui-btn-ghost", type: "button", onclick: () => addRow() }, icon("plus", "ui-i-sm"), "Добавить строку"));
      if (nameOffset) cell.style.left = `${nameOffset}px`;
      return cell;
    }
    if (definition.code === "line_no") {
      const cell = h("td", { class: "ui-sticky" });
      cell.style.left = "0px";
      return cell;
    }
    if (index === totalIndex) return totalCell;
    if (index === totalIndex - 1) return h("td", { class: "ui-col-num ui-muted" }, "Итого");
    return h("td", {});
  });
  if (!readOnly) footCells.push(h("td", {}));

  const headCells = definitions.map((definition) => {
    const cell = h("th", { class: definition.code === "name" || definition.code === "line_no" ? "ui-sticky" : "" }, definition.label);
    if (definition.code === "name" && nameOffset) cell.style.left = `${nameOffset}px`;
    if (definition.code === "line_no") cell.style.left = "0px";
    return cell;
  });
  if (!readOnly) headCells.push(h("th", {}));

  return {
    element: h(
      "div",
      { class: "ui-lines-block" },
      h(
        "div",
        { class: "ui-table-wrap ui-lines-wrap" },
        h("table", { class: "ui-table ui-lines", "aria-label": "Строки документа" }, h("thead", {}, h("tr", {}, ...headCells)), tbody, h("tfoot", {}, h("tr", {}, ...footCells))),
      ),
      errorsBox,
    ),

    update(doc, failedChecks) {
      lastDocDate = getDocDate();
      // Какие ячейки отмечены непройденными проверками: путь lines[позиция].код.
      const failedByLine = new Map();
      for (const [path, message] of failedChecks) {
        const match = /^lines\[(\d+)\]\.(\w+)$/.exec(path);
        if (!match) continue;
        if (!failedByLine.has(match[1])) failedByLine.set(match[1], new Map());
        failedByLine.get(match[1]).set(match[2], message);
      }

      const known = new Map(rows.filter((row) => row.id !== null).map((row) => [row.id, row]));
      const fromServer = [];
      for (const line of doc.lines) {
        let row = known.get(line.id);
        if (!row) {
          row = createRow(line.id);
          rows.push(row);
          tbody.append(row.element);
        }
        row.failed = failedByLine.get(String(line.position)) ?? new Map();
        syncRow(row, line);
        fromServer.push(row);
      }
      // Строки, которых на сервере больше нет (удалены в другом окне), убираются.
      for (const row of [...rows]) {
        if (row.id !== null && !fromServer.includes(row)) {
          row.element.remove();
          rows.splice(rows.indexOf(row), 1);
        }
      }
      // Порядок строк как на сервере; несохранённые новые остаются в конце. Узлы переставляются
      // только при расхождении: перестановка сбросила бы фокус.
      const wanted = [...fromServer, ...rows.filter((row) => row.id === null)];
      const inDom = [...tbody.children];
      if (wanted.length !== inDom.length || wanted.some((row, index) => row.element !== inDom[index])) {
        tbody.append(...wanted.map((row) => row.element));
        rows.splice(0, rows.length, ...wanted);
      }
      renumber();
      recomputeTotal();
    },

    /**
     * Строки для PATCH. Сервер принимает список строк целиком и каждую строку как её полное
     * состояние (чего нет в строке, то становится пустым), поэтому уходит всё, что в строках
     * сейчас есть, а не только изменённое. Значение, которое не удалось разобрать, не
     * отправляется и не стирает сохранённое: вместо него идёт прежнее с сервера.
     */
    buildPatch() {
      const included = [];
      const lines = [];
      for (const row of rows) {
        const item = row.id === null ? {} : { id: row.id };
        const sent = new Map();
        for (const definition of definitions) {
          const result = row.controls.get(definition.code).read();
          const value = result.error ? (row.saved.get(definition.code) ?? null) : result.value;
          sent.set(definition.code, value);
          if (value !== null && value !== undefined) item[definition.code] = value;
        }
        // Пустая новая строка не сохраняется, пока в неё ничего не введено.
        const filled = [...sent.values()].some((value) => value !== null && value !== undefined);
        if (row.id === null && !filled) continue;
        included.push({ row, sent });
        lines.push(item);
      }
      return {
        lines,
        onSent(doc) {
          included.forEach(({ row, sent }, index) => {
            if (row.id === null && doc.lines[index]) row.id = doc.lines[index].id;
            // Ячейка, которую не меняли с момента отправки, больше не «грязная».
            for (const [code, value] of sent) {
              const now = row.controls.get(code).read();
              if (!now.error && JSON.stringify(now.value) === JSON.stringify(value)) row.dirty.delete(code);
            }
          });
        },
        onRejected(errors) {
          for (const [path, text] of Object.entries(errors)) {
            const match = /^lines\.(\d+)\.(\w+)$/.exec(path);
            const target = match ? included[Number(match[1])] : null;
            if (!target) continue;
            setCellError(target.row, match[2], text);
            target.row.dirty.delete(match[2]);
          }
        },
      };
    },

    addRow,

    /** Справочник ставок НДС заново по дате документа (форма ручного ввода: дату ввели позже). */
    refreshOptions() {
      lastDocDate = getDocDate();
      for (const row of rows) {
        for (const definition of definitions) {
          if (definition.kind !== "vat_rate") continue;
          const control = row.controls.get(definition.code);
          const current = control.read().value;
          control.setOptions(rateOptions(current), current);
        }
      }
    },

    /**
     * Строки для создания документа: { ok, lines, reject(errors) }. Пустые строки пропускаются.
     * Значение, которое не разобрать, отмечается в ячейке, и ok будет false.
     */
    collect() {
      const included = [];
      const lines = [];
      let ok = true;
      for (const row of rows) {
        const item = {};
        for (const definition of definitions) {
          const result = row.controls.get(definition.code).read();
          if (result.error) {
            setCellError(row, definition.code, result.error);
            ok = false;
          } else if (result.value !== null && result.value !== undefined) {
            item[definition.code] = result.value;
          }
        }
        if (Object.keys(item).length === 0) continue;
        included.push(row);
        lines.push(item);
      }
      return {
        ok,
        lines,
        reject(errors) {
          for (const [path, text] of Object.entries(errors)) {
            const match = /^lines\.(\d+)\.(\w+)$/.exec(path);
            const row = match ? included[Number(match[1])] : null;
            if (row) setCellError(row, match[2], text);
          }
        },
      };
    },

    /** Окончательно удаляет строки, ожидающие отмены: экран закрывается. */
    flushDeletes() {
      for (const row of [...rows]) if (row.pendingDelete) finalize(row);
    },

    focusCell(position, code) {
      const row = rows.filter((candidate) => !candidate.pendingDelete)[position - 1];
      row?.controls.get(code)?.input.focus();
    },
  };
}
