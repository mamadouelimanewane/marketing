"use strict";

const visaStatus = document.querySelector("[data-visa-status]");

async function visaFetch(url, values) {
  const response = await fetch(url, { method: "POST", body: values, credentials: "same-origin" });
  const data = await response.json();
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Torodo attend votre confirmation.");
  }
  return data;
}

async function getVisa(form, action) {
  const credential = window.PublicKeyCredential;
  if (!credential?.parseCreationOptionsFromJSON || !credential?.parseRequestOptionsFromJSON) {
    throw new Error("Utilisez un navigateur récent qui prend en charge les clés d’accès.");
  }
  const challenge = await visaFetch("/visa/challenge", new URLSearchParams({
    token: form.elements.token.value, action,
    opportunity: form.dataset.opportunity || "0",
    draft: form.dataset.draft || "0",
    version: form.elements.version_id?.value || "0",
    sender: form.elements.sender?.value || "",
    snapshot: form.elements.snapshot?.value || "",
  }));
  const signed = action === "register"
    ? await navigator.credentials.create({ publicKey: credential.parseCreationOptionsFromJSON(challenge.options) })
    : await navigator.credentials.get({ publicKey: credential.parseRequestOptionsFromJSON(challenge.options) });
  if (!signed) throw new Error("La clé d’accès n’a pas été confirmée.");
  return { visa_ticket: challenge.ticket, visa_assertion: JSON.stringify(signed.toJSON()) };
}

function showVisaError(error) {
  if (!visaStatus) return;
  visaStatus.textContent = error.name === "NotAllowedError"
    ? "Confirmation annulée ou expirée."
    : error instanceof SyntaxError ? "Impossible de confirmer. Rechargez Torodo." : error.message;
}

const register = document.querySelector("#visa-register");
if (register) register.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter || register.querySelector("button");
  button.disabled = true;
  try {
    const values = await getVisa(register, "register");
    await visaFetch(register.action, new URLSearchParams({ token: register.elements.token.value, ...values }));
    window.location.reload();
  } catch (error) {
    showVisaError(error);
  } finally {
    button.disabled = false;
  }
});

for (const form of document.querySelectorAll("form[data-visa]")) {
  let submitting = false;
  form.addEventListener("submit", async (event) => {
    if (submitting) return;
    event.preventDefault();
    for (const input of form.querySelectorAll("[name=visa_ticket],[name=visa_assertion]")) input.remove();
    const button = event.submitter || form.querySelector("button");
    button.disabled = true;
    if (visaStatus) visaStatus.textContent = "Confirmez sur votre appareil…";
    try {
      const values = await getVisa(form, form.dataset.visa);
      for (const [name, value] of Object.entries(values)) {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = name;
        input.value = value;
        form.append(input);
      }
      submitting = true;
      button.disabled = false;
      form.requestSubmit(button);
    } catch (error) {
      showVisaError(error);
    } finally {
      submitting = false;
      button.disabled = false;
    }
  });
}
