// Экран «Загрузка» (задача 5.3, PRD §6.1): зона перетаскивания, очередь файлов, ручной ввод.

import { h, replaceContent } from "../dom.js";
import { formatClockUp, formatFileSize, plural } from "../format.js";
import { icon } from "../icons.js";
import { getMeta } from "../meta.js";
import { addFiles, clearFinished, getItems, isPending, remove, retry, subscribe } from "../upload.js";

const ACCEPT = ".jpg,.jpeg,.png,.heic,.heif,.pdf,image/jpeg,image/png,image/heic,image/heif,application/pdf";
const HINT_REPROCESS = "Документ в ошибке обработки: откройте его и нажмите «Распознать заново»";

function isPdf(file) {
  return file.type === "application/pdf" || /\.pdf$/i.test(file.name);
}

function resultCell(item) {
  switch (item.status) {
    case "queued":
      return [h("span", { class: "ui-caption" }, "В очереди")];
    case "waiting":
      return [
        h("span", { class: "ui-badge" }, "Ждёт"),
        h("button", { class: "ui-btn ui-btn-sm ui-btn-ghost", type: "button", onclick: () => remove(item.id) }, "Убрать"),
      ];
    case "sending":
      return [h("span", { class: "ui-num ui-muted", dataset: { role: "percent" } }, `${Math.round(item.progress * 100)}%`)];
    case "done": {
      const { result } = item;
      if (result.result === "duplicate") {
        const nodes = [
          h("span", { class: "ui-badge" }, "Уже загружен ранее"),
          h("a", { class: "ui-link", href: `#/documents/${result.document_id}` }, `№ ${result.document_id}`),
        ];
        return nodes;
      }
      return [
        h("span", { class: "ui-badge ui-badge-verified" }, "Принят"),
        h("a", { class: "ui-link", href: `#/documents/${result.document_id}` }, "Открыть"),
      ];
    }
    case "failed":
      return [
        h("span", { class: "is-fail" }, item.error),
        h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: () => retry(item.id) }, icon("refresh", "ui-i-sm"), "Повторить"),
      ];
    default:
      return [h("span", { class: "is-fail" }, item.error)];
  }
}

function hintOf(item) {
  if (item.status === "waiting") {
    return `${item.error}. Продолжу в ${formatClockUp(item.resumeAt, getMeta().timezone)}`;
  }
  const result = item.result;
  return item.status === "done" && result.result === "duplicate" && result.document_status === "failed"
    ? HINT_REPROCESS
    : "";
}

function fileRow(item) {
  const bar = h("span", {});
  bar.style.width = `${Math.round(item.progress * 100)}%`;
  const result = h("div", { class: "ui-file-result" }, ...resultCell(item));
  const hint = h("div", { class: "ui-caption ui-file-hint" }, hintOf(item));
  hint.hidden = !hint.textContent;
  const progress = h("div", { class: "ui-progress" }, item.status === "rejected" || item.status === "failed" ? null : bar);
  const element = h(
    "div",
    { class: "ui-file", role: "listitem" },
    h("span", { class: "ui-file-icon" }, icon(isPdf(item.file) ? "file" : "image")),
    h("div", {}, h("div", { class: "ui-file-name", title: item.file.name }, item.file.name), h("div", { class: "ui-file-meta" }, formatFileSize(item.file.size)), hint),
    progress,
    result,
  );

  return {
    element,
    update(next, kind) {
      if (kind === "progress") {
        bar.style.width = `${Math.round(next.progress * 100)}%`;
        const percent = result.querySelector("[data-role=percent]");
        if (percent) percent.textContent = `${Math.round(next.progress * 100)}%`;
        return;
      }
      bar.style.width = `${Math.round(next.progress * 100)}%`;
      replaceContent(result, ...resultCell(next));
      hint.textContent = hintOf(next);
      hint.hidden = !hint.textContent;
      replaceContent(progress, next.status === "rejected" || next.status === "failed" ? null : bar);
    },
  };
}

function actionCard({ href, iconName, title, text, disabled = false }) {
  const content = [icon(iconName), h("span", { class: "ui-action-title" }, title), h("span", { class: "ui-action-sub" }, text)];
  if (disabled) return h("div", { class: "ui-card ui-action", "aria-disabled": "true" }, ...content);
  return h("a", { class: "ui-card ui-action", href }, ...content, icon("arrow-up-right", "ui-action-arrow"));
}

