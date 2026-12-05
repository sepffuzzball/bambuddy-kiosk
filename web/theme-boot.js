// Runs synchronously in <head>, before style.css, so the saved theme is in
// place for the first paint. Keep THEME_IDS in sync with themes.js (tested).
(function () {
  var THEME_IDS = [
    'tokyo-night', 'tokyo-night-storm',
    'catppuccin-mocha', 'catppuccin-macchiato', 'catppuccin-frappe', 'catppuccin-latte',
    'dracula', 'nord', 'gruvbox-dark', 'one-dark', 'rose-pine', 'solarized-dark', 'everforest-dark',
    'graphite-teal'
  ];
  var LIGHT = ['catppuccin-latte'];
  var id = 'tokyo-night';
  try {
    var saved = window.localStorage.getItem('bambuddy-kiosk.theme');
    if (saved && THEME_IDS.indexOf(saved) !== -1) id = saved;
  } catch (e) {
    /* storage unavailable: keep the default */
  }
  var root = document.documentElement;
  root.setAttribute('data-theme', id);
  var meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.setAttribute('content', LIGHT.indexOf(id) !== -1 ? 'light' : 'dark');
}());
