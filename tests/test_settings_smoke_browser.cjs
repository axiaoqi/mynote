// Requires `npm install` (Playwright) and Microsoft Edge: node --test tests/test_settings_smoke_browser.cjs
// Baseline guard for the settings dialog refactor: every settings control stays in the page,
// the dialog fits the viewport, and visible controls never overflow the settings body sideways.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');

const html = read('templates/index.html')
  .replace(/{%[\s\S]*?%}/g, '').replace(/{{[\s\S]*?}}/g, '')
  .replace(/<script[\s\S]*?<\/script>/g, '').replace(/<link[^>]*>/g, '');
const appScript = read('static/app.js')
  .replace(/bindEvents\(\);\s*bindSecurityEvents\(\);\s*bootstrap\(\);\s*$/, '');
const settingsScript = read('static/settings.js');
const secureScript = read('static/secure-data.js');

// Selectors that the refactor must keep, whatever section or tab they end up in.
const controls = [
  '#profile-form input[name="display_name"]', '#password-form input[name="new_password"]',
  '#mfa-settings-form', '#mfa-setup-button', '#mfa-binding-form', '#mfa-recovery-panel',
  '#import-button', '[data-export="markdown"]', '[data-export="json"]', '[data-export="backup"]',
  '#vault-settings-open', '#backup-form input[name="time_of_day"]', '#backup-form input[name="password"]',
  '#backup-now', '#backup-refresh', '#backup-files', '#admin-section', '#registration-toggle', '#vault-idle-form',
  '#admin-user-list', '#logout-button', '#app-version',
];

const viewports = [{ width: 1280, height: 800 }, { width: 1024, height: 768 }, { width: 390, height: 844 }, { width: 844, height: 390 }];

