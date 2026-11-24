// Экран «Реестр» (задача 5.4, PRD §6.15, §6.16): сводка, фильтры, таблица, опрос статусов.
//
// Состояние (фильтры, сортировка, страница) живёт в адресе: «Назад» из карточки возвращает ту
// же выборку. Новые документы в таблицу сами не вставляются, чтобы строки не уезжали из-под
// мыши: появляется плашка «Новых документов: N, показать».

import { ApiError, api } from "../api.js";
import { confirmDialog } from "../components/dialogs.js";
import { multiChip, periodChip, singleChip, textChip } from "../components/filters.js";
import { closePopover } from "../components/popover.js";
import { showToast } from "../components/notices.js";
import { h, replaceContent } from "../dom.js";
import { formatArrival, formatDate, formatMoney, plural } from "../format.js";
import { icon } from "../icons.js";
import { getMeta } from "../meta.js";
import { startPolling } from "../poll.js";
import { href, navigate, updateUrl } from "../router.js";
import { refreshSummary } from "../summary.js";

const PAGE_SIZE = 20;
const DEFAULT_SORT = "-uploaded_at";
const SORTS = new Set(["date", "-date", "uploaded_at", "-uploaded_at", "total", "-total"]);
const TYPE_LABELS = { receipt: "Чек", z2: "З-2", unknown: "Документ" };
const MONTHS = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе", "сентябре", "октябре", "ноябре", "декабре"];
const IN_PROGRESS = new Set(["uploaded", "processing"]);
const BADGES = {
  uploaded: "ui-badge",
  processing: "ui-badge ui-badge-processing",
  needs_review: "ui-badge ui-badge-review",
  verified: "ui-badge ui-badge-verified",
  failed: "ui-badge ui-badge-failed",
};

// ---------------------------------------------------------------- состояние и адрес

function emptyState() {
  return { type: null, status: [], source: null, date_from: null, date_to: null, counterparty: "", q: "", has_warnings: false, sort: DEFAULT_SORT, page: 1 };
}

function readState(query) {
  const sort = query.get("sort");
  return {
    type: query.get("type"),
    status: query.getAll("status"),
    source: query.get("source"),
    date_from: query.get("date_from"),
    date_to: query.get("date_to"),
    counterparty: query.get("counterparty") ?? "",
    q: query.get("q") ?? "",
    has_warnings: query.get("has_warnings") === "1",
    sort: SORTS.has(sort) ? sort : DEFAULT_SORT,
    page: Math.max(1, Number(query.get("page")) || 1),
  };
}

function filterQuery(state) {
  return {
    type: state.type,
    source: state.source,
    date_from: state.date_from,
    date_to: state.date_to,
    counterparty: state.counterparty,
    q: state.q,
    has_warnings: state.has_warnings ? "true" : null,
  };
}

function urlOf(state) {
  return href("/documents", {
    type: state.type,
    status: state.status,
    source: state.source,
    date_from: state.date_from,
    date_to: state.date_to,
    counterparty: state.counterparty,
    q: state.q,
    has_warnings: state.has_warnings ? "1" : null,
    sort: state.sort === DEFAULT_SORT ? null : state.sort,
    page: state.page > 1 ? state.page : null,
  });
}

function hasFilters(state) {
  return Boolean(state.type || state.status.length || state.source || state.date_from || state.date_to || state.counterparty || state.q || state.has_warnings);
}

const sameSet = (a, b) => a.length === b.length && a.every((item) => b.includes(item));

// ---------------------------------------------------------------- разметка частей

function documentTitle(item) {
  const label = TYPE_LABELS[item.type] ?? "Документ";
  if (item.type === "unknown") return `Документ № ${item.id}`;
  return `${label} № ${item.registry.doc_number ?? "—"}`;
}

function documentSubtitle(item) {
  return item.registry.counterparty_name ?? (item.type === "unknown" ? item.file_name : null) ?? "";
}

