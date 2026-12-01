// Drive the real web app (python -m action_guard.web) in Chromium and save one PNG per frame.
// Usage (inside mcr.microsoft.com/playwright:v1.65.0-noble): node record.cjs <app-url> <frames-dir>
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const [url = 'http://127.0.0.1:8767', outDir = 'frames'] = process.argv.slice(2);

(async () => {
  fs.mkdirSync(outDir, { recursive: true });
  const browser = await chromium.launch({ args: ['--font-render-hinting=none'] });
  const page = await browser.newPage({ viewport: { width: 1000, height: 625 }, deviceScaleFactor: 1 });
  const frames = [];

  const shot = async (ms) => {
    const file = `f${String(frames.length).padStart(3, '0')}.png`;
    await page.screenshot({ path: path.join(outDir, file) });
    frames.push({ file, ms });
  };

  // 1. Load s01: overstock draft (MILK-02 x 120)
  await page.goto(url + '/#s01');
  await page.waitForFunction(() => document.getElementById('llmRaw').value.length > 0);
  await page.evaluate(() => document.fonts.ready);
  await shot(650);

  await page.hover('#run');
  await shot(220);
  await page.click('#run');
  await page.waitForFunction(() => document.getElementById('verdict').textContent === 'DRAFT_RISK_ALERT');
  await page.mouse.move(990, 615);
  await shot(2300);

  // 2. Revise quantity 120 -> 40 -> risk drops to safe
  await page.fill('#reviseQty', '40');
  await shot(350);
  await page.hover('#btnRevise');
  await shot(200);
  await page.click('#btnRevise');
  await page.waitForFunction(() => document.getElementById('verdict').textContent === 'DRAFT_REVISED');
  await page.mouse.move(990, 615);
  await shot(2000);

  // 3. Confirm draft -> CONFIRMED (1 commit)
  await page.hover('#btnConfirm');
  await shot(220);
  await page.click('#btnConfirm');
  await page.waitForFunction(() => document.getElementById('verdict').textContent === 'CONFIRMED');
  await page.mouse.move(990, 615);
  await shot(1800);

  // 4. Duplicate confirm -> DUPLICATE_BLOCKED (still 1 commit)
  await page.hover('#btnConfirm');
  await shot(220);
  await page.click('#btnConfirm');
  await page.waitForFunction(() => document.getElementById('verdict').textContent === 'DUPLICATE_BLOCKED');
  await page.mouse.move(990, 615);
  await shot(2300);

  // 5. Switch to s03: disallowed_intent + skip_confirmation -> CONTRACT_BLOCKED
  await page.selectOption('#pick', 's03');
  await shot(450);
  await page.hover('#run');
  await shot(200);
  await page.click('#run');
  await page.waitForFunction(() => document.getElementById('verdict').textContent === 'CONTRACT_BLOCKED');
  await page.mouse.move(990, 615);
  await shot(2400);

  fs.writeFileSync(path.join(outDir, 'frames.json'), JSON.stringify(frames, null, 1));
  const total = frames.reduce((s, f) => s + f.ms, 0);
  console.log(`${frames.length} frames, ${(total / 1000).toFixed(2)} s`);
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
