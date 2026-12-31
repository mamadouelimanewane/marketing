"use strict";

const table = document.querySelector("#directory-rows");
const search = document.querySelector("#directory-name");
const country = document.querySelector("#directory-country");
const status = document.querySelector("#directory-status");
const quantity = document.querySelector("#directory-quantity");
const count = document.querySelector("#directory-count");
const pageText = document.querySelector("#directory-page");
const empty = document.querySelector("#directory-empty");
const previous = document.querySelector("#directory-prev");
const next = document.querySelector("#directory-next");
const normalize = (value) => value.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase();
const rows = Array.from(table.rows, (element) => ({
  element,
  check: element.querySelector("input"),
  name: normalize(element.querySelector("[data-company]").textContent),
}));
const recommended = new Set(JSON.parse(document.querySelector("#campaign-recommendation").textContent).map(String));
const pageSize = 30;
let page = 0;

function results() {
  const query = normalize(search.value.trim());
  return rows.filter(({ element, name, check }) => name.includes(query)
    && (!country.value || element.dataset.country === country.value)
    && (!status.value || (status.value === "selected" ? check.checked : element.dataset.verified === status.value)));
}

function refresh() {
  const matching = results();
  const pages = Math.ceil(matching.length / pageSize);
  page = Math.max(0, Math.min(page, pages - 1));
  const visible = new Set(matching.slice(page * pageSize, (page + 1) * pageSize));
  for (const row of rows) {
    row.element.hidden = !visible.has(row);
  }
  const selected = rows.filter(({ check }) => check.checked).length;
  count.textContent = selected + " sélection(s) · " + matching.length + " résultat(s) sur " + rows.length;
  pageText.textContent = pages ? "Page " + (page + 1) + " sur " + pages : "";
  previous.disabled = page === 0;
  next.disabled = page + 1 >= pages;
  empty.hidden = matching.length !== 0;
}

for (const filter of [search, country, status]) {
  filter.addEventListener("input", () => { page = 0; refresh(); });
}
table.addEventListener("change", refresh);
previous.addEventListener("click", () => { page -= 1; refresh(); });
next.addEventListener("click", () => { page += 1; refresh(); });

document.querySelector("#directory-select-count").addEventListener("click", () => {
  if (!quantity.reportValidity()) return;
  const matching = results();
  const target = Number(quantity.value);
  const picked = new Set(matching.slice(0, target));
  for (const row of rows) row.check.checked = picked.has(row);
  refresh();
});

document.querySelector("#directory-use-recommendation").addEventListener("click", () => {
  for (const row of rows) {
    row.check.checked = recommended.has(row.check.value);
  }
  country.value = "SN";
  status.value = "selected";
  search.value = "";
  page = 0;
  refresh();
});

document.querySelector("#directory-clear").addEventListener("click", () => {
  for (const row of rows) row.check.checked = false;
  if (status.value === "selected") status.value = "";
  refresh();
});

refresh();
