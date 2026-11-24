// Карточка документа (задача 5.5, PRD §6.11): слева изображение, справа поля, строки и
// проверки. Правки сохраняются сами (autosave.js), подтверждение и действия: см. actions.

import { ApiError, api } from "../api.js";
import { createAutosave } from "../autosave.js";
import { failedChecksMap, renderChecks } from "../components/checks.js";
import { createFieldsForm } from "../components/fields.js";
import { createLines } from "../components/lines.js";
import { createSplitter } from "../components/splitter.js";
import { createViewer } from "../components/viewer.js";
import { documentTitle, fallbackMarks, statusBadge } from "../doc-view.js";
import { h, replaceContent } from "../dom.js";
import { formatArrival, formatDate, formatMoney, toDateTimeInput } from "../format.js";
import { icon } from "../icons.js";
import { getMeta } from "../meta.js";
import { startPolling } from "../poll.js";
import { loadRefs } from "../refs.js";

const IN_PROGRESS = new Set(["uploaded", "processing"]);

const ACTION_NAMES = {
  created: "Документ создан",
  field_changed: "Изменено поле",
  line_added: "Добавлена строка",
  line_deleted: "Удалена строка",
  confirmed: "Документ подтверждён",
  unconfirmed: "Подтверждение снято",
  deleted: "Документ удалён",
  type_changed: "Изменён тип документа",
  reprocessed: "Запущено повторное распознавание",
  filled_manually: "Заполнение вручную",
  recognized: "Документ распознан",
  processing_failed: "Ошибка обработки",
};

