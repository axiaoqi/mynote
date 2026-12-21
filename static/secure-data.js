"use strict";

const vaultUi = { unlocked: false, configured: false, epoch: 0, lastActive: 0, lastTouch: 0, timer: null, busy: false, view: "all", createGroup: false, navigationOnly: false, settingsOnly: false, lockRequest: null, idleMs: 5 * 60 * 1000 };
// settingsOnly: opened from Settings to set or change the access password. Saving it unlocks the
// private area in the sidebar but keeps the user in Settings instead of switching areas.
// The auto-lock time is per user; the server reports it with vault status and private note lists.
function setVaultIdle(seconds) { if (seconds > 0) vaultUi.idleMs = seconds * 1000; }

function resetVaultForms() {
  $("#vault-unlock-form").reset(); $("#vault-password-form").reset();
}

function clearSensitiveUi() {
  vaultUi.epoch++; vaultUi.unlocked = false; clearTimeout(vaultUi.timer);
  resetVaultForms();
  state.privateNavigationUnlocked = false; state.privateGroups = [];
  if (state.area === "private" || state.currentNote?.is_private || state.notes.some(note => note.is_private)) clearPrivateWorkspace();
  else renderGroups();
  for (const id of ["#vault-dialog", "#export-dialog", "#zip-password-dialog"]) if ($(id).open) $(id).close();
  resetBackupUi();
}

function clearPrivateWorkspace() {
  clearTimeout(state.saveTimer); state.saveTimer = null;
  state.sessionEpoch++; state.area = "normal"; state.currentGroup = "home";
  state.currentNote = null; state.notes = []; state.groups = state.normalGroups || []; state.privateGroups = [];
  state.dirty = false; state.composing = false; state.pendingConflict = null;
  state.localConflictDraft = null; state.conflictServer = null; state.search = ""; els.search.value = "";
  els.clearSearch.classList.add("hidden"); els.search.placeholder = "搜索全部便签";
  clearEditor(); renderGroups(); renderGroupSelect(); renderNotes();
  els.listTitle.textContent = "首页"; els.emptyTrash.classList.add("hidden");
  closePrivateDialogs();
  persistLocation(); mobileView("list");
}

function closePrivateDialogs() {
  for (const dialog of [els.inputDialog, els.confirmDialog, els.conflict]) if (dialog.open) dialog.close("cancel");
  els.inputDialogField.value = ""; els.confirmMessage.textContent = "";
}

async function lockPrivateArea(notifyServer = true) {
  const wasPrivate = state.area === "private";
  vaultUi.epoch++; vaultUi.unlocked = false; clearTimeout(vaultUi.timer); resetVaultForms();
  state.privateGroups = [];
  state.privateNavigationUnlocked = false;
  if (wasPrivate) clearPrivateWorkspace();
  else {
    // A valid grant also permits private matches in ordinary search.
    const hadPrivate = state.currentNote?.is_private || state.notes.some(note => note.is_private);
    state.sessionEpoch++;
    state.notes = state.notes.filter(note => !note.is_private);
    if (state.currentNote?.is_private) {
      state.currentNote = null; state.localConflictDraft = null; state.conflictServer = null;
      state.pendingConflict = null; state.composing = false;
      clearEditor();
      if (els.conflict.open) els.conflict.close();
    }
    if (hadPrivate) closePrivateDialogs();
    renderNotes(); renderGroups(); renderGroupSelect();
  }
  if (notifyServer) {
    // api() holds back every request issued from here on until the lock has been
    // answered; otherwise a search sent right after locking can reach the server
    // first, still find the grant valid and bring private notes back.
    const request = api("/api/vault/lock", { method: "POST" });
    const pending = vaultUi.lockRequest = request.catch(() => {});
    try { await request; }
    catch (error) { toast(error.message, "error"); }
    finally { if (vaultUi.lockRequest === pending) vaultUi.lockRequest = null; }
  }
  if (state.user) {
    try { await loadNotes(); } catch (_) {}
  }
}

