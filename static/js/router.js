// Маршруты по hash: #/documents?status=needs_review, #/documents/57. Карточка по ссылке
// из бота открывается по адресу /ui/#/documents/<id> (PRD §6.18).

const RETURN_KEY = "receipts.return_to";

const ROUTES = [
  { name: "login", pattern: /^\/login$/, public: true },
  { name: "register", pattern: /^\/register$/, public: true },
  { name: "upload", pattern: /^\/upload$/ },
  { name: "manual", pattern: /^\/manual\/(receipt|z2)$/, params: ["type"] },
  { name: "registry", pattern: /^\/documents$/ },
  { name: "document", pattern: /^\/documents\/(\d+)$/, params: ["id"] },
  { name: "stats", pattern: /^\/stats$/ },
  { name: "telegram", pattern: /^\/telegram$/ },
];

/** Разбирает hash: { name, params, query, public } или null для неизвестного адреса. */
export function matchRoute(hash = location.hash) {
  const raw = hash.replace(/^#/, "") || "/documents";
  const [path, queryString = ""] = raw.split("?");
  for (const route of ROUTES) {
    const match = route.pattern.exec(path);
    if (!match) continue;
    const params = Object.fromEntries((route.params ?? []).map((key, i) => [key, match[i + 1]]));
    return {
      name: route.name,
      params,
      query: new URLSearchParams(queryString),
      public: route.public === true,
    };
  }
  return null;
}

/** Адрес для ссылки: href("/documents", { status: ["needs_review"], page: 2 }). */
export function href(path, query = {}) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === null || value === undefined || value === "" || value === false) continue;
    for (const item of Array.isArray(value) ? value : [value]) params.append(key, String(item));
  }
  const text = params.toString();
  return `#${path}${text ? `?${text}` : ""}`;
}

/** Переход на другой экран. replace: без новой записи в истории. */
export function navigate(hash, { replace = false } = {}) {
  if (replace) {
    history.replaceState(null, "", hash);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  } else {
    location.hash = hash;
  }
}

/** Меняет адрес текущего экрана (фильтры, страница) без повторной отрисовки. */
export function updateUrl(hash) {
  history.replaceState(null, "", hash);
}

/** Куда вернуться после входа: ссылка, по которой пришли без сессии. */
export function rememberReturnTo(hash) {
  sessionStorage.setItem(RETURN_KEY, hash);
}

export function takeReturnTo() {
  const hash = sessionStorage.getItem(RETURN_KEY);
  sessionStorage.removeItem(RETURN_KEY);
  return hash || null;
}

/** Подписка на смену адреса. Возвращает отписку. */
export function onRouteChange(handler) {
  window.addEventListener("hashchange", handler);
  return () => window.removeEventListener("hashchange", handler);
}
