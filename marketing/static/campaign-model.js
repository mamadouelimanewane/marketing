"use strict";

const editor = document.querySelector("#campaign-model");
const upload = document.querySelector("#campaign-audience");
const statusText = document.querySelector("#audience-status");
const search = document.querySelector("#audience-search");
const navigation = document.querySelector("#audience-navigation");
const nameField = document.querySelector("#preview-name");
const subjectField = document.querySelector("#preview-subject");
const bodyField = document.querySelector("#preview-body");
const positionField = document.querySelector("#preview-position");
const previous = document.querySelector("#preview-prev");
const next = document.querySelector("#preview-next");

const sample = { entreprise: "Entreprise Exemple", pays: "", preuve: "" };
let allRecords = [sample];
let filtered = allRecords;
let index = 0;

function format(text, record) {
  return text.replace(/\{\{(entreprise|preuve)\}\}/g, (_, field) => record[field])
    .replace(/\n{3,}/g, "\n\n").trim();
}

function show() {
  const record = filtered[index];
  nameField.textContent = record ? [record.entreprise, record.pays].filter(Boolean).join(" · ") : "Aucun résultat";
  subjectField.textContent = record ? format(editor.elements.subject.value, record) : "";
  bodyField.textContent = record ? format(editor.elements.body.value, record) : "";
  positionField.textContent = record ? String(index + 1) + " / " + filtered.length : "0";
  previous.disabled = index < 1;
  next.disabled = index + 1 >= filtered.length;
}

function loadAudience(records, status) {
  allRecords = records;
  filtered = allRecords;
  search.value = "";
  index = 0;
  navigation.hidden = !records.length;
  statusText.textContent = status;
  show();
}

editor.addEventListener("input", show);
search.addEventListener("input", () => {
  const normalize = (text) => text.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase();
  const query = normalize(search.value.trim());
  filtered = allRecords.filter((record) => normalize(record.entreprise + " " + record.pays).includes(query));
  index = 0;
  show();
});
previous.addEventListener("click", () => {
  if (index > 0) index -= 1;
  show();
});
next.addEventListener("click", () => {
  if (index + 1 < filtered.length) index += 1;
  show();
});
upload.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = upload.querySelector("button");
  const file = upload.elements.file.files[0];
  if (!file || file.size > 4 * 1024 * 1024) {
    statusText.textContent = "Choisissez un fichier CSV de 4 Mio au maximum.";
    return;
  }
  button.disabled = true;
  statusText.textContent = "Lecture du CSV…";
  try {
    const response = await fetch(upload.action, {
      method: "POST", body: new FormData(upload), credentials: "same-origin",
    });
    const result = await response.json();
    if (!response.ok || !Array.isArray(result.records)) {
      throw new Error(typeof result.detail === "string" ? result.detail : "Le CSV n’a pas pu être lu.");
    }
    loadAudience(result.records, result.records.length + " organisation(s) · " + result.duplicates + " doublon(s) ignoré(s)"
      + (result.incomplete ? " · " + result.incomplete + " preuve(s) incomplète(s) omise(s)." : "."));
  } catch (error) {
    statusText.textContent = error instanceof SyntaxError ? "Le CSV n’a pas pu être lu." : error.message;
  } finally {
    button.disabled = false;
  }
});
const savedAudience = document.querySelector("#saved-campaign-audience");
if (savedAudience) {
  const records = JSON.parse(savedAudience.textContent);
  loadAudience(records, records.length ? records.length + " aperçu(s) · Vague de février enregistrée."
    : "Aucun cabinet dans la sélection enregistrée.");
} else {
  show();
}
