// Сборка разметки без innerHTML: текст попадает в страницу только через узлы Text и
// textContent, поэтому данные документов не могут стать разметкой (PRD §8).

function appendChild(parent, child) {
  if (child === null || child === undefined || child === false || child === true) return;
  if (Array.isArray(child)) {
    for (const item of child) appendChild(parent, item);
    return;
  }
  parent.append(child instanceof Node ? child : String(child));
}

/**
 * h("button", { class: "ui-btn", onclick: fn }, "Подтвердить") создаёт элемент.
 * Свойства: class, dataset, for, onсобытие (функция), остальные пишутся в свойство элемента,
 * а если такого свойства нет (aria-*, readonly, inputmode, colspan), то в атрибут.
 * null, undefined и false пропускаются: удобно для условных свойств и детей.
 */
export function h(tag, props, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(props ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") {
      element.className = value;
    } else if (name === "dataset") {
      Object.assign(element.dataset, value);
    } else if (name === "for") {
      element.htmlFor = value;
    } else if (name.startsWith("on") && typeof value === "function") {
      element.addEventListener(name.slice(2).toLowerCase(), value);
    } else if (name in element && !name.includes("-")) {
      element[name] = value;
    } else {
      element.setAttribute(name, value === true ? "" : String(value));
    }
  }
  appendChild(element, children);
  return element;
}

/** Заменяет содержимое элемента. */
export function replaceContent(element, ...children) {
  element.replaceChildren();
  appendChild(element, children);
  return element;
}

let idCounter = 0;
/** Уникальный id для связи подписи и поля (aria-labelledby, for). */
export function uniqueId(prefix = "id") {
  idCounter += 1;
  return `${prefix}-${idCounter}`;
}
