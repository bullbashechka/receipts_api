// Общие части форм входа и регистрации.

import { ApiError, fieldErrors } from "../api.js";
import { h } from "../dom.js";
import { sentence } from "../format.js";

/** Поле с подписью: подпись оборачивает поле, поэтому читается и скринридером, и тестами. */
export function labeledInput(label, attributes) {
  const input = h("input", { class: "ui-input", ...attributes });
  return { element: h("label", {}, label, input), input };
}

/** Строка ошибки под формой: скрыта, пока нечего показать. */
export function errorBox() {
  const element = h("div", { class: "ui-field-msg is-fail", role: "alert", hidden: true });
  return {
    element,
    show(text) {
      element.textContent = text;
      element.hidden = false;
    },
    hide() {
      element.hidden = true;
      element.textContent = "";
    },
  };
}

const EMAIL_PATTERN = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

export function isEmail(value) {
  return EMAIL_PATTERN.test(value);
}

/** Текст ошибки входа или регистрации для человека. */
export function authErrorText(error) {
  if (error instanceof ApiError && error.status === 422) {
    const errors = fieldErrors(error);
    if ("email" in errors) return "Введите корректный адрес почты";
    if ("password" in errors) return "Пароль должен быть от 8 до 128 символов";
  }
  return sentence(error?.message ?? "Не удалось выполнить действие");
}
