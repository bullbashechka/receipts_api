// Карточка документа (задача 5.5, PRD §6.10-§6.12): слева изображение, справа поля, строки и
// проверки. Правки сохраняются сами (autosave.js). Внизу действия по статусу документа.

import { ApiError, api, fieldErrors } from "../api.js";
import { createAutosave } from "../autosave.js";
import { failedChecksMap, renderChecks } from "../components/checks.js";
import { chooseDialog, confirmDialog } from "../components/dialogs.js";
import { createFieldsForm, showForKind } from "../components/fields.js";
import { createLines } from "../components/lines.js";
import { showToast } from "../components/notices.js";
import { createSplitter } from "../components/splitter.js";
import { createViewer } from "../components/viewer.js";
import { documentTitle, fallbackMarks, statusBadge } from "../doc-view.js";
import { h, replaceContent } from "../dom.js";
import { formatArrival, toDateTimeInput } from "../format.js";
import { icon } from "../icons.js";
import { getMeta } from "../meta.js";
import { startPolling } from "../poll.js";
import { navigate } from "../router.js";
import { loadRefs } from "../refs.js";

const IN_PROGRESS = new Set(["uploaded", "processing"]);
const TYPE_CHOICES = [
  { value: "receipt", label: "Чек" },
  { value: "z2", label: "Накладная З-2" },
];
const QR_STATUS_TEXT = {
  read: "QR-код ОФД прочитан",
  absent: "QR-код на фото не найден",
  unreadable: "QR-код виден, но не прочитан",
  multiple: "На фото несколько QR-кодов: значения из них не подставлены",
};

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
  sheet_attached: "Присоединён лист",
  attached: "Присоединён к другому документу",
};

