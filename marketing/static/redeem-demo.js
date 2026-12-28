const code = window.location.hash.slice(1);
if (/^[A-Za-z0-9_-]{43}$/.test(code)) {
  window.history.replaceState(null, "", "/open");
  document.querySelector("#invite-code").value = code;
  document.querySelector("#invite-form").requestSubmit();
}