for (const viewport of viewports) {
  for (const isAdmin of [true, false]) {
    test(`settings dialog opens cleanly at ${viewport.width}x${viewport.height} as ${isAdmin ? 'admin' : 'member'}`, async () => {
      const browser = await chromium.launch({ channel: 'msedge', headless: true });
      try {
        const page = await browser.newPage({ viewport });
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
        await page.setContent(html);
        await page.addStyleTag({ path: path.join(root, 'static/styles.css') });
        await page.addScriptTag({ content: appScript });
        await page.evaluate(isAdmin => {
          window.requests = [];
          state.user = { id: 1, display_name: '测试成员', username: 'tester', is_admin: isAdmin, is_active: true };
          api = async url => {
            window.requests.push(url);
            if (url === '/api/mfa') return { enabled: false, recovery_codes_remaining: 0 };
            if (url === '/api/vault') return { configured: true, unlocked: false, idle_seconds: 7200 };
            if (url === '/api/backups') return { config: { enabled: false, interval_days: 1, time_of_day: '03:00', retention_days: 30, password_set: false, directory: 'instance/backups/tester_1/' }, files: [] };
            if (url === '/api/admin/users') return { registration_open: true, users: [state.user, { id: 2, username: 'member', display_name: '家庭成员', is_active: true }] };
            throw new Error(`unexpected request ${url}`);
          };
          bindEvents();
          bindSecurityEvents();
        }, isAdmin);
        await page.addScriptTag({ content: settingsScript });
        await page.addScriptTag({ content: secureScript });
        await page.evaluate(() => openSettings());

        assert.equal(await page.locator('#settings-dialog').evaluate(el => el.open), true);
        for (const selector of controls) assert.equal(await page.locator(selector).count(), 1, `${selector} stays in the page`);
        assert.equal(await page.locator('#admin-section').evaluate(el => !el.classList.contains('hidden')), isAdmin, 'admin section follows the account role');
        assert.equal(await page.locator('#profile-form input[name="display_name"]').inputValue(), '测试成员');
        assert.match(await page.locator('#backup-directory').textContent(), /tester_1/);
        const requests = await page.evaluate(() => window.requests);
        assert.ok(requests.includes('/api/mfa') && requests.includes('/api/backups') && requests.includes('/api/vault'));
        assert.equal(await page.locator('#vault-idle-form input[name="idle_minutes"]').inputValue(), '120', 'the saved auto-lock time is filled in');
        assert.equal(await page.locator('#vault-idle-label').textContent(), '2 小时', 'whole hours read as hours');
        assert.equal(requests.includes('/api/admin/users'), isAdmin);

        // Each visible tab shows exactly its own panel, and every panel fits the dialog.
        const expectedTabs = isAdmin ? ['account', 'security', 'data', 'family'] : ['account', 'security', 'data'];
        assert.deepEqual(await page.$$eval('#settings-tabs [role="tab"]:not([hidden])', tabs => tabs.map(tab => tab.dataset.settingsTab)), expectedTabs);
        const close = await page.locator('#settings-close').boundingBox();
        const fullScreen = viewport.width <= 760 || viewport.height <= 500;
        for (const name of expectedTabs) {
          await page.locator(`#settings-tab-${name}`).click();
          const shown = await page.$$eval('#settings-dialog [role="tabpanel"]', panels => panels.filter(panel => !panel.hidden).map(panel => panel.id));
          assert.deepEqual(shown, [`settings-panel-${name}`]);
          assert.equal(await page.locator(`#settings-tab-${name}`).getAttribute('aria-selected'), 'true');
          assert.deepEqual(await page.locator('#settings-close').boundingBox(), close, 'switching tabs never moves or resizes the dialog');
          const layout = await page.evaluate(() => {
            const dialog = document.querySelector('#settings-dialog').getBoundingClientRect();
            const body = document.querySelector('#settings-dialog .settings-body');
            const bodyRect = body.getBoundingClientRect();
            const overflowing = [...body.querySelectorAll('input, button, select, textarea, a, label')]
              .filter(el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden')
              .filter(el => { const rect = el.getBoundingClientRect(); return rect.width && (rect.left < bodyRect.left - 1 || rect.right > bodyRect.right + 1); })
              .map(el => el.id || el.name || el.textContent.trim().slice(0, 20));
            return {
              dialog: { top: dialog.top, left: dialog.left, bottom: dialog.bottom, right: dialog.right },
              horizontalScroll: body.scrollWidth - body.clientWidth, overflowing,
            };
          });
          assert.ok(layout.dialog.top >= 0 && layout.dialog.left >= 0, `dialog starts inside the viewport on ${name}`);
          assert.ok(layout.dialog.bottom <= viewport.height + 1 && layout.dialog.right <= viewport.width + 1, `dialog ends inside the viewport on ${name}`);
          assert.ok(layout.horizontalScroll <= 1, `settings body never scrolls sideways on ${name}`);
          assert.deepEqual(layout.overflowing, [], `visible controls stay inside the settings body on ${name}`);
          if (fullScreen) {
            assert.deepEqual(layout.dialog, { top: 0, left: 0, bottom: viewport.height, right: viewport.width }, `phones and short screens show settings full screen on ${name}`);
          }
          // Scrolled to the end, the last control of the tab sits fully inside the scroll area.
          const reach = await page.evaluate(() => {
            const body = document.querySelector('#settings-dialog .settings-body');
            body.scrollTop = body.scrollHeight;
            const controls = [...body.querySelectorAll('input, button, textarea, a, label')].filter(el => el.getClientRects().length);
            const last = controls.at(-1).getBoundingClientRect(), area = body.getBoundingClientRect();
            body.scrollTop = 0;
            return { last: last.bottom, area: area.bottom };
          });
          assert.ok(reach.last <= reach.area + 1, `the last control on ${name} can be scrolled into view`);
        }

        // Arrow keys, Home and End move between visible tabs and wrap around.
        await page.locator('#settings-tab-account').click();
        await page.keyboard.press('ArrowRight');
        assert.equal(await page.evaluate(() => document.activeElement.id), 'settings-tab-security');
        await page.keyboard.press('End');
        assert.equal(await page.locator(`#settings-tab-${expectedTabs.at(-1)}`).getAttribute('aria-selected'), 'true');
        await page.keyboard.press('ArrowRight');
        assert.equal(await page.locator('#settings-tab-account').getAttribute('aria-selected'), 'true');
        assert.equal(await page.$$eval('#settings-tabs [tabindex="0"]', tabs => tabs.length), 1, 'only the selected tab is in the tab order');

        // Unsaved recovery codes keep the security tab in view.
        await page.locator('#settings-tab-security').click();
        await page.evaluate(() => displayRecoveryCodes(['code-one', 'code-two']));
        await page.locator('#settings-tab-data').click();
        assert.equal(await page.locator('#settings-tab-security').getAttribute('aria-selected'), 'true');
        await page.locator('#mfa-ack-codes').click();
        await page.locator('#settings-tab-data').click();
        assert.equal(await page.locator('#settings-tab-data').getAttribute('aria-selected'), 'true');

        await page.locator('#settings-close').click();
        assert.equal(await page.locator('#settings-dialog').evaluate(el => el.open), false);
        assert.deepEqual(errors, []);
      } finally {
        await browser.close();
      }
    });
  }
}
