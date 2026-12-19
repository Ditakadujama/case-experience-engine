const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const base = process.env.MATCHER_URL || 'http://127.0.0.1:8765';
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH || chromium.executablePath(),
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(base, { waitUntil: 'networkidle' });
    await page.locator('[data-tab="settings"]').click();
    await page.locator('#source-status').waitFor();
    if (await page.locator('#import-csv').count()) throw new Error('CSV import control is still visible');
    if (!(await page.locator('#tab-settings').textContent()).includes('chat_history02.icu_disease_summary')) {
      throw new Error('Database source is not described in the UI');
    }
    await page.locator('#check-source').click();
    await page.waitForFunction(() => document.getElementById('source-status').textContent.includes('5081 条记录'));
    if (errors.length) throw new Error(errors.join('; '));
    console.log('Database-input browser check passed.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
