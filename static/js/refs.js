// Справочники для выбора в карточке: категории расходов и ставки НДС.

import { api } from "./api.js";

let loading = null;
let categories = [];
let rates = [];

export function loadRefs() {
  loading ??= Promise.all([api.get("/categories", undefined, { auth: false }), api.get("/vat-rates", undefined, { auth: false })])
    .then(([loadedCategories, loadedRates]) => {
      categories = loadedCategories;
      rates = loadedRates;
    })
    .catch((error) => {
      loading = null;
      throw error;
    });
  return loading;
}

export const getCategories = () => categories;

/** Ставки, действующие на дату документа («ГГГГ-ММ-ДД»), и текущая, даже если уже закрыта. */
export function ratesFor(date, currentCode) {
  return rates.filter((rate) => {
    if (rate.code === currentCode) return true;
    if (!date) return true;
    return (!rate.valid_from || rate.valid_from <= date) && (!rate.valid_to || rate.valid_to >= date);
  });
}