function statusCell(item, meta) {
  const name = meta.statuses[item.status] ?? item.status_name;
  const nodes = [h("span", { class: BADGES[item.status] }, name.charAt(0).toUpperCase() + name.slice(1))];
  if (item.status === "failed" && item.failure_reason) nodes.push(h("div", { class: "ui-err" }, item.failure_reason));
  return nodes;
}

function marksCell(item) {
  const marks = [];
  if (item.fallback_ocr) marks.push(h("span", { class: "ui-mark", title: "Текст прочитан запасным распознаванием (Tesseract)" }, "OCR"));
  if (item.fallback_parse) marks.push(h("span", { class: "ui-mark", title: "Поля разобраны правилами, без языковой модели" }, "Разбор"));
  return marks.length ? h("span", { class: "ui-marks" }, ...marks) : null;
}

function interactive(target) {
  return target instanceof Element && target.closest("a, button, input, label") !== null;
}

// ---------------------------------------------------------------- экран

export function mount({ container, route, shell }) {
  shell.setCrumbs([{ label: "Реестр" }]);
  const meta = getMeta();
  const timeZone = meta.timezone;

  let state = readState(route.query);
  let data = null;
  let summary = null;
  let baseline = 0;
  let newCount = 0;
  let destroyed = false;
  let loadToken = 0;
  let ticks = 0;
  const selected = new Set();

  // ---- каркас: части, которые перерисовываются по отдельности
  const subtitle = h("p", {});
  const excelCount = h("span", { class: "ui-count" });
  const excelButton = h("button", { class: "ui-btn ui-btn-on-ink", type: "button", onclick: exportExcel }, icon("download"), "Реестр в Excel", excelCount);
  const tiles = h("div", { class: "ui-grid-4" });
  const bannerSlot = h("div", {});
  const search = h("input", {
    class: "ui-input",
    type: "search",
    placeholder: "Номер, контрагент, позиция",
    "aria-label": "Поиск по реестру",
    value: state.q,
    autocomplete: "off",
  });
  let searchTimer = null;
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => setState({ q: search.value.trim() }), 300);
  });
  const warningsInput = h("input", { type: "checkbox", checked: state.has_warnings, onchange: () => setState({ has_warnings: warningsInput.checked }) });
  const selection = h("span", { class: "ui-selection", hidden: true });
  const chipsBox = h("span", { class: "ui-chips" });
  const newBar = h("button", { class: "ui-newbar ui-newbar-float", type: "button", hidden: true, onclick: showNew });
  const tableBox = h("div", { class: "ui-table-wrap" });
  const footer = h("div", { class: "ui-table-foot" });

  // ---- фильтры-капсулы
  const typeOptions = [{ value: "receipt", label: "Чек" }, { value: "z2", label: "Накладная З-2" }, { value: "unknown", label: "Не определён" }];
  const statusOptions = ["uploaded", "processing", "needs_review", "verified", "failed"].map((value) => ({
    value,
    label: meta.statuses[value].charAt(0).toUpperCase() + meta.statuses[value].slice(1),
  }));
  const sourceOptions = Object.entries(meta.sources).map(([value, label]) => ({ value, label }));
  const chips = [
    singleChip({ title: "Тип", options: typeOptions, get: () => state.type, set: (value) => setState({ type: value }) }),
    multiChip({ title: "Статус", options: statusOptions, get: () => state.status, set: (value) => setState({ status: value }) }),
    singleChip({ title: "Источник", options: sourceOptions, get: () => state.source, set: (value) => setState({ source: value }) }),
    periodChip({ title: "Период", get: () => ({ from: state.date_from, to: state.date_to }), set: ({ from, to }) => setState({ date_from: from, date_to: to }), format: formatDate }),
    textChip({ title: "Контрагент", placeholder: "Название или БИН/ИИН", get: () => state.counterparty, set: (value) => setState({ counterparty: value }) }),
  ];
  replaceContent(chipsBox, ...chips.map((chip) => chip.element));

  // ---- состояние → адрес и загрузка
  function setState(patch, { keepPage = false } = {}) {
    state = { ...state, ...patch, page: keepPage ? (patch.page ?? state.page) : 1 };
    selected.clear();
    updateUrl(urlOf(state));
    chips.forEach((chip) => chip.update());
    return load();
  }

  async function load() {
    const token = ++loadToken;
    try {
      // Сводка раньше списка: номер самого свежего документа берётся до выборки, и документ,
      // пришедший между запросами, не потеряется для плашки «Новых».
      const fresh = await refreshSummary();
      const list = await api.get("/documents", { ...filterQuery(state), status: state.status, sort: state.sort, limit: PAGE_SIZE, offset: (state.page - 1) * PAGE_SIZE });
      if (destroyed || token !== loadToken) return;
      const pages = Math.max(1, Math.ceil(list.total_count / PAGE_SIZE));
      if (state.page > pages) {
        state.page = pages;
        updateUrl(urlOf(state));
        await load();
        return;
      }
      summary = fresh;
      data = list;
      baseline = fresh.latest_id;
      newCount = 0;
      for (const id of [...selected]) if (!list.items.some((item) => item.id === id)) selected.delete(id);
      renderAll();
    } catch (error) {
      if (destroyed || token !== loadToken) return;
      renderFailure(error);
    }
  }

  // ---- отрисовка
  function renderAll() {
    renderHero();
    renderTiles();
    renderBanner();
    renderTable();
    renderFooter();
    renderSelection();
    renderNewBar();
  }

  function renderHero() {
    const total = summary.total;
    const review = summary.by_status.needs_review;
    subtitle.textContent = total === 0
      ? "Здесь появятся загруженные документы"
      : review > 0
        ? `${total} ${plural(total, "документ", "документа", "документов")} · ${review} ${plural(review, "ждёт", "ждут", "ждут")} проверки`
        : `${total} ${plural(total, "документ", "документа", "документов")}`;
    const verified = data.verified_count;
    excelCount.textContent = String(verified);
    excelButton.disabled = verified === 0;
    excelButton.title = verified === 0 ? "Нет проверенных документов по этим фильтрам: в Excel попадают только проверенные" : "";
  }

  function renderTiles() {
    const monthName = MONTHS[Number(summary.verified_month.slice(5, 7)) - 1];
    const defs = [
      { label: "Требует проверки", badge: "ui-badge-review", statuses: ["needs_review"], value: summary.by_status.needs_review, foot: summary.needs_review_with_warnings ? `с замечаниями ${summary.needs_review_with_warnings}` : "замечаний нет" },
      { label: "Распознаётся", badge: "ui-badge-processing", statuses: ["uploaded", "processing"], value: summary.by_status.processing, foot: summary.by_status.uploaded ? `и ${summary.by_status.uploaded} в очереди` : "очередь пуста" },
      { label: "Ошибка обработки", badge: "ui-badge-failed", statuses: ["failed"], value: summary.by_status.failed, foot: summary.by_status.failed ? "нужно решение" : "всё в порядке" },
      { label: `Проверено в ${monthName}`, badge: "ui-badge-verified", statuses: ["verified"], value: summary.verified_month_count, foot: `${formatMoney(summary.verified_month_total)} ₸` },
    ];
    replaceContent(
      tiles,
      ...defs.map((def) =>
        h(
          "button",
          {
            class: "ui-card ui-stat",
            type: "button",
            "aria-pressed": String(sameSet(state.status, def.statuses)),
            onclick: () => setState({ status: sameSet(state.status, def.statuses) ? [] : def.statuses }),
          },
          h("span", { class: `ui-badge ${def.badge}` }, def.label),
          h("span", { class: "ui-stat-value" }, String(def.value)),
          h("span", { class: "ui-stat-foot" }, h("span", {}, def.foot), icon("arrow-up-right", "ui-i-sm")),
        ),
      ),
    );
  }

  function renderBanner() {
    const count = summary.degraded_count;
    if (count === 0) {
      replaceContent(bannerSlot);
      return;
    }
    replaceContent(
      bannerSlot,
      h(
        "div",
        { class: "ui-banner" },
        icon("refresh"),
        h("span", {}, `${count} ${plural(count, "документ прочитан", "документа прочитаны", "документов прочитаны")} в резервном режиме. Когда сервисы распознавания доступны, их можно распознать заново.`),
        h("span", { class: "ui-spacer" }),
        h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: reprocessDegraded }, "Распознать заново все", h("span", { class: "ui-count" }, String(count))),
      ),
    );
  }

  function sortHeader(label, key) {
    const current = state.sort.replace(/^-/, "") === key;
    const arrow = current ? (state.sort.startsWith("-") ? " ↓" : " ↑") : "";
    return h(
      "th",
      { class: `ui-col-num${current ? " is-sorted" : ""}`, "aria-sort": current ? (state.sort.startsWith("-") ? "descending" : "ascending") : null },
      h("button", { class: "ui-th-sort", type: "button", onclick: () => setState({ sort: state.sort === `-${key}` ? key : `-${key}` }) }, `${label}${arrow}`),
    );
  }

  function rowOf(item) {
    const checkbox = h("input", {
      type: "checkbox",
      checked: selected.has(item.id),
      "aria-label": `Выбрать документ № ${item.id}`,
      onchange: () => {
        if (checkbox.checked) selected.add(item.id);
        else selected.delete(item.id);
        row.classList.toggle("is-selected", checkbox.checked);
        renderSelection();
        syncHeaderCheckbox();
      },
    });
    const registry = item.registry;
    const row = h(
      "tr",
      { class: selected.has(item.id) ? "is-selected" : null, dataset: { id: String(item.id), version: String(item.version) }, onclick: (event) => { if (!interactive(event.target)) navigate(`#/documents/${item.id}`); } },
      h("td", { class: "ui-col-check" }, checkbox),
      h("td", { class: "ui-doc" }, h("a", { href: `#/documents/${item.id}` }, documentTitle(item)), h("small", {}, documentSubtitle(item))),
      h("td", { class: "ui-col-num" }, registry.counterparty_bin ?? ""),
      h("td", { class: "ui-col-num" }, formatDate(registry.doc_date)),
      h("td", { class: "ui-col-num" }, registry.total === null ? "" : formatMoney(registry.total)),
      h("td", {}, ...statusCell(item, meta)),
      h("td", {}, item.warnings_count > 0 ? h("span", { class: "ui-warn", title: "Замечаний от проверок и сомнительных полей" }, icon("alert", "ui-i-sm"), String(item.warnings_count)) : null),
      h("td", {}, marksCell(item)),
      h("td", {}, meta.sources[item.source] ?? item.source),
      h("td", { class: "ui-col-num ui-muted" }, formatArrival(item.created_at, timeZone)),
    );
    return row;
  }

  let headerCheckbox = null;
  function syncHeaderCheckbox() {
    if (headerCheckbox === null || data === null) return;
    const onPage = data.items.length;
    const picked = data.items.filter((item) => selected.has(item.id)).length;
    headerCheckbox.checked = onPage > 0 && picked === onPage;
    headerCheckbox.indeterminate = picked > 0 && picked < onPage;
  }

  function renderTable() {
    if (data.total_count === 0) {
      headerCheckbox = null;
      const nothingAtAll = !hasFilters(state) && summary.total === 0;
      replaceContent(
        tableBox,
        h(
          "div",
          { class: "ui-empty" },
          h("div", { class: "ui-empty-title" }, nothingAtAll ? "Документов пока нет" : "Ничего не найдено"),
          h("div", { class: "ui-muted" }, nothingAtAll ? "Загрузите первые фото чеков или накладных, они появятся здесь." : "Попробуйте изменить или сбросить фильтры."),
          nothingAtAll
            ? h("a", { class: "ui-btn ui-btn-primary", href: "#/upload" }, "Загрузить документы")
            : h("button", { class: "ui-btn", type: "button", onclick: resetFilters }, "Сбросить фильтры"),
        ),
      );
      return;
    }
    headerCheckbox = h("input", {
      type: "checkbox",
      "aria-label": "Выбрать все на странице",
      onchange: () => {
        for (const item of data.items) {
          if (headerCheckbox.checked) selected.add(item.id);
          else selected.delete(item.id);
        }
        renderTable();
        renderSelection();
      },
    });
    replaceContent(
      tableBox,
      h(
        "table",
        { class: "ui-table" },
        h(
          "thead",
          {},
          h(
            "tr",
            {},
            h("th", { class: "ui-col-check" }, headerCheckbox),
            h("th", {}, "Документ"),
            h("th", { class: "ui-col-num" }, "БИН/ИИН"),
            sortHeader("Дата", "date"),
            sortHeader("Сумма", "total"),
            h("th", {}, "Статус"),
            h("th", {}, "Замечания"),
            h("th", {}, "Резерв"),
            h("th", {}, "Источник"),
            sortHeader("Поступил", "uploaded_at"),
          ),
        ),
        h("tbody", {}, ...data.items.map(rowOf)),
      ),
    );
    syncHeaderCheckbox();
  }

  function renderFooter() {
    const pages = Math.max(1, Math.ceil(data.total_count / PAGE_SIZE));
    if (data.total_count === 0) {
      replaceContent(footer);
      footer.hidden = true;
      return;
    }
    footer.hidden = false;
    const from = (state.page - 1) * PAGE_SIZE + 1;
    const to = from + data.items.length - 1;
    const go = (page) => setState({ page }, { keepPage: true });
    replaceContent(
      footer,
      h("span", {}, `${from}–${to} из ${data.total_count}`),
      h(
        "div",
        { class: "ui-pager" },
        h("button", { class: "ui-icon-btn", type: "button", "aria-label": "Назад", disabled: state.page <= 1, onclick: () => go(state.page - 1) }, icon("chevron-left")),
        h("span", { class: "ui-num" }, `${state.page} / ${pages}`),
        h("button", { class: "ui-icon-btn", type: "button", "aria-label": "Вперёд", disabled: state.page >= pages, onclick: () => go(state.page + 1) }, icon("chevron-right")),
      ),
    );
  }

  function renderSelection() {
    if (selected.size === 0) {
      selection.hidden = true;
      replaceContent(selection);
      return;
    }
    selection.hidden = false;
    replaceContent(
      selection,
      h("span", { class: "ui-caption" }, `Выбрано: ${selected.size}`),
      h("button", { class: "ui-btn ui-btn-sm ui-btn-ghost ui-btn-danger", type: "button", onclick: deleteSelected }, icon("trash", "ui-i-sm"), "Удалить выбранные"),
    );
  }

  function renderNewBar() {
    newBar.hidden = newCount === 0;
    newBar.replaceChildren(icon("arrow-up", "ui-i-sm"), `Новых документов: ${newCount}, показать`);
  }

  function renderFailure(error) {
    replaceContent(
      tableBox,
      h(
        "div",
        { class: "ui-empty" },
        h("div", { class: "ui-empty-title" }, "Не удалось загрузить реестр"),
        h("div", { class: "ui-muted" }, error instanceof ApiError ? error.message : "Нет связи с сервером"),
        h("button", { class: "ui-btn", type: "button", onclick: load }, "Повторить"),
      ),
    );
  }

  // ---- действия
  function resetFilters() {
    search.value = "";
    warningsInput.checked = false;
    return setState({ ...emptyState(), sort: state.sort });
  }

  function showNew() {
    return load();
  }

  async function exportExcel() {
    try {
      await api.download("/exports/registry.xlsx", filterQuery(state), "Реестр.xlsx");
    } catch (error) {
      showToast(error instanceof ApiError ? error.message : "Не удалось выгрузить реестр");
    }
  }

  async function reprocessDegraded() {
    try {
      const result = await api.post("/documents/reprocess-degraded");
      showToast(`Отправлено на повторное распознавание: ${result.count}`);
    } catch (error) {
      showToast(error instanceof ApiError ? error.message : "Не удалось отправить на распознавание");
    }
    await load();
  }

  async function deleteSelected() {
    closePopover();
    const ids = [...selected];
    const verified = data.items.filter((item) => selected.has(item.id) && item.status === "verified").length;
    const confirmed = await confirmDialog({
      title: `Удалить ${ids.length} ${plural(ids.length, "документ", "документа", "документов")}?`,
      text: `Файлы и данные удалятся без возможности восстановить.${verified ? ` Среди них проверенных: ${verified}.` : ""}`,
      confirmLabel: "Удалить",
      danger: true,
    });
    if (!confirmed || destroyed) return;
    let deleted = 0;
    for (const id of ids) {
      try {
        await api.delete(`/documents/${id}`);
        deleted += 1;
      } catch {
        // Остальные удаляются дальше, итог покажет, сколько получилось.
      }
    }
    selected.clear();
    showToast(`Удалено ${deleted} из ${ids.length}`);
    await load();
  }

  // ---- опрос: статусы строк «в работе» и новые документы
  async function tick() {
    if (data === null) return;
    ticks += 1;

    const pending = data.items.filter((item) => IN_PROGRESS.has(item.status)).map((item) => item.id);
    if (pending.length) {
      const fresh = await api.get("/documents", { ids: pending.join(","), limit: 100 });
      if (destroyed) return;
      let changed = false;
      for (const item of fresh.items) {
        const index = data.items.findIndex((candidate) => candidate.id === item.id);
        if (index < 0 || data.items[index].version === item.version) continue;
        data.items[index] = item;
        const row = tableBox.querySelector(`tr[data-id="${item.id}"]`);
        if (row) row.replaceWith(rowOf(item));
        changed = true;
      }
      if (changed) {
        summary = await refreshSummary();
        if (destroyed) return;
        renderHero();
        renderTiles();
        renderBanner();
      }
    }

    if (ticks % 2 === 0) {
      summary = await refreshSummary();
      const fresh = await api.get("/documents", { ...filterQuery(state), status: state.status, newer_than: baseline, limit: 1 });
      if (destroyed) return;
      newCount = fresh.total_count;
      renderHero();
      renderTiles();
      renderBanner();
      renderNewBar();
    }
  }

  // ---- каркас страницы
  replaceContent(
    container,
    h("section", { class: "ui-hero" }, h("div", { class: "ui-hero-row" }, h("div", {}, h("h1", {}, "Реестр документов"), subtitle), h("div", { class: "ui-hero-actions" }, excelButton))),
    h(
      "div",
      { class: "ui-page" },
      h("section", { class: "ui-tray ui-overlap" }, h("div", { class: "ui-tray-head" }, h("span", { class: "ui-tray-title" }, "Сводка"), h("span", { class: "ui-caption" }, "в Excel попадают только проверенные")), tiles),
      bannerSlot,
      h(
        "section",
        { class: "ui-card" },
        h(
          "div",
          { class: "ui-toolbar" },
          h("div", { class: "ui-searchbox" }, icon("search"), search),
          chipsBox,
          h("label", { class: "ui-check" }, warningsInput, "Есть замечания"),
          h("span", { class: "ui-spacer" }),
          selection,
        ),
        h("div", { class: "ui-table-area" }, newBar, tableBox),
        footer,
      ),
    ),
  );
  replaceContent(subtitle, "Загрузка…");
  excelButton.disabled = true;
  footer.hidden = true;

  const polling = startPolling(tick, 3000);
  load();

  return () => {
    destroyed = true;
    clearTimeout(searchTimer);
    polling.stop();
    closePopover();
  };
}
