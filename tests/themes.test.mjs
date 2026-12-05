import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  THEMES, DEFAULT_THEME, THEME_STORAGE_KEY, isTheme, applyTheme, currentTheme,
} from '../web/themes.js';

const css = readFileSync(new URL('../web/style.css', import.meta.url), 'utf8');
const boot = readFileSync(new URL('../web/theme-boot.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../web/index.html', import.meta.url), 'utf8');

const CORE_TOKENS = [
  'bg', 'bg-grid', 'panel', 'panel-2', 'panel-3', 'line', 'line-strong',
  'text', 'text-2', 'muted',
  'accent', 'accent-hi', 'accent-lo', 'accent-ink', 'accent-glow',
  'ok', 'warn', 'err', 'err-bg', 'info', 'info-ink',
];

/** Declarations of the rule whose selector list contains html[data-theme="<id>"]. */
function themeBlock(id) {
  const re = /([^{}]+)\{([^{}]*)\}/g;
  let m;
  while ((m = re.exec(css))) {
    const selectors = m[1].split(',').map((s) => s.trim());
    if (selectors.includes(`html[data-theme="${id}"]`)) return m[2];
  }
  return null;
}

function tokens(block) {
  const out = {};
  for (const m of block.matchAll(/--([a-z0-9-]+)\s*:\s*([^;]+);/g)) out[m[1]] = m[2].trim();
  return out;
}

const hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
function luminance(h) {
  const [r, g, b] = hex(h).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const [x, y] = [luminance(a), luminance(b)].sort((m, n) => n - m);
  return (x + 0.05) / (y + 0.05);
}

test('theme list: 14 unique themes with the Tokyo Night default', () => {
  assert.equal(THEMES.length, 14);
  const ids = THEMES.map((t) => t.id);
  assert.equal(new Set(ids).size, ids.length, 'ids are unique');
  assert.equal(new Set(THEMES.map((t) => t.label)).size, ids.length, 'labels are unique');
  assert.equal(DEFAULT_THEME, 'tokyo-night');
  assert.ok(ids.includes(DEFAULT_THEME));
  assert.equal(ids[0], DEFAULT_THEME, 'default listed first');
  for (const t of THEMES) {
    assert.match(t.id, /^[a-z0-9-]+$/);
    assert.ok(t.label && /^[\x20-\x7e]+$/.test(t.label), `ASCII label for ${t.id}`);
    assert.ok(['dark', 'light'].includes(t.scheme));
  }
  assert.deepEqual(THEMES.filter((t) => t.scheme === 'light').map((t) => t.id), ['catppuccin-latte']);
  for (const id of ['graphite-teal', 'catppuccin-latte', 'tokyo-night-storm', 'rose-pine', 'everforest-dark']) {
    assert.ok(isTheme(id), id);
  }
  assert.equal(isTheme('nope'), false);
  assert.equal(isTheme(undefined), false);
});

test('every theme id has a style.css block defining the core tokens', () => {
  for (const { id } of THEMES) {
    const block = themeBlock(id);
    assert.ok(block, `html[data-theme="${id}"] block exists`);
    const t = tokens(block);
    for (const name of CORE_TOKENS) assert.ok(t[name], `${id} defines --${name}`);
    assert.match(block, /color-scheme:\s*(dark|light)/, `${id} sets color-scheme`);
  }
});

