// Изображение страницы документа (PRD §6.11): масштаб, перемещение, страницы, «исходное /
// обработанное». Изображения идут через fetch с токеном и показываются через blob: адрес,
// потому что <img src> не передаёт заголовок авторизации.

import { ApiError, api } from "../api.js";
import { h, replaceContent } from "../dom.js";
import { icon } from "../icons.js";

const MIN_ZOOM = 0.25;
const MAX_ZOOM = 8;
const ZOOM_STEP = 0.25;

/** createViewer({ documentId, pages }) -> { element, update(pages), destroy() }. */
export function createViewer({ documentId, pages }) {
  let pageCount = pages.length;
  let pageIndex = 0;
  let variant = "processed";
  let zoom = 1;
  let rotation = 0;
  let panX = 0;
  let panY = 0;
  let destroyed = false;
  let showToken = 0;
  const urls = new Map();

  const stage = h("div", { class: "ui-viewer-stage" });
  const topLeft = h("div", { class: "ui-float", hidden: true });
  const zoomLabel = h("button", { class: "ui-num ui-zoom-label", type: "button", "aria-label": "Сбросить масштаб", onclick: () => setZoom(1, true) }, "100%");
  const variantButtons = {
    original: h("button", { type: "button", onclick: () => setVariant("original") }, "Исходное"),
    processed: h("button", { type: "button", onclick: () => setVariant("processed") }, "Обработанное"),
  };

  function renderTransform(image) {
    if (image) image.style.transform = `translate(${panX}px, ${panY}px) rotate(${rotation}deg) scale(${zoom})`;
    zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
  }
  const currentImage = () => stage.querySelector("img");

  function setZoom(next, reset = false, around = null) {
    const clamped = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, next));
    if (reset) {
      panX = 0;
      panY = 0;
    } else if (around) {
      // Точка под указателем остаётся на месте.
      const ratio = clamped / zoom;
      panX = around.x - (around.x - panX) * ratio;
      panY = around.y - (around.y - panY) * ratio;
    }
    zoom = clamped;
    renderTransform(currentImage());
  }

  function setVariant(next) {
    variant = next;
    for (const [name, button] of Object.entries(variantButtons)) button.setAttribute("aria-pressed", String(name === variant));
    show();
  }

  async function fetchUrl(number, wanted) {
    const key = `${number}:${wanted}`;
    if (urls.has(key)) return urls.get(key);
    const { blob } = await api.blob(`/documents/${documentId}/pages/${number}/image`, { variant: wanted });
    const url = URL.createObjectURL(blob);
    urls.set(key, url);
    return url;
  }

  async function show() {
    const token = ++showToken;
    renderPager();
    if (pageCount === 0) {
      replaceContent(stage, h("div", { class: "ui-viewer-empty" }, "Изображение появится после обработки"));
      return;
    }
    replaceContent(stage, h("div", { class: "ui-viewer-empty" }, "Загрузка изображения…"));
    const number = pageIndex + 1;
    try {
      let url;
      try {
        url = await fetchUrl(number, variant);
      } catch (error) {
        // Обработанной версии может не быть (страница не обрабатывалась): показываем исходную.
        if (!(error instanceof ApiError) || error.status !== 404 || variant === "original") throw error;
        url = await fetchUrl(number, "original");
      }
      if (destroyed || token !== showToken) return;
      const image = h("img", { src: url, alt: `Страница ${number}` });
      // Не через h(): он пропускает false, а -webkit-user-drag из CSS Firefox не понимает.
      image.draggable = false;
      replaceContent(stage, image);
      renderTransform(image);
    } catch (error) {
      if (destroyed || token !== showToken) return;
      replaceContent(
        stage,
        h(
          "div",
          { class: "ui-viewer-empty" },
          h("span", {}, error instanceof ApiError ? error.message : "Не удалось загрузить изображение"),
          h("button", { class: "ui-btn ui-btn-sm", type: "button", onclick: show }, "Повторить"),
        ),
      );
    }
  }

  function renderPager() {
    topLeft.hidden = pageCount < 2;
    replaceContent(
      topLeft,
      h("button", { type: "button", "aria-label": "Предыдущая страница", disabled: pageIndex === 0, onclick: () => go(-1) }, icon("chevron-left", "ui-i-sm")),
      h("span", { class: "ui-num" }, `${pageIndex + 1} / ${pageCount}`),
      h("button", { type: "button", "aria-label": "Следующая страница", disabled: pageIndex >= pageCount - 1, onclick: () => go(1) }, icon("chevron-right", "ui-i-sm")),
    );
  }

  function go(step) {
    pageIndex = Math.min(pageCount - 1, Math.max(0, pageIndex + step));
    panX = 0;
    panY = 0;
    show();
  }

  // Колесо меняет масштаб, перетаскивание двигает лист.
  stage.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      const rect = stage.getBoundingClientRect();
      const around = { x: event.clientX - rect.left - rect.width / 2, y: event.clientY - rect.top - rect.height / 2 };
      setZoom(zoom * (event.deltaY < 0 ? 1.1 : 1 / 1.1), false, around);
    },
    { passive: false },
  );
  // Лист двигаем сами: перетаскивание браузером («взять картинку») прервало бы жест.
  stage.addEventListener("dragstart", (event) => event.preventDefault());
  stage.addEventListener("pointerdown", (event) => {
    // С кнопки («Повторить») жест не начинается: захват указателя отобрал бы у неё нажатие.
    if (event.button !== 0 || event.target.closest("button")) return;
    stage.setPointerCapture(event.pointerId);
    stage.classList.add("is-dragging");
    let lastX = event.clientX;
    let lastY = event.clientY;
    const move = (moveEvent) => {
      panX += moveEvent.clientX - lastX;
      panY += moveEvent.clientY - lastY;
      lastX = moveEvent.clientX;
      lastY = moveEvent.clientY;
      renderTransform(currentImage());
    };
    const stop = () => {
      stage.classList.remove("is-dragging");
      stage.removeEventListener("pointermove", move);
      stage.removeEventListener("pointerup", stop);
      stage.removeEventListener("pointercancel", stop);
    };
    stage.addEventListener("pointermove", move);
    stage.addEventListener("pointerup", stop);
    stage.addEventListener("pointercancel", stop);
  });

  const element = h(
    "section",
    { class: "ui-viewer", "aria-label": "Изображение документа" },
    h("div", { class: "ui-viewer-bar" }, topLeft, h("div", { class: "ui-float" }, variantButtons.original, variantButtons.processed)),
    stage,
    h(
      "div",
      { class: "ui-viewer-bar is-bottom" },
      h(
        "div",
        { class: "ui-float" },
        h("button", { type: "button", "aria-label": "Уменьшить", onclick: () => setZoom(zoom - ZOOM_STEP) }, icon("zoom-out", "ui-i-sm")),
        zoomLabel,
        h("button", { type: "button", "aria-label": "Увеличить", onclick: () => setZoom(zoom + ZOOM_STEP) }, icon("zoom-in", "ui-i-sm")),
        h("button", { type: "button", "aria-label": "Повернуть", onclick: () => { rotation = (rotation + 90) % 360; renderTransform(currentImage()); } }, icon("rotate", "ui-i-sm")),
      ),
    ),
  );

  setVariant("processed");

  return {
    element,
    update(nextPages) {
      if (nextPages.length === pageCount) return;
      // Документ распознан заново: страницы другие, кэш изображений не годится.
      for (const url of urls.values()) URL.revokeObjectURL(url);
      urls.clear();
      pageCount = nextPages.length;
      pageIndex = Math.min(pageIndex, Math.max(0, pageCount - 1));
      show();
    },
    destroy() {
      destroyed = true;
      for (const url of urls.values()) URL.revokeObjectURL(url);
      urls.clear();
    },
  };
}
