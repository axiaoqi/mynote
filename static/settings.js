"use strict";

// Settings dialog: tabs, account, two-step verification, imports and exports, backups and
// family accounts. Loads after app.js (state, api, toast, runForm, confirmAction, securityUi)
// and before secure-data.js, whose settings entry asks canCloseSecurity() first.

const settingsUi = {
  vaultIdleVersion: 0,
  dialog: $("#settings-dialog"),
  body: $("#settings-dialog .settings-body"),
  tabs: $("#settings-tabs"),
  adminSection: $("#admin-section"),
  adminUsers: $("#admin-user-list"),
  registrationToggle: $("#registration-toggle"),
  tab: "account", // The last tab stays selected for this page session.
  mfaEnabled: false,
  exportKind: "backup",
};

// ---- Dialog and tabs ----

function settingsTabs() { return $$("[role='tab']", settingsUi.tabs); }

function selectSettingsTab(name, focus = false) {
  const visible = settingsTabs().filter(tab => !tab.hidden);
  const target = visible.find(tab => tab.dataset.settingsTab === name) || visible[0];
  for (const tab of settingsTabs()) {
    const selected = tab === target;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    $(`#${tab.getAttribute("aria-controls")}`).hidden = !selected;
  }
  settingsUi.tab = target.dataset.settingsTab;
  settingsUi.body.scrollTop = 0;
  if (focus) target.focus();
}

function switchSettingsTab(name, focus = false) {
  // Pending recovery codes and running security requests keep the security tab in view.
  if (name !== settingsUi.tab && !canCloseSecurity()) return;
  selectSettingsTab(name, focus);
}

function canCloseSecurity() {
  if (securityUi.busy) { toast("正在处理安全设置，请稍候"); return false; }
  if (securityUi.codesPending) { toast("请先保存恢复码，并点击“我已安全保存”"); return false; }
  return true;
}

async function openSettings() {
  const user = state.user;
  $("#profile-form input[name='display_name']").value = user.display_name;
  $("#settings-tab-family").hidden = !user.is_admin;
  settingsUi.adminSection.classList.toggle("hidden", !user.is_admin);
  selectSettingsTab(settingsUi.tab);
  settingsUi.dialog.showModal();
  // Each section loads on its own and reports its own failure.
  await Promise.allSettled([refreshMfa(), refreshBackupSettings(), refreshVaultIdle(), user.is_admin ? refreshAdminUsers() : null]);
}

// Leave nothing sensitive or stale behind when the dialog closes.
function resetSettingsForms() {
  clearBinding();
  $("#password-form").reset();
  $("#mfa-settings-form").reset();
  const backup = $("#backup-form");
  for (const name of ["current_password", "password", "confirm_password"]) backup.elements[name].value = "";
  const idleForm = $("#vault-idle-form");
  idleForm.elements.password.value = "";
  delete idleForm.dataset.dirty;
  for (const error of $$(".form-error", settingsUi.dialog)) error.textContent = "";
  $("#mfa-recovery-codes").value = "";
  $("#mfa-recovery-panel").classList.add("hidden");
  securityUi.codesPending = false;
}

// ---- Account ----

function factorBody(value = "") {
  const factor = String(value).trim();
  return /^[0-9]{6}$/.test(factor) ? { code: factor } : { recovery_code: factor };
}

async function saveProfile(form) {
  const data = await api("/api/account", { method: "PATCH", body: { display_name: form.elements.display_name.value } });
  state.user = data.user;
  $("#user-display-name").textContent = data.user.display_name;
  $("#user-avatar").textContent = [...data.user.display_name][0];
}

async function changePassword(form) {
  if (!(await flushSave())) return false;
  const body = Object.fromEntries(new FormData(form));
  Object.assign(body, factorBody(body.factor));
  await api("/api/account", { method: "PATCH", body });
  form.reset();
}

