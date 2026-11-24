// Каркас приложения после входа: боковая панель, верхняя строка, рабочая область (AppShell).

import { h, replaceContent } from "../dom.js";
import { icon } from "../icons.js";
import { navigate } from "../router.js";

const NAV = [
  {
    section: "Документы",
    items: [
      { name: "upload", href: "#/upload", icon: "upload", label: "Загрузка" },
      { name: "registry", href: "#/documents", icon: "registry", label: "Реестр", counter: true },
    ],
  },
  {
    section: "Отчёты",
    items: [{ name: "stats", href: "#/stats", icon: "chart", label: "Расходы" }],
  },
  {
    section: "Каналы",
    items: [{ name: "telegram", icon: "send", label: "Telegram", soon: true }],
  },
];

// Экраны, которые подсвечивают пункт меню другого экрана.
const HIGHLIGHT = { document: "registry", manual: "upload" };

// Экраны, на которых боковая панель сворачивается до значков: изображению и полям нужна ширина.
const RAIL_ROUTES = new Set(["document"]);

function isTyping(target) {
  return (
    target instanceof HTMLElement &&
    (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName))
  );
}

/** createShell({ user, onLogout }) -> { element, main, setActive, setCrumbs, setRegistryCount, destroy }. */
export function createShell({ user, onLogout }) {
  const links = new Map();
  let counter = null;

  const navNodes = NAV.flatMap((group) => [
    h("div", { class: "ui-nav-section ui-label-mono ui-hide-rail" }, group.section),
    ...group.items.map((item) => {
      const content = [
        icon(item.icon),
        h("span", { class: "ui-hide-rail" }, item.label),
      ];
      if (item.counter) {
        counter = h("span", { class: "ui-nav-count ui-hide-rail", hidden: true });
        content.push(counter);
      }
      if (item.soon) {
        content.push(h("span", { class: "ui-nav-soon ui-hide-rail" }, "СКОРО"));
        return h(
          "span",
          { class: "ui-nav-item", "aria-disabled": "true", title: item.label },
          ...content,
        );
      }
      const link = h("a", { class: "ui-nav-item", href: item.href, "aria-label": item.label }, ...content);
      links.set(item.name, link);
      return link;
    }),
  ]);

  const search = h("input", {
    type: "search",
    placeholder: "Поиск документа",
    "aria-label": "Поиск документа",
    autocomplete: "off",
    onkeydown: (event) => {
      if (event.key === "Enter" && search.value.trim()) {
        navigate(`#/documents?q=${encodeURIComponent(search.value.trim())}`);
        search.value = "";
        search.blur();
      } else if (event.key === "Escape") {
        search.blur();
      }
    },
  });

  const crumbs = h("div", { class: "ui-crumbs" });
  const main = h("main", { class: "ui-main" });
  const logoutButton = h(
    "button",
    { class: "ui-icon-btn ui-hide-rail", type: "button", "aria-label": "Выйти", title: "Выйти", onclick: onLogout },
    icon("logout"),
  );

  const element = h(
    "div",
    { class: "ui-app" },
    h(
      "aside",
      { class: "ui-sidebar" },
      h(
        "div",
        { class: "ui-brand" },
        h("span", { class: "ui-label-mono ui-hide-rail" }, "Рабочее место"),
        h("span", { class: "ui-brand-name ui-hide-rail" }, "Чеки и накладные"),
        h("span", { class: "ui-show-rail" }, icon("panel")),
      ),
      h("nav", { class: "ui-nav" }, ...navNodes),
      h(
        "div",
        { class: "ui-sidebar-foot" },
        h(
          "div",
          { class: "ui-user" },
          h("span", { class: "ui-avatar", "aria-hidden": "true" }, user.email.charAt(0).toUpperCase()),
          h("span", { class: "ui-user-mail ui-hide-rail" }, user.email),
          logoutButton,
        ),
      ),
    ),
    h(
      "header",
      { class: "ui-topbar" },
      crumbs,
      h("label", { class: "ui-search" }, icon("search"), search, h("span", { class: "ui-kbd" }, "/")),
    ),
    main,
  );

  // «/» из любого места, кроме полей ввода, ведёт в поиск.
  const onKeydown = (event) => {
    if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey || isTyping(event.target)) return;
    event.preventDefault();
    search.focus();
  };
  document.addEventListener("keydown", onKeydown);

  return {
    element,
    main,

    /** Подсвечивает пункт меню текущего экрана и сворачивает панель на карточке документа. */
    setActive(routeName) {
      const active = HIGHLIGHT[routeName] ?? routeName;
      for (const [name, link] of links) {
        if (name === active) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      }
      element.classList.toggle("is-rail", RAIL_ROUTES.has(routeName));
    },

    /** Путь в верхней строке: [{ label, href }, ..., { label }]. Последний без ссылки. */
    setCrumbs(parts) {
      const nodes = [];
      parts.forEach((part, index) => {
        if (index > 0) nodes.push(icon("chevron-right", "ui-i-sm"));
        const last = index === parts.length - 1;
        nodes.push(
          last || !part.href
            ? h(last ? "strong" : "span", {}, part.label)
            : h("a", { href: part.href }, part.label),
        );
      });
      replaceContent(crumbs, ...nodes);
    },

    /** Число документов, ждущих проверки, рядом с пунктом «Реестр». */
    setRegistryCount(count) {
      if (counter === null) return;
      counter.textContent = count ? String(count) : "";
      counter.hidden = !count;
    },

    destroy() {
      document.removeEventListener("keydown", onKeydown);
    },
  };
}
