// Экран «Вход» (PRD §6.17).

import { h, replaceContent } from "../dom.js";
import { authErrorText, errorBox, labeledInput } from "../components/forms.js";
import { navigate, takeReturnTo } from "../router.js";
import { login } from "../session.js";

export function mount({ container }) {
  const email = labeledInput("Email", { type: "email", autocomplete: "username", name: "email" });
  const password = labeledInput("Пароль", {
    type: "password",
    autocomplete: "current-password",
    name: "password",
  });
  const error = errorBox();
  const submit = h("button", { class: "ui-btn ui-btn-primary ui-btn-block", type: "submit" }, "Войти");

  const form = h(
    "form",
    {
      class: "ui-auth-form",
      novalidate: true,
      onsubmit: async (event) => {
        event.preventDefault();
        error.hide();
        if (!email.input.value.trim() || !password.input.value) {
          error.show("Введите email и пароль");
          return;
        }
        submit.disabled = true;
        try {
          await login(email.input.value.trim(), password.input.value);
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
      h("h1", { class: "ui-auth-heading" }, "Вход"),
      h("div", { class: "ui-caption" }, "Фото документа, проверенные данные, выгрузка в Excel"),
    ),
    email.element,
    password.element,
    error.element,
    submit,
    h(
      "div",
      { class: "ui-note" },
      h("span", {}, "Вход действует 30 дней на этом компьютере. На общем компьютере не забудьте выйти."),
    ),
    h("div", { class: "ui-caption ui-center" }, "Нет аккаунта? ", h("a", { class: "ui-link", href: "#/register" }, "Зарегистрироваться")),
  );

  replaceContent(container, authPage(form));
  email.input.focus();
}

/** Общая рамка экранов входа и регистрации: чёрная полоса с названием и карточка формы. */
export function authPage(form) {
  return h(
    "div",
    { class: "ui-auth" },
    h(
      "div",
      { class: "ui-auth-band" },
      h("span", { class: "ui-label-mono ui-auth-eyebrow" }, "Рабочее место"),
      h("div", { class: "ui-auth-title" }, "Чеки и накладные"),
    ),
    h("div", { class: "ui-auth-card ui-card" }, form),
  );
}
