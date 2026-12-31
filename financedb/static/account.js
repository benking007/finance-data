"use strict";

const accountElement = (id) => document.getElementById(id);
const quotaNumber = new Intl.NumberFormat("zh-CN");
const accountPath = location.pathname;
const nextPage = new URLSearchParams(location.search).get("next");
const nextPaths = {operations: "/operations", users: "/admin/users"};
const authSuffix = Object.hasOwn(nextPaths, nextPage) ? `?next=${nextPage}` : "";
let viewer = null;
let canRevokeApiKey = false;
let grantsEnabled = false;
let licenseRequired = false;
const grants = {catalog: null, user: null, saved: new Set(), saving: false, counts: new Map()};

function showAccountStatus(id, message = "", failed = false) {
  const target = accountElement(id);
  target.textContent = message;
  target.classList.toggle("error", failed);
}

function page(section, title) {
  document.title = `${title} · 金融数据台`;
  showAccountStatus("account-status");
  accountElement(section).hidden = false;
}

async function accountRequest(path, method = "GET", data) {
  const request = {method, cache: "no-store"};
  if (data !== undefined) {
    request.headers = {"Content-Type": "application/json"};
    request.body = JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(path, request);
  } catch {
    throw new Error("无法连接站点，请重试。");
  }
  if (response.status === 204) return null;
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(typeof body?.detail === "string" ? body.detail : `操作失败（${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function renderAccount(user) {
  accountElement("account-welcome").textContent = `${user.username} · ${user.is_admin ? "管理员" : "普通用户"}`;
  accountElement("account-user-admin-link").hidden = !user.is_admin;
  accountElement("account-limit").textContent = quotaNumber.format(user.daily_limit);
  accountElement("account-used").textContent = quotaNumber.format(user.used_today);
  accountElement("account-remaining").textContent = quotaNumber.format(user.remaining_today);
  accountElement("account-create-key").textContent = user.has_api_key ? "重置密钥" : "生成密钥";
  accountElement("account-revoke-key").hidden = !canRevokeApiKey || !user.has_api_key;
  accountElement("account-key-status").textContent = user.has_api_key
    ? `已启用 · ${user.api_key_mask || "••••"}` : "暂无密钥";
}

function clearIssuedKey() {
  accountElement("account-key-value").textContent = "";
  accountElement("account-new-key").hidden = true;
  showAccountStatus("account-copy-status");
}

async function submitCredentials(event, registering) {
  event.preventDefault();
  const form = event.currentTarget;
  const action = registering ? "register" : "login";
  const id = `account-${action}`;
  const username = accountElement(`${id}-name`).value.trim();
  const password = accountElement(`${id}-password`).value;
  if (registering && accountElement("account-register-confirm").value !== password) {
    showAccountStatus(`${id}-status`, "两次输入的密码不一致。", true);
    accountElement("account-register-confirm").focus();
    return;
  }
  if (registering && licenseRequired && !accountElement("account-register-accept").checked) {
    showAccountStatus(`${id}-status`, "请先阅读并同意许可与使用说明。", true);
    accountElement("account-register-accept").focus();
    return;
  }
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  showAccountStatus(`${id}-status`, registering ? "正在注册…" : "正在登录…");
  try {
    const payload = {username, password};
    if (registering && licenseRequired) payload.accepted_license = true;
    const {user} = await accountRequest(`/auth/${action}`, "POST", payload);
    form.reset();
    location.replace(user.is_admin && authSuffix ? nextPaths[nextPage] : "/account");
  } catch (error) {
    showAccountStatus(`${id}-status`, error.message, true);
    button.disabled = false;
  }
}

function appendCell(row, value, tag = "td") {
  const cell = document.createElement(tag);
  if (tag === "th") cell.scope = "row";
  cell.textContent = value;
  row.append(cell);
  return cell;
}

function renderUser(user) {
  const row = document.createElement("tr");
  appendCell(row, user.username, "th");
  appendCell(row, user.is_admin ? "管理员" : "普通用户");
  const used = appendCell(row, quotaNumber.format(user.used_today));
  const remaining = appendCell(row, quotaNumber.format(user.remaining_today));
  const limitCell = appendCell(row, "");
  const form = document.createElement("form");
  form.className = "account-limit-form";
  const limit = document.createElement("input");
  limit.type = "number";
  limit.step = "1";
  limit.min = "0";
  limit.max = "2147483647";
  limit.value = user.daily_limit;
  limit.required = true;
  limit.setAttribute("aria-label", `${user.username} 的每日额度`);
  const button = document.createElement("button");
  button.type = "submit";
  button.className = "button";
  button.textContent = "保存";
  button.disabled = true;
  limit.addEventListener("input", () => {
    button.disabled = !limit.validity.valid || Number(limit.value) === user.daily_limit;
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    limit.disabled = true;
    showAccountStatus("account-users-status", `正在保存 ${user.username} 的额度…`);
    try {
      const result = await accountRequest(`/auth/admin/users/${encodeURIComponent(user.id)}`, "PATCH", {daily_limit: Number(limit.value)});
      user = result.user;
      limit.value = user.daily_limit;
      used.textContent = quotaNumber.format(user.used_today);
      remaining.textContent = quotaNumber.format(user.remaining_today);
      showAccountStatus("account-users-status", `已保存 ${user.username} 的每日额度。`);
    } catch (error) {
      showAccountStatus("account-users-status", error.message, true);
      button.disabled = false;
    } finally {
      limit.disabled = false;
    }
  });
  form.append(limit, button);
  limitCell.append(form);
  if (grantsEnabled) {
    const tunnel = appendCell(row, "");
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = Boolean(user.tushare_realtime);
    toggle.setAttribute("aria-label", `${user.username} 允许穿透 Tushare 实时接口`);
    toggle.addEventListener("change", async () => {
      toggle.disabled = true;
      showAccountStatus("account-users-status", `正在保存 ${user.username} 的穿透权限…`);
      try {
        const result = await accountRequest(`/auth/admin/users/${encodeURIComponent(user.id)}/tushare-realtime`,
                                            "PUT", {allowed: toggle.checked});
        user.tushare_realtime = Boolean(result.allowed);
        toggle.checked = user.tushare_realtime;
        showAccountStatus("account-users-status",
          `${user.username} 的 Tushare 实时穿透已${user.tushare_realtime ? "开启" : "关闭"}。`);
      } catch (error) {
        toggle.checked = Boolean(user.tushare_realtime);
        showAccountStatus("account-users-status", error.message, true);
      } finally {
        toggle.disabled = false;
      }
    });
    tunnel.append(toggle);
  }
  if (grantsEnabled) {
    const grantCell = appendCell(row, "");
    const count = makeElement("span", `${quotaNumber.format(user.dataset_count ?? 0)} 个`);
    const manage = makeElement("button", "管理", "link-button");
    manage.type = "button";
    manage.setAttribute("aria-label", `管理 ${user.username} 的数据集授权`);
    manage.addEventListener("click", () => void openGrants(user));
    grants.counts.set(user.id, count);
    grantCell.append(count, " ", manage);
  }
  return row;
}

function makeElement(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function grantBoxes() {
  return [...accountElement("account-grants-categories").querySelectorAll("input[data-dataset]")];
}

function updateGrantControls() {
  const boxes = grantBoxes();
  const checked = new Set(boxes.filter((box) => box.checked).map((box) => box.dataset.dataset));
  for (const group of accountElement("account-grants-categories").querySelectorAll(".grants-category")) {
    const items = [...group.querySelectorAll("input[data-dataset]")];
    const selected = items.filter((box) => box.checked).length;
    const all = group.querySelector("input[data-category]");
    all.checked = selected === items.length;
    all.indeterminate = selected > 0 && selected < items.length;
    group.querySelector(".grants-category-count").textContent = `${selected}/${items.length}`;
  }
  const saved = grants.saved;
  const dirty = checked.size !== saved.size || [...checked].some((id) => !saved.has(id));
  accountElement("account-grants-count").textContent =
    `已选 ${quotaNumber.format(checked.size)} / ${quotaNumber.format(boxes.length)}${dirty ? "，未保存" : ""}`;
  accountElement("account-grants-save").disabled = !dirty || grants.saving;
}

function filterGrants() {
  const term = accountElement("account-grants-search").value.trim().toLowerCase();
  for (const group of accountElement("account-grants-categories").querySelectorAll(".grants-category")) {
    let visible = 0;
    for (const label of group.querySelectorAll(".grants-items label")) {
      const match = !term || label.dataset.search.includes(term);
      label.hidden = !match;
      visible += match;
    }
    group.hidden = visible === 0;
  }
}

function renderGrants(datasets) {
  grants.saved = new Set(datasets);
  const groups = new Map();
  for (const item of grants.catalog) {
    if (!groups.has(item.category)) groups.set(item.category, []);
    groups.get(item.category).push(item);
  }
  accountElement("account-grants-categories").replaceChildren(...[...groups].map(([category, items]) => {
    const group = makeElement("fieldset", undefined, "grants-category");
    const legend = makeElement("legend");
    const all = makeElement("label", undefined, "checkbox");
    const allBox = makeElement("input");
    allBox.type = "checkbox";
    allBox.dataset.category = category;
    allBox.addEventListener("change", () => {
      for (const box of group.querySelectorAll("input[data-dataset]")) {
        if (!box.closest("label").hidden) box.checked = allBox.checked;
      }
      updateGrantControls();
    });
    all.append(allBox, makeElement("span", `全选 ${category}`), makeElement("span", "", "muted fine grants-category-count"));
    legend.append(all);
    const list = makeElement("div", undefined, "grants-items");
    for (const item of items) {
      const label = makeElement("label", undefined, "checkbox");
      label.dataset.search = `${item.id} ${item.title}`.toLowerCase();
      const box = makeElement("input");
      box.type = "checkbox";
      box.dataset.dataset = item.id;
      box.checked = grants.saved.has(item.id);
      box.addEventListener("change", updateGrantControls);
      label.append(box, makeElement("span", item.title), makeElement("code", item.id));
      list.append(label);
    }
    group.append(legend, list);
    return group;
  }));
  filterGrants();
  updateGrantControls();
}

async function openGrants(user) {
  const panel = accountElement("account-grants");
  showAccountStatus("account-grants-status", `正在读取 ${user.username} 的授权…`);
  try {
    if (!grants.catalog) grants.catalog = (await accountRequest("/auth/admin/datasets")).datasets;
    const result = await accountRequest(`/auth/admin/users/${encodeURIComponent(user.id)}/datasets`);
    grants.user = {id: result.user_id, username: result.username};
    accountElement("account-grants-title").textContent = result.username;
    panel.hidden = false;
    renderGrants(result.datasets);
    showAccountStatus("account-grants-status", result.datasets.length ? "" : `${result.username} 目前没有任何数据集授权。`);
    panel.scrollIntoView({block: "start"});
  } catch (error) {
    panel.hidden = !grants.user;
    showAccountStatus("account-users-status", error.message, true);
  }
}

accountElement("account-grants-search").addEventListener("input", filterGrants);
accountElement("account-grants-clear").addEventListener("click", () => {
  for (const box of grantBoxes()) box.checked = false;
  updateGrantControls();
});
accountElement("account-grants-close").addEventListener("click", () => {
  accountElement("account-grants").hidden = true;
  grants.user = null;
});
accountElement("account-grants-editor").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (accountElement("account-grants-save").disabled || !grants.user) return;
  const {id, username} = grants.user;
  const datasets = grantBoxes().filter((box) => box.checked).map((box) => box.dataset.dataset);
  grants.saving = true;
  updateGrantControls();
  showAccountStatus("account-grants-status", `正在保存 ${username} 的授权…`);
  try {
    const result = await accountRequest(`/auth/admin/users/${encodeURIComponent(id)}/datasets`, "PUT", {datasets});
    grants.saved = new Set(result.datasets);
    const count = grants.counts.get(result.user_id);
    if (count) count.textContent = `${quotaNumber.format(result.datasets.length)} 个`;
    showAccountStatus("account-grants-status",
      `已保存 ${result.username} 的授权，共 ${quotaNumber.format(result.datasets.length)} 个数据集。`);
  } catch (error) {
    showAccountStatus("account-grants-status", error.message, true);
  } finally {
    grants.saving = false;
    updateGrantControls();
  }
});

accountElement("account-login-form").addEventListener("submit", (event) => void submitCredentials(event, false));
accountElement("account-register-form").addEventListener("submit", (event) => void submitCredentials(event, true));
accountElement("account-register-link").querySelector("a").href = `/register${authSuffix}`;
accountElement("account-signin-link").href = `/login${authSuffix}`;

accountElement("account-logout").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await accountRequest("/auth/logout", "POST");
    clearIssuedKey();
    location.replace("/login");
  } catch (error) {
    showAccountStatus("account-status", error.message, true);
    button.disabled = false;
  }
});

accountElement("account-create-key").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (viewer.has_api_key && !window.confirm("重置会立即停用现有密钥。确定继续吗？")) return;
  const revoke = accountElement("account-revoke-key");
  button.disabled = true;
  revoke.disabled = true;
  clearIssuedKey();
  showAccountStatus("account-key-feedback", "正在生成密钥…");
  try {
    const result = await accountRequest("/account/api-key", "POST");
    viewer = result.user;
    renderAccount(viewer);
    accountElement("account-key-value").textContent = result.api_key;
    accountElement("account-new-key").hidden = false;
    showAccountStatus("account-key-feedback");
  } catch (error) {
    showAccountStatus("account-key-feedback", error.message, true);
  } finally {
    button.disabled = false;
    revoke.disabled = false;
  }
});

accountElement("account-revoke-key").addEventListener("click", async (event) => {
  if (!window.confirm("撤销后，现有密钥将立即失效。确定继续吗？")) return;
  const button = event.currentTarget;
  const create = accountElement("account-create-key");
  button.disabled = true;
  create.disabled = true;
  try {
    const result = await accountRequest("/account/api-key", "DELETE");
    viewer = result.user;
    clearIssuedKey();
    renderAccount(viewer);
    showAccountStatus("account-key-feedback", "密钥已撤销。");
  } catch (error) {
    showAccountStatus("account-key-feedback", error.message, true);
  } finally {
    button.disabled = false;
    create.disabled = false;
  }
});

accountElement("account-copy-key").addEventListener("click", async () => {
  const code = accountElement("account-key-value");
  if (!code.textContent) return;
  try {
    await navigator.clipboard.writeText(code.textContent);
    showAccountStatus("account-copy-status", "已复制。");
  } catch {
    const range = document.createRange();
    range.selectNodeContents(code);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    showAccountStatus("account-copy-status", "已选中密钥，请使用复制快捷键。");
  }
});

window.addEventListener("pagehide", clearIssuedKey);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});

async function initializeAccount() {
  try {
    const session = await accountRequest("/auth/session");
    viewer = session.user;
    canRevokeApiKey = Boolean(session.can_revoke_api_key);
    grantsEnabled = Boolean(session.dataset_grants);
    licenseRequired = Boolean(session.license_required);
    const licenseBox = accountElement("account-register-license");
    if (licenseBox) {
      licenseBox.hidden = !licenseRequired;
      accountElement("account-register-accept").required = false;
    }
    accountElement("account-nav").hidden = !viewer;
    if (accountPath === "/account") accountElement("account-nav").setAttribute("aria-current", "page");
    accountElement("account-logout").hidden = !viewer;
    accountElement("account-operations-nav").hidden = !(viewer?.is_admin && session.operations);
    if (viewer && (accountPath === "/login" || accountPath === "/register")) {
      location.replace(viewer.is_admin && authSuffix ? nextPaths[nextPage] : "/account");
    } else if (accountPath === "/login") {
      page("account-login", "登录");
    } else if (accountPath === "/register") {
      page("account-register", "注册账户");
    } else if (!viewer) {
      location.replace(accountPath === "/admin/users" ? "/login?next=users" : "/login");
    } else if (accountPath === "/admin/users" && !viewer.is_admin) {
      showAccountStatus("account-status", "此页面仅供管理员访问。", true);
    } else if (accountPath === "/admin/users") {
      page("account-users", "用户管理");
      showAccountStatus("account-users-status", "正在读取用户…");
      if (grantsEnabled) {
        accountElement("account-grants-column").hidden = false;
        accountElement("account-tushare-column").hidden = false;
        accountElement("account-users-lead").textContent = "查看用户的调用情况，调整每日 API 额度、数据集授权，以及是否允许穿透 Tushare 实时接口。默认不穿透。";
      }
      const result = await accountRequest("/auth/admin/users");
      accountElement("account-user-rows").replaceChildren(...result.users.map(renderUser));
      showAccountStatus("account-users-status", result.users.length ? "" : "暂无用户。");
    } else {
      renderAccount(viewer);
      page("account-overview", "我的账户");
    }
  } catch (error) {
    showAccountStatus("account-status", error.message, true);
    showAccountStatus("account-users-status");
  }
}

void initializeAccount();