async function logout() {
  if (!canCloseSecurity() || !(await flushSave())) return;
  try {
    await api("/api/logout", { method: "POST" });
    await api("/api/session");
  } catch (_) {}
  settingsUi.dialog.close();
  showAuth();
}

// ---- Two-step verification ----

function renderMfa(data) {
  settingsUi.mfaEnabled = data.enabled;
  $("#mfa-status").textContent = data.enabled
    ? `已开启 · 剩余 ${data.recovery_codes_remaining} 个恢复码。更换验证器请先关闭，再重新绑定。`
    : "尚未开启";
  $("#mfa-setup-button").classList.toggle("hidden", data.enabled);
  for (const id of ["#mfa-codes-button", "#mfa-disable-button", "#mfa-proof-label"]) $(id).classList.toggle("hidden", !data.enabled);
  $("#mfa-proof-label input").required = data.enabled;
  renderPasswordFactor();
}

// Changing the password needs a verification code only while two-step verification is on.
function renderPasswordFactor() {
  $("#password-factor-label").classList.toggle("hidden", !settingsUi.mfaEnabled);
  $("#password-factor-label input").required = settingsUi.mfaEnabled;
}

async function refreshMfa() {
  const buttons = ["#mfa-setup-button", "#mfa-codes-button", "#mfa-disable-button"].map(id => $(id));
  buttons.forEach(button => button.disabled = true);
  try {
    renderMfa(await api("/api/mfa"));
    buttons.forEach(button => button.disabled = false);
  } catch (error) {
    $("#mfa-status").textContent = "读取二次验证状态失败，请关闭设置后重试";
    toast(error.message, "error");
  }
}

function clearBinding() {
  $("#mfa-binding-form").reset();
  $("#mfa-binding-form").classList.add("hidden");
  $("#mfa-qr").removeAttribute("src");
  $("#mfa-secret").value = "";
}

function displayRecoveryCodes(codes) {
  securityUi.codesPending = true;
  $("#mfa-recovery-codes").value = codes.join("\n");
  $("#mfa-recovery-panel").classList.remove("hidden");
  $("#mfa-recovery-panel").scrollIntoView({ block: "nearest" });
}

const mfaConfirmations = {
  disable: ["关闭二次验证", "关闭后，登录将只需密码。确定关闭二次验证？", "关闭"],
  "recovery-codes": ["重新生成恢复码", "重新生成后，所有旧恢复码立即失效。继续？", "重新生成"],
};

async function submitMfaSettings(form, action) {
  if (securityUi.codesPending) { toast("请先保存当前恢复码"); return; }
  if (!["setup", "disable", "recovery-codes"].includes(action)) return;
  if (mfaConfirmations[action] && !(await confirmAction(...mfaConfirmations[action]))) return;
  await runForm(form, async () => {
    if (!(await flushSave())) return false;
    const body = Object.fromEntries(new FormData(form));
    Object.assign(body, factorBody(body.factor));
    const data = await api(`/api/mfa/${action}`, { method: "POST", body });
    form.reset();
    clearBinding();
    if (action === "setup") {
      $("#mfa-secret").value = data.secret;
      $("#mfa-qr").src = data.qr_code;
      $("#mfa-binding-form .form-error").textContent = "";
      $("#mfa-binding-form").classList.remove("hidden");
      $("#mfa-binding-form input[name='code']").focus();
      return false;
    }
    await refreshMfa();
    if (data.recovery_codes) displayRecoveryCodes(data.recovery_codes);
  }, { security: true, success: action === "disable" ? "二次验证已关闭，其他设备已退出" : "恢复码已更新，其他设备已退出" });
}

async function confirmMfaBinding(form) {
  if (!(await flushSave())) return false;
  const data = await api("/api/mfa/enable", { method: "POST", body: Object.fromEntries(new FormData(form)) });
  clearBinding();
  await refreshMfa();
  displayRecoveryCodes(data.recovery_codes);
}

