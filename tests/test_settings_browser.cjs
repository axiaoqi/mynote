// Requires Playwright and Microsoft Edge: node --test tests/test_settings_browser.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');

// Exercise the real markup, CSS and event handlers with an isolated admin API.
const html = read('templates/index.html')
  .replace(/{%[\s\S]*?%}/g, '').replace(/{{[\s\S]*?}}/g, '')
  .replace(/<script[\s\S]*?<\/script>/g, '').replace(/<link[^>]*>/g, '');
const script = read('static/app.js')
  .replace(/bindEvents\(\);\s*bindSecurityEvents\(\);\s*bootstrap\(\);\s*$/, '');
const settingsScript = read('static/settings.js');

test('dialog cancel and close bypass required fields and Escape never reuses a prior confirmation', async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
      const page = await browser.newPage({ viewport });
      await page.setContent(html);
      await page.addStyleTag({ path: path.join(root, 'static/styles.css') });
      await page.addScriptTag({ content: script });
      async function openInput() {
        await page.evaluate(() => { window.inputResult = 'pending'; askInput('新建分组').then(value => { window.inputResult = value; }); });
      }
      await openInput();
      await page.locator('#input-dialog-confirm').click();
      assert.equal(await page.locator('#input-dialog').evaluate(el => el.open), true, 'confirm still validates the required name');
      await page.locator('#input-dialog .secondary-button').click();
      await page.waitForFunction(() => window.inputResult === null);
      assert.equal(await page.locator('#input-dialog').evaluate(el => el.open), false);
      await openInput();
      await page.locator('#input-dialog .dialog-close').click();
      await page.waitForFunction(() => window.inputResult === null);
      await openInput();
      await page.locator('#input-dialog-field').fill('测试分组');
      await page.locator('#input-dialog-confirm').click();
      await page.waitForFunction(() => window.inputResult === '测试分组');
      await openInput();
      await page.locator('#input-dialog-field').fill('不要创建');
      await page.keyboard.press('Escape');
      await page.waitForFunction(() => window.inputResult === null);
      await page.close();
    }
  } finally { await browser.close(); }
});

for (const viewport of [{ width: 1280, height: 800 }, { width: 1440, height: 1080 }, { width: 390, height: 844 }, { width: 844, height: 390 }]) {
  test(`settings switches preserve the close button at ${viewport.width}x${viewport.height}`, async () => {
    const browser = await chromium.launch({ channel: 'msedge', headless: true });
    try {
      const page = await browser.newPage({ viewport });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.setContent(html);
      await page.addStyleTag({ path: path.join(root, 'static/styles.css') });
      await page.addScriptTag({ content: script });
      await page.evaluate(async () => {
        state.user = { id: 1, display_name: '测试管理员', username: 'owner', is_admin: true, is_active: true };
        window.registrationOpen = true;
        window.failNextChange = false;
        api = async (url, options) => {
          if (url === '/api/admin/users') return { registration_open: window.registrationOpen, users: [state.user, { id: 2, username: 'member', display_name: '家庭成员', is_active: true }] };
          if (url === '/api/admin/registration') {
            if (window.failNextChange) { window.failNextChange = false; throw new Error('测试请求失败'); }
            window.registrationOpen = options.body.open;
            return { registration_open: window.registrationOpen };
          }
          if (url === '/api/backups') return { config: { enabled: false, interval_days: 1, time_of_day: '03:00', retention_days: 30, password_set: false }, files: [] };
          return { enabled: false };
        };
        bindEvents();
        bindSecurityEvents();
      });
      await page.addScriptTag({ content: settingsScript });
      await page.evaluate(() => openSettings());
      const layout = () => page.evaluate(() => {
        const dialog = document.querySelector('#settings-dialog');
        const close = document.querySelector('#settings-close');
        const rect = close.getBoundingClientRect();
        return { scroll: dialog.scrollTop, top: rect.top, bottom: rect.bottom, reachable: document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2) === close };
      });
      const initial = await layout();
      // Family account switches live on the admin-only family tab.
      await page.locator('#settings-tab-family').click();
      await checkClose();
      async function checkClose() {
        const current = await layout();
        assert.equal(current.scroll, 0, 'only the settings body may scroll');
        assert.equal(current.top, initial.top, 'close button must not move');
        assert.ok(current.reachable && current.top >= 0 && current.bottom <= viewport.height, 'close button remains visible and clickable');
      }
      const toggle = page.locator('#registration-toggle');
      const visibleSwitch = page.locator('#registration-toggle + .switch');
      await visibleSwitch.scrollIntoViewIfNeeded();
      await checkClose();
      // Both pointer and keyboard focus used to scroll the entire dialog.
      await visibleSwitch.click();
      assert.equal(await toggle.isChecked(), false);
      assert.equal(await page.evaluate(() => window.registrationOpen), false);
      await checkClose();
      await page.keyboard.press('Space');
      assert.equal(await toggle.isChecked(), true);
      assert.equal(await page.evaluate(() => window.registrationOpen), true);
      await checkClose();
      await page.evaluate(() => { window.failNextChange = true; });
      await visibleSwitch.click();
      assert.equal(await toggle.isChecked(), true, 'failed requests restore the switch');
      await checkClose();
      await page.locator('[data-user-active="2"] + .switch').click();
      assert.equal(await page.locator('[data-user-active="2"]').isChecked(), false);
      await checkClose();
      // Also check layout after feedback expires and after reopening settings.
      await page.waitForFunction(() => !document.querySelector('.dialog-toast-region'));
      await checkClose();
      await page.locator('#settings-close').click();
      assert.equal(await page.locator('#settings-dialog').evaluate(el => el.open), false);
      await page.evaluate(() => openSettings());
      await checkClose();
      await page.keyboard.press('Escape');
      assert.equal(await page.locator('#settings-dialog').evaluate(el => el.open), false);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
    }
  });
}