function syncPrivateExpiry(expiresAt, idleSeconds) {
  setVaultIdle(idleSeconds);
  if (!expiresAt) {
    if (vaultUi.unlocked) lockPrivateArea(false);
    return;
  }
  vaultUi.unlocked = true;
  state.privateNavigationUnlocked = true;
  renderNavigation();
  vaultUi.lastActive = expiresAt * 1000 - vaultUi.idleMs;
  armVaultTimer();
}

function armVaultTimer() {
  clearTimeout(vaultUi.timer);
  vaultUi.timer = setTimeout(() => lockPrivateArea(), Math.max(0, vaultUi.idleMs - (Date.now() - vaultUi.lastActive)));
}

async function vaultActivity(event) {
  const privateEditor = state.currentNote?.is_private && (!event || event.target.closest("#editor-shell"));
  if (!vaultUi.unlocked || (state.area !== "private" && !privateEditor) || document.visibilityState !== "visible") return;
  const now = Date.now();
  if (now - vaultUi.lastActive >= vaultUi.idleMs) { await lockPrivateArea(); return; }
  vaultUi.lastActive = now; armVaultTimer();
  if (now - vaultUi.lastTouch < 15000) return;
  vaultUi.lastTouch = now;
  const epoch = vaultUi.epoch;
  try { await api("/api/vault/touch", { method: "POST" }); }
  catch (error) { if (epoch === vaultUi.epoch) { await lockPrivateArea(false); toast(error.message, "error"); } }
}

async function activatePrivateArea() {
  const epoch = ++vaultUi.epoch;
  vaultUi.unlocked = true; vaultUi.lastActive = vaultUi.lastTouch = Date.now(); armVaultTimer();
  state.privateNavigationUnlocked = true;
  if (vaultUi.navigationOnly) {
    const data = await api("/api/groups?space=private");
    if (epoch !== vaultUi.epoch) return;
    state.privateGroups = data.groups;
    if (state.area === "private") state.groups = data.groups;
    navigationState.privateCollapsed = false; saveNavigationState(); renderGroups();
    if ($("#vault-dialog").open) $("#vault-dialog").close();
    return;
  }
  state.sessionEpoch++; state.area = "private"; state.currentNote = null; state.notes = []; state.groups = [];
  clearEditor();
  if (vaultUi.createGroup) { navigationState.privateCollapsed = false; saveNavigationState(); }
  if ($("#vault-dialog").open) $("#vault-dialog").close();
  if (els.settings.open) els.settings.close();
  await loadGroups();
  if (epoch !== vaultUi.epoch || state.area !== "private") return;
  const view = ["all", "home", "trash"].includes(vaultUi.view) || state.groups.some(group => String(group.id) === String(vaultUi.view)) ? vaultUi.view : "all";
  await selectView(view, false);
  if (epoch !== vaultUi.epoch) return;
  if (vaultUi.createGroup) { vaultUi.createGroup = false; await createGroup(); }
}

async function enterPrivateArea(view = "all", create = false, navigationOnly = false) {
  if (!(await flushSave())) return;
  vaultUi.view = view; vaultUi.createGroup = create; vaultUi.navigationOnly = navigationOnly; vaultUi.settingsOnly = false;
  const epoch = vaultUi.epoch;
  try {
    const status = await api("/api/vault");
    if (epoch !== vaultUi.epoch) return;
    vaultUi.configured = status.configured; setVaultIdle(status.idle_seconds);
    if (status.unlocked) {
      await api("/api/vault/touch", { method: "POST" });
      if (epoch === vaultUi.epoch) await activatePrivateArea();
    } else {
      if (state.area === "private") await lockPrivateArea(false);
      await showVault();
    }
  } catch (error) { toast(error.message, "error"); }
}

