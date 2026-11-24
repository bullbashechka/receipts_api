// Экран «Расходы» (задача 5.6, PRD §6.14): сколько потрачено по категориям за период.
// Считаются строки чеков по дате чека; конец периода включается (сервер ждёт конец не
// включительно, поэтому уходит полночь следующего дня).

import { ApiError, api } from "../api.js";
import { h, replaceContent } from "../dom.js";
import { centsToMoney, formatDate, formatMoney, moneyToCents, monthBounds, nextDay, todayIn, yearBounds, zonedMidnight } from "../format.js";
import { getMeta } from "../meta.js";
import { href, updateUrl } from "../router.js";

const UNCATEGORIZED = "Без категории";

export function mount({ container, route, shell }) {
  shell.setCrumbs([{ label: "Расходы" }]);
  const timeZone = getMeta().timezone;
  const today = todayIn(timeZone);
  const month = monthBounds(today);
  let destroyed = false;
  let loadToken = 0;

  let state = {
    from: route.query.get("from") ?? month.first,
    to: route.query.get("to") ?? month.last,
    unverified: route.query.get("unverified") === "1",
  };

  const subtitle = h("p", {});
  const presetBox = h("div", { class: "ui-presets" });
  const fromInput = h("input", { class: "ui-input", type: "date", value: state.from, "aria-label": "Период с", onchange: () => setState({ from: fromInput.value }) });
  const toInput = h("input", { class: "ui-input", type: "date", value: state.to, "aria-label": "Период по", onchange: () => setState({ to: toInput.value }) });
  const unverifiedInput = h("input", { type: "checkbox", checked: state.unverified, onchange: () => setState({ unverified: unverifiedInput.checked }) });
  const message = h("div", { class: "ui-field-msg is-fail", role: "alert", hidden: true });
  const result = h("div", {});

  const presets = [
    { label: "Этот месяц", range: () => month },
    { label: "Прошлый месяц", range: () => monthBounds(today, -1) },
    { label: "Этот год", range: () => yearBounds(today) },
  ];

  function renderPresets() {
    replaceContent(
      presetBox,
      ...presets.map((preset) => {
        const range = preset.range();
        const active = range.first === state.from && range.last === state.to;
        return h("button", { class: "ui-chip", type: "button", "aria-pressed": String(active), onclick: () => setState({ from: range.first, to: range.last }) }, preset.label);
      }),
    );
  }

  function setState(patch) {
    state = { ...state, ...patch };
    fromInput.value = state.from;
    toInput.value = state.to;
    updateUrl(href("/stats", { from: state.from, to: state.to, unverified: state.unverified ? "1" : null }));
    load();
  }

  function renderSubtitle() {
    subtitle.textContent = `${formatDate(state.from)} – ${formatDate(state.to)} · ${state.unverified ? "с неподтверждёнными чеками" : "только подтверждённые чеки"}`;
  }

  function renderRows(stats) {
    if (stats.length === 0) {
      replaceContent(
        result,
        h(
          "div",
          { class: "ui-empty" },
          h("div", { class: "ui-empty-title" }, "За выбранный период расходов нет"),
          h("div", { class: "ui-muted" }, "Считаются строки проверенных чеков, дата берётся с чека. Включите «Учитывать неподтверждённые», чтобы увидеть и чеки на проверке."),
        ),
      );
      return;
    }
    // Крупнейшая категория сверху, «Без категории» всегда в конце.
    const rows = stats
      .map((item) => ({ name: item.category_name ?? UNCATEGORIZED, count: item.items_count, cents: moneyToCents(item.total_expenses), uncategorized: item.category_name === null }))
      .sort((a, b) => Number(a.uncategorized) - Number(b.uncategorized) || (b.cents > a.cents ? 1 : b.cents < a.cents ? -1 : 0));
    const total = rows.reduce((sum, row) => sum + row.cents, 0n);
    const count = rows.reduce((sum, row) => sum + row.count, 0);

    replaceContent(
      result,
      h(
        "div",
        { class: "ui-table-wrap" },
        h(
          "table",
          { class: "ui-table ui-stats" },
          h("thead", {}, h("tr", {}, h("th", {}, "Категория"), h("th", { class: "ui-col-num" }, "Позиций"), h("th", { class: "ui-col-num" }, "Сумма, ₸"), h("th", {}, "Доля"))),
          h(
            "tbody",
            {},
            ...rows.map((row) => {
              const share = total > 0n ? Number((row.cents * 1000n) / total) / 10 : 0;
              const bar = h("span", {});
              bar.style.width = `${share}%`;
              return h(
                "tr",
                {},
                h("td", { class: "ui-doc" }, row.name),
                h("td", { class: "ui-col-num" }, String(row.count)),
                h("td", { class: "ui-col-num" }, formatMoney(centsToMoney(row.cents))),
                h("td", {}, h("div", { class: "ui-share" }, h("div", { class: "ui-progress" }, bar), h("span", { class: "ui-num ui-muted" }, `${Math.round(share)}%`))),
              );
            }),
          ),
          h("tfoot", {}, h("tr", {}, h("td", {}, "Итого"), h("td", { class: "ui-col-num" }, String(count)), h("td", { class: "ui-col-num" }, formatMoney(centsToMoney(total))), h("td", {}))),
        ),
      ),
      h("div", { class: "ui-caption ui-stats-note" }, "Чеки возврата пока не вычитаются из расходов. Скидка на весь чек раскладывается по категориям пропорционально."),
    );
  }

  async function load() {
    const token = ++loadToken;
    renderPresets();
    renderSubtitle();
    if (!state.from || !state.to || state.from > state.to) {
      message.hidden = false;
      message.textContent = state.from > state.to ? "Дата «С» позже даты «По»" : "Укажите обе даты периода";
      replaceContent(result);
      return;
    }
    message.hidden = true;
    replaceContent(result, h("div", { class: "ui-empty" }, "Загрузка…"));
    try {
      const stats = await api.get("/documents/stats", {
        period_start: zonedMidnight(state.from, timeZone),
        period_end: zonedMidnight(nextDay(state.to), timeZone),
        include_unverified: state.unverified ? "true" : "false",
      });
      if (destroyed || token !== loadToken) return;
      renderRows(stats);
    } catch (error) {
      if (destroyed || token !== loadToken) return;
      replaceContent(
        result,
        h("div", { class: "ui-empty" }, h("div", { class: "ui-empty-title" }, "Не удалось загрузить расходы"), h("div", { class: "ui-muted" }, error instanceof ApiError ? error.message : "Нет связи с сервером"), h("button", { class: "ui-btn", type: "button", onclick: load }, "Повторить")),
      );
    }
  }

  replaceContent(
    container,
    h("section", { class: "ui-hero" }, h("h1", {}, "Расходы"), subtitle),
    h(
      "div",
      { class: "ui-page" },
      h(
        "section",
        { class: "ui-tray ui-overlap" },
        h("div", { class: "ui-tray-head" }, h("span", { class: "ui-tray-title" }, "По категориям"), h("span", { class: "ui-caption" }, "по дате чека")),
        h(
          "div",
          { class: "ui-card" },
          h("div", { class: "ui-toolbar" }, presetBox, h("label", { class: "ui-period" }, "С", fromInput), h("label", { class: "ui-period" }, "По", toInput), h("label", { class: "ui-check" }, unverifiedInput, "Учитывать неподтверждённые"), message),
          result,
        ),
      ),
    ),
  );
  load();

  return () => {
    destroyed = true;
  };
}
