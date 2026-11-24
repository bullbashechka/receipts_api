// Окно «Войдите снова» поверх текущего экрана, когда вход перестал действовать. Введённое на
// экране не теряется, а после входа прерванный запрос повторяется сам (api.js).

import { h, uniqueId } from "../dom.js";
import { login, session } from "../session.js";
import { authErrorText, errorBox, labeledInput } from "./forms.js";
import { openModal } from "./dialogs.js";

export function showReloginDialog() {
  return new Promise((resolve) => {
    const titleId = uniqueId("relogin");
    const previousUserId = session.user?.id ?? null;
    const email = labeledInput("Email", {
      type: "email",
      autocomplete: "username",
      value: session.user?.email ?? "",
    });
    const password = labeledInput("Пароль", { type: "password", autocomplete: "current-password" });
    const error = errorBox();
    const submit = h("button", { class: "ui-btn ui-btn-primary", type: "submit" }, "Войти");

    const form = h(
      "form",
      {
        novalidate: true,
        onsubmit: async (event) => {
          event.preventDefault();
          error.hide();
          submit.disabled = true;
          try {
            const user = await login(email.input.value.trim(), password.input.value);
            modal.close();
            // Вошёл другой человек: данные на экране чужие, страница открывается заново.
            if (previousUserId !== null && user.id !== previousUserId) location.reload();
            else resolve();
          } catch (failure) {
            error.show(authErrorText(failure));
            password.input.select();
          } finally {
            submit.disabled = false;
          }
        },
      },
      h(
        "div",
        { class: "ui-dialog-body" },
        h("h2", { class: "ui-dialog-title", id: titleId }, "Войдите снова"),
        h("div", { class: "ui-muted" }, "Вход перестал действовать. Введите пароль, и работа продолжится там же."),
        email.element,
        password.element,
        error.element,
      ),
      h("div", { class: "ui-dialog-foot" }, submit),
    );

    const modal = openModal(form, { labelledBy: titleId, closable: false });
    password.input.focus();
  });
}