export function mount({ container, shell }) {
  shell.setCrumbs([{ label: "Загрузка" }]);
  const rows = new Map();

  const input = h("input", {
    type: "file",
    multiple: true,
    accept: ACCEPT,
    hidden: true,
    onchange: () => {
      addFiles([...input.files]);
      input.value = "";
    },
  });
  const dropTitle = h("div", { class: "ui-drop-title" }, "Перетащите фото или PDF сюда");
  const drop = h(
    "div",
    { class: "ui-drop" },
    h("span", { class: "ui-drop-icon" }, icon("upload")),
    dropTitle,
    h("div", { class: "ui-caption" }, "JPG, PNG, HEIC, PDF до 10 МБ, в PDF до 10 страниц. Можно сразу много файлов."),
    h("button", { class: "ui-btn ui-btn-primary ui-drop-button", type: "button", onclick: () => input.click() }, "Выбрать файлы"),
    input,
  );

  const list = h("div", { class: "ui-card ui-files", role: "list" });
  const summary = h("span", { class: "ui-caption" });
  const clearButton = h("button", { class: "ui-btn ui-btn-sm ui-btn-ghost", type: "button", onclick: clearFinished }, "Очистить список");

  function refreshSummary() {
    const items = getItems();
    const finished = items.filter((item) => !isPending(item)).length;
    summary.textContent = items.length
      ? `Обработано ${finished} из ${items.length} · распознавание идёт в фоне, результат появится в реестре`
      : "Распознавание идёт в фоне, результат появится в реестре";
    list.hidden = items.length === 0;
    clearButton.hidden = items.length === 0 || finished !== items.length;
  }

  function addRow(item) {
    const row = fileRow(item);
    rows.set(item.id, row);
    list.append(row.element);
  }

  getItems().forEach(addRow);
  refreshSummary();

  const unsubscribe = subscribe((item, kind) => {
    if (kind === "cleared") {
      rows.clear();
      list.replaceChildren();
      getItems().forEach(addRow);
    } else if (kind === "added") {
      addRow(item);
    } else {
      rows.get(item.id)?.update(item, kind);
    }
    if (kind !== "progress") refreshSummary();
  });

  // Файлы можно бросить в любое место окна: иначе браузер открыл бы их вместо страницы.
  let depth = 0;
  const hasFiles = (event) => [...(event.dataTransfer?.types ?? [])].includes("Files");
  const setOver = (over, count = 0) => {
    drop.classList.toggle("is-over", over);
    dropTitle.textContent = over
      ? `Отпустите, чтобы загрузить ${count || ""} ${plural(count, "файл", "файла", "файлов")}`.replace("  ", " ")
      : "Перетащите фото или PDF сюда";
  };
  const onDragEnter = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth += 1;
    setOver(true, event.dataTransfer.items?.length ?? 0);
  };
  const onDragOver = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  };
  const onDragLeave = (event) => {
    if (!hasFiles(event)) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0) setOver(false);
  };
  const onDrop = (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth = 0;
    setOver(false);
    addFiles([...event.dataTransfer.files]);
  };
  window.addEventListener("dragenter", onDragEnter);
  window.addEventListener("dragover", onDragOver);
  window.addEventListener("dragleave", onDragLeave);
  window.addEventListener("drop", onDrop);

  replaceContent(
    container,
    h(
      "section",
      { class: "ui-hero" },
      h("h1", {}, "Загрузка документов"),
      h("p", {}, "Фото и сканы кассовых чеков и накладных З-2"),
    ),
    h(
      "div",
      { class: "ui-page" },
      h(
        "section",
        { class: "ui-tray ui-overlap" },
        h("div", { class: "ui-tray-head" }, h("span", { class: "ui-tray-title" }, "Файлы"), summary, clearButton),
        h(
          "div",
          { class: "ui-stack" },
          drop,
          list,
          h("div", { class: "ui-note" }, icon("info"), h("span", {}, "Изображения и текст передаются сервисам распознавания luna6 и OpenAI")),
        ),
      ),
      h(
        "div",
        { class: "ui-grid-3" },
        actionCard({ href: "#/manual/receipt", iconName: "receipt", title: "Ввести чек вручную", text: "Когда фото нет или его не прочитать" }),
        actionCard({ href: "#/manual/z2", iconName: "invoice", title: "Ввести накладную З-2", text: "Все графы формы, строки и подписи" }),
        actionCard({ iconName: "send", title: "Подключить Telegram", text: "Скоро: фото чеков прямо в бот", disabled: true }),
      ),
    ),
  );

  return () => {
    unsubscribe();
    window.removeEventListener("dragenter", onDragEnter);
    window.removeEventListener("dragover", onDragOver);
    window.removeEventListener("dragleave", onDragLeave);
    window.removeEventListener("drop", onDrop);
  };
}
