// Заглушка экрана, который появится на следующих шагах задачи 5.

import { h, replaceContent } from "../dom.js";

export function placeholder(title, subtitle) {
  return {
    mount({ container, route }) {
      const text = typeof title === "function" ? title(route) : title;
      replaceContent(
        container,
        h("section", { class: "ui-hero" }, h("h1", {}, text), subtitle ? h("p", {}, subtitle) : null),
        h(
          "div",
          { class: "ui-page" },
          h("div", { class: "ui-tray ui-overlap" }, h("div", { class: "ui-card ui-card-pad ui-muted" }, "Раздел в работе")),
        ),
      );
    },
  };
}