test('the default theme also backs :root', () => {
  assert.match(css, /:root,\s*html\[data-theme="tokyo-night"\]\s*\{/);
});

test('info (EXT chip) stays distinct from the accent in every theme', () => {
  for (const { id } of THEMES) {
    const t = tokens(themeBlock(id));
    assert.notEqual(t.info.toLowerCase(), t.accent.toLowerCase(), id);
    assert.notEqual(t.info.toLowerCase(), t['accent-hi'].toLowerCase(), id);
  }
});

test('theme text contrast: >= 4.5 for body and muted text, chips readable', () => {
  for (const { id, scheme } of THEMES) {
    const t = tokens(themeBlock(id));
    for (const surface of ['bg', 'panel', 'panel-2']) {
      assert.ok(contrast(t.text, t[surface]) >= 4.5, `${id} text on ${surface}`);
      assert.ok(contrast(t.muted, t[surface]) >= 4.5, `${id} muted on ${surface}`);
    }
    assert.ok(contrast(t['accent-ink'], t.accent) >= 4.5, `${id} primary button text`);
    assert.ok(contrast(t['info-ink'], t.info) >= 4.5, `${id} EXT chip text`);
    if (scheme === 'light') {
      for (const tone of ['accent-hi', 'ok', 'warn', 'err', 'text-2', 'muted']) {
        assert.ok(contrast(t[tone], t['panel-3']) >= 4.5, `${id} ${tone} on panel-3`);
      }
      assert.ok(contrast(t['line-strong'], t.panel) >= 2, `${id} borders visible`);
    }
  }
});

test('style.css: accent/status tints go through tokens, not hard-coded rgba', () => {
  const rules = css.slice(css.indexOf('/* scale */'));
  for (const rgb of ['45, 212, 191', '143, 209, 106', '243, 165, 60', '240, 113, 96', '121, 174, 232']) {
    assert.ok(!rules.includes(`rgba(${rgb}`), `rgba(${rgb}, ...) converted to a token`);
  }
  assert.ok(!/#[0-9a-f]{6}\b/i.test(rules), 'no hex colours outside the theme blocks');
});

test('theme-boot.js: same ids as themes.js, default and storage key, loaded before style.css', () => {
  const list = /THEME_IDS\s*=\s*\[([^\]]*)\]/.exec(boot);
  assert.ok(list, 'THEME_IDS array present');
  const ids = [...list[1].matchAll(/'([^']+)'/g)].map((m) => m[1]);
  assert.deepEqual(ids, THEMES.map((t) => t.id));
  assert.ok(boot.includes(`'${THEME_STORAGE_KEY}'`));
  assert.ok(boot.includes(`var id = '${DEFAULT_THEME}'`));
  const bootAt = html.indexOf('<script src="theme-boot.js"></script>');
  assert.ok(bootAt > 0, 'boot script is a classic (non-module) script');
  assert.ok(bootAt < html.indexOf('href="style.css"'), 'boot script runs before the stylesheet');
  assert.ok(bootAt < html.indexOf('</head>'));
});

test('gear button sits immediately before the connection pill', () => {
  const right = html.slice(html.indexOf('class="topbar-right"'));
  const gear = right.indexOf('id="open-settings"');
  const conn = right.indexOf('id="conn"');
  assert.ok(gear > 0 && gear < conn);
  assert.match(right.slice(0, conn), /aria-label="Settings"/);
});

function fakeDoc(meta = true) {
  const attrs = {};
  const metaEl = meta ? { setAttribute: (k, v) => { attrs[k] = v; } } : null;
  return {
    documentElement: { dataset: {} },
    querySelector: (sel) => (sel === 'meta[name="color-scheme"]' ? metaEl : null),
    meta: attrs,
  };
}

function fakeStorage({ fail = false } = {}) {
  const data = new Map();
  return {
    data,
    setItem(k, v) {
      if (fail) throw new Error('quota');
      data.set(k, v);
    },
    getItem: (k) => data.get(k) ?? null,
  };
}

test('applyTheme sets data-theme, color-scheme meta and persists', () => {
  const doc = fakeDoc();
  const storage = fakeStorage();
  assert.equal(applyTheme('catppuccin-latte', { doc, storage }), 'catppuccin-latte');
  assert.equal(doc.documentElement.dataset.theme, 'catppuccin-latte');
  assert.equal(doc.meta.content, 'light');
  assert.equal(storage.data.get(THEME_STORAGE_KEY), 'catppuccin-latte');
  assert.equal(currentTheme(doc), 'catppuccin-latte');

  applyTheme('nord', { doc, storage });
  assert.equal(doc.meta.content, 'dark');
  assert.equal(storage.data.get(THEME_STORAGE_KEY), 'nord');
});

test('applyTheme falls back on unknown ids and survives storage errors', () => {
  const doc = fakeDoc(false);
  assert.equal(applyTheme('<script>', { doc, storage: fakeStorage() }), DEFAULT_THEME);
  assert.equal(doc.documentElement.dataset.theme, DEFAULT_THEME);
  assert.equal(applyTheme('dracula', { doc, storage: fakeStorage({ fail: true }) }), 'dracula');
  assert.equal(doc.documentElement.dataset.theme, 'dracula');
  doc.documentElement.dataset.theme = 'bogus';
  assert.equal(currentTheme(doc), DEFAULT_THEME);
});
