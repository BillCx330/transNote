// Runs before CSS/UI so the first paint already has the saved theme. Kept as a
// separate file (instead of an inline script) so the page can use a strict CSP.
(function () {
  try {
    var saved = localStorage.getItem('tn-theme') || 'system';
    var dark = saved === 'dark' || (saved === 'system' && matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    var accent = localStorage.getItem('tn-accent') || 'cobalt';
    document.documentElement.dataset.accent = ['cobalt', 'pine', 'clay', 'plum'].indexOf(accent) >= 0 ? accent : 'cobalt';
  } catch (e) {
    document.documentElement.dataset.theme = 'light';
    document.documentElement.dataset.accent = 'cobalt';
  }
})();
