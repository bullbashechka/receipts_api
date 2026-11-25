// Числа, даты и время так, как их показывает интерфейс (PRD §5, §11).
// Деньги и количества приходят из API строками с точкой («10989.80») и в таком же виде уходят
// обратно: через Number они бы теряли точность, поэтому здесь только работа со строками.

const NBSP = " ";

function groupThousands(digits) {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, NBSP);
}

function toDecimalString(value) {
  if (value === null || value === undefined || value === "") return null;
  const text = typeof value === "number" ? String(value) : String(value).trim();
  return /^\d+(\.\d+)?$/.test(text) ? text : null;
}

/** «10989.80» -> «10 989,80» (неразрывные пробелы). Пусто для null и непонятных значений. */
export function formatMoney(value) {
  const text = toDecimalString(value);
  if (text === null) return value === null || value === undefined ? "" : String(value);
  const [whole, fraction = ""] = text.split(".");
  return `${groupThousands(whole)},${(fraction + "00").slice(0, 2)}`;
}

/** «0.452» -> «0,452», «2.000» -> «2»: до трёх знаков, лишние нули убираются. */
export function formatQuantity(value) {
  const text = toDecimalString(value);
  if (text === null) return value === null || value === undefined ? "" : String(value);
  const [whole, fraction = ""] = text.split(".");
  const trimmed = fraction.replace(/0+$/, "");
  return trimmed ? `${groupThousands(whole)},${trimmed}` : groupThousands(whole);
}

/**
 * Введённое человеком число в строку для API: «1 234,56», «1234.56», «1,234.56» и «1.234,56»
 * дают «1234.56». Последний из знаков «,» и «.» считается десятичным, остальные группируют
 * разряды. null, если это не число.
 */
export function parseMoney(text) {
  let value = String(text ?? "").replace(/[\s  ]/g, "");
  if (!value) return null;
  const lastComma = value.lastIndexOf(",");
  const lastDot = value.lastIndexOf(".");
  if (lastComma >= 0 && lastDot >= 0) {
    value =
      lastComma > lastDot
        ? value.replace(/\./g, "").replace(",", ".")
        : value.replace(/,/g, "");
  } else if (lastComma >= 0) {
    value = value.split(",").length > 2 ? value.replace(/,/g, "") : value.replace(",", ".");
  } else if (lastDot >= 0 && value.split(".").length > 2) {
    value = value.replace(/\./g, "");
  }
  return /^\d+(\.\d+)?$/.test(value) ? value : null;
}

/** «2026-11-14» -> «14.11.2026». Дата без времени не зависит от часового пояса. */
export function formatDate(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value ?? ""));
  return match ? `${match[3]}.${match[2]}.${match[1]}` : value ? String(value) : "";
}

function partsIn(timeZone, instant) {
  const parts = new Intl.DateTimeFormat("ru-RU", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(instant);
  return Object.fromEntries(parts.map((part) => [part.type, part.value]));
}

function toInstant(value) {
  const instant = new Date(value);
  return Number.isNaN(instant.getTime()) ? null : instant;
}

/** Момент в часовом поясе системы (а не компьютера): «14.11.2026 18:32». */
export function formatDateTime(value, timeZone) {
  if (!value) return "";
  const instant = toInstant(value);
  if (instant === null) return String(value);
  const p = partsIn(timeZone, instant);
  return `${p.day}.${p.month}.${p.year} ${p.hour}:${p.minute}`;
}

/** «14:32» по часам системы для момента в миллисекундах, с округлением вверх до минуты:
 *  обещание «продолжу в …» не опережает само действие. */
export function formatClockUp(milliseconds, timeZone) {
  const p = partsIn(timeZone, new Date(Math.ceil(milliseconds / 60_000) * 60_000));
  return `${p.hour}:${p.minute}`;
}

/** Значение для поля datetime-local: «2026-11-14T18:32» по часам системы. */
export function toDateTimeInput(value, timeZone) {
  if (!value) return "";
  const instant = toInstant(value);
  if (instant === null) return "";
  const p = partsIn(timeZone, instant);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}

function offsetMinutes(timeZone, instantMs) {
  const name = new Intl.DateTimeFormat("en-US", { timeZone, timeZoneName: "longOffset" })
    .formatToParts(new Date(instantMs))
    .find((part) => part.type === "timeZoneName")?.value;
  const match = /GMT([+-])(\d{2}):(\d{2})/.exec(name ?? "");
  if (!match) return 0;
  return (match[1] === "-" ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3]));
}