export function mount({ container, route, shell }) {
  const id = Number(route.params.id);
  const meta = getMeta();
  let destroyed = false;
  let doc = null;
  let view = null;
  let polling = null;

  container.classList.add("is-flush");
  shell.setCrumbs([{ label: "Реестр", href: "#/documents" }, { label: `Документ № ${id}` }]);
  replaceContent(container, h("div", { class: "ui-empty" }, "Загрузка…"));

  // ---------------------------------------------------------------- автосохранение
  const indicator = h("span", { class: "ui-saved", role: "status" });
  function setIndicator(state, message) {
    indicator.className = `ui-saved${state === "saved" ? " is-ok" : state === "failed" || state === "rejected" ? " is-fail" : ""}`;
    if (state === "saving") indicator.replaceChildren(h("span", { class: "ui-spin" }), "Сохраняется…");
    else if (state === "saved") indicator.replaceChildren(icon("check", "ui-i-sm"), "Сохранено");
    else if (state === "failed") indicator.replaceChildren(icon("alert", "ui-i-sm"), `Не сохранено: ${message ?? "нет связи"}, повторяем`);
    else if (state === "rejected") indicator.replaceChildren(icon("alert", "ui-i-sm"), "Не сохранено: проверьте значения в отмеченных полях");
    else indicator.replaceChildren();
  }

  const autosave = createAutosave({
    documentId: id,
    getVersion: () => doc.version,
    onState: setIndicator,
    onSaved: (fresh) => {
      doc = fresh;
      view?.apply(fresh);
    },
    onConflict: (message) => view?.showConflict(message),
  });

  const warnBeforeLeaving = (event) => {
    if (!autosave.hasPending()) return;
    event.preventDefault();
    event.returnValue = "";
  };
  window.addEventListener("beforeunload", warnBeforeLeaving);

  // ---------------------------------------------------------------- построение экрана
  const structureKey = (d) => `${d.type}|${d.status === "needs_review"}|${Boolean(d.file_format)}|${d.status}`;

  function docDate() {
    if (!doc) return null;
    if (doc.type === "z2") return doc.fields.doc_date?.value ?? null;
    const moment = doc.fields.issued_at?.value;
    return moment ? toDateTimeInput(moment, meta.timezone).slice(0, 10) : null;
  }

  function buildView(initial) {
    const readOnly = initial.status !== "needs_review";
    const typeMeta = initial.type === "unknown" ? null : meta.document_types[initial.type];
    const hasImage = Boolean(initial.file_format);
    let activeTab = "fields";
    let failed = new Map();

    // ---- левая часть
    const viewer = hasImage ? createViewer({ documentId: id, pages: initial.pages }) : null;
    const split = h("div", { class: `ui-split${hasImage ? "" : " is-single"}` });

    // ---- шапка
    const title = h("h1", {});
    const badgeSlot = h("span", {});
    const marksSlot = h("span", { class: "ui-marks" });
    const metaLine = h("div", { class: "ui-doc-meta" });
    const noticeSlot = h("div", { class: "ui-notice-slot" });

    // ---- поля, строки, проверки
    const form = typeMeta
      ? createFieldsForm({
          definitions: typeMeta.header,
          meta,
          readOnly,
          onChange: (code, result) => {
            autosave.queue({
              fields: { [code]: result.value },
              onSent: () => form.markSent(code, result.value),
              onRejected: (errors) => {
                const text = errors[`fields.${code}`];
                if (text) form.setError(code, text);
              },
            });
          },
        })
      : null;
    const lines = typeMeta
      ? createLines({
          docType: initial.type,
          definitions: typeMeta.line,
          meta,
          readOnly,
          getDocDate: docDate,
          onChange: () => autosave.queue(lines.buildPatch()),
        })
      : null;
    const linesTitle = h("div", { class: "ui-group-title ui-label-mono" });
    const checksBox = h("div", {});
    const fieldsPanel = h("div", { class: "ui-tab-panel", role: "tabpanel" });
    const ocrPanel = h("div", { class: "ui-tab-panel", role: "tabpanel", hidden: true });
    const historyPanel = h("div", { class: "ui-tab-panel", role: "tabpanel", hidden: true });

    if (typeMeta) {
      replaceContent(
        fieldsPanel,
        form.element,
        h("div", { class: "ui-group" }, linesTitle, lines.element),
        h("div", { class: "ui-group" }, h("div", { class: "ui-group-title ui-label-mono" }, "Проверки"), checksBox),
      );
    } else {
      replaceContent(fieldsPanel, h("div", { class: "ui-banner" }, icon("info"), h("span", {}, "Тип документа не определён.")));
    }

    function focusPath(path) {
      const field = /^fields\.(\w+)$/.exec(path);
      if (field) return form?.focus(field[1]);
      const cell = /^lines\[(\d+)\]\.(\w+)$/.exec(path);
      if (cell) lines?.focusCell(Number(cell[1]), cell[2]);
    }

    // ---- вкладки
    const tabs = [{ key: "fields", label: "Поля", panel: fieldsPanel }];
    if (hasImage) tabs.push({ key: "ocr", label: "Текст OCR", panel: ocrPanel });
    tabs.push({ key: "history", label: "История", panel: historyPanel });
    const loaded = new Set();
    const tabButtons = new Map();
    const failedBadge = h("span", { class: "ui-count", hidden: true });

    function selectTab(key) {
      activeTab = key;
      for (const tab of tabs) {
        tab.panel.hidden = tab.key !== key;
        tabButtons.get(tab.key).setAttribute("aria-selected", String(tab.key === key));
      }
      if (key === "ocr" && !loaded.has("ocr")) {
        loaded.add("ocr");
        loadOcr();
      }
      if (key === "history") loadHistory();
    }
    const tabList = h(
      "div",
      { class: "ui-tabs", role: "tablist" },
      ...tabs.map((tab) => {
        const button = h("button", { class: "ui-tab", role: "tab", type: "button", "aria-selected": String(tab.key === activeTab), onclick: () => selectTab(tab.key) }, tab.label, tab.key === "fields" ? failedBadge : null);
        tabButtons.set(tab.key, button);
        return button;
      }),
    );

    async function loadOcr() {
      replaceContent(ocrPanel, h("div", { class: "ui-muted" }, "Загрузка…"));
      try {
        const data = await api.get(`/documents/${id}/ocr-text`);
        if (destroyed) return;
        const pages = data.pages.filter((page) => page.text.trim());
        replaceContent(
          ocrPanel,
          ...(pages.length
            ? pages.map((page) => h("div", { class: "ui-ocr-page" }, h("div", { class: "ui-caption" }, `Страница ${page.page_number}${page.ocr_engine ? ` · ${page.ocr_engine}` : ""}`), h("pre", { class: "ui-ocr" }, page.text)))
            : [h("div", { class: "ui-muted" }, "Текст на изображении не распознан")]),
        );
      } catch (error) {
        if (destroyed) return;
        loaded.delete("ocr");
        replaceContent(ocrPanel, h("div", { class: "ui-muted" }, error instanceof ApiError ? error.message : "Не удалось загрузить текст"));
      }
    }

    function labelOfPath(path) {
      if (!path) return "";
      if (path === "lines.order") return "Порядок строк";
      const field = /^fields\.(\w+)$/.exec(path);
      if (field) return typeMeta?.header.find((item) => item.code === field[1])?.label ?? field[1];
      const cell = /^lines\[(\d+)\]\.(\w+)$/.exec(path);
      if (cell) return `Строка ${cell[1]}: ${typeMeta?.line.find((item) => item.code === cell[2])?.label ?? cell[2]}`;
      return path;
    }
    const showValue = (value) => (value === null || value === undefined || value === "" ? "пусто" : typeof value === "object" ? JSON.stringify(value) : String(value));

    async function loadHistory() {
      try {
        const entries = await api.get(`/documents/${id}/audit`);
        if (destroyed) return;
        replaceContent(
          historyPanel,
          ...(entries.length
            ? [...entries].reverse().map((entry) =>
                h(
                  "div",
                  { class: "ui-history-item" },
                  h("div", { class: "ui-history-head" }, h("strong", {}, ACTION_NAMES[entry.action] ?? entry.action), h("span", { class: "ui-caption" }, `${entry.actor === "system" ? "система" : "вы"} · ${formatArrival(entry.created_at, meta.timezone)}`)),
                  entry.field_path ? h("div", { class: "ui-history-change" }, h("span", { class: "ui-muted" }, labelOfPath(entry.field_path)), ": ", h("span", { class: "ui-num" }, showValue(entry.old_value)), " → ", h("span", { class: "ui-num" }, showValue(entry.new_value))) : null,
                ),
              )
            : [h("div", { class: "ui-muted" }, "Записей пока нет")]),
        );
      } catch (error) {
        if (destroyed) return;
        replaceContent(historyPanel, h("div", { class: "ui-muted" }, error instanceof ApiError ? error.message : "Не удалось загрузить историю"));
      }
    }

    // ---- панель справа
    const conflictSlot = h("div", {});
    const panel = h(
      "section",
      { class: "ui-panel" },
      h("div", { class: "ui-panel-head" }, h("div", { class: "ui-doc-title" }, title, badgeSlot, marksSlot), metaLine),
      noticeSlot,
      tabList,
      h("div", { class: "ui-panel-body" }, conflictSlot, fieldsPanel, ocrPanel, historyPanel),
      h("div", { class: "ui-actionbar" }, indicator, h("span", { class: "ui-spacer" })),
    );

    if (viewer) split.append(viewer.element, createSplitter(split), panel);
    else split.append(panel);

    // ---- обновление по данным сервера
    function renderNotice(current) {
      let node = null;
      if (IN_PROGRESS.has(current.status)) node = h("div", { class: "ui-banner" }, h("span", { class: "ui-spin" }), h("span", {}, "Документ распознаётся. Поля появятся здесь, когда распознавание закончится."));
      else if (current.status === "failed") node = h("div", { class: "ui-banner is-fail" }, icon("alert"), h("span", {}, current.failure_reason ?? "Не удалось обработать документ"));
      else if (current.status === "verified") node = h("div", { class: "ui-banner" }, icon("check-circle"), h("span", {}, "Документ подтверждён. Чтобы править, снимите подтверждение."));
      replaceContent(noticeSlot, node);
    }

    return {
      key: structureKey(initial),
      element: split,

      apply(current) {
        title.textContent = documentTitle(current);
        replaceContent(badgeSlot, statusBadge(meta, current.status));
        replaceContent(marksSlot, ...fallbackMarks(current, { long: true }));
        const parts = [meta.sources[current.source] ?? current.source];
        if (current.file_name) parts.push(current.file_name);
        parts.push(`поступил ${formatArrival(current.created_at, meta.timezone)}`);
        if (current.run_number > 1) parts.push(`прогон ${current.run_number}`);
        replaceContent(metaLine, ...parts.flatMap((part, index) => (index ? [h("span", {}, "·"), h("span", {}, part)] : [h("span", {}, part)])));
        renderNotice(current);
        viewer?.update(current.pages);

        if (!typeMeta) return;
        failed = failedChecksMap(current.checks);
        form.update(current, failed);
        lines.update(current, failed);
        linesTitle.textContent = `Строки · ${current.lines.length}`;
        const failures = current.checks.filter((check) => check.result === "failed").length;
        failedBadge.hidden = failures === 0;
        failedBadge.textContent = String(failures);
        replaceContent(checksBox, renderChecks(current.checks, meta.checks, focusPath));
        if (activeTab === "history" && loaded.has("history")) loadHistory();
      },

      showConflict(message) {
        replaceContent(
          conflictSlot,
          h("div", { class: "ui-banner is-fail" }, icon("alert"), h("span", {}, message), h("span", { class: "ui-spacer" }), h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: reloadAfterConflict }, "Обновить")),
        );
      },

      clearConflict() {
        replaceContent(conflictSlot);
      },

      destroy() {
        lines?.flushDeletes();
        viewer?.destroy();
      },
    };
  }

  // ---------------------------------------------------------------- загрузка и опрос
  function show(fresh) {
    const changedStructure = view === null || view.key !== structureKey(fresh);
    doc = fresh;
    if (changedStructure) {
      view?.destroy();
      view = buildView(fresh);
      replaceContent(container, view.element);
    }
    view.apply(fresh);

    const inProgress = IN_PROGRESS.has(fresh.status);
    if (inProgress && polling === null) polling = startPolling(refresh, 3000);
    if (!inProgress && polling !== null) {
      polling.stop();
      polling = null;
    }
  }

  async function refresh() {
    const fresh = await api.get(`/documents/${id}`);
    if (destroyed) return;
    if (fresh.version !== doc.version || fresh.status !== doc.status) show(fresh);
  }

  async function reloadAfterConflict() {
    try {
      const fresh = await api.get(`/documents/${id}`);
      if (destroyed) return;
      autosave.reset();
      view?.clearConflict();
      view = null;
      show(fresh);
    } catch (error) {
      view?.showConflict(error instanceof ApiError ? error.message : "Не удалось обновить");
    }
  }

  function showFailure(error) {
    const notFound = error instanceof ApiError && error.status === 404;
    replaceContent(
      container,
      h(
        "div",
        { class: "ui-empty" },
        h("div", { class: "ui-empty-title" }, notFound ? "Документ не найден" : "Не удалось открыть документ"),
        h("div", { class: "ui-muted" }, notFound ? "Возможно, его удалили." : error instanceof ApiError ? error.message : "Нет связи с сервером"),
        h("a", { class: "ui-btn", href: "#/documents" }, "К реестру"),
      ),
    );
  }

  Promise.all([api.get(`/documents/${id}`), loadRefs()])
    .then(([fresh]) => {
      if (!destroyed) show(fresh);
    })
    .catch((error) => {
      if (!destroyed) showFailure(error);
    });

  return () => {
    destroyed = true;
    polling?.stop();
    view?.destroy();
    autosave.stop();
    window.removeEventListener("beforeunload", warnBeforeLeaving);
    container.classList.remove("is-flush");
  };
}