// Settings actions share one pattern (runForm): errors stay in the section, buttons lock while a
// request runs, risky actions use the in-app confirmation, and closing the dialog clears secrets.
async function openPage(browser, viewport) {
  const page = await browser.newPage({ viewport });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setContent(html);
  await page.addStyleTag({ path: path.join(root, 'static/styles.css') });
  await page.addScriptTag({ content: script });
  await page.evaluate(() => {
    window.calls = [];
    window.pending = {};
    window.mfaEnabled = true;
    window.vaultIdle = 300;
    // Stand-ins for the private-area page code in secure-data.js.
    window.setVaultIdle = seconds => { window.pageIdle = seconds; };
    window.syncPrivateExpiry = () => {};
    state.user = { id: 1, display_name: '测试管理员', username: 'owner', is_admin: true, is_active: true };
    flushSave = async () => true;
    // Requests named in window.pending wait until the test calls release(url).
    window.release = url => { const resolve = window.pending[url]; delete window.pending[url]; resolve(); };
    const hold = url => window.pending[url] ? new Promise(resolve => { window.pending[url] = resolve; }) : null;
    api = async (url, options = {}) => {
      window.calls.push(`${options.method || 'GET'} ${url}`);
      const vaultIdle = window.vaultIdle;  // what the server held when the request was sent
      await hold(url);
      if (url === '/api/vault') return { configured: true, unlocked: false, idle_seconds: vaultIdle };
      if (url === '/api/vault/idle') { window.vaultIdle = options.body.idle_minutes * 60; return { ok: true, idle_seconds: window.vaultIdle, vault_expires_at: null }; }
      if (url === '/api/mfa') return { enabled: window.mfaEnabled, recovery_codes_remaining: 5 };
      if (url === '/api/mfa/disable') { window.mfaEnabled = false; return {}; }
      if (url === '/api/backups') return { config: { enabled: false, interval_days: 1, time_of_day: '03:00', retention_days: 30, password_set: true, directory: 'instance/backups/owner_1/' }, files: [] };
      if (url === '/api/admin/users') return { registration_open: true, users: [state.user, { id: 2, username: 'member', display_name: '家庭成员', is_active: true }] };
      if (url === '/api/account' && options.body.new_password) throw new Error('当前密码不正确');
      if (url === '/api/account') return { user: { ...state.user, display_name: options.body.display_name } };
      throw new Error(`unexpected request ${url}`);
    };
    bindEvents();
    bindSecurityEvents();
  });
  await page.addScriptTag({ content: settingsScript });
  return { page, errors };
}

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`settings actions share one feedback pattern at ${viewport.width}px`, async () => {
    const browser = await chromium.launch({ channel: 'msedge', headless: true });
    try {
      const { page, errors } = await openPage(browser, viewport);

      // Sections load in parallel: admin users are requested while two-step status is still pending.
      await page.evaluate(() => { window.pending['/api/mfa'] = true; window.opening = openSettings(); });
      await page.waitForFunction(() => window.calls.includes('GET /api/admin/users'));
      assert.ok(await page.evaluate(() => window.calls.includes('GET /api/backups')));
      await page.evaluate(() => { release('/api/mfa'); return window.opening; });
      assert.match(await page.locator('#mfa-status').textContent(), /已开启/);
      assert.equal(await page.locator('#password-factor-label').isVisible(), true, 'two-step state drives the password form');

      // A failed password change reports inside its form, not as a toast, and unlocks the button.
      await page.locator('#password-form input[name="current_password"]').fill('wrong-password');
      await page.locator('#password-form input[name="new_password"]').fill('new-password-123');
      await page.locator('#password-form input[name="factor"]').fill('123456');
      await page.locator('#password-form button[type="submit"]').click();
      await page.waitForFunction(() => document.querySelector('#password-form .form-error').textContent);
      assert.equal(await page.locator('#password-form .form-error').textContent(), '当前密码不正确');
      assert.equal(await page.locator('#password-form button[type="submit"]').isDisabled(), false);
      assert.equal(await page.locator('.dialog-toast-region .toast.error').count(), 0);

      // A running save locks the form, so a second submit sends nothing.
      await page.evaluate(() => { window.pending['/api/account'] = true; });
      await page.locator('#profile-form input[name="display_name"]').fill('新昵称');
      await page.locator('#profile-form button[type="submit"]').click();
      assert.equal(await page.locator('#profile-form button[type="submit"]').isDisabled(), true);
      await page.evaluate(() => document.querySelector('#profile-form').requestSubmit());
      await page.evaluate(() => release('/api/account'));
      await page.waitForFunction(() => state.user.display_name === '新昵称');
      assert.equal(await page.evaluate(() => window.calls.filter(call => call === 'PATCH /api/account').length), 2, 'one password attempt and one nickname save');
      assert.equal(await page.locator('#user-display-name').textContent(), '新昵称');

      // Turning two-step verification off asks in the app's own dialog first.
      await page.locator('#settings-tab-security').click();
      await page.locator('#mfa-settings-form input[name="current_password"]').fill('owner-password');
      await page.locator('#mfa-settings-form input[name="factor"]').fill('123456');
      await page.locator('#mfa-disable-button').click();
      assert.equal(await page.locator('#confirm-dialog').evaluate(el => el.open), true);
      await page.locator('#confirm-dialog .secondary-button').click();
      assert.equal(await page.evaluate(() => window.calls.includes('POST /api/mfa/disable')), false, 'cancel sends nothing');
      await page.locator('#mfa-disable-button').click();
      await page.locator('#confirm-button').click();
      await page.waitForFunction(() => window.calls.includes('POST /api/mfa/disable'));
      await page.waitForFunction(() => document.querySelector('#mfa-status').textContent === '尚未开启');
      assert.equal(await page.locator('#password-factor-label').isHidden(), true);

      // Family account switches carry a readable name.
      await page.locator('#settings-tab-family').click();
      assert.equal(await page.locator('[data-user-active="2"]').getAttribute('aria-label'), '启用 家庭成员 的账号');

      // A ZIP password mismatch is reported inside the backup form.
      await page.locator('#settings-tab-data').click();
      await page.locator('#backup-form input[name="current_password"]').fill('old-zip-password');
      await page.locator('#backup-form input[name="password"]').fill('zip-password-1');
      await page.locator('#backup-form input[name="confirm_password"]').fill('zip-password-2');
      await page.locator('#backup-form button[type="submit"]').click();
      await page.waitForFunction(() => document.querySelector('#backup-form .form-error').textContent);
      assert.equal(await page.locator('#backup-form .form-error').textContent(), '两次输入的 ZIP 密码不一致');
      assert.equal(await page.evaluate(() => window.calls.includes('PUT /api/backups')), false);

      // A status refresh that answers late undoes neither a newer save nor an unsaved pick.
      await page.locator('#settings-tab-security').click();
      const idle = page.locator('#vault-idle-form');
      await idle.waitFor({ state: 'visible' });
      await page.evaluate(() => { window.pending['/api/vault'] = true; window.slowRefresh = refreshVaultIdle(); });
      const minutes = idle.locator('input[name="idle_minutes"]');
      // Out-of-range or fractional minutes are stopped in the page before any request.
      for (const bad of ['0', '1441', '2.5']) {
        await minutes.fill(bad);
        await idle.locator('input[name="password"]').fill('private-password123');
        await idle.locator('button').click();
        assert.equal(await minutes.evaluate(input => input.validity.valid), false, `${bad} is refused`);
      }
      assert.equal(await page.evaluate(() => window.calls.includes('PUT /api/vault/idle')), false);
      await minutes.fill('90');
      await idle.locator('input[name="password"]').fill('private-password123');
      await idle.locator('button').click();
      await page.waitForFunction(() => document.querySelector('#vault-idle-label').textContent === '90 分钟');
      await page.evaluate(() => { release('/api/vault'); return window.slowRefresh; });
      assert.equal(await page.locator('#vault-idle-label').textContent(), '90 分钟', 'a late refresh does not undo a newer save');
      assert.equal(await minutes.inputValue(), '90');
      assert.equal(await page.evaluate(() => window.pageIdle), 5400);
      await page.evaluate(() => { window.pending['/api/vault'] = true; window.slowRefresh = refreshVaultIdle(); });
      await minutes.fill('120');
      await page.evaluate(() => { release('/api/vault'); return window.slowRefresh; });
      assert.equal(await minutes.inputValue(), '120', 'a late refresh keeps an unsaved entry');
      await idle.locator('input[name="password"]').fill('private-password123');

      // Closing clears typed secrets and old errors.
      await page.locator('#settings-close').click();
      assert.equal(await page.locator('#settings-dialog').evaluate(el => el.open), false);
      // The dialog's close event runs in its own task.
      await page.waitForFunction(() => !document.querySelector('#backup-form input[name="password"]').value, null, { timeout: 2000 });
      const leftovers = await page.evaluate(() => ({
        secrets: [...document.querySelectorAll('#settings-dialog input[type="password"]')].map(input => input.value).filter(Boolean),
        errors: [...document.querySelectorAll('#settings-dialog .form-error')].map(error => error.textContent).filter(Boolean),
      }));
      assert.deepEqual(leftovers, { secrets: [], errors: [] });
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
    }
  });
}
