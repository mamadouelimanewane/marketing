function revealAnchor(anchor) {
  const target = document.getElementById(anchor.hash.slice(1));
  for (let panel = target?.closest('details'); panel; panel = panel.parentElement.closest('details')) {
    panel.open = true;
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest('a[data-reveal]');
  if (link) {
    revealAnchor(link);
  }
});

revealAnchor(window.location);
