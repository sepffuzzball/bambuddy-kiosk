// Theme catalogue for the Settings picker. Each id has a matching
// html[data-theme="<id>"] block in style.css. theme-boot.js keeps its own
// copy of the ids (it runs before modules load); tests keep the two in sync.

export const THEME_STORAGE_KEY = 'bambuddy-kiosk.theme';
export const DEFAULT_THEME = 'tokyo-night';

export const THEMES = Object.freeze([
  { id: 'tokyo-night', label: 'Tokyo Night', scheme: 'dark' },
  { id: 'tokyo-night-storm', label: 'Tokyo Night Storm', scheme: 'dark' },
  { id: 'catppuccin-mocha', label: 'Catppuccin Mocha', scheme: 'dark' },
  { id: 'catppuccin-macchiato', label: 'Catppuccin Macchiato', scheme: 'dark' },
  { id: 'catppuccin-frappe', label: 'Catppuccin Frappe', scheme: 'dark' },
  { id: 'catppuccin-latte', label: 'Catppuccin Latte (light)', scheme: 'light' },
  { id: 'dracula', label: 'Dracula', scheme: 'dark' },
  { id: 'nord', label: 'Nord', scheme: 'dark' },
  { id: 'gruvbox-dark', label: 'Gruvbox Dark', scheme: 'dark' },
  { id: 'one-dark', label: 'One Dark', scheme: 'dark' },
  { id: 'rose-pine', label: 'Rose Pine', scheme: 'dark' },
  { id: 'solarized-dark', label: 'Solarized Dark', scheme: 'dark' },
  { id: 'everforest-dark', label: 'Everforest Dark', scheme: 'dark' },
  { id: 'graphite-teal', label: 'Graphite Teal', scheme: 'dark' },
].map((t) => Object.freeze(t)));

export const isTheme = (id) => typeof id === 'string' && THEMES.some((t) => t.id === id);

export const themeById = (id) => THEMES.find((t) => t.id === id) || THEMES.find((t) => t.id === DEFAULT_THEME);

/** The theme currently on the page (set by theme-boot.js), falling back to the default. */
export function currentTheme(doc = globalThis.document) {
  const id = doc?.documentElement?.dataset?.theme;
  return isTheme(id) ? id : DEFAULT_THEME;
}

/**
 * Apply a theme live and remember it. Unknown ids fall back to the default.
 * Storage failures (private mode, quota) are ignored: the theme still applies.
 */
export function applyTheme(id, { doc = globalThis.document, storage = globalThis.localStorage } = {}) {
  const theme = themeById(isTheme(id) ? id : DEFAULT_THEME);
  if (doc?.documentElement) {
    doc.documentElement.dataset.theme = theme.id;
    const meta = doc.querySelector?.('meta[name="color-scheme"]');
    if (meta) meta.setAttribute('content', theme.scheme);
  }
  try {
    storage?.setItem(THEME_STORAGE_KEY, theme.id);
  } catch {
    /* not persisted; still applied */
  }
  return theme.id;
}
