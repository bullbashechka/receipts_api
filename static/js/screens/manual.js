// Ручной ввод документа (задача 5.3, PRD §6.13): та же форма, что в карточке, но без
// изображения и без автосохранения: документ создаётся кнопками внизу (POST /documents).

import { ApiError, api, fieldErrors } from "../api.js";
import { renderChecks } from "../components/checks.js";
import { confirmDialog } from "../components/dialogs.js";
import { createFieldsForm } from "../components/fields.js";
import { createLines } from "../components/lines.js";
import { showToast } from "../components/notices.js";
import { h, replaceContent } from "../dom.js";
import { getMeta } from "../meta.js";
import { loadRefs } from "../refs.js";
import { navigate } from "../router.js";

const TITLES = { receipt: "Новый чек", z2: "Новая накладная З-2" };

export function mount({ container, route, shell, setLeaveGuard }) {
  const type = route.params.type;
  const meta = getMeta();
  const typeMeta = meta.document_types[type];
  const title = TITLES[type];
  let destroyed = false;
  let dirty = false;
  let saving = false;

  shell.setCrumbs([{ label: "Загрузка", href: "#/upload" }, { label: title }]);
  container.classList.add("is-flush");
  replaceContent(container, h("div", { class: "ui-empty" }, "Загрузка…"));

  const warnBeforeClosing = (event) => {
    if (!dirty) return;
    event.preventDefault();
    event.returnValue = "";
  };
  window.addEventListener("beforeunload", warnBeforeClosing);
  // Уход на другой экран с заполненной формой: спрашиваем (app.js вызывает защиту).
  setLeaveGuard(async () => {
    if (!dirty) return true;
    return confirmDialog({
      title: "Уйти без сохранения?",
      text: "Введённые данные будут потеряны.",
      confirmLabel: "Уйти",
      cancelLabel: "Остаться",
    });
  });

  loadRefs()
    .then(() => {
      if (!destroyed) build();
    })
    .catch((error) => {
      if (destroyed) return;
      replaceContent(
        container,
        h(
          "div",
          { class: "ui-empty" },
          h("div", { class: "ui-empty-title" }, "Не удалось открыть форму"),
          h("div", { class: "ui-muted" }, error instanceof ApiError ? error.message : "Нет связи с сервером"),
          h("a", { class: "ui-btn", href: "#/upload" }, "К загрузке"),
        ),
      );
    });

  function build() {
    const form = createFieldsForm({
      definitions: typeMeta.header,
      meta,
      readOnly: false,
      onChange: () => lines.refreshOptions(),
      onTakeQr: () => {},
    });
    const docDate = () => {
      const value = form.read(type === "z2" ? "doc_date" : "issued_at");
      return typeof value === "string" ? value.slice(0, 10) : null;
    };
    const lines = createLines({ docType: type, definitions: typeMeta.line, meta, readOnly: false, getDocDate: docDate, onChange: () => {} });
    lines.addRow(false);

    const buttons = {
      cancel: h("button", { class: "ui-btn ui-btn-ghost", type: "button", onclick: () => navigate("#/upload") }, "Отмена"),
      save: h("button", { class: "ui-btn", type: "button", onclick: () => save(false) }, "Сохранить"),
      confirm: h("button", { class: "ui-btn ui-btn-primary", type: "button", onclick: () => save(true) }, "Сохранить и подтвердить"),
    };
    const setBusy = (busy) => {
      saving = busy;
      buttons.save.disabled = busy;
      buttons.confirm.disabled = busy;
    };

    async function save(confirm, acknowledged = []) {
      if (saving) return;
      const header = form.collect();
      const rows = lines.collect();
      if (!header.ok || !rows.ok) {
        showToast("Исправьте отмеченные значения");
        return;
      }
      setBusy(true);
      try {
        const created = await api.post("/documents", { type, fields: header.fields, lines: rows.lines, confirm, acknowledged_warnings: acknowledged });
        dirty = false;
        showToast(confirm ? "Документ создан и подтверждён" : "Документ сохранён");
        navigate(`#/documents/${created.id}`, { replace: true });
      } catch (error) {
        setBusy(false);
        if (destroyed) return;
        if (error instanceof ApiError && error.status === 409 && error.detail?.warnings) {
          const warnings = error.detail.warnings;
          const accepted = await confirmDialog({
            title: "Подтвердить с замечаниями?",
            text: "Проверки нашли расхождения. Подтвердите, только если сверили их с документом: принятые замечания попадут в историю.",
            content: renderChecks(warnings.map((warning) => ({ code: warning.code, result: "failed", message: warning.message, fields: [] })), meta.checks, () => {}),
            confirmLabel: "Подтвердить с замечаниями",
          });
          if (accepted && !destroyed) await save(true, warnings.map((warning) => warning.code));
          return;
        }
        if (error instanceof ApiError && error.status === 422) {
          const errors = fieldErrors(error);
          let first = null;
          for (const [path, text] of Object.entries(errors)) {
            const field = /^fields\.(\w+)$/.exec(path);
            if (field) {
              form.setError(field[1], text);
              first ??= field[1];
            }
          }
          rows.reject(errors);
          showToast("Исправьте отмеченные значения");
          if (first) form.focus(first);
          return;
        }
        showToast(error instanceof ApiError ? error.message : "Не удалось сохранить документ");
      }
    }

    const panel = h(
      "section",
      { class: "ui-panel" },
      h("div", { class: "ui-panel-head" }, h("div", { class: "ui-doc-title" }, h("h1", {}, title)), h("div", { class: "ui-doc-meta" }, h("span", {}, "Ручной ввод"), h("span", {}, "·"), h("span", {}, "у документа не будет изображения"))),
      h(
        "div",
        { class: "ui-panel-body ui-manual-body" },
        form.element,
        h("div", { class: "ui-group" }, h("div", { class: "ui-group-title ui-label-mono" }, "Строки"), lines.element),
      ),
      h("div", { class: "ui-actionbar" }, h("span", { class: "ui-spacer" }), buttons.cancel, buttons.save, buttons.confirm),
    );
    replaceContent(container, h("div", { class: "ui-split is-single" }, panel));
    panel.addEventListener("input", () => {
      dirty = true;
    });
    form.focus(typeMeta.header[0].code);
  }

  return () => {
    destroyed = true;
    window.removeEventListener("beforeunload", warnBeforeClosing);
    container.classList.remove("is-flush");
  };
}
