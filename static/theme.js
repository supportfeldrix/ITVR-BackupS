// Loaded in <head> (blocking) so the saved theme is applied before first paint: no flash.
(function () {
  var KEY = 'itvr-theme';
  var saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) { /* storage blocked */ }
  var theme = saved === 'light' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', theme);

  function label(t) { return t === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'; }
  function paint() {
    var t = document.documentElement.getAttribute('data-theme');
    document.querySelectorAll('[data-theme-toggle]').forEach(function (b) {
      b.textContent = t === 'dark' ? '\u2600 Light mode' : '\u263E Dark mode';
      b.setAttribute('aria-label', label(t));
    });
  }
  document.addEventListener('DOMContentLoaded', function () {
    paint();
    document.querySelectorAll('[data-theme-toggle]').forEach(function (b) {
      b.addEventListener('click', function () {
        var next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', next);
        try { localStorage.setItem(KEY, next); } catch (e) { /* ignore */ }
        paint();
      });
    });
  });
})();
