// Header menu ("Scraper"): closes when you click elsewhere or press Escape.
(() => {
  const menus = document.querySelectorAll('.nav-menu');
  document.addEventListener('click', (e) => {
    menus.forEach((m) => { if (m.open && !m.contains(e.target)) m.open = false; });
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    menus.forEach((m) => {
      if (m.open) { m.open = false; m.querySelector('summary').focus(); }
    });
  });
})();