const pad = (number) => String(number).padStart(2, "0");

/** Полночь даты «2026-11-01» в часовом поясе системы с её смещением: «2026-11-01T00:00:00+05:00». */
export function zonedMidnight(date, timeZone) {
  const [year, month, day] = date.split("-").map(Number);
  const utcMidnight = Date.UTC(year, month - 1, day);
  let offset = offsetMinutes(timeZone, utcMidnight);
  offset = offsetMinutes(timeZone, utcMidnight - offset * 60000);
  const sign = offset < 0 ? "-" : "+";
  const abs = Math.abs(offset);
  return `${date}T00:00:00${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
}

/** Сегодняшняя дата «ГГГГ-ММ-ДД» по часам системы. */
export function todayIn(timeZone) {
  const p = partsIn(timeZone, new Date());
  return `${p.year}-${p.month}-${p.day}`;
}

/** С заглавной буквы: «неверный email» -> «Неверный email». */
export function sentence(text) {
  const value = String(text ?? "");
  return value.charAt(0).toUpperCase() + value.slice(1);
}

/** Размер файла: «820 КБ», «3,4 МБ». */
export function formatFileSize(bytes) {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} КБ`;
  return `${(bytes / (1024 * 1024)).toFixed(1).replace(".", ",")} МБ`;
}

/** Склонение по числу: plural(3, "файл", "файла", "файлов") -> «файла». */
export function plural(count, one, few, many) {
  const rest100 = count % 100;
  const rest10 = count % 10;
  if (rest100 >= 11 && rest100 <= 14) return many;
  if (rest10 === 1) return one;
  if (rest10 >= 2 && rest10 <= 4) return few;
  return many;
}

/** Время поступления в реестре: «24.11 10:42» в этом году, «24.11.2025» в прошлых. */
export function formatArrival(value, timeZone) {
  if (!value) return "";
  const instant = toInstant(value);
  if (instant === null) return String(value);
  const p = partsIn(timeZone, instant);
  const thisYear = partsIn(timeZone, new Date()).year;
  return p.year === thisYear ? `${p.day}.${p.month} ${p.hour}:${p.minute}` : `${p.day}.${p.month}.${p.year}`;
}


/** Сумма строкой («1234.56») в копейках BigInt: складывать суммы без потери точности. */
export function moneyToCents(text) {
  const parsed = parseMoney(text);
  if (parsed === null) return 0n;
  const [whole, fraction = ""] = parsed.split(".");
  return BigInt(whole) * 100n + BigInt((fraction + "00").slice(0, 2));
}

/** Копейки BigInt обратно в строку для API и formatMoney: 123456n -> «1234.56». */
export function centsToMoney(cents) {
  return `${cents / 100n}.${String(cents % 100n).padStart(2, "0")}`;
}

const dateParts = (date) => date.split("-").map(Number);
const toIsoDate = (utcMs) => new Date(utcMs).toISOString().slice(0, 10);

/** Следующий день: «2026-11-30» -> «2026-12-01». */
export function nextDay(date) {
  const [year, month, day] = dateParts(date);
  return toIsoDate(Date.UTC(year, month - 1, day + 1));
}

/** Первый и последний день месяца, в котором лежит дата. */
export function monthBounds(date, shiftMonths = 0) {
  const [year, month] = dateParts(date);
  const first = Date.UTC(year, month - 1 + shiftMonths, 1);
  const last = Date.UTC(year, month + shiftMonths, 0);
  return { first: toIsoDate(first), last: toIsoDate(last) };
}

/** Первый и последний день года, в котором лежит дата. */
export function yearBounds(date) {
  const [year] = dateParts(date);
  return { first: `${year}-01-01`, last: `${year}-12-31` };
}
