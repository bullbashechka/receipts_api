// Экран «Регистрация» (PRD §6.17). После регистрации вход выполняется сразу.

import { h, replaceContent } from "../dom.js";
import { authErrorText, errorBox, isEmail, labeledInput } from "../components/forms.js";
import { navigate, takeReturnTo } from "../router.js";
import { register } from "../session.js";
import { authPage } from "./login.js";

export function mount({ container }) {
  const email = labeledInput("Email", { type: "email", autocomplete: "username", name: "email" });
  const password = labeledInput("Пароль", {
    type: "password",
    autocomplete: "new-password",
    name: "password",
  });
  const error = errorBox();
  const submit = h(
    "button",
    { class: "ui-btn ui-btn-primary ui-btn-block", type: "submit" },
    "Зарегистрироваться",
  );

  const form = h(
    "form",
    {
      class: "ui-auth-form",
      novalidate: true,
      onsubmit: async (event) => {
        event.preventDefault();
        error.hide();
        const address = email.input.value.trim();
        const secret = password.input.value;
        if (!isEmail(address)) {
          error.show("Введите корректный адрес почты");
          return;
        }
        if (secret.length < 8 || secret.length > 128) {
          error.show("Пароль должен быть от 8 до 128 символов");
          return;
        }
        submit.disabled = true;
        try {
          await register(address, secret);
          navigate(takeReturnTo() ?? "#/documents");
        } catch (failure) {
          error.show(authErrorText(failure));
          submit.disabled = false;
        }
      },
    },
    h(
      "div",
      {},
      h("h1", { class: "ui-auth-heading" }, "Регистрация"),
      h("div", { class: "ui-caption" }, "Каждый пользователь видит только свои документы"),
    ),
    email.element,
    password.element,
    h("div", { class: "ui-caption" }, "Пароль от 8 до 128 символов"),
    error.element,
    submit,
    h("div", { class: "ui-caption ui-center" }, "Уже есть аккаунт? ", h("a", { class: "ui-link", href: "#/login" }, "Войти")),
  );

  replaceContent(container, authPage(form));
  email.input.focus();
}