function downloadRecoveryCodes() {
  const content = `MyNote 恢复码 · ${state.user.username}\n每个只能使用一次，请单独安全保存。\n\n${$("#mfa-recovery-codes").value}\n`;
  const url = URL.createObjectURL(new Blob([content], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url; link.download = "mynote-recovery-codes.txt";
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function acknowledgeRecoveryCodes() {
  securityUi.codesPending = false;
  $("#mfa-recovery-codes").value = "";
  $("#mfa-recovery-panel").classList.add("hidden");
}

// ---- Imports and exports ----

function openExport(kind) {
  settingsUi.exportKind = kind;
  const form = $("#export-form"), json = kind === "json";
  form.reset(); $(".form-error", form).textContent = "";
  $("#export-password-fields").classList.toggle("hidden", json);
  form.elements.password.required = form.elements.confirm_password.required = !json;
  $("#export-title").textContent = json ? "导出 JSON" : "导出加密 ZIP";
  $("#export-tip").textContent = json ? "JSON 文件不加密，包含账号密码时会以明文导出。请妥善保存。" : "输入密码才能解压 ZIP；请另行保管密码。包含账号密码中的便签时，请先解锁“账号密码”。AES ZIP 可用 7-Zip、WinRAR 等工具解压。";
  $("#export-dialog").showModal();
}

async function downloadExport(form) {
  const kind = settingsUi.exportKind, json = kind === "json", sessionEpoch = state.sessionEpoch;
  if (!json && form.elements.password.value !== form.elements.confirm_password.value) throw new Error("两次输入的 ZIP 密码不一致");
  if (!(await flushSave())) return false;
  const response = await fetch(`/api/export/${kind}`, json ? { credentials: "same-origin", cache: "no-store" } : {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": state.csrf }, body: JSON.stringify({ password: form.elements.password.value }),
  });
  if (!response.ok) { const data = await response.json(); throw new Error(data.error || "导出失败"); }
  const blob = await response.blob();
  if (sessionEpoch !== state.sessionEpoch) return false;
  const url = URL.createObjectURL(blob), link = document.createElement("a");
  link.href = url; link.download = json ? "mynote-export.json" : kind === "markdown" ? "mynote-markdown.zip" : "mynote-full-backup.zip";
  document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  $("#export-dialog").close();
}

// ---- Automatic backups ----

// Private-area auto-lock time. The form appears once an access password exists.
// A status refresh that answers late never replaces a time the user has picked
// (dataset.dirty) or one saved after the refresh was sent (vaultIdleVersion).
function renderVaultIdle(status) {
  const minutes = Math.round((status.idle_seconds || 300) / 60), form = $("#vault-idle-form");
  $("#vault-idle-label").textContent = formatIdleMinutes(minutes);
  form.classList.toggle("hidden", !status.configured);
  if (form.dataset.dirty !== "true") form.elements.idle_minutes.value = String(minutes);
}

async function refreshVaultIdle() {
  const version = settingsUi.vaultIdleVersion;
  const status = await api("/api/vault");
  if (version !== settingsUi.vaultIdleVersion) return;
  setVaultIdle(status.idle_seconds);
  renderVaultIdle(status);
}

async function saveVaultIdle(form) {
  const body = { idle_minutes: Number(form.elements.idle_minutes.value), password: form.elements.password.value };
  form.elements.password.value = "";
  settingsUi.vaultIdleVersion++;
  const data = await api("/api/vault/idle", { method: "PUT", body });
  delete form.dataset.dirty;
  setVaultIdle(data.idle_seconds);
  $("#vault-idle-label").textContent = formatIdleMinutes(body.idle_minutes);
  syncPrivateExpiry(data.vault_expires_at);
}

async function refreshBackupSettings() {
  const userId = state.user?.id;
  try {
    const data = await api("/api/backups");
    if (userId !== state.user?.id) return;
    const form = $("#backup-form"), config = data.config;
    $("#backup-directory").textContent = config.directory || "instance/backups/用户名_账号编号/";
    form.elements.enabled.checked = Boolean(config.enabled);
    for (const key of ["interval_days", "time_of_day", "retention_days"]) form.elements[key].value = config[key];
    form.elements.password.required = !config.password_set;
    form.dataset.passwordSet = String(Boolean(config.password_set));
    $("#backup-current-password-label").classList.toggle("hidden", !config.password_set);
    form.elements.current_password.value = "";
    form.elements.current_password.required = false;
    form.elements.password.placeholder = config.password_set ? "已设置；留空保留原密码" : "尚未设置，请输入 ZIP 解压密码";
    $("#backup-password-status").textContent = config.password_set ? "ZIP 解压密码已设置。修改密码需验证原密码；保存后新备份使用新密码，旧备份仍使用旧密码。" : "ZIP 解压密码尚未设置，请输入并确认后保存。";
    form.elements.password.value = form.elements.confirm_password.value = "";
    const formatTime = value => new Date(value * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" });
    $("#backup-status").textContent = config.last_error || `${config.last_success ? `上次成功生成：${formatTime(config.last_success)}。` : "尚未生成备份。"}${config.enabled && config.next_run ? `下次备份：${formatTime(config.next_run)}（北京时间）` : "自动备份未开启。"}`;
    renderBackupFiles(data.files);
  } catch (error) { toast(error.message, "error"); }
}

function renderBackupFiles(files) {
  const list = $("#backup-files"); list.replaceChildren();
  if (!files.length) { list.textContent = "暂无可用备份"; return; }
  for (const file of files) {
    const link = document.createElement("a"); link.href = `/api/backups/${file.id}`;
    link.textContent = `${file.filename} · ${(file.size / 1024).toFixed(1)} KB`;
    link.download = file.filename; list.append(link);
  }
}

// Called when the page is hidden for good, so no backup details stay in the DOM.
function resetBackupUi() {
  $("#backup-form").reset();
  $("#backup-files").replaceChildren();
}

async function saveBackupSettings(form) {
  const data = Object.fromEntries(new FormData(form));
  data.enabled = form.elements.enabled.checked;
  if (data.password !== data.confirm_password) throw new Error("两次输入的 ZIP 密码不一致");
  await api("/api/backups", { method: "PUT", body: data });
  await refreshBackupSettings();
}

async function runBackupNow() {
  await api("/api/backups/run", { method: "POST" });
  await refreshBackupSettings();
}

// Reload only the file list, so unsaved schedule edits stay in the form.
async function refreshBackupFiles() {
  const userId = state.user?.id;
  const data = await api("/api/backups");
  if (userId === state.user?.id) renderBackupFiles(data.files);
}

// ---- Family accounts (admin only) ----

async function refreshAdminUsers() {
  try {
    const data = await api("/api/admin/users");
    settingsUi.registrationToggle.checked = data.registration_open;
    renderAdminUsers(data.users);
  } catch (error) { toast(error.message, "error"); }
}

function renderAdminUsers(users) {
  settingsUi.adminUsers.innerHTML = users.map(user => {
    const name = escapeHtml(user.display_name);
    const control = user.id === state.user.id
      ? '<small>当前账号</small>'
      : `<label class="switch-row" title="启用账号"><input type="checkbox" data-user-active="${user.id}" aria-label="启用 ${name} 的账号" ${user.is_active ? "checked" : ""}><span class="switch"></span></label>`;
    return `
    <div class="admin-user">
      <span class="avatar">${escapeHtml([...user.display_name][0] || "?")}</span>
      <span class="user-copy"><strong>${name} ${user.is_admin ? '<span class="admin-badge">管理员</span>' : ""}</strong><small>@${escapeHtml(user.username)}</small></span>
      ${control}
    </div>`;
  }).join("");
}

async function setRegistrationOpen(open) {
  try {
    const data = await api("/api/admin/registration", { method: "PATCH", body: { open } });
    state.registrationOpen = data.registration_open;
    toast(data.registration_open ? "已开放注册" : "已关闭注册");
  } catch (error) { settingsUi.registrationToggle.checked = !open; toast(error.message, "error"); }
}

async function setUserActive(input) {
  try {
    await api(`/api/admin/users/${input.dataset.userActive}`, { method: "PATCH", body: { is_active: input.checked } });
    toast(input.checked ? "账号已启用" : "账号已停用");
  } catch (error) { input.checked = !input.checked; toast(error.message, "error"); }
}

// ---- Events ----

function bindSettingsEvents() {
  const submit = (selector, action, options) => $(selector).addEventListener("submit", event => {
    event.preventDefault();
    runForm(event.target, () => action(event.target), options);
  });

  $("#user-menu-button").addEventListener("click", openSettings);
  $("#settings-close").addEventListener("click", () => { if (canCloseSecurity()) settingsUi.dialog.close(); });
  settingsUi.dialog.addEventListener("cancel", event => { if (!canCloseSecurity()) event.preventDefault(); });
  settingsUi.dialog.addEventListener("close", resetSettingsForms);
  window.addEventListener("beforeunload", event => {
    if (securityUi.codesPending || securityUi.busy) { event.preventDefault(); event.returnValue = ""; }
  });
  settingsUi.tabs.addEventListener("click", event => {
    const tab = event.target.closest("[role='tab']");
    if (tab) switchSettingsTab(tab.dataset.settingsTab);
  });
  settingsUi.tabs.addEventListener("keydown", event => {
    const tabs = settingsTabs().filter(tab => !tab.hidden);
    const index = tabs.findIndex(tab => tab.dataset.settingsTab === settingsUi.tab);
    const next = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    switchSettingsTab(tabs[(next + tabs.length) % tabs.length].dataset.settingsTab, true);
  });

  submit("#profile-form", saveProfile, { success: "昵称已更新" });
  submit("#password-form", changePassword, { success: "密码已更新" });
  $("#logout-button").addEventListener("click", logout);

  $("#mfa-settings-form").addEventListener("submit", event => {
    event.preventDefault();
    submitMfaSettings(event.target, event.submitter?.value);
  });
  submit("#mfa-binding-form", confirmMfaBinding, { security: true, success: "二次验证已开启，其他设备已退出" });
  $("#mfa-download-codes").addEventListener("click", downloadRecoveryCodes);
  $("#mfa-ack-codes").addEventListener("click", acknowledgeRecoveryCodes);

  $("#import-button").addEventListener("click", () => els.importInput.click());
  els.importInput.addEventListener("change", () => importFile(els.importInput.files[0]));
  $$("[data-export]", settingsUi.dialog).forEach(button => button.addEventListener("click", () => openExport(button.dataset.export)));
  $("#export-close").addEventListener("click", () => { $("#export-form").reset(); $("#export-dialog").close(); });
  $("#export-dialog").addEventListener("close", () => $("#export-form").reset());
  submit("#export-form", downloadExport);

  submit("#backup-form", saveBackupSettings, { success: "备份设置已保存" });
  submit("#vault-idle-form", saveVaultIdle, { success: "自动锁定时间已保存" });
  $("#vault-idle-form").elements.idle_minutes.addEventListener("input", event => { event.target.form.dataset.dirty = "true"; });
  $("#backup-form input[name='password']").addEventListener("input", () => {
    const form = $("#backup-form");
    form.elements.current_password.required = form.dataset.passwordSet === "true" && form.elements.password.value.length > 0;
  });
  const backupFiles = $("#backup-files-section");
  $("#backup-now").addEventListener("click", () => runForm(backupFiles, runBackupNow, { success: "加密备份已生成" }));
  $("#backup-refresh").addEventListener("click", () => runForm(backupFiles, refreshBackupFiles));

  settingsUi.registrationToggle.addEventListener("change", () => setRegistrationOpen(settingsUi.registrationToggle.checked));
  settingsUi.adminUsers.addEventListener("change", event => {
    const input = event.target.closest("[data-user-active]");
    if (input) setUserActive(input);
  });
}

bindSettingsEvents();