async function showVault() {
  resetVaultForms();
  if (!$("#vault-dialog").open) $("#vault-dialog").showModal();
  const epoch = ++vaultUi.epoch;
  try {
    const status = await api("/api/vault");
    if (epoch !== vaultUi.epoch || !$("#vault-dialog").open) return;
    vaultUi.configured = status.configured; setVaultIdle(status.idle_seconds);
    $("#vault-account-proof").classList.toggle("hidden", status.configured);
    $("#vault-account-proof input").required = !status.configured;
    $("#vault-old-proof").classList.toggle("hidden", !status.configured);
    $("#vault-old-proof input").required = status.configured;
    const settingsOnly = vaultUi.settingsOnly;
    $("#vault-password-panel").open = settingsOnly || !status.configured;
    $("#vault-unlock-form").classList.toggle("hidden", settingsOnly || !status.configured);
    $("#vault-status").textContent = !status.configured ? "首次使用，请验证登录密码并设置独立访问密码。"
      : settingsOnly ? "修改访问密码需要验证当前访问密码。保存后仍留在设置中。"
      : `验证独立密码后进入。连续 ${formatIdleMinutes(Math.round(vaultUi.idleMs / 60000))}未使用后自动锁定。`;
  } catch (error) { toast(error.message, "error"); }
}

function askZipPassword(message = "请输入 ZIP 解压密码") {
  const dialog = $("#zip-password-dialog"), form = $("#zip-password-form");
  form.reset(); $("#zip-password-tip").textContent = message;
  dialog.showModal(); form.elements.password.focus();
  return new Promise(resolve => {
    let value = null;
    function submit(event) { event.preventDefault(); value = form.elements.password.value; dialog.close(); }
    form.addEventListener("submit", submit);
    dialog.addEventListener("close", () => { form.removeEventListener("submit", submit); form.reset(); resolve(value); }, { once: true });
  });
}

function bindSecureDataEvents() {
  $("#vault-open").addEventListener("click", () => enterPrivateArea());
  $("#private-toggle").addEventListener("click", async () => {
    if (state.privateNavigationUnlocked && !navigationState.privateCollapsed) {
      navigationState.privateCollapsed = true; saveNavigationState(); closeGroupActionMenu(); renderNavigation();
    } else await enterPrivateArea("all", false, true);
  });
  $("#vault-settings-open").addEventListener("click", async () => {
    if (!canCloseSecurity() || !(await flushSave())) return;
    vaultUi.createGroup = false; vaultUi.view = "all";
    vaultUi.navigationOnly = vaultUi.settingsOnly = true;
    await showVault();
  });
  $("#vault-close").addEventListener("click", () => $("#vault-dialog").close());
  $("#vault-dialog").addEventListener("close", resetVaultForms);
  $("#private-lock").addEventListener("click", () => lockPrivateArea());
  $("#private-new-group").addEventListener("click", async () => {
    navigationState.privateCollapsed = false; saveNavigationState(); renderNavigation();
    if (state.area === "private") await createGroup();
    else await enterPrivateArea("all", true);
  });
  for (const type of ["pointerdown", "keydown", "input", "scroll"]) els.workspace.addEventListener(type, vaultActivity, { capture: true, passive: true });
  document.addEventListener("visibilitychange", async () => {
    if (document.visibilityState === "hidden") resetVaultForms();
    if (document.visibilityState === "visible" && vaultUi.unlocked) {
      if (Date.now() - vaultUi.lastActive >= vaultUi.idleMs) await lockPrivateArea();
      else {
        try { const status = await api("/api/vault"); if (!status.unlocked) await lockPrivateArea(false); }
        catch (_) { await lockPrivateArea(false); }
      }
    }
  });
  window.addEventListener("pagehide", clearSensitiveUi);
  for (const [id, endpoint] of [["#vault-unlock-form", "/api/vault/unlock"], ["#vault-password-form", "/api/vault/password"]]) {
    $(id).addEventListener("submit", async event => {
      event.preventDefault(); if (vaultUi.busy) return;
      const form = event.target, epoch = vaultUi.epoch; vaultUi.busy = true;
      try {
        await api(endpoint, { method: "POST", body: Object.fromEntries(new FormData(form)) });
        form.reset();
        if (epoch !== vaultUi.epoch || !$("#vault-dialog").open) return;
        const savedFromSettings = vaultUi.settingsOnly && id === "#vault-password-form";
        vaultUi.configured = true;
        await activatePrivateArea();
        if (savedFromSettings) { toast("访问密码已保存"); refreshVaultIdle().catch(() => {}); }
      } catch (error) { form.reset(); toast(error.message, "error"); }
      finally { vaultUi.busy = false; }
    });
  }
  $("#zip-password-close").addEventListener("click", () => $("#zip-password-dialog").close());
}

bindSecureDataEvents();
