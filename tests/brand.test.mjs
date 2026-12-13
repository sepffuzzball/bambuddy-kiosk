import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  BRAND_MAX, COMMON_BRANDS, LAST_BRAND_KEY, cleanBrand, validBrand, brandOptions, matchBrand,
  loadLastBrand, saveLastBrand, paletteColorName,
} from '../web/brand.js';

function memStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => data.set(k, String(v)),
    removeItem: (k) => data.delete(k),
    data,
  };
}

test('cleanBrand / validBrand trim, collapse, and bound length', () => {
  assert.equal(cleanBrand('  Poly   maker \n'), 'Poly maker');
  assert.equal(cleanBrand(null), '');
  assert.equal(validBrand('   '), '');
  assert.equal(validBrand('x'.repeat(BRAND_MAX)), 'x'.repeat(BRAND_MAX));
  assert.equal(validBrand('x'.repeat(BRAND_MAX + 1)), '');
  assert.equal(validBrand('other'), '', '"Other" is the chip, not a brand');
});

test('brandOptions: inventory brands first, deduped case-insensitively, then common list', () => {
  const spools = [
    { brand: 'eSUN' }, { brand: 'Fiberlogy' }, { brand: 'fiberlogy ' }, { brand: null }, { brand: '' },
    { brand: 'bambu lab' }, { brand: 'Fiberlogy' }, {},
  ];
  const opts = brandOptions(spools);
  // Fiberlogy (3) first, then bambu lab / eSUN (1 each, alphabetical); first spelling wins.
  assert.deepEqual(opts.slice(0, 3), ['Fiberlogy', 'bambu lab', 'eSUN']);
  assert.equal(opts.filter((o) => o.toLowerCase() === 'bambu lab').length, 1);
  assert.equal(opts.filter((o) => o.toLowerCase() === 'esun').length, 1);
  for (const b of COMMON_BRANDS) assert.ok(opts.some((o) => o.toLowerCase() === b.toLowerCase()), b);
  assert.ok(!opts.includes('Other'));
});

test('brandOptions: extra (last brand) is offered ahead of the common list, cap on inventory', () => {
  assert.deepEqual(brandOptions([], { extra: ['Jayo'] }).slice(0, 2), ['Jayo', 'Bambu Lab']);
  assert.deepEqual(brandOptions([], { extra: ['polymaker'] })[0], 'polymaker');
  const many = Array.from({ length: 10 }, (_, i) => ({ brand: `B${i}` }));
  assert.equal(brandOptions(many, { max: 3 }).length, 3 + COMMON_BRANDS.length);
  assert.deepEqual(brandOptions(undefined), [...COMMON_BRANDS]);
});

test('matchBrand is case-insensitive', () => {
  assert.equal(matchBrand(['Bambu Lab', 'eSUN'], ' esun '), 'eSUN');
  assert.equal(matchBrand(['Bambu Lab'], 'Jayo'), null);
  assert.equal(matchBrand(['Bambu Lab'], ''), null);
});

test('last brand round-trips; no brand forgets it; bad storage is harmless', () => {
  const st = memStorage();
  assert.equal(loadLastBrand(st), '');
  saveLastBrand('  Sunlu ', st);
  assert.equal(st.data.get(LAST_BRAND_KEY), 'Sunlu');
  assert.equal(loadLastBrand(st), 'Sunlu');
  saveLastBrand('', st);
  assert.equal(st.data.has(LAST_BRAND_KEY), false);
  assert.equal(loadLastBrand(memStorage({ [LAST_BRAND_KEY]: 'x'.repeat(99) })), '');
  const broken = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
  assert.equal(loadLastBrand(broken), '');
  assert.doesNotThrow(() => saveLastBrand('Sunlu', broken));
});

test('paletteColorName only names exact palette colours', () => {
  const palette = [['Orange', '#f07a1a'], ['Black', '#1f1f1f']];
  assert.equal(paletteColorName(palette, 'Orange', '#F07A1A'), 'Orange');
  assert.equal(paletteColorName(palette, '#123456', '#123456'), '');
  assert.equal(paletteColorName(palette, 'Orange', '#123456'), '');
  assert.equal(paletteColorName(palette, undefined, '#f07a1a'), '');
});