export function mount({ container, route, shell }) {
  const id = Number(route.params.id);
  const meta = getMeta();
  let destroyed = false;
  let doc = null;
  let view = null;
  let polling = null;
  let busy = false;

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

  // ---------------------------------------------------------------- действия
  const message = (error, fallback) => (error instanceof ApiError ? error.message : fallback);

  /** Действие над документом: кнопки заблокированы, пока оно идёт; сбои понятно показываются. */
  async function act(task) {
    if (busy) return;
    busy = true;
    view?.renderActions(doc);
    try {
      await task();
    } catch (error) {
      if (destroyed) return;
      if (error instanceof ApiError && error.status === 409 && typeof error.detail === "string") view?.showConflict(error.message);
      else showToast(message(error, "Не удалось выполнить действие"));
    } finally {
      busy = false;
      if (!destroyed) view?.renderActions(doc);
    }
  }

  async function confirmDocument(acknowledged = []) {
    // Правки, которые человек только что внёс, должны дойти до сервера раньше подтверждения.
    await autosave.idle();
    if (destroyed) return;
    try {
      const fresh = await api.post(`/documents/${id}/confirm`, { version: doc.version, acknowledged_warnings: acknowledged });
      show(fresh);
      showToast("Документ подтверждён");
    } catch (error) {
      if (error instanceof ApiError && error.status === 409 && error.detail?.warnings) {
        // Свежие проверки уже записаны на сервере: показываем их и спрашиваем, принять ли.
        show(await api.get(`/documents/${id}`));
        const warnings = error.detail.warnings;
        const accepted = await confirmDialog({
          title: "Подтвердить с замечаниями?",
          text: "Проверки нашли расхождения. Подтвердите, только если сверили их с документом: принятые замечания попадут в историю.",
          content: renderChecks(warnings.map((warning) => ({ code: warning.code, result: "failed", message: warning.message, fields: [] })), meta.checks, () => {}),
          confirmLabel: "Подтвердить с замечаниями",
        });
        if (accepted && !destroyed) await confirmDocument(warnings.map((warning) => warning.code));
        return;
      }
      if (error instanceof ApiError && error.status === 422) {
        view?.showMissing(error);
        return;
      }
      throw error;
    }
  }

  const unconfirmDocument = async () => {
    show(await api.post(`/documents/${id}/unconfirm`));
  };

  async function reprocess() {
    const userFields = Object.values(doc.fields).filter((cell) => cell.value !== null && cell.source === "user").length;
    const kept = userFields + (doc.lines_edited ? 1 : 0);
    const keptText = doc.lines_edited ? `${userFields} полей и строки` : `${userFields}`;
    const agreed = await confirmDialog({
      title: "Распознать заново?",
      text: kept
        ? `Ваши правки (${keptText}) сохранятся, остальные поля распознаются заново.`
        : "Документ будет распознан заново: прежние значения заменятся новыми.",
      confirmLabel: "Распознать заново",
    });
    if (!agreed || destroyed) return;
    await autosave.idle();
    show(await api.post(`/documents/${id}/reprocess`, { version: doc.version }));
  }

  /** Страницы этого документа становятся следующими страницами документа targetId. */
  async function attachTo(targetId) {
    await autosave.idle();
    if (destroyed) return;
    const target = await api.post(`/documents/${id}/attach`, { version: doc.version, target_id: targetId });
    showToast(`Лист присоединён, документ № ${target.id} распознаётся заново`);
    navigate(`#/documents/${target.id}`);
  }

  async function attachToChosen() {
    const input = h("input", { class: "ui-input ui-num", type: "number", min: "1", step: "1", inputmode: "numeric", required: true, value: doc.continuation_of ?? "" });
    // Enter в поле подтверждает, а не отменяет (первая кнопка окна это «Отмена»).
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      input.form?.querySelector('button[value="confirm"]')?.click();
    });
    const agreed = await confirmDialog({
      title: "Присоединить к другому документу?",
      text: "Страницы этого документа станут следующими страницами выбранного, а сам он пропадёт из реестра. Выбранный документ распознается заново, ваши правки в нём сохранятся.",
      content: h("label", { class: "ui-stack" }, h("span", { class: "ui-field-label" }, "Номер документа"), input),
      confirmLabel: "Присоединить",
    });
    if (!agreed || destroyed) return;
    const targetId = Number(input.value);
    if (!Number.isInteger(targetId) || targetId < 1) {
      showToast("Укажите номер документа");
      return;
    }
    await attachTo(targetId);
  }

  async function fillManually() {
    show(await api.post(`/documents/${id}/manual`, { version: doc.version }));
  }

  async function chooseType(initialChoice = null) {
    let type = initialChoice;
    if (type === null) {
      type = await chooseDialog({
        title: "Сменить тип документа?",
        text: "Значения прежнего типа будут заменены: поля, строки и проверки очистятся. Если документ уже распознавался, поля нового типа извлекаются из сохранённого текста.",
        options: TYPE_CHOICES.filter((choice) => choice.value !== doc.type),
      });
    }
    if (type === null || destroyed) return;
    await autosave.idle();
    show(await api.post(`/documents/${id}/type`, { version: doc.version, type }));
  }

  async function deleteDocument() {
    const agreed = await confirmDialog({
      title: "Удалить документ?",
      text: "Файл и данные документа удалятся без возможности восстановить.",
      confirmLabel: "Удалить",
      danger: true,
    });
    if (!agreed || destroyed) return;
    await api.delete(`/documents/${id}`);
    showToast("Документ удалён");
    navigate("#/documents");
  }

  const downloadExcel = () => api.download(`/documents/${id}/export.xlsx`, undefined, "Документ.xlsx");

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
          onTakeQr: (code, value) => {
            autosave.queue({ fields: { [code]: value } });
            // Поле обновится по ответу сервера; пока оно показывает прежнее значение.
          },
          onFocus: (code) => highlight({ scope: "header", code, lineId: null, label: typeMeta.header.find((item) => item.code === code)?.label ?? code }),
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
          onFocus: (lineId, code) => highlight({ scope: "line", code, lineId, label: typeMeta.line.find((item) => item.code === code)?.label ?? code }),
        })
      : null;
    const linesTitle = h("div", { class: "ui-group-title ui-label-mono" });
    const linesHint = h("div", { class: "ui-field-msg is-fail", hidden: true });
    const checksBox = h("div", {});
    const qrSlot = h("div", {});
    const chooserSlot = h("div", {});
    const fieldsPanel = h("div", { class: "ui-tab-panel", role: "tabpanel" });
    const ocrPanel = h("div", { class: "ui-tab-panel", role: "tabpanel", hidden: true });
    const historyPanel = h("div", { class: "ui-tab-panel", role: "tabpanel", hidden: true });

    if (typeMeta) {
      replaceContent(
        fieldsPanel,
        qrSlot,
        form.element,
        h("div", { class: "ui-group" }, linesTitle, linesHint, lines.element),
        h("div", { class: "ui-group" }, h("div", { class: "ui-group-title ui-label-mono" }, "Проверки"), checksBox),
      );
    } else {
      replaceContent(fieldsPanel, chooserSlot);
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
      if (key === "ocr") loadOcr().then(() => applyHighlight());
      if (key === "history") {
        loaded.add("history");
        loadHistory();
      }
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

    // ---- текст OCR: подсветка значения выбранного поля
    // Позиции фрагментов отдаёт сервер (matches): значение ищется в тексте теми же правилами,
    // что и уверенность поля, в JavaScript этот поиск не повторяется.
    let ocrData = null;
    let ocrVersion = null;
    let ocrLoading = null;
    let selected = null;
    const ocrNote = h("div", { class: "ui-caption ui-ocr-note" });
    const ocrBody = h("div", {});
    replaceContent(ocrPanel, ocrNote, ocrBody);
    const pagePres = new Map();

    function ensureOcr() {
      if (ocrData !== null && ocrVersion === doc?.version) return Promise.resolve();
      if (ocrData === null) replaceContent(ocrBody, h("div", { class: "ui-muted" }, "Загрузка…"));
      ocrLoading ??= api
        .get(`/documents/${id}/ocr-text`)
        .then((data) => {
          ocrData = data;
          ocrVersion = doc.version;
          renderOcr();
        })
        .catch((error) => {
          if (!destroyed) replaceContent(ocrBody, h("div", { class: "ui-muted" }, message(error, "Не удалось загрузить текст")));
        })
        .finally(() => {
          ocrLoading = null;
        });
      return ocrLoading;
    }

    function renderOcr() {
      if (destroyed) return;
      pagePres.clear();
      const pages = ocrData.pages.filter((page) => page.text.trim());
      replaceContent(
        ocrBody,
        ...(pages.length
          ? pages.map((page) => {
              const pre = h("pre", { class: "ui-ocr" }, page.text);
              pagePres.set(page.page_number, { pre, text: page.text });
              return h("div", { class: "ui-ocr-page" }, h("div", { class: "ui-caption" }, `Страница ${page.page_number}${page.ocr_engine ? ` · ${page.ocr_engine}` : ""}`), pre);
            })
          : [h("div", { class: "ui-muted" }, "Текст на изображении не распознан")]),
      );
      applyHighlight();
    }

    /** Режет текст страницы на куски: обычный текст и фрагменты в mark (только узлы, без разметки). */
    function applyHighlight() {
      let total = 0;
      let firstMark = null;
      for (const [pageNumber, { pre, text }] of pagePres) {
        const spans = (selected && ocrData
          ? ocrData.matches.filter((match) => match.page_number === pageNumber && match.scope === selected.scope && match.code === selected.code && (selected.scope === "header" || match.line_id === selected.lineId))
          : []
        )
          .map((match) => [match.start, match.end])
          .sort((a, b) => a[0] - b[0]);
        const nodes = [];
        let cursor = 0;
        for (const [start, end] of spans) {
          if (start < cursor) continue;
          if (start > cursor) nodes.push(text.slice(cursor, start));
          const mark = h("mark", {}, text.slice(start, end));
          firstMark ??= mark;
          nodes.push(mark);
          cursor = end;
          total += 1;
        }
        nodes.push(text.slice(cursor));
        replaceContent(pre, ...nodes);
      }
      if (!selected) ocrNote.textContent = "Выберите поле слева: его значение подсветится в тексте.";
      else ocrNote.textContent = total ? `Поле «${selected.label}»: найдено в тексте ${total} ${total === 1 ? "раз" : "раза"}` : `Поле «${selected.label}»: значение не найдено в тексте`;
      if (firstMark && !ocrPanel.hidden) firstMark.scrollIntoView({ block: "center" });
    }

    async function highlight(next) {
      selected = next;
      if (!hasImage) return;
      if (ocrData === null || ocrVersion !== doc?.version) await ensureOcr();
      else applyHighlight();
    }

    function loadOcr() {
      return ensureOcr();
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
        replaceContent(historyPanel, h("div", { class: "ui-muted" }, message(error, "Не удалось загрузить историю")));
      }
    }

    // ---- нижняя панель: индикатор сохранения и действия по статусу
    const actionsSlot = h("div", { class: "ui-actions" });
    const conflictSlot = h("div", {});

    function actionButton(label, options, onclick) {
      return h(
        "button",
        { class: options.class ?? "ui-btn", type: "button", disabled: busy || options.disabled, title: options.title ?? null, onclick: () => act(onclick) },
        options.icon ? icon(options.icon) : null,
        label,
      );
    }

    function renderActions(current) {
      const buttons = [];
      buttons.push(actionButton("Удалить", { class: "ui-btn ui-btn-ghost ui-btn-danger", icon: "trash" }, deleteDocument));
      const canRestart = Boolean(current.file_format) && (current.status === "needs_review" || current.status === "failed");
      if (canRestart) buttons.push(actionButton("Распознать заново", { icon: "refresh" }, reprocess));
      if (canRestart) buttons.push(actionButton("Присоединить к документу…", {}, attachToChosen));
      if (current.status === "needs_review" && current.type !== "unknown") buttons.push(actionButton("Сменить тип", {}, () => chooseType()));
      if (current.status === "failed") buttons.push(actionButton("Заполнить вручную", {}, fillManually));
      if (current.status === "needs_review" || current.status === "verified") {
        buttons.push(
          actionButton("Скачать Excel", { icon: "download", disabled: current.status !== "verified", title: current.status === "verified" ? null : "Excel доступен после подтверждения" }, downloadExcel),
        );
      }
      if (current.status === "needs_review") {
        buttons.push(actionButton("Подтвердить", { class: "ui-btn ui-btn-primary", disabled: current.type === "unknown", title: current.type === "unknown" ? "Сначала выберите тип документа" : null }, () => confirmDocument()));
      }
      if (current.status === "verified") buttons.push(actionButton("Снять подтверждение", {}, unconfirmDocument));
      replaceContent(actionsSlot, ...buttons);
    }

    const panel = h(
      "section",
      { class: "ui-panel" },
      h("div", { class: "ui-panel-head" }, h("div", { class: "ui-doc-title" }, title, badgeSlot, marksSlot), metaLine),
      noticeSlot,
      tabList,
      h("div", { class: "ui-panel-body" }, conflictSlot, fieldsPanel, ocrPanel, historyPanel),
      h("div", { class: "ui-actionbar" }, indicator, h("span", { class: "ui-spacer" }), actionsSlot),
    );

    if (viewer) split.append(viewer.element, createSplitter(split), panel);
    else split.append(panel);

    // ---- обновление по данным сервера
    function renderNotice(current) {
      let node = null;
      if (IN_PROGRESS.has(current.status)) node = h("div", { class: "ui-banner" }, h("span", { class: "ui-spin" }), h("span", {}, "Документ распознаётся. Поля появятся здесь, когда распознавание закончится."));
      else if (current.status === "failed") node = h("div", { class: "ui-banner is-fail" }, icon("alert"), h("span", {}, current.failure_reason ?? "Не удалось обработать документ"));
      else if (current.status === "verified") node = h("div", { class: "ui-banner" }, icon("check-circle"), h("span", {}, "Документ подтверждён. Чтобы править, снимите подтверждение."));
      else if (current.status === "needs_review" && current.continuation_of) {
        const target = current.continuation_of;
        node = h(
          "div",
          { class: "ui-banner is-doubt", dataset: { continuation: String(target) } },
          icon("info"),
          h("span", {}, "Похоже, это продолжение ", h("a", { href: `#/documents/${target}` }, `документа № ${target}`), ": на листе нет номера, даты и суммы."),
          h("span", { class: "ui-spacer" }),
          h("button", { class: "ui-btn ui-btn-sm ui-btn-primary", type: "button", onclick: () => act(() => attachTo(target)) }, `Присоединить к № ${target}`),
        );
      }
      replaceContent(noticeSlot, node);
    }

    function renderQrBlock(current) {
      const qr = current.qr;
      if (!qr || current.type !== "receipt") {
        replaceContent(qrSlot);
        return;
      }
      const parts = [];
      for (const code of ["fiscal_sign", "rnm", "total", "issued_at"]) {
        if (qr.data?.[code] === undefined) continue;
        const kind = typeMeta.header.find((item) => item.code === code)?.kind ?? "text";
        const label = typeMeta.header.find((item) => item.code === code)?.label ?? code;
        parts.push(`${label}: ${showForKind(kind, qr.data[code], meta.timezone)}`);
      }
      const match = current.checks.find((check) => check.code === "QR_MATCH");
      const badge = match?.result === "passed" ? h("span", { class: "ui-badge ui-badge-verified" }, "Совпадает") : match?.result === "failed" ? h("span", { class: "ui-badge ui-badge-failed" }, "Расходится") : null;
      replaceContent(
        qrSlot,
        h(
          "div",
          { class: "ui-qr" },
          h("span", { class: "ui-qr-icon" }, icon("qr", "ui-i-sm")),
          h("div", {}, h("div", { class: "ui-qr-title" }, QR_STATUS_TEXT[qr.status] ?? "QR-код"), parts.length ? h("div", { class: "ui-caption" }, `${parts.join(" · ")}. Поля с пометкой QR взяты из него.`) : null),
          badge,
        ),
      );
    }

    function renderChooser(current) {
      if (current.type !== "unknown") return;
      if (current.status !== "needs_review") {
        replaceContent(chooserSlot, h("div", { class: "ui-banner" }, icon("info"), h("span", {}, "Тип документа не определён.")));
        return;
      }
      replaceContent(
        chooserSlot,
        h(
          "div",
          { class: "ui-chooser" },
          h("div", { class: "ui-chooser-title" }, "Тип документа не определён"),
          h("div", { class: "ui-muted" }, "Выберите тип, и появятся поля для заполнения. Если документ уже распознавался, значения будут извлечены из сохранённого текста."),
          h("div", { class: "ui-chooser-buttons" }, ...TYPE_CHOICES.map((choice) => h("button", { class: "ui-btn ui-btn-primary", type: "button", disabled: busy, onclick: () => act(() => chooseType(choice.value)) }, choice.label))),
        ),
      );
    }

    return {
      key: structureKey(initial),
      element: split,
      renderActions,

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
        renderActions(current);
        viewer?.update(current.pages);

        if (!typeMeta) {
          renderChooser(current);
          return;
        }
        const failed = failedChecksMap(current.checks);
        form.update(current, failed);
        lines.update(current, failed);
        renderQrBlock(current);
        linesTitle.textContent = `Строки · ${current.lines.length}`;
        const noLines = current.checks.find((check) => check.code === "NO_LINES" && check.result === "failed");
        linesHint.hidden = !noLines;
        linesHint.textContent = noLines ? "Строки не извлечены: добавьте их по изображению." : "";
        const failures = current.checks.filter((check) => check.result === "failed").length;
        failedBadge.hidden = failures === 0;
        failedBadge.textContent = String(failures);
        replaceContent(checksBox, renderChecks(current.checks, meta.checks, focusPath));
        if (activeTab === "history" && loaded.has("history")) loadHistory();
      },

      showConflict(text) {
        replaceContent(
          conflictSlot,
          h("div", { class: "ui-banner is-fail" }, icon("alert"), h("span", {}, text), h("span", { class: "ui-spacer" }), h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: reloadAfterConflict }, "Обновить")),
        );
      },

      clearConflict() {
        replaceContent(conflictSlot);
      },

      /** 422 при подтверждении: не заполнены обязательные поля, они отмечаются и первое получает фокус. */
      showMissing(error) {
        selectTab("fields");
        let first = null;
        const errors = fieldErrors(error);
        for (const [path, text] of Object.entries(errors)) {
          const field = /^fields\.(\w+)$/.exec(path);
          if (field && form) {
            form.setError(field[1], text);
            first ??= () => form.focus(field[1]);
          }
          const cell = /^lines\.(\d+)\.(\w+)$/.exec(path);
          if (cell && lines) first ??= () => lines.focusCell(Number(cell[1]) + 1, cell[2]);
        }
        showToast("Заполните обязательные поля, они отмечены красным");
        first?.();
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
      view?.showConflict(message(error, "Не удалось обновить"));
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
        h("div", { class: "ui-muted" }, notFound ? "Возможно, его удалили." : message(error, "Нет связи с сервером")),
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
