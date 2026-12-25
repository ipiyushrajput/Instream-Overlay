// Render the default overlay art: every templates/<type>.html becomes a transparent
// backend/app/art/defaults/<type>.png. Run from anywhere:
//
//   node tools/default_art/render.cjs            # all templates
//   node tools/default_art/render.cjs logo qr    # just these
//
// Needs Playwright with Chromium (npx playwright install chromium on a fresh machine).
// The PNGs are committed, so the backend never renders at runtime.
const path = require('path');
const fs = require('fs');
const { chromium } = require('playwright');

const ROOT = __dirname;
const OUT = path.resolve(ROOT, '../../backend/app/art/defaults');

(async () => {
  const wanted = process.argv.slice(2);
  const templates = fs.readdirSync(path.join(ROOT, 'templates'))
    .filter((f) => f.endsWith('.html'))
    .map((f) => f.replace(/\.html$/, ''))
    .filter((name) => !wanted.length || wanted.includes(name));
  if (!templates.length) throw new Error(`no templates match: ${wanted.join(' ')}`);
  fs.mkdirSync(OUT, { recursive: true });

  const browser = await chromium.launch();
  for (const name of templates) {
    const file = path.join(ROOT, 'templates', `${name}.html`);
    const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
    await page.goto(`file://${file}`);
    await page.evaluate(() => document.fonts.ready);
    // Templates declare their canvas size; full-frame (1920x1080) by default.
    const size = await page.evaluate(() => document.body.dataset.size || '1920x1080');
    const [width, height] = size.split('x').map(Number);
    await page.setViewportSize({ width, height });
    const out = path.join(OUT, `${name}.png`);
    await page.screenshot({ path: out, omitBackground: true, clip: { x: 0, y: 0, width, height } });
    console.log(`${name}.png  ${width}x${height}`);
    await page.close();
  }
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
