"use strict";

const element = (id) => document.getElementById(id);
const number = new Intl.NumberFormat("zh-CN");
const beijingDate = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai", dateStyle: "short"});
const app = {
  config: null,
  key: "",
  keyPrompt: false,
  catalogStarted: false,
  datasets: [],
  sourceCatalog: null,
  selectedSource: null,
  expandedCatalog: new Set(),
  catalogDatabaseError: false,
  selected: null,
  details: null,
  catalogRequest: 0,
  rowRequest: 0,
  detailRequest: 0,
  query: null,
  cursors: [null],
  page: 0,
  rows: [],
  ops: null,
  opsBusy: false,
  targetDirty: false,
  targetSubmitting: false,
  fullJob: null,
  historyTree: null,
  historyTreeLoading: false,
  historyTable: null,
  historyCoverageRequest: null,
  freshness: null,
  freshnessCheckId: null,
  freshnessRequest: null,
  tableRefreshPending: new Set(),
  tableRefreshErrors: new Map(),
  tableScheduleRows: new Map(),
  tableFilter: tableScheduleFilter.parse(location.search),
  tableStateButtons: new Map(),
  tableBatch: [],
  scheduleCards: new Map(),
};

const opsPoll = {controller: null, fullDue: 0, retryAt: 0, failures: 0, submitted: new Map()};
const OPS_PROGRESS_MS = 2000;
const OPS_FULL_MS = 10000;

const jobModes = {sample: "样本验证", history: "历史回补", incremental: "增量采集"};
const statuses = {
  waiting: "等待", waiting_token: "等待 Token", pending: "等待", running: "运行中", queued: "排队中", starting: "正在启动",
  stopping: "正在停止", cancelling: "正在停止", stopped: "已停止", cancelled: "已停止",
  completed: "已完成", complete: "已完成", initialized: "已初始化", success: "成功", failed: "失败",
  partial: "部分完成", skipped: "已跳过", blocked: "受阻", interrupted: "已中断", unsupported: "未适配",
  unstarted: "待开始", done: "已完成", empty: "无新增", idle: "待开始", retired: "已停用",
};

const DATE_RESET_MAX_DAYS = 31;
const BACKFILL_CODE_LIMIT = 200;
const BACKFILL_CODE_PATTERN = /^[0-9A-Z][0-9A-Z._-]{0,31}$/;
const BACKFILL_CODE_SEPARATORS = /[\s,，、;；]+/;

function node(tag, content, className) {
  const result = document.createElement(tag);
  if (content !== undefined) result.textContent = content;
  if (className) result.className = className;
  return result;
}

function feedback(id, message = "", isError = false) {
  const target = typeof id === "string" ? element(id) : id;
  target.textContent = message;
  target.classList.toggle("error", isError);
}

function pill(id, label, state = "") {
  const target = typeof id === "string" ? element(id) : id;
  target.textContent = label;
  target.dataset.state = state;
}

function display(value) {
  if (value === undefined || value === null || value === "") return "—";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function displayDate(value) {
  const text = display(value);
  return /^\d{8}$/.test(text) ? `${text.slice(0, 4)}-${text.slice(4, 6)}-${text.slice(6)}` : text;
}

function displayTime(value, timeStyle = "short") {
  if (!value) return "—";
  const time = new Date(value);
  if (Number.isNaN(time.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle, timeZone: "Asia/Shanghai"}).format(time);
}

function kv(target, pairs) {
  target.replaceChildren(...pairs.map(([key, value]) => {
    const item = node("div");
    item.append(node("dt", key), node("dd", value));
    return item;
  }));
}

function asTable(target, header, rows, empty, dataTable = false) {
  target.replaceChildren();
  if (!rows.length) {
    target.append(node("p", empty, "empty"));
    return;
  }
  const table = node("table", undefined, dataTable ? "data-table" : "");
  const headings = node("tr");
  for (const label of header) {
    const cell = node("th", label);
    cell.scope = "col";
    headings.append(cell);
  }
  const head = node("thead");
  head.append(headings);
  const body = node("tbody");
  for (const row of rows) {
    const line = node("tr");
    for (const value of row) {
      const cell = node("td");
      if (value instanceof Node) {
        cell.append(value);
      } else {
        cell.textContent = display(value);
        if (dataTable) cell.title = display(value);
      }
      line.append(cell);
    }
    body.append(line);
  }
  table.append(head, body);
  target.append(table);
}

async function request(path, options = {}, responseType = "json") {
  const headers = new Headers(options.headers || {});
  const key = path.startsWith("/v1/") ? app.key : "";
  if (key) headers.set("X-API-Key", key);
  if (options.body !== undefined) headers.set("Content-Type", "application/json");
  const response = await fetch(path, {...options, headers, cache: "no-store"});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const failure = new Error(typeof error.detail === "string" ? error.detail : `请求失败（${response.status}）`);
    failure.status = response.status;
    if (failure.status === 401 && key && key === app.key) disconnectQueryKey(failure.message);
    if (failure.status === 401 && path.startsWith("/ops/")) {
      location.replace("/login?next=operations");
    } else if (failure.status === 401 && !key && path.startsWith("/v1/") && app.config?.user) {
      location.replace("/login");
    }
    throw failure;
  }
  return responseType === "blob" ? response.blob() : response.json();
}

const collectionLabels = {
  configured: ["已配置", "ok"], pending_review: ["待适配", "warning"],
  offline_excluded: ["停止离线", ""],
  realtime: ["实时接口", "busy"], file: ["文件导入", "busy"],
  discontinued: ["已停更", ""], derived: ["计算生成", ""],
  private: ["账户数据", ""], write: ["账户操作", ""],
};

function collectionStatus(entry) {
  if (entry.mode === "discontinued" && entry.collection_status === "configured") return ["停更历史已配置", "ok"];
  const special = ["realtime", "file", "discontinued", "derived", "private", "write"];
  const status = special.includes(entry.mode) ? entry.mode : entry.collection_status;
  const normalized = entry.profile_ids?.length ? "configured" : "pending_review";
  return collectionLabels[status] || collectionLabels[normalized];
}

function sourceAvailability(entry) {
  const [label, tone] = collectionStatus(entry);
  const tag = node("span", undefined, "state-pill catalog-entry-state");
  pill(tag, label, tone);
  return tag;
}

function makeCatalogBranches(entries) {
  const root = {groups: new Map(), items: []};
  for (const entry of entries) {
    const path = entry.path?.length > 1 ? entry.path : [entry.category, entry.title];
    let branch = root;
    for (const [index, title] of path.slice(0, -1).entries()) {
      if (!branch.groups.has(title)) {
        const group = {title, key: JSON.stringify(path.slice(0, index + 1)), groups: new Map(), items: [], count: 0};
        branch.groups.set(title, group);
        branch.items.push(group);
      }
      branch = branch.groups.get(title);
      branch.count += 1;
    }
    branch.items.push(entry);
  }
  return root.items;
}

function renderCatalogNode(item, options, level = 0) {
  const row = node("li");
  if (item.items) {
    row.className = "catalog-branch";
    const button = node("button", undefined, "catalog-branch-button");
    button.type = "button";
    const children = node("ul", undefined, "catalog-children");
    children.append(...item.items.map((child) => renderCatalogNode(child, options, level + 1)));
    const open = options.searching || (!level && options.classification) || app.expandedCatalog.has(item.key);
    const setExpanded = (expanded) => {
      button.setAttribute("aria-expanded", String(expanded));
      children.hidden = !expanded;
    };
    setExpanded(Boolean(open));
    button.append(node("i", undefined, "catalog-chevron"), node("span", item.title, "catalog-branch-title"),
      node("span", number.format(item.count), "catalog-branch-count"));
    button.addEventListener("click", () => {
      const expanded = children.hidden;
      if (expanded) app.expandedCatalog.add(item.key);
      else app.expandedCatalog.delete(item.key);
      setExpanded(expanded);
    });
    row.append(button, children);
    return row;
  }

  row.className = "catalog-leaf";
  const button = node("button", undefined, "catalog-leaf-button");
  button.type = "button";
  button.dataset.doc = String(item.doc_id);
  if (String(item.doc_id) === app.selectedSource) button.setAttribute("aria-current", "true");
  const title = node("div", undefined, "catalog-leaf-title");
  title.append(node("strong", item.title));
  if (item.api_names?.length) title.append(node("span", item.api_names.join(" · "), "catalog-api-name"));
  button.append(title, sourceAvailability(item));
  button.addEventListener("click", () => selectSource(item));
  row.append(button);
  return row;
}

function renderSourceList(list, term, classification) {
  const entries = app.sourceCatalog.entries;
  const shown = entries.filter((entry) => (!classification || entry.category === classification)
    && (!term || [entry.title, entry.doc_id, ...(entry.path || []), ...(entry.api_names || []),
      ...(entry.profile_ids || []), collectionStatus(entry)[0]].some((value) => String(value).toLocaleLowerCase().includes(term))));
  element("visible-count").textContent = `${number.format(shown.length)} 项`;
  list.classList.add("catalog-tree");
  list.replaceChildren(...makeCatalogBranches(shown).map((item) => renderCatalogNode(item, {searching: Boolean(term), classification})));
  if (!shown.length) list.append(node("li", "无匹配目录条目。", "no-items"));
}

function renderList() {
  const term = element("search").value.trim().toLocaleLowerCase();
  const classification = element("category").value;
  const list = element("datasets");
  if (app.sourceCatalog) {
    renderSourceList(list, term, classification);
    return;
  }
  list.classList.remove("catalog-tree");
  const shown = app.datasets.filter((dataset) => (
    (!classification || classification === dataset.category)
    && (!term || [dataset.id, dataset.title, dataset.category].some((value) => String(value).toLocaleLowerCase().includes(term)))
  ));
  element("visible-count").textContent = shown.length ? `${number.format(shown.length)} 项` : "";
  list.replaceChildren();
  if (!shown.length) {
    list.append(node("li", app.datasets.length ? "无匹配数据集。" : "暂无可浏览的数据集。", "no-items"));
  }
  for (const dataset of shown) {
    const entry = node("li");
    const button = node("button");
    button.type = "button";
    if (dataset.id === app.selected) button.setAttribute("aria-current", "true");
    button.append(node("strong", dataset.title), node("span", dataset.id));
    button.addEventListener("click", () => selectDataset(dataset.id));
    entry.append(button);
    list.append(entry);
  }
}

function updateCatalogMetrics(dataAvailable) {
  const collection = app.sourceCatalog;
  element("catalog-description").textContent = collection
    ? "浏览 Tushare 官方分类，查看采集配置和本地入库覆盖。"
    : "查看数据分类、字段定义和本地入库覆盖。";
  element("metric-datasets-label").textContent = collection ? "官方目录条目" : "查询目录";
  element("metric-configured-card").hidden = !collection;
  element("metric-configured-card").parentElement.classList.toggle("metrics-official", Boolean(collection));
  element("metric-datasets").textContent = number.format(collection?.entries.length ?? app.datasets.length);
  element("metric-configured").textContent = collection
    ? number.format(collection.configured_count ?? collection.entries.filter((entry) => entry.collection_status === "configured").length) : "—";
  element("metric-loaded").textContent = dataAvailable
    ? number.format(app.datasets.filter((entry) => entry.row_count > 0).length) : "—";
  element("metric-rows").textContent = dataAvailable
    ? number.format(app.datasets.reduce((sum, dataset) => sum + (dataset.row_count || 0), 0)) : "—";
}

function openSourceAncestors(entry) {
  const path = entry.path || [entry.category, entry.title];
  for (let index = 1; index < path.length; index += 1) app.expandedCatalog.add(JSON.stringify(path.slice(0, index)));
}

async function loadCatalog() {
  const sequence = ++app.catalogRequest;
  feedback("catalog-status", "正在载入目录…");
  try {
    const fullCatalog = app.config?.mode === "local" && (app.config.user?.is_admin || Boolean(app.key));
    const [dataResult, sourceResult] = await Promise.allSettled([
      request("/v1/datasets"), fullCatalog ? request("/v1/source-catalog") : Promise.resolve(null),
    ]);
    if (sequence !== app.catalogRequest) return false;
    app.sourceCatalog = sourceResult.status === "fulfilled" ? sourceResult.value : null;
    const dataAvailable = dataResult.status === "fulfilled";
    if (!dataAvailable && !app.sourceCatalog) throw dataResult.reason;
    app.catalogDatabaseError = !dataAvailable;
    app.datasets = dataAvailable ? (dataResult.value.datasets || []) : [];
    updateCatalogMetrics(dataAvailable);
    const category = element("category");
    const selected = category.value;
    const groups = [...new Set((app.sourceCatalog?.entries || app.datasets).map((dataset) => dataset.category))];
    category.replaceChildren(new Option("全部分类", ""), ...groups.map((title) => new Option(title, title)));
    if (groups.includes(selected)) category.value = selected;
    const sourceFailure = sourceResult.status === "rejected" && ![401, 403].includes(sourceResult.reason.status);
    const message = !dataAvailable ? dataResult.reason.message : sourceFailure ? "完整来源目录暂时无法载入。" : "";
    feedback("catalog-status", message, Boolean(message));
    app.keyPrompt = false;
    if (app.key && !queryKeyStorage.save(app.key) && !message) {
      feedback("catalog-status", "已连接。当前浏览器无法保存查询密钥。");
    }
    updateQueryKeyControls();
    if (app.sourceCatalog?.entries.length) {
      const entries = app.sourceCatalog.entries;
      const preferred = entries.find((entry) => String(entry.doc_id) === app.selectedSource)
        || entries.find((entry) => entry.profile_ids?.includes(app.selected || "daily")) || entries[0];
      openSourceAncestors(preferred);
      renderList();
      await selectSource(preferred, app.selected);
    } else if (app.datasets.length) {
      const preferred = app.datasets.find((dataset) => dataset.id === app.selected)
        || app.datasets.find((dataset) => dataset.id === "daily")
        || app.datasets[0];
      await selectDataset(preferred.id);
    } else {
      clearSelection("当前密钥暂无已开放的数据集。");
      renderList();
    }
    return true;
  } catch (error) {
    if (sequence !== app.catalogRequest) return false;
    if (error.status === 401) {
      revealKey(error.message);
      feedback("catalog-status");
    } else {
      feedback("catalog-status", error.message, true);
    }
    return false;
  }
}

function clearSelection(message) {
  app.selected = null;
  app.selectedSource = null;
  app.details = null;
  app.query = null;
  app.detailRequest += 1;
  app.rowRequest += 1;
  element("detail").hidden = true;
  element("detail-empty").hidden = false;
  element("detail-empty").replaceChildren(node("p", message));
}

function markSourceSelection() {
  for (const button of element("datasets").querySelectorAll(".catalog-leaf-button")) {
    if (button.dataset.doc === app.selectedSource) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  }
}

function sourceProfileOptions(entry) {
  return (entry?.profile_ids || []).map((id) => app.datasets.find((profile) => profile.id === id)).filter(Boolean);
}

function renderSourceFields(entry, queryable) {
  const container = element("source-fields");
  const lists = [
    ["输入参数", entry?.input_fields || []],
    ["输出字段", entry?.output_fields || []],
  ].filter(([, fields]) => fields.length);
  container.hidden = !lists.length;
  container.open = !queryable;
  const list = element("source-field-lists");
  list.replaceChildren(...lists.map(([title, fields]) => {
    const section = node("section");
    const values = node("ul");
    values.append(...fields.map((field) => {
      const li = node("li");
      li.append(node("code", typeof field === "string" ? field : field.name));
      return li;
    }));
    section.append(node("h3", title), values);
    return section;
  }));
}

function unconfiguredDescription(entry) {
  if (entry.collection_status === "offline_excluded") return "离线采集已关闭，已入库记录仍可查询。";
  if (entry.profile_ids?.length) {
    return app.catalogDatabaseError ? "目标数据库连接后可查看入库记录。" : "采集已配置，当前会话无法查询该数据集的入库记录。";
  }
  const descriptions = {
    realtime: "来源提供实时数据，离线查询功能尚未配置。",
    file: "来源为独立文件，导入后可查询历史记录。",
    discontinued: "来源接口已停更，官方文档保留其历史定义。",
    derived: "这是由其他行情或指标计算生成的数据。",
    private: "此接口读取账户私有数据。",
    write: "此接口用于管理账户数据。",
  };
  return descriptions[entry.mode] || "已登记官方文档和字段，采集配置待接入。";
}

function renderDatasetDetails(dataset, entry = null) {
  app.details = dataset;
  app.rows = [];
  app.query = null;
  const queryable = Boolean(dataset?.queryable);
  const fields = dataset?.fields || [];
  element("detail-empty").hidden = true;
  element("detail").hidden = false;
  element("dataset-title").textContent = entry?.title || dataset.title;
  element("dataset-category").textContent = entry?.path?.slice(0, -1).join(" / ") || dataset?.category || entry?.category || "";
  const identifier = entry?.api_names?.join(" / ") || dataset?.id || "";
  element("dataset-id").textContent = identifier;
  element("dataset-id").hidden = !identifier;
  element("dataset-description").textContent = dataset?.description || (entry ? unconfiguredDescription(entry) : "");
  const availability = element("dataset-availability");
  availability.hidden = !entry && !dataset?.retired;
  if (entry) pill(availability, ...collectionStatus(entry));
  else if (dataset?.retired) pill(availability, "已停用");
  const profileOptions = sourceProfileOptions(entry);
  const picker = element("profile-picker");
  element("profile-picker-label").hidden = profileOptions.length < 2;
  picker.replaceChildren(...profileOptions.map((profile) => new Option(profile.id, profile.id)));
  if (dataset) picker.value = dataset.id;

  element("dataset-coverage").hidden = !dataset;
  if (dataset) {
    const ranges = dataset.min_date || dataset.max_date
      ? `${displayDate(dataset.min_date)} 至 ${displayDate(dataset.max_date)}` : "暂无";
    kv(element("dataset-coverage"), [
      ...(dataset.storage_table ? [["业务表", dataset.storage_table]] : []),
      ["已入库记录", number.format(dataset.row_count || 0)],
      ["已入库日期范围", ranges],
      ["最近同步", displayTime(dataset.last_sync)],
      ...(dataset.retired ? [["停用", `${displayDate(dataset.retired.since)} 起停止采集，历史照常可查`]] : []),
    ]);
  }
  const source = element("source-doc");
  const link = dataset?.source_doc_url;
  source.hidden = !link || !link.startsWith("https://");
  if (!source.hidden) source.href = link;
  else source.removeAttribute("href");
  element("query-code").value = "";
  element("query-start").value = "";
  element("query-end").value = "";
  element("code-label").hidden = !dataset?.code_field;
  element("start-label").hidden = !dataset?.date_field;
  element("end-label").hidden = !dataset?.date_field;
  element("csv").hidden = !dataset?.can_export;
  element("csv").disabled = true;
  element("table-tab").hidden = !queryable;
  element("dictionary-tab").hidden = !fields.length;
  element("rows-container").replaceChildren();
  element("chart").hidden = true;
  element("page-text").textContent = "";
  if (fields.length) asTable(element("dictionary-pane"), ["字段", "类型", "单位", "定义"],
    fields.map((field) => [field.name, field.type, field.unit, field.description]), "此数据集暂无已登记的字段。");
  renderSourceFields(entry, queryable);
  showDictionary(!queryable);
  if (!fields.length) element("dictionary-pane").hidden = true;
  if (queryable) return beginQuery();
}

function selectSource(entry, preferred) {
  app.selectedSource = String(entry.doc_id);
  markSourceSelection();
  const profiles = sourceProfileOptions(entry);
  const profile = profiles.find((item) => item.id === preferred) || profiles[0];
  if (profile) return selectDataset(profile.id, entry);
  app.detailRequest += 1;
  app.rowRequest += 1;
  app.selected = null;
  renderDatasetDetails(null, entry);
}

async function selectDataset(id, entry = null) {
  const selection = ++app.detailRequest;
  app.rowRequest += 1;
  app.selected = id;
  if (!entry) {
    app.selectedSource = null;
    renderList();
  }
  try {
    const dataset = await request(`/v1/datasets/${encodeURIComponent(id)}`);
    if (selection !== app.detailRequest) return;
    await renderDatasetDetails(dataset, entry);
  } catch (error) {
    if (selection !== app.detailRequest) return;
    if (entry) {
      if (error.status === 503) app.catalogDatabaseError = true;
      renderDatasetDetails(null, entry);
      feedback("catalog-status", error.message, true);
    } else {
      clearSelection(error.message);
      renderList();
    }
  }
}

function showDictionary(open) {
  element("query-pane").hidden = open;
  element("dictionary-pane").hidden = !open;
  element("table-tab").setAttribute("aria-pressed", String(!open));
  element("dictionary-tab").setAttribute("aria-pressed", String(open));
  if (!open) drawChart(app.rows);
}

function queryParams() {
  const params = new URLSearchParams();
  const values = [
    ["code", element("query-code").value.trim()],
    ["start", element("query-start").value],
    ["end", element("query-end").value],
    ["limit", element("query-limit").value],
  ];
  for (const [key, value] of values) {
    if (value) params.set(key, value);
  }
  return params;
}

function beginQuery() {
  app.query = queryParams();
  app.cursors = [null];
  app.page = 0;
  return viewPage(0);
}

function rowsPath(cursor, format) {
  const params = new URLSearchParams(app.query);
  if (cursor) params.set("cursor", cursor);
  if (format) params.set("format", format);
  return `/v1/datasets/${encodeURIComponent(app.details.id)}/rows?${params}`;
}

async function viewPage(page) {
  if (!app.details || !app.query || page < 0 || page >= app.cursors.length) return;
  const sequence = ++app.rowRequest;
  feedback("query-status", "正在读取记录…");
  element("previous").disabled = true;
  element("next").disabled = true;
  try {
    if (!app.details.queryable) {
      element("page-text").textContent = "";
      element("csv").disabled = true;
      app.rows = [];
      drawChart([]);
      asTable(element("rows-container"), [], [], "此目录条目的查询适配尚未配置。");
      feedback("query-status");
      return;
    }
    const result = await request(rowsPath(app.cursors[page]));
    if (sequence !== app.rowRequest) return;
    app.page = page;
    app.rows = result.rows || [];
    const columns = result.fields || [];
    app.cursors.length = page + 1;
    if (result.next_cursor) app.cursors.push(result.next_cursor);
    asTable(element("rows-container"), columns, app.rows.map((row) => columns.map((field) => row[field])),
      "这个筛选范围暂无已入库记录。", true);
    drawChart(app.rows);
    element("page-text").textContent = `第 ${page + 1} 页 · ${number.format(app.rows.length)} 条`;
    element("previous").disabled = page === 0;
    element("next").disabled = !result.next_cursor;
    element("csv").disabled = app.rows.length === 0;
    feedback("query-status");
  } catch (error) {
    if (sequence !== app.rowRequest) return;
    element("page-text").textContent = "";
    element("csv").disabled = true;
    app.rows = [];
    element("rows-container").replaceChildren();
    drawChart([]);
    feedback("query-status", error.message, true);
  }
}

function drawChart(rows) {
  const chart = element("chart");
  const dateField = app.details?.date_field;
  const codeField = app.details?.code_field;
  const code = codeField && rows[0]?.[codeField];
  const single = code ? rows.filter((row) => row[codeField] === code) : rows;
  const definitions = [
    ["close", "收盘价"], ["unit_nav", "单位净值"], ["nav", "净值"],
    ["index_value", "指数值"], ["value", "数值"],
  ];
  const series = definitions.find(([name]) => single.filter((row) => row[dateField] && row[name] !== null
    && row[name] !== "" && Number.isFinite(Number(row[name]))).length >= 2);
  chart.hidden = !series;
  if (!series || element("query-pane").hidden || element("catalog-view").hidden) return;
  const [field, label] = series;
  const data = single.filter((row) => row[dateField] && row[field] !== null && row[field] !== ""
    && Number.isFinite(Number(row[field]))).sort((a, b) => String(a[dateField]).localeCompare(String(b[dateField])));
  element("chart-title").textContent = [code, label, "本页走势"].filter(Boolean).join(" · ");
  const canvas = element("chart-canvas");
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const context = canvas.getContext("2d");
  if (!context) return;
  context.scale(ratio, ratio);
  const left = 49;
  const right = width - 12;
  const top = 13;
  const bottom = height - 27;
  const values = data.map((row) => Number(row[field]));
  const min = Math.min(...values);
  const max = Math.max(...values);
  const range = max - min;
  const position = (value) => range ? bottom - (value - min) / range * (bottom - top) : (top + bottom) / 2;
  context.font = "12px system-ui";
  context.fillStyle = "#52627e";
  context.strokeStyle = "#d6e4f6";
  for (let i = 0; i <= 3; i++) {
    const y = top + (bottom - top) / 3 * i;
    context.fillText(number.format(max - range / 3 * i), 0, y + 4, left - 8);
    context.beginPath();
    context.moveTo(left, y);
    context.lineTo(right, y);
    context.stroke();
  }
  const dateText = (row) => displayDate(row[dateField]).slice(0, 10);
  context.fillText(dateText(data[0]), left, height - 6);
  const trailing = dateText(data.at(-1));
  context.fillText(trailing, right - context.measureText(trailing).width, height - 6);
  context.strokeStyle = "#1768e7";
  context.lineWidth = 2;
  context.beginPath();
  values.forEach((value, index) => {
    const x = left + index / (values.length - 1) * (right - left);
    const y = position(value);
    if (index === 0) context.moveTo(x, y);
    else context.lineTo(x, y);
  });
  context.stroke();
}

function updateQueryKeyControls() {
  const visible = !element("catalog-view").hidden;
  element("key-panel").hidden = !visible || !app.keyPrompt;
  element("reconnect-key").hidden = !visible || !app.key || app.keyPrompt;
}

function revealKey(message = "") {
  app.keyPrompt = true;
  updateQueryKeyControls();
  app.datasets = [];
  app.rows = [];
  app.sourceCatalog = null;
  updateCatalogMetrics(false);
  element("metric-datasets").textContent = "—";
  clearSelection("连接查询 API 后可浏览数据。");
  renderList();
  feedback("key-status", message, Boolean(message));
  if (!element("catalog-view").hidden) element("access-key").focus();
}

function disconnectQueryKey(message = "") {
  queryKeyStorage.remove(app.key);
  app.key = "";
  ++app.catalogRequest;
  feedback("catalog-status");
  revealKey(message);
}

function connectCatalog() {
  updateQueryKeyControls();
  if (app.catalogStarted || !app.config || element("catalog-view").hidden) return;
  app.catalogStarted = true;
  if (app.config.api_key_required && !app.key) revealKey();
  else void loadCatalog();
}

function switchView() {
  if (app.config?.mode === "local" && location.pathname === "/" && location.hash === "#operations") {
    location.replace("/operations");
    return;
  }
  const requestedOps = app.config?.operations && location.pathname === "/operations";
  element("catalog-view").hidden = Boolean(requestedOps);
  element("operations-view").hidden = !requestedOps;
  document.querySelectorAll("[data-view]").forEach((link) => {
    if (link.dataset.view === (requestedOps ? "operations" : "catalog")) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (requestedOps) {
    void pollOperations(true);
    void loadHistoryDatasets();
  } else drawChart(app.rows);
  void connectCatalog();
}

function jobLabel(status) {
  return statuses[status] || status || "—";
}

function jobActive(status) {
  return ["queued", "starting", "running", "stopping", "cancelling"].includes(status);
}

function collectionJob(state, lane) {
  const key = `${lane}_job`;
  if (state && key in state) return state[key];
  const legacy = state?.job;
  const legacyLane = legacy?.mode === "incremental" ? "incremental" : "offline";
  return legacyLane === lane ? legacy : null;
}

function incrementalJobs(state) {
  if (Array.isArray(state?.incremental_jobs)) return state.incremental_jobs;
  const legacy = collectionJob(state, "incremental");
  return legacy ? [legacy] : [];
}

function collectionJobs(state) {
  return state?.active_jobs ?? [collectionJob(state, "offline"), state?.history_backfill,
    state?.dashboard_repair, state?.dashboard_check, ...incrementalJobs(state), ...(state?.table_refresh_jobs || [])];
}

function collectionActive(state) {
  return collectionJobs(state).some((job) => jobActive(job?.status));
}

function scheduleLaneLabel(lane) {
  return lane === "incremental_fast" ? "快任务" : "慢任务";
}

function databaseReady(state) {
  return !state.target || state.target.status === "ready";
}

function dataAuditActive(audit) {
  return jobActive(audit?.status) || audit?.status === "repairing";
}

function collectionUnavailableReason(state, needsToken = true) {
  if (app.config.demo) return "演示环境仅供查看。";
  if (state.target?.status === "needs_password") return "请在目标数据库中输入 MySQL 密码并连接。";
  if (!databaseReady(state)) return state.target?.error || "请先初始化或重新连接目标数据库。";
  if (needsToken && !state.has_token) return "请先在 Tushare 连接中填写 Token。";
  return "";
}

function jobBlockedReason(state, lane, startBlocked) {
  const audit = state.data_audit;
  if ((lane === "dashboard_check" || lane === "dashboard_repair") && opsPoll.submitted.has("dashboard")) {
    return "正在核对已提交的任务，请稍候。";
  }
  if (audit?.status === "repairing" || (audit?.status === "stopping" && audit.repair)) return "当前补齐结束后可启动。";
  if (lane === "backfill") {
    return jobActive(state.history_backfill?.status) ? "当前单表回刷结束后可启动。" : collectionUnavailableReason(state);
  }
  if (lane === "dashboard_repair" && jobActive(state.dashboard_check?.status)) return "近期数据检查任务结束后可启动。";
  if (lane === "dashboard_check") {
    return jobActive(state.dashboard_repair?.status) ? "一次性修复结束后可检测。" : collectionUnavailableReason(state, false);
  }
  if (lane === "table-refresh" || lane === "dashboard_repair") return collectionUnavailableReason(state);
  if (lane === "offline" && jobActive(collectionJob(state, lane)?.status)) return "当前离线任务结束后可启动。";
  if (lane && lane !== "offline") {
    const busy = startBlocked ?? incrementalJobs(state)
      .some((job) => (job.lane || "incremental") === lane && jobActive(job.status));
    if (busy) return lane === "incremental_fast" ? "当前快任务结束后可启动。" : "相关慢任务结束后可启动。";
  }
  if (!lane && collectionActive(state)) return "当前采集任务结束后可启动。";
  return collectionUnavailableReason(state);
}

function stopCollection(job, message, target) {
  if (job?.id && jobActive(job.status)) {
    return performOperation(`/ops/jobs/stop?job_id=${encodeURIComponent(job.id)}`, "POST", undefined, message, target);
  }
}

function updateDatabaseTargetControls(state) {
  const jobRunning = collectionActive(state) || app.tableRefreshPending.size > 0;
  const auditRunning = dataAuditActive(state?.data_audit);
  const choicesDisabled = !state?.target || app.config.demo || app.targetSubmitting || jobRunning || auditRunning;
  const showMySQL = element("database-target-mysql").checked;
  element("database-target-choices").disabled = choicesDisabled;
  const fields = element("database-mysql-fields");
  fields.hidden = !showMySQL;
  fields.disabled = choicesDisabled || !showMySQL;
  const submit = element("database-target-submit");
  submit.disabled = choicesDisabled;
  submit.title = auditRunning ? "走查或补齐结束后可切换目标数据库" : jobRunning ? "采集任务结束后可切换目标数据库" : "";
}

function renderDatabaseTarget(state) {
  const target = state.target;
  const mysql = target?.mysql;
  const labels = {ready: ["已就绪", "ok"], needs_password: ["待输入密码", "warning"], unavailable: ["连接不可用", "error"]};
  const [label, tone] = labels[target?.status] || ["待连接", ""];
  pill("database-target-status", app.config.demo ? "演示库" : label, app.config.demo ? "" : tone);

  let summary = "";
  if (target?.kind === "mysql") {
    const host = mysql?.host;
    const address = host?.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
    const destination = [address && `${address}:${mysql.port}`, mysql?.database].filter(Boolean).join(" / ");
    summary = `当前目标为 MySQL${destination ? ` · ${destination}` : ""}${target.password_saved ? " · 密码已加密保存" : ""}`;
  } else if (target?.kind === "sqlite") {
    summary = `当前目标为本地 SQLite${target.sqlite_path ? ` · ${target.sqlite_path}` : ""}`;
  }
  element("database-target-current").textContent = [summary, target?.error].filter(Boolean).join("。 ");

  if (!app.targetDirty) {
    element("database-target-sqlite").checked = target?.kind !== "mysql";
    element("database-target-mysql").checked = target?.kind === "mysql";
    element("database-mysql-host").value = mysql?.host || "127.0.0.1";
    element("database-mysql-port").value = mysql?.port || 3306;
    element("database-mysql-name").value = mysql?.database || "";
    element("database-mysql-user").value = mysql?.username || "";
    element("database-mysql-tls").checked = Boolean(mysql?.tls);
    element("database-mysql-remember").checked = !mysql || target.status === "needs_password" || Boolean(target.password_saved);
    element("database-mysql-password").placeholder = target?.password_saved ? "留空使用已保存的密码" : "";
  }
  updateDatabaseTargetControls(state);
}

function targetIdentity(target) {
  if (!target) return null;
  const {kind, status, sqlite_path, mysql} = target;
  return JSON.stringify([kind, status, sqlite_path, mysql?.host, mysql?.port, mysql?.database, mysql?.username, mysql?.tls]);
}

function resetForDatabaseTarget(state) {
  app.fullJob = null;
  app.freshnessRequest?.abort();
  app.freshnessRequest = null;
  app.freshness = null;
  app.freshnessCheckId = null;
  app.tableRefreshErrors.clear();
  renderFreshnessUnknown(null);
  renderFreshnessSnapshots(null);
  feedback("freshness-feedback");
  feedback("job-initialization-feedback");
  feedback("history-backfill-feedback");
  feedback("dashboard-check-feedback");
  feedback("dashboard-repair-feedback");
  void loadHistoryTableCoverage(state);
  element("table-schedule-rows").replaceChildren();
  app.tableScheduleRows.clear();
  for (const card of app.scheduleCards.values()) card.panel.remove();
  app.scheduleCards.clear();
  app.catalogRequest += 1;
  app.datasets = [];
  app.rows = [];
  element("rows-container").replaceChildren();
  updateCatalogMetrics(false);
  const ready = databaseReady(state);
  const source = app.selectedSource;
  clearSelection(ready ? "正在读取目标数据库…" : "请先在数据运营中初始化目标数据库。");
  app.selectedSource = source;
  renderList();
  if (ready && app.catalogStarted && (!app.config.api_key_required || app.key)) {
    void loadCatalog();
  } else if (!ready && app.sourceCatalog) {
    app.catalogDatabaseError = true;
    const entry = app.sourceCatalog.entries.find((item) => String(item.doc_id) === source);
    if (entry) selectSource(entry);
  }
}

function statusKind(status) {
  if (jobActive(status)) return "busy";
  if (["failed", "blocked", "interrupted"].includes(status)) return "error";
  if (["partial", "waiting_token"].includes(status)) return "warning";
  if (["completed", "complete", "initialized", "success", "done", "empty", "skipped"].includes(status)) return "ok";
  return "";
}

function badge(status, fallback) {
  const result = node("span", undefined, "state-pill");
  pill(result, status ? jobLabel(status) : fallback, statusKind(status));
  return result;
}

function sumGroups(groups, calculate) {
  return groups.reduce((sum, group) => sum + (calculate(group) || 0), 0);
}

function processedDatasets(groups, datasets, total) {
  if (datasets.length !== total) {
    return sumGroups(groups, (group) => group.status === "initialized" ? group.datasets_total : group.datasets_finished);
  }
  const unprocessed = ["queued", "pending", "waiting", "unstarted", "cancelled", "stopped", "interrupted", "running", "starting", "stopping"];
  return datasets.filter((dataset) => dataset.status && !unprocessed.includes(dataset.status)).length;
}

function progressOf(groups, datasets = [], status) {
  if (groups.length && groups.every((group) => Number.isInteger(group.partitions_total) && group.partitions_total >= 0)) {
    const total = sumGroups(groups, (group) => group.partitions_total);
    if (total > 0) {
      return {done: sumGroups(groups, (group) => (group.partitions_done || 0) + (group.partitions_failed || 0)), total, unit: "分片"};
    }
  }
  const total = sumGroups(groups, (group) => group.datasets_total);
  if (total > 0) return {done: processedDatasets(groups, datasets, total), total, unit: "数据集"};
  return status && !["complete", "completed", "success"].includes(status) ? null : {done: Number(Boolean(status)), total: 1};
}

function drawProgress(progress, label, measure, status) {
  progress.dataset.state = statusKind(status);
  if (!measure) {
    progress.removeAttribute("value");
    progress.removeAttribute("title");
    progress.removeAttribute("aria-valuetext");
    label.textContent = jobActive(status) ? "统计中" : "—";
    return;
  }
  progress.max = measure.total;
  progress.value = Math.min(measure.total, measure.done);
  progress.title = measure.unit ? `已处理 ${number.format(measure.done)} / ${number.format(measure.total)} ${measure.unit}` : "";
  if (progress.title) progress.setAttribute("aria-valuetext", progress.title);
  else progress.removeAttribute("aria-valuetext");
  label.textContent = `${Math.floor((progress.value / measure.total) * 100)}%`;
}

function datasetIssue(datasets) {
  const issue = datasets.find((dataset) => dataset.message && (dataset.failed > 0
    || ["failed", "blocked", "partial", "unsupported"].includes(dataset.status)));
  if (!issue) return "";
  const label = issue.title || issue.dataset_id;
  return label ? `${label} · ${issue.message}` : issue.message;
}

function resultDetails(group, datasets = [], currentDataset) {
  const details = node("div", undefined, "stage-result");
  const issue = datasetIssue(datasets);
  if (currentDataset) details.append(node("strong", `正在采集 ${currentDataset}`));
  else if (group.waiting_for?.length) details.append(node("span", `等待依赖 ${group.waiting_for.join("、")}`));
  const metrics = [];
  if (group.datasets_total) metrics.push(`${number.format(processedDatasets([group], datasets, group.datasets_total))} / ${number.format(group.datasets_total)} 个数据集`);
  if (group.partitions_done) metrics.push(`${number.format(group.partitions_done)} 个分片完成`);
  if (group.partitions_failed) metrics.push(`${number.format(group.partitions_failed)} 个分片失败`);
  if (group.rows) metrics.push(`${number.format(group.rows)} 行入库`);
  details.append(node("span", metrics.join(" · ") || "—"));
  if (issue) details.append(node("span", issue, "stage-issue"));
  return details;
}

function isFullJob(entry) {
  return entry?.is_full ?? (entry?.mode === "history" && !entry.start && !entry.end);
}

function pendingInitializationBatch(state) {
  const initialized = new Set(state?.initialized_categories || []);
  return (state?.initialization_batch_categories || []).filter((category) => !initialized.has(category));
}

function renderFullJob(state) {
  const offline = collectionJob(state, "offline");
  const current = isFullJob(offline) ? offline : null;
  const job = current || state.full_job || app.fullJob || (state.history || []).find(isFullJob);
  if (job) app.fullJob = job;
  const groups = job?.categories || [];
  const datasets = job?.datasets || [];
  const initialized = new Set(state.initialized_categories || []);
  const scheduleTotals = new Map(schedulesFrom(state).map(({category, datasets_total}) => [category, datasets_total]));
  const fullCategories = state.full_history_categories || [...scheduleTotals.keys()];
  const stages = new Map(fullCategories.map((name) => [name, {name, status: "idle", datasets_total: scheduleTotals.get(name)}]));
  for (const group of groups) {
    if (!state.full_history_categories || stages.has(group.name)) stages.set(group.name, group);
  }
  for (const name of initialized) {
    if (!stages.has(name)) stages.set(name, {name});
  }
  const allInitialized = state.all_categories_initialized ?? (stages.size > 0
    && [...stages.values()].every((group) => initialized.has(group.name) || group.status === "initialized"));
  const initializedView = allInitialized && !jobActive(current?.status);
  const status = initializedView ? "initialized" : job?.status;
  const pendingBatch = pendingInitializationBatch(state);
  const mark = element("job-initialization-submit");
  element("job-initialization-actions").hidden = !pendingBatch.length || app.config.demo;
  element("job-initialization-list").textContent = pendingBatch.length
    ? `在当前目标库标记 ${pendingBatch.join("、")}，下次全库离线时生效。` : "";
  mark.disabled = app.config.demo || !pendingBatch.length || !databaseReady(state);
  pill("job-state", status ? jobLabel(status) : "待开始", statusKind(status));
  const button = element("job-submit");
  const blocked = initializedView ? "当前目标库的所有分类均已初始化。" : jobBlockedReason(state, "offline");
  button.disabled = Boolean(blocked);
  button.title = blocked;
  button.textContent = initializedView ? "启动离线" : status === "partial" ? "补跑未完成分类"
    : ["cancelled", "interrupted"].includes(status) ? "继续采集"
      : status && !jobActive(status) ? "重新执行" : "启动离线";
  element("job-blocked").textContent = jobActive(current?.status) ? "" : blocked;
  const stop = element("job-stop");
  stop.hidden = !jobActive(current?.status);
  stop.disabled = app.config.demo || !["queued", "starting", "running"].includes(current?.status);
  const timing = [job?.start && job?.end && `数据日期 ${dateRange(job)}`,
    job?.started_at && `开始 ${displayTime(job.started_at)}`, job?.finished_at && `结束 ${displayTime(job.finished_at)}`].filter(Boolean);
  element("job-timing").textContent = timing.join(" · ");
  element("job-timing").hidden = !timing.length;
  element("job-message").textContent = job?.message || "";
  element("job-message").hidden = !job?.message;
  const progress = initializedView ? {done: 1, total: 1} : progressOf(groups, datasets, status);
  drawProgress(element("job-overall-progress"), element("job-overall-percent"), progress, status);

  asTable(element("job-progress"), ["阶段", "状态", "进度 / 结果"], [...stages.values()].map((group) => {
    if (group.status === "initialized" || (initialized.has(group.name)
      && (!jobActive(current?.status) || group.status === "complete"))) {
      const details = group.status === "complete" ? resultDetails(group) : node("span", "全库离线时跳过");
      return [group.name, badge("initialized"), details];
    }
    const entries = datasets.filter((dataset) => dataset.category === group.name);
    const currentDataset = group.current_dataset ?? entries.find((dataset) => dataset.status === "running")?.dataset_id;
    const waiting = group.status === "queued" && !group.waiting_for?.length
      || entries.length && entries.every((item) => item.status === "unstarted");
    const stageStatus = waiting ? "unstarted" : group.status;
    return [group.name, badge(stageStatus, "待开始"), resultDetails(group, entries, currentDataset)];
  }), "启动后显示各分类的采集进度。");
}

function historyTableLabel(entry) {
  return entry?.dataset_id ? `${entry.title} (${entry.dataset_id})` : entry?.title;
}

function findHistoryTable(entries, datasetId) {
  for (const entry of entries || []) {
    if (entry.dataset_id && entry.dataset_id === datasetId) return entry;
    const match = entry.children && findHistoryTable(entry.children, datasetId);
    if (match) return match;
  }
  return null;
}

async function loadHistoryTableCoverage(state = app.ops) {
  app.historyCoverageRequest?.abort();
  app.historyCoverageRequest = null;
  const datasetId = app.historyTable?.dataset_id;
  const status = element("history-backfill-coverage");
  if (app.historyTable?.group) {
    status.hidden = false;
    feedback(status, "一次回刷本组全部表，早于某张表历史起点的日期按该表起点算；以相同日期再次启动会跳过已完成分片。");
    return;
  }
  status.hidden = !datasetId;
  if (!datasetId) {
    feedback(status);
    return;
  }
  if (app.targetSubmitting) {
    feedback(status, "正在连接目标数据库…");
    return;
  }
  if (state && !databaseReady(state)) {
    feedback(status, "目标数据库连接后可查询数据日期范围。");
    return;
  }

  const controller = new AbortController();
  app.historyCoverageRequest = controller;
  feedback(status, "正在查询数据日期范围…");
  try {
    const {min_date, max_date, has_rows} = await request(
      `/ops/history-datasets/${encodeURIComponent(datasetId)}/coverage`, {signal: controller.signal},
    );
    if (controller.signal.aborted) return;
    const message = min_date || max_date
      ? `当前库最早数据日期 ${displayDate(min_date)} · 最新数据日期 ${displayDate(max_date)}`
      : has_rows ? "当前库已有记录，暂无可用日期。" : "当前库中此表尚未入库。";
    feedback(status, message);
  } catch (error) {
    if (!controller.signal.aborted) feedback(status, `查询数据日期范围失败（${error.message}）`, true);
  }
}

function appendHistoryLevel(entries, root = false) {
  const branches = entries.some((entry) => entry.children);
  const tables = entries.some((entry) => entry.dataset_id);
  const title = root ? "数据分类" : branches && tables ? "子分类或数据表" : branches ? "子分类" : "数据表";
  const label = node("label", title);
  const select = node("select");
  const placeholder = node("option", `请选择${title}`);
  placeholder.value = "";
  select.required = true;
  select.append(placeholder, ...entries.map((entry, index) => {
    const option = node("option", historyTableLabel(entry));
    option.value = String(index);
    return option;
  }));
  label.append(select);
  element("history-backfill-path").append(label);
  select.addEventListener("change", () => {
    while (label.nextElementSibling) label.nextElementSibling.remove();
    const selected = select.value === "" ? null : entries[Number(select.value)];
    app.historyTable = selected?.dataset_id || (selected?.group && !selected.children) ? selected : null;
    if (selected?.children?.length) {
      const whole = {title: `整组回刷（${number.format(selected.children.length)} 张表）`, group: selected.group};
      appendHistoryLevel(selected.group ? [whole, ...selected.children] : selected.children);
    }
    updateHistoryBackfillControls();
    void loadHistoryTableCoverage();
  });
}

async function loadHistoryDatasets() {
  if (app.historyTree || app.historyTreeLoading) return;
  app.historyTreeLoading = true;
  const status = element("history-backfill-catalog-status");
  const retry = element("history-backfill-retry");
  retry.hidden = true;
  status.textContent = "正在加载可回刷的数据表…";
  try {
    const {tree} = await request("/ops/history-datasets");
    app.historyTree = tree;
    if (tree.length) {
      appendHistoryLevel(tree, true);
      element("history-backfill-catalog").hidden = true;
      element("history-backfill-form").hidden = false;
    } else {
      status.textContent = "暂无可按日期回刷的数据表。";
    }
    if (app.ops) renderHistoryBackfill(app.ops);
  } catch (error) {
    status.textContent = `加载数据表失败（${error.message}）`;
    retry.hidden = false;
  } finally {
    app.historyTreeLoading = false;
  }
}

function parseBackfillCodes(text) {
  const codes = [...new Set(text.split(BACKFILL_CODE_SEPARATORS).filter(Boolean).map((code) => code.toUpperCase()))];
  const invalid = codes.filter((code) => !BACKFILL_CODE_PATTERN.test(code));
  if (invalid.length) {
    return {codes, error: `代码格式不正确：${invalid.slice(0, 5).join("、")}（只能含字母、数字和 . _ -，例如 000300.SH）`};
  }
  if (codes.length > BACKFILL_CODE_LIMIT) {
    return {codes, error: `代码清单最多 ${BACKFILL_CODE_LIMIT} 个，当前 ${codes.length} 个。`};
  }
  return {codes, error: ""};
}

function updateBackfillCodeInput() {
  const input = element("history-backfill-codes");
  const hint = element("history-backfill-codes-hint");
  const table = app.historyTable;
  const support = table?.code_list;
  const reason = !table ? "先选择数据表。" : table.group ? "整组回刷不能指定代码，请单选一张数据表。"
    : support?.param ? "" : `${support?.reason || "该表不支持指定代码"}。`;
  input.disabled = Boolean(reason) || Boolean(app.config?.demo);
  const parsed = reason ? {codes: [], error: ""} : parseBackfillCodes(input.value);
  feedback(hint, reason ? `${reason}不填时回刷整张表。` : parsed.error
    || (parsed.codes.length ? `只回刷 ${number.format(parsed.codes.length)} 个代码（按 ${support.param} 请求），其他代码的分片不受影响；续跑时填同一清单。`
      : `可填 ${support.param}，逗号或换行分隔；不填时回刷整张表。`), Boolean(parsed.error));
  return {...parsed, active: !reason && parsed.codes.length > 0};
}

function updateHistoryBackfillControls() {
  const codeList = updateBackfillCodeInput();
  const start = element("history-backfill-start");
  const end = element("history-backfill-end");
  const today = beijingDate.format(new Date());
  start.max = today;
  end.max = today;
  const dates = start.value && end.value;
  const invalidRange = dates && (start.value > end.value || end.value > today);
  const blocked = app.ops ? jobBlockedReason(app.ops, "backfill") : "";
  const submit = element("history-backfill-submit");
  submit.disabled = !app.ops || Boolean(blocked || invalidRange || codeList.error) || !app.historyTable || !dates;
  submit.title = blocked || codeList.error;
  const reset = element("date-reset-open");
  const days = dates ? (Date.parse(end.value) - Date.parse(start.value)) / 86400000 + 1 : 0;
  reset.hidden = Boolean(app.config?.demo);
  reset.disabled = !app.ops || !databaseReady(app.ops) || !app.historyTable?.dataset_id || !dates
    || invalidRange || days > DATE_RESET_MAX_DAYS || codeList.active;
  reset.title = codeList.active ? "清除日期数据会删除整张表这些日期的全部代码，请先清空代码清单"
    : days > DATE_RESET_MAX_DAYS ? `一次最多清除 ${DATE_RESET_MAX_DAYS} 天` : "";
  const active = jobActive(app.ops?.history_backfill?.status);
  const rangeMessage = start.value > end.value ? "结束日期需晚于或等于开始日期。" : "结束日期不能晚于北京时间今天。";
  element("history-backfill-blocked").textContent = active || !app.historyTree?.length ? ""
    : invalidRange ? rangeMessage : blocked;
}

async function openDateReset() {
  const button = element("date-reset-open");
  const datasetId = app.historyTable?.dataset_id;
  if (button.disabled || !datasetId || app.opsBusy) return;
  const target = {dataset_id: datasetId, start: element("history-backfill-start").value,
    end: element("history-backfill-end").value};
  feedback("history-backfill-feedback", "正在统计要清除的数据…");
  let plan;
  try {
    plan = await request("/ops/date-resets/preview", {method: "POST", body: JSON.stringify(target)});
  } catch (error) {
    feedback("history-backfill-feedback", `统计失败（${error.message}）`, true);
    return;
  }
  feedback("history-backfill-feedback");
  const dialog = element("date-reset-confirm");
  dialog.plan = plan;
  const range = plan.start === plan.end ? plan.start : `${plan.start} 至 ${plan.end}`;
  element("date-reset-summary").textContent =
    `将删除 ${historyTableLabel(app.historyTable) || datasetId} ${range} 的 ${number.format(plan.rows)} 行数据。`;
  const statuses = Object.entries(plan.partition_statuses || {})
    .map(([status, count]) => `${jobLabel(status)} ${number.format(count)}`).join("、");
  element("date-reset-partitions").textContent = `同时重置 ${number.format(plan.partitions)} 个分片记录`
    + (statuses ? `（${statuses}）。` : "。");
  element("date-reset-phrase").textContent = plan.confirm_phrase;
  const input = element("date-reset-input");
  input.value = "";
  element("date-reset-submit").disabled = true;
  feedback("date-reset-feedback");
  dialog.returnValue = "";
  dialog.showModal();
  input.focus();
}

function submitDateReset(plan) {
  const body = {dataset_id: plan.dataset_id, start: plan.start, end: plan.end,
    fingerprint: plan.fingerprint, confirm: element("date-reset-input").value};
  return performOperation("/ops/date-resets", "POST", body, (result) => {
    const done = result.date_reset;
    return `已删除 ${number.format(done.rows_deleted)} 行，重置 ${number.format(done.partitions_reset)} 个分片记录。`
      + "用同一日期点「启动回刷」即可重新采集。";
  }, "history-backfill-feedback").then(() => loadHistoryTableCoverage());
}

function renderDashboardTask(prefix, job) {
  const field = name => element(`${prefix}-${name}`);
  field("panel").hidden = !job;
  if (!job) return;
  const {status, current, completed, total, progress, issues = []} = job;
  const active = jobActive(status);
  const check = prefix === "dashboard-check";
  const checking = check && job.mode !== "fix";
  const label = status === "running" ? (checking ? "检测中" : "修复中") : jobLabel(status);
  pill(field("state"), label, statusKind(status));
  const stop = field("stop");
  stop.textContent = checking ? "停止检测" : "停止修复";
  stop.hidden = !active || app.config.demo;
  stop.disabled = stop.hidden || !job.id || !["queued", "starting", "running"].includes(status);
  field("report").hidden = status === "idle";
  if (status === "idle") return;
  field("current").textContent = active ? current : check && job.start ? `日线范围 ${dateRange(job)}` : "";
  field("count").textContent = total ? `已完成 ${completed} / ${total} 步` : "";
  field("progress").value = progress;
  field("percent").textContent = `${progress}%`;
  field("message").textContent = job.message || "";
  field("issues").hidden = !issues.length;
  const summary = check ? "待核实 · 不自动修复" : "查看核对提示";
  field("summary").textContent = `${summary}（${issues.length} 条）`;
  field("list").replaceChildren(...issues.map((item) => node("li", item)));
  field("time").textContent = [
    job.started_at && `开始于 ${displayTime(job.started_at)}`,
    job.finished_at && `结束于 ${displayTime(job.finished_at)}`,
  ].filter(Boolean).join(" · ");
  const log = field("log");
  log.hidden = !job.id;
  log.onclick = () => showOpsLog({run_id: job.id});
}

let dashboardGapSignature = "";

function renderDashboardCheck(state) {
  const job = state.dashboard_check;
  element("dashboard-integrity-panel").hidden = !job && !state.dashboard_repair;
  renderDashboardTask("dashboard-check", job);
  if (!job) return;
  const active = jobActive(job.status);
  const blocked = active ? "" : jobBlockedReason(state, "dashboard_check");
  const start = element("dashboard-check-start");
  start.hidden = active;
  start.disabled = active || Boolean(blocked) || app.targetSubmitting;
  start.textContent = job.status === "idle" ? "检测近期缺失" : "重新检测";
  element("dashboard-check-blocked").textContent = blocked;

  const gaps = ["complete", "partial"].includes(job.status) ? job.gaps || [] : [];
  const table = element("dashboard-check-gaps");
  table.hidden = !gaps.length;
  const signature = JSON.stringify(gaps);
  if (signature !== dashboardGapSignature) {
    dashboardGapSignature = signature;
    if (gaps.length) {
      asTable(table, ["数据表", "数据日期", "标的或范围", "缺失原因"],
        gaps.map(gap => [gap.title || gap.dataset_id, gap.date,
          gap.code || (gap.date.length === 7 ? "当月" : "见缺失原因"), gap.reason]), "");
    } else table.replaceChildren();
  }
  if (gaps.length || job.status === "complete") {
    pill("dashboard-check-state", `确认缺失 ${number.format(gaps.length)} 处`,
      gaps.length || job.issues?.length ? "warning" : "ok");
  }
  const fix = element("dashboard-check-fix");
  const unavailable = !gaps.length || blocked ? "" : !job.can_fix || !job.check_id
    ? "请重新检测后再修复。" : collectionUnavailableReason(state);
  fix.hidden = !gaps.length;
  fix.disabled = fix.hidden || Boolean(blocked || unavailable) || app.targetSubmitting;
  element("dashboard-check-fix-blocked").textContent = unavailable;
}

function renderDashboardRepair(state) {
  const job = state.dashboard_repair;
  renderDashboardTask("dashboard-repair", job);
  if (!job) return;
  const action = {idle: "开始修复", failed: "重试修复", partial: "重试未完成步骤",
    cancelled: "继续修复", interrupted: "继续修复"}[job.status];
  const blocked = action ? jobBlockedReason(state, "dashboard_repair") : "";
  const start = element("dashboard-repair-start");
  start.hidden = !action;
  start.disabled = !action || Boolean(blocked) || app.targetSubmitting;
  start.textContent = action || "";
  element("dashboard-repair-blocked").textContent = blocked;
}

function renderHistoryBackfill(state) {
  const job = state.history_backfill;
  const status = job?.status;
  const stop = element("history-backfill-stop");
  stop.hidden = !jobActive(status) || app.config.demo;
  stop.disabled = !["queued", "starting", "running"].includes(status);
  pill("history-backfill-state", status ? jobLabel(status) : "待开始", statusKind(status));
  updateHistoryBackfillControls();
  element("history-backfill-report").hidden = !job;
  if (!job) return;

  const groups = job.categories || [];
  const datasets = job.datasets || [];
  const table = job.group ? `${job.title} · ${number.format(job.group_datasets?.length || 0)} 张表`
    : historyTableLabel(findHistoryTable(app.historyTree, job.dataset_id)) || job.dataset_id;
  kv(element("history-backfill-metadata"), [
    [job.group ? "分组" : "数据表", table], ["数据日期", dateRange(job)],
    ...(job.codes?.length ? [["代码清单", `${job.codes.join("、")}（${number.format(job.codes.length)} 个，其他代码不在本次范围）`]] : []),
    ["启动时间", displayTime(job.started_at)],
  ]);
  drawProgress(element("history-backfill-progress"), element("history-backfill-percent"), progressOf(groups, datasets, status), status);
  const group = groups[0];
  element("history-backfill-result").replaceChildren(
    ...(group ? [resultDetails(group, datasets, group.current_dataset)] : []),
  );
  element("history-backfill-message").textContent = job.message || "";
  const backfillLog = element("history-backfill-log");
  backfillLog.hidden = !job.id;
  backfillLog.onclick = () => showOpsLog({run_id: job.id});
}

function createScheduleCard(category) {
  const panel = node("article", undefined, "panel schedule-card");
  const header = node("header", undefined, "schedule-card-header");
  const actions = node("div", undefined, "schedule-card-actions");
  const summary = badge(null, "待开始");
  const start = node("button", "启动增量", "button schedule-start");
  start.type = "button";
  start.setAttribute("aria-label", `启动${category}增量采集`);
  const stop = node("button", "停止", "button schedule-stop");
  stop.type = "button";
  stop.setAttribute("aria-label", `停止${category}增量采集`);
  actions.append(summary, start, stop);
  header.append(node("h3", category), actions);
  const body = node("div", undefined, "schedule-card-body");
  const description = node("p", undefined, "muted schedule-description");
  const progressLine = node("div", undefined, "progress-cell schedule-progress");
  const progress = node("progress");
  progress.setAttribute("aria-label", `${category}增量进度`);
  const percent = node("span");
  progressLine.append(progress, percent);
  const result = node("p", undefined, "muted schedule-result");

  const meta = node("dl", undefined, "ops-kv schedule-meta");
  const status = node("p", undefined, "feedback schedule-card-feedback");
  status.setAttribute("role", "status");
  body.append(description, progressLine, result, meta, status);
  panel.append(header, body);

  const card = {panel, summary, start, stop, description, progress, percent, result, meta, status, activeJob: null};
  start.addEventListener("click", () => performOperation("/ops/category-jobs", "POST", {category}, "增量任务已提交。", status));
  stop.addEventListener("click", () => {
    if (!stop.disabled) stopCollection(card.activeJob, "已请求停止。", status);
  });
  return card;
}

function categoryCollectionJob(state, schedule) {
  const jobs = incrementalJobs(state);
  const {category, active_job_id: activeJobId} = schedule;
  if (activeJobId) {
    const current = jobs.find((job) => job.id === activeJobId);
    if (current) return current;
  }
  const belongsToCategory = (job) => job.category === category
    || Object.hasOwn(job.scheduled_categories || {}, category)
    || job.categories?.some((group) => group.name === category);
  return jobs.find((job) => jobActive(job.status) && belongsToCategory(job)) || jobs.find(belongsToCategory);
}

function updateScheduleCard(card, schedule, state, viewOnly) {
  const current = categoryCollectionJob(state, schedule);
  const activeHere = jobActive(current?.status);
  card.activeJob = activeHere ? current : null;
  const queued = !activeHere && schedule.queued;
  const group = current?.categories?.find((item) => item.name === schedule.category) || schedule.progress;
  const status = activeHere ? (current.status === "running" ? group?.status || current.status : current.status)
    : queued ? "queued" : group?.status || schedule.last_status;
  pill(card.summary, status ? jobLabel(status) : "待开始", statusKind(status));
  const lane = schedule.lane || "incremental";
  const laneLabel = scheduleLaneLabel(lane);
  const blocked = jobBlockedReason(state, lane, schedule.start_blocked);
  card.start.hidden = activeHere;
  card.start.disabled = viewOnly || Boolean(blocked);
  card.start.title = blocked;
  const batch = current?.categories?.length > 1;
  card.stop.textContent = batch ? "停止本批" : "停止";
  card.stop.setAttribute("aria-label", batch ? "停止本批分类增量采集" : `停止${schedule.category}增量采集`);
  card.stop.hidden = !activeHere || !jobActive(status);
  card.stop.disabled = viewOnly || !["queued", "starting", "running"].includes(current?.status);
  card.description.textContent = `${laneLabel} · ${number.format(schedule.datasets_total || 0)} 张数据表`;
  const progress = group && !queued ? [group] : [];
  const datasetProgress = current?.datasets?.filter((item) => item.category === schedule.category) || [];
  drawProgress(card.progress, card.percent, progressOf(progress, datasetProgress, queued ? null : status), status);
  const issue = !queued && datasetIssue(datasetProgress);
  const currentDataset = activeHere && group?.current_dataset;
  const dependencies = activeHere && group?.waiting_for || [];
  const result = issue || (currentDataset ? `正在采集 ${currentDataset}`
    : dependencies.length ? `等待依赖 ${dependencies.join("、")}`
    : queued ? "已到执行时间，等待启动。" : schedule.last_message);
  card.result.textContent = result || "";
  card.result.hidden = !result;
  card.result.classList.toggle("stage-issue", Boolean(issue));

  kv(card.meta, [["上次启动", displayTime(current?.started_at || schedule.last_started_at)]]);
}

function schedulesFrom(state) {
  const suggestions = Object.entries(state.catalog_coverage || {}).filter(([, entry]) => entry.configured > 0);
  return state.category_schedules || suggestions.map(([category, entry]) => ({category, datasets_total: entry.configured}));
}

function renderScheduleCards(state) {
  const target = element("category-schedule-grid");
  const viewOnly = app.config.demo || !Array.isArray(state.category_schedules);
  const schedules = [...schedulesFrom(state)].sort((a, b) => Number(b.lane === "incremental_fast") - Number(a.lane === "incremental_fast"));
  const active = new Set(schedules.map((item) => item.category));
  for (const [category, card] of app.scheduleCards) {
    if (!active.has(category)) {
      card.panel.remove();
      app.scheduleCards.delete(category);
    }
  }
  feedback("category-schedule-feedback", schedules.length ? "" : "暂无可定时采集的分类。");
  for (const schedule of schedules) {
    let card = app.scheduleCards.get(schedule.category);
    if (!card) {
      card = createScheduleCard(schedule.category);
      app.scheduleCards.set(schedule.category, card);
      target.append(card.panel);
    }
    updateScheduleCard(card, schedule, state, viewOnly);
  }
}

const tableScheduleCadence = {
  daily: "每日", trading_day: "每个交易日", weekly: "每周", monthly: "月末", rolling: "每日滚动检查",
};
const tableScheduleKind = {daily: "日频数据", history: "历史数据", current: "当前数据"};
const tableScheduleRetention = {current_entity: "当前名录", current_membership: "最新名单"};

function sameTablePlan(first, second) {
  return first?.enabled === second?.enabled && first?.time === second?.time;
}

function updateTableScheduleControls(row) {
  const state = app.ops;
  const editable = !app.config.demo && databaseReady(state) && !app.targetSubmitting && !row.pending;
  row.enabled.disabled = !editable;
  row.time.disabled = !editable;
  row.restore.disabled = !editable || row.draft.time === null;
  row.save.disabled = !editable || row.draft.time === "" || sameTablePlan(row.draft, row.saved);
  const blocked = jobBlockedReason(state, row.schedule.lane || "incremental", row.schedule.start_blocked ?? false);
  row.run.hidden = Boolean(row.activeJob);
  row.run.disabled = !editable || Boolean(blocked);
  row.run.title = blocked;
  row.stop.hidden = !row.activeJob;
  row.stop.disabled = !editable || !["queued", "starting", "running"].includes(row.activeJob?.status);
}

async function submitTableSchedule(row, submit) {
  if (row.pending || app.opsBusy) return;
  row.pending = true;
  updateTableScheduleControls(row);
  try {
    await submit();
  } finally {
    row.pending = false;
    if (app.tableScheduleRows.get(row.datasetId) === row) updateTableScheduleControls(row);
  }
}

function createTableScheduleRow(schedule) {
  const {dataset_id: datasetId, title = datasetId} = schedule;
  const line = node("tr");
  const name = node("div", undefined, "stage-result");
  const type = node("span", undefined, "muted fine");
  name.append(node("strong", title), node("code", datasetId), type);
  const enabled = node("input");
  enabled.type = "checkbox";
  enabled.setAttribute("aria-label", `启用${title}定时增量`);
  const checkbox = node("label", undefined, "checkbox");
  checkbox.append(enabled);
  const time = node("input");
  time.type = "time";
  time.setAttribute("aria-label", `${title}执行时间`);
  const timing = node("div", undefined, "stage-result");
  const recommendation = node("span", undefined, "muted fine");
  timing.append(time, recommendation);
  const upcoming = node("div", undefined, "stage-result");
  const next = node("span");
  const recheck = node("span", undefined, "muted fine");
  upcoming.append(next, recheck);
  const result = node("div", undefined, "stage-result");
  const summary = badge(null, "未启用");
  const previous = node("span", undefined, "muted fine");
  const activity = node("div", undefined, "stage-result table-schedule-progress");
  activity.hidden = true;
  const progressBar = node("progress");
  progressBar.setAttribute("aria-label", `${title}分片进度`);
  const progressSummary = node("span", undefined, "muted fine");
  const lastProgress = node("span", undefined, "muted fine");
  activity.append(progressBar, progressSummary, lastProgress);
  const detail = node("span", undefined, "muted fine");
  result.append(summary, previous, activity, detail);
  const actions = node("div", undefined, "table-schedule-actions");
  const save = node("button", "保存", "button");
  const restore = node("button", "用默认时间", "button");
  const run = node("button", "立即更新", "button");
  const stop = node("button", "停止", "button");
  for (const [button, label] of [[save, "保存计划"], [restore, "恢复默认时间"], [run, "立即更新"], [stop, "停止更新"]]) {
    button.type = "button";
    button.setAttribute("aria-label", `${label} · ${title}`);
  }
  const message = node("p", undefined, "feedback fine");
  message.setAttribute("role", "status");
  actions.append(save, restore, run, stop, message);
  for (const content of [name, checkbox, timing, upcoming, result, actions]) {
    const cell = node("td");
    cell.append(content);
    line.append(cell);
  }
  const row = {datasetId, line, type, enabled, time, recommendation, next, recheck, summary, previous, detail,
    activity, progressBar, progressSummary, lastProgress, save, restore, run, stop, message,
    schedule, saved: null, draft: null, pending: false, activeJob: null};
  enabled.addEventListener("change", () => {
    row.draft.enabled = enabled.checked;
    updateTableScheduleControls(row);
  });
  time.addEventListener("input", () => {
    row.draft.time = time.value === row.schedule.default_time ? null : time.value;
    updateTableScheduleControls(row);
  });
  restore.addEventListener("click", () => {
    row.draft.time = null;
    time.value = row.schedule.default_time;
    updateTableScheduleControls(row);
  });
  save.addEventListener("click", () => {
    if (!save.disabled) void submitTableSchedule(row, () => performOperation(
      "/ops/table-schedules", "PUT", {dataset_id: datasetId, ...row.draft}, "计划已保存。", message,
    ));
  });
  run.addEventListener("click", () => {
    if (!run.disabled) void submitTableSchedule(row, () => performOperation(
      "/ops/table-jobs", "POST", {dataset_id: datasetId}, "更新任务已提交。", message,
    ));
  });
  stop.addEventListener("click", () => {
    if (!stop.disabled) void submitTableSchedule(row, () => stopCollection(row.activeJob, "已请求停止。", message));
  });
  return row;
}

function updateTableScheduleProgress(row, progress, status) {
  row.activity.hidden = !progress || ["queued", "starting", "unstarted"].includes(progress.status);
  if (row.activity.hidden) return;

  const done = (progress.completed || 0) + (progress.skipped || 0) + (progress.failed || 0);
  const total = progress.planned;
  const measured = Number.isInteger(total) && total > 0;
  const count = measured ? `${number.format(done)} / ${number.format(total)}` : number.format(done);
  const planning = !Number.isInteger(total) && !done && jobActive(status);
  row.progressBar.hidden = !measured && (!jobActive(status) || total === 0);
  drawProgress(row.progressBar, row.progressSummary, measured ? {done, total, unit: "分片"} : null, status);
  row.progressSummary.textContent = [
    planning ? "分片总数统计中" : `已处理 ${count} 个分片`,
    progress.failed > 0 && `${number.format(progress.failed)} 个失败`,
    `${number.format(progress.rows || 0)} 行入库`,
  ].filter(Boolean).join(" · ");
  row.lastProgress.hidden = !progress.last_progress_at;
  if (progress.last_progress_at) {
    const minutes = Math.floor((Date.now() - Date.parse(progress.last_progress_at)) / 60000);
    row.lastProgress.textContent = [
      `最近进展 ${displayTime(progress.last_progress_at, "medium")}`,
      minutes > 0 && jobActive(status) && `${number.format(minutes)} 分钟前`,
    ].filter(Boolean).join(" · ");
  }
}

function updateTableScheduleRow(row, schedule, jobs) {
  const saved = {enabled: Boolean(schedule.enabled), time: schedule.configured_time ?? null};
  const acceptSaved = !row.draft || sameTablePlan(row.draft, row.saved) || sameTablePlan(row.draft, saved);
  row.schedule = schedule;
  row.saved = saved;
  if (acceptSaved) {
    row.draft = {...saved};
    row.enabled.checked = saved.enabled;
    row.time.value = saved.time ?? schedule.default_time;
  }
  const weeklyDay = ["一", "二", "三", "四", "五", "六", "日"][schedule.weekday ?? 4];
  const cadence = schedule.cadence === "weekly" && weeklyDay ? `每周${weeklyDay}` : tableScheduleCadence[schedule.cadence];
  row.type.textContent = [tableScheduleRetention[schedule.retention] || tableScheduleKind[schedule.kind], cadence]
    .filter(Boolean).join(" · ");
  const adjustedTime = saved.time && schedule.time && schedule.time !== saved.time;
  row.recommendation.textContent = [`默认 ${schedule.default_time}`, adjustedTime && `实际 ${schedule.time}`].filter(Boolean).join(" · ");
  row.next.textContent = schedule.calendar_pending ? "等待读取日历" : displayTime(schedule.next_run);
  row.recheck.hidden = !schedule.weekly_recheck;
  row.recheck.textContent = schedule.weekly_recheck ? `周度回查 ${displayTime(schedule.weekly_recheck)}` : "";
  row.activeJob = jobs.get(schedule.active_job_id) || (schedule.active_job_id
    ? {id: schedule.active_job_id, status: "running", datasets_total: 1} : null);
  const progress = row.activeJob?.datasets?.find((dataset) => dataset.dataset_id === schedule.dataset_id);
  const status = row.activeJob?.status === "running" ? progress?.status || "running"
    : row.activeJob?.status || (schedule.queued ? "queued" : schedule.last_status);
  pill(row.summary, status ? jobLabel(status) : schedule.enabled ? "待运行" : "未启用", statusKind(status));
  row.previous.textContent = progress?.started_at ? `本次启动 ${displayTime(progress.started_at)}`
    : schedule.last_started_at ? `上次启动 ${displayTime(schedule.last_started_at)}` : "";
  updateTableScheduleProgress(row, progress, status);
  row.detail.textContent = progress?.message || (!row.activeJob && schedule.last_message) || "";
  const batch = row.activeJob?.datasets_total > 1;
  row.stop.textContent = batch ? "停止本批" : "停止";
  row.stop.setAttribute("aria-label", batch ? "停止本批数据更新" : `停止更新 · ${schedule.title || row.datasetId}`);
  updateTableScheduleControls(row);
}

function readTableFilter() {
  return {
    category: element("table-schedule-category").value,
    kind: element("table-schedule-kind").value,
    search: element("table-schedule-search").value.trim(),
    states: app.tableFilter.states,
  };
}

function saveTableFilter(filter) {
  app.tableFilter = filter;
  if (location.pathname !== "/operations") return;
  const query = tableScheduleFilter.serialize(filter, location.search);
  if (query !== location.search) history.replaceState(history.state, "", `${location.pathname}${query}${location.hash}`);
}

function renderTableStates(counts, total) {
  const group = element("table-schedule-states");
  if (!app.tableStateButtons.size) {
    for (const state of [{id: null, label: "全部", tone: ""}, ...tableScheduleFilter.states]) {
      const button = node("button", undefined, "table-state-chip");
      button.type = "button";
      button.dataset.tone = state.tone;
      button.append(node("span", state.label), node("span", "0", "table-state-count"));
      button.addEventListener("click", () => {
        app.tableFilter = tableScheduleFilter.toggle(readTableFilter(), state.id);
        renderTableSchedules(app.ops);
      });
      app.tableStateButtons.set(state.id, button);
      group.append(button);
    }
  }
  const chosen = new Set(app.tableFilter.states);
  for (const [state, button] of app.tableStateButtons) {
    const count = state === null ? total : counts[state];
    const pressed = state === null ? !chosen.size : chosen.has(state);
    button.lastChild.textContent = number.format(count);
    button.setAttribute("aria-pressed", String(pressed));
    button.setAttribute("aria-label", `${state === null ? "全部状态" : tableScheduleFilter.label(state)}：${count} 张表`);
  }
}

function updateTableBatchControl(state, visible) {
  const button = element("table-schedule-run-all");
  app.tableBatch = tableScheduleFilter.runnable(visible);
  const editable = !app.config.demo && databaseReady(state) && !app.targetSubmitting;
  const unavailable = !editable ? collectionUnavailableReason(state) || "当前不能提交任务。"
    : jobBlockedReason(state, "table-refresh", false);
  const reason = unavailable || (!app.tableBatch.length
    ? (visible.length ? "筛选结果里的表都已在运行、排队或所在通道正忙。" : "没有匹配的数据表。") : "");
  button.textContent = app.tableBatch.length ? `全部立即更新（${number.format(app.tableBatch.length)}）` : "全部立即更新";
  button.disabled = Boolean(reason) || app.opsBusy;
  button.title = reason;
}

function tableFilterDescription(filter) {
  return [
    filter.states.length ? `状态：${filter.states.map(tableScheduleFilter.label).join("、")}` : "状态：全部",
    `分类：${filter.category || "全部分类"}`,
    filter.kind && `更新方式：${element("table-schedule-kind").selectedOptions[0]?.textContent || filter.kind}`,
    filter.search && `查找：“${filter.search}”`,
  ].filter(Boolean).join(" · ");
}

function openTableBatchConfirm() {
  const button = element("table-schedule-run-all");
  if (button.disabled || !app.ops) return;
  const filter = readTableFilter();
  const {visible} = tableScheduleFilter.apply(app.ops.table_schedules || [], filter);
  const batch = tableScheduleFilter.runnable(visible);
  if (!batch.length) return;
  const dialog = element("table-schedule-confirm");
  dialog.datasetIds = batch.map((schedule) => schedule.dataset_id);
  const slots = app.ops.job_slots;
  element("table-schedule-confirm-count").textContent = `将立即更新筛选出的 ${number.format(batch.length)} 张表`
    + (slots ? `（同时运行上限 ${number.format(slots.limit)} 个任务，当前运行 ${number.format(slots.running)} 个、排队 ${number.format(slots.queued)} 个）。` : "。");
  element("table-schedule-confirm-filter").textContent = tableFilterDescription(filter);
  const shown = batch.slice(0, 8).map((schedule) => {
    const item = node("li");
    item.append(node("span", schedule.title || schedule.dataset_id), " ", node("code", schedule.dataset_id));
    return item;
  });
  if (batch.length > shown.length) shown.push(node("li", `等共 ${number.format(batch.length)} 张`, "muted"));
  element("table-schedule-confirm-tables").replaceChildren(...shown);
  const skipped = visible.length - batch.length;
  element("table-schedule-confirm-skipped").textContent = skipped
    ? `另有 ${number.format(skipped)} 张已在运行、排队或所在通道正忙，本次不提交。` : "";
  dialog.returnValue = "";
  dialog.showModal();
}

function submitTableBatch(datasetIds) {
  return performOperation("/ops/table-jobs/batch", "POST", {dataset_ids: datasetIds}, (result) => {
    const started = result.batch?.started?.length || 0;
    const skipped = result.batch?.skipped || [];
    return [`已提交 ${number.format(started)} 张表的更新任务。`,
      skipped.length && `${number.format(skipped.length)} 张未提交（已在运行、排队或所在通道正忙）。`].filter(Boolean).join("");
  }, "table-schedule-feedback");
}

function renderTableSchedules(state, progressOnly = false) {
  const table = element("table-schedule-panel");
  const schedules = state?.table_schedules || [];
  table.hidden = !schedules.length;
  if (!schedules.length) return;
  const jobs = new Map([...(state.active_jobs || []), ...incrementalJobs(state)].map((job) => [job.id, job]));
  const body = element("table-schedule-rows");
  if (progressOnly) {
    for (const row of app.tableScheduleRows.values()) {
      if (row.line.parentNode === body && row.schedule.active_job_id) updateTableScheduleRow(row, row.schedule, jobs);
    }
    return;
  }

  const category = element("table-schedule-category");
  const categories = [...new Set(schedules.map((schedule) => schedule.category))];
  const categoryValues = Array.from(category.options, (option) => option.value);
  if (categoryValues.join("\n") !== ["", ...categories].join("\n")) {
    const previous = category.value;
    category.replaceChildren(...["", ...categories].map((name) => {
      const option = node("option", name || "全部分类");
      option.value = name;
      return option;
    }));
    const restored = categoryValues.length ? previous : app.tableFilter.category;
    category.value = restored !== null && (!restored || categories.includes(restored)) ? restored : categories[0];
  }
  const filter = readTableFilter();
  const {visible, counts, base} = tableScheduleFilter.apply(schedules, filter);
  renderTableStates(counts, base.length);
  saveTableFilter(filter);
  const enabled = visible.filter((schedule) => schedule.enabled).length;
  const summary = element("table-schedule-summary");
  const label = visible.length ? `${number.format(visible.length)} 张表 · ${number.format(enabled)} 张已启用` : "没有匹配的数据表。";
  if (summary.textContent !== label) summary.textContent = label;
  element("table-schedule-results").hidden = !visible.length;
  updateTableBatchControl(state, visible);

  let next = body.firstChild;
  for (const schedule of visible) {
    let row = app.tableScheduleRows.get(schedule.dataset_id);
    if (!row) {
      row = createTableScheduleRow(schedule);
      app.tableScheduleRows.set(schedule.dataset_id, row);
    }
    updateTableScheduleRow(row, schedule, jobs);
    if (row.line !== next) body.insertBefore(row.line, next);
    next = row.line.nextSibling;
  }
  while (next) {
    const removed = next;
    next = next.nextSibling;
    removed.remove();
  }
}

function auditCount(value) {
  return Number.isInteger(value) && value >= 0 ? number.format(value) : "—";
}

function freshnessTableName(row) {
  const name = node("div", undefined, "stage-result");
  name.append(node("strong", row.title || row.dataset_id), node("code", row.dataset_id));
  if (row.category) name.append(node("span", row.category, "muted fine"));
  return name;
}

function freshnessDates(row) {
  if (row.basis !== "snapshot") return [displayDate(row.max_date), displayDate(row.expected_date)];

  const latest = node("div", undefined, "stage-result");
  latest.append(node("span", row.last_snapshot_date ? `完整同步 ${displayDate(row.last_snapshot_date)}`
    : "暂无完整同步"),
    node("span", `最新业务日期 ${displayDate(row.max_date)}`, "muted fine"));
  const expected = row.expected_date ? `应同步 ${displayDate(row.expected_date)}` : "—";
  if (row.expected_at) return [latest, `${expected} ${row.expected_at.slice(11, 16)} 后`];
  return [latest, expected];
}

function renderFreshnessUnknown(report) {
  const rows = report?.unknown_tables || [];
  const details = element("freshness-unknown");
  details.hidden = !rows.length;
  if (!rows.length) {
    details.open = false;
    element("freshness-unknown-results").replaceChildren();
    return;
  }
  element("freshness-unknown-summary").textContent = `暂无法判断 · ${number.format(rows.length)} 张表`;
  asTable(element("freshness-unknown-results"), ["数据表", "当前最新日期", "预期最新日期", "原因"],
    rows.map((row) => [freshnessTableName(row), ...freshnessDates(row), row.reason]));
}

function renderFreshnessSnapshots(report) {
  const rows = (report?.snapshot_tables || []).filter((row) => row.status === "fresh");
  const details = element("freshness-snapshots");
  const table = element("freshness-snapshot-results");
  details.hidden = !rows.length;
  if (!rows.length) {
    details.open = false;
    table.replaceChildren();
    return;
  }
  element("freshness-snapshots-summary").textContent = `已同步名录和名单 · ${number.format(rows.length)} 张表`;
  asTable(table, ["数据表", "最新业务日期", "最近完整同步", "预期同步日期"],
    rows.map((row) => [freshnessTableName(row), displayDate(row.max_date), displayDate(row.last_snapshot_date),
      displayDate(row.expected_date)]));
}

function setFreshnessReport(report) {
  app.freshness = report;
  renderFreshnessUnknown(report);
  renderFreshnessSnapshots(report);
}

function renderFreshness(state) {
  const check = state?.dashboard_check;
  // Import each report once. A later single-table refresh may already have newer results.
  if (app.freshnessCheckId !== (check?.id || null)) {
    app.freshnessCheckId = check?.id || null;
    app.freshnessRequest?.abort();
    app.freshnessRequest = null;
    app.tableRefreshErrors.clear();
    feedback("freshness-feedback");
    setFreshnessReport(null);
  }
  if (!app.freshness && check?.freshness && !jobActive(check.status)) setFreshnessReport(check.freshness);
  const report = app.freshness;

  const metrics = element("freshness-metrics");
  metrics.hidden = !report;
  if (report) kv(metrics, [
    ["检测时间", displayTime(report.checked_at)],
    ["已检测", auditCount(report.checked)],
    ["待刷新", auditCount(report.stale_tables.length)],
  ]);

  const jobs = new Map((state?.table_refresh_jobs || []).map((job) => [job.dataset_id, job]));
  const rows = new Map((report?.stale_tables || []).map((row) => [row.dataset_id, row]));
  for (const [id, job] of jobs) {
    if (jobActive(job.status) && !rows.has(id)) rows.set(id, {dataset_id: id, title: job.title, retention: job.retention});
  }
  const target = element("freshness-results");
  target.hidden = !report && !rows.size;
  element("freshness-report").hidden = target.hidden;
  if (target.hidden) return;
  element("freshness-summary").textContent = report
    ? `最新入库日期与名录同步 · ${number.format(report.stale_tables.length)} 张表待刷新`
    : "最新入库日期与名录同步 · 正在刷新";

  const focusedDataset = document.activeElement?.dataset?.tableRefresh;
  let focusedButton;
  const blocked = state ? jobBlockedReason(state, "table-refresh") : "正在读取采集状态。";
  const columns = ["数据表", "当前最新日期", "预期最新日期", "检测说明", "刷新进度", "操作"];
  asTable(target, columns, [...rows.values()].map((row) => {
    const id = row.dataset_id;
    const job = jobs.get(id);
    const pending = app.tableRefreshPending.has(id)
      || opsPoll.submitted.has(jobStartKey("/ops/jobs/table-refresh", {dataset_id: id}));
    const active = jobActive(job?.status);
    const status = pending && !active ? "starting" : job?.status;
    const progress = node("div", undefined, "stage-result");
    progress.append(badge(status, "待刷新"));
    if (job && active) {
      const bar = node("progress");
      const percent = node("span");
      bar.setAttribute("aria-label", `${row.title || id}刷新进度`);
      const line = node("div", undefined, "schedule-progress");
      line.append(bar, percent);
      progress.append(line);
      drawProgress(bar, percent, progressOf(job.categories || [], job.datasets || [], status), status);
    }
    const issue = job && datasetIssue(job.datasets || []);
    const submissionError = !active && app.tableRefreshErrors.get(id);
    const message = submissionError || issue || job?.message;
    if (message) progress.append(node("span", message, submissionError || issue ? "stage-issue" : "muted fine"));
    progress.append(opsLogLink({dataset_id: id}, "抓取日志"));

    const label = {current_entity: "同步名录", current_membership: "同步最新名单"}[row.retention] || "单表刷新";
    const refresh = node("button", label, "button");
    refresh.type = "button";
    refresh.dataset.tableRefresh = id;
    refresh.setAttribute("aria-label", `刷新${row.title || id}`);
    refresh.title = pending ? "正在提交刷新任务。" : active ? "当前数据表正在刷新。"
      : blocked || (app.targetSubmitting ? "正在切换目标数据库。" : "");
    refresh.disabled = Boolean(refresh.title);
    refresh.addEventListener("click", () => void startTableRefresh(id));
    if (focusedDataset === id) focusedButton = refresh;
    return [freshnessTableName(row), ...freshnessDates(row), row.reason || "—", progress, refresh];
  }), report?.checked ? "本次检测未发现需要刷新的数据表。" : "暂时无法判断已初始化的数据表是否需要刷新。");
  if (focusedButton && !focusedButton.disabled) focusedButton.focus({preventScroll: true});
}

async function loadFreshness() {
  const state = app.ops;
  if (!state || !databaseReady(state) || app.targetSubmitting) return;
  app.freshnessRequest?.abort();
  const controller = new AbortController();
  app.freshnessRequest = controller;
  feedback("freshness-feedback");
  renderFreshness(state);
  try {
    const report = await request("/ops/freshness", {signal: controller.signal});
    if (!controller.signal.aborted) setFreshnessReport(report);
  } catch (error) {
    if (!controller.signal.aborted) feedback("freshness-feedback", error.message, true);
  } finally {
    if (app.freshnessRequest === controller) {
      app.freshnessRequest = null;
      renderFreshness(app.ops);
    }
  }
}

async function startTableRefresh(id) {
  const state = app.ops;
  const path = "/ops/jobs/table-refresh";
  const body = {dataset_id: id};
  const key = jobStartKey(path, body);
  if (!state || jobBlockedReason(state, "table-refresh") || app.targetSubmitting
      || app.tableRefreshPending.has(id) || opsPoll.submitted.has(key)
      || state.table_refresh_jobs?.some((job) => job.dataset_id === id && jobActive(job.status))) return;
  const target = targetIdentity(state.target);
  app.tableRefreshPending.add(id);
  app.tableRefreshErrors.delete(id);
  renderFreshness(state);
  updateDatabaseTargetControls(state);
  try {
    const result = await requestJobStart(path, {method: "POST", body: JSON.stringify(body)});
    if (target !== targetIdentity(app.ops?.target)) return;
    opsPoll.submitted.set(key, null);
    feedback("freshness-feedback", acceptedMessage(result, `${id} 刷新任务已提交。`));
  } catch (error) {
    if (target !== targetIdentity(app.ops?.target)) return;
    if (error.status && error.status < 500) app.tableRefreshErrors.set(id, error.message);
    else unknownSubmission(key, "freshness-feedback");
  } finally {
    app.tableRefreshPending.delete(id);
    if (app.ops) {
      renderFreshness(app.ops);
      updateDatabaseTargetControls(app.ops);
    }
    if (opsPoll.submitted.has(key)) {
      invalidateOpsRead();
      void pollOperations(true);
    }
  }
}

function auditDifferences(result) {
  return (result.missing || 0) + (result.changed || 0);
}

function dateRange(record) {
  return [...new Set([record.start, record.end].filter(Boolean).map(displayDate))].join(" 至 ");
}

function renderDataAudit(state) {
  const audit = state.data_audit;
  const status = audit?.status;
  const repairing = status === "repairing";
  const active = dataAuditActive(audit);
  const select = element("data-audit-category");
  const categories = state.data_audit_categories || schedulesFrom(state).map((item) => item.category);
  if (JSON.stringify(Array.from(select.options, (option) => option.value).slice(1)) !== JSON.stringify(categories)) {
    const previous = select.value;
    const placeholder = node("option", "请选择分类");
    placeholder.value = "";
    select.replaceChildren(placeholder, ...categories.map((category) => {
      const option = node("option", category);
      option.value = category;
      return option;
    }));
    if (categories.includes(previous)) select.value = previous;
    else if (categories.includes(audit?.category)) select.value = audit.category;
  }

  const blocked = collectionUnavailableReason(state) || (!categories.length ? "暂无可走查的分类。" : "");
  const start = element("data-audit-submit");
  const stop = element("data-audit-stop");
  select.disabled = Boolean(blocked || active);
  start.disabled = Boolean(blocked || active || !select.value);
  start.title = blocked;
  stop.hidden = !active || app.config.demo;
  stop.disabled = !["starting", "running", "repairing"].includes(status);
  stop.textContent = repairing ? "停止补齐" : "停止走查";
  element("data-audit-blocked").textContent = active ? "" : blocked;

  const statusLabel = {starting: "启动走查", running: "走查中", repairing: "补齐中", repaired: "已补齐"}[status];
  pill("data-audit-state", statusLabel || (status ? jobLabel(status) : "待开始"),
    repairing ? "busy" : status === "repaired" ? "ok" : statusKind(status));
  element("data-audit-report").hidden = !audit;
  if (!audit) return;

  const results = [...(audit.results || [])].sort((left, right) => auditDifferences(right) - auditDifferences(left));
  const scope = audit.scope || dateRange(audit);
  const count = results.filter((item) => auditDifferences(item) > 0).length;
  const hasComparedData = results.some((item) => item.checked_partitions > 0);
  kv(element("data-audit-metrics"), [
    ["走查分类", audit.category],
    ["走查范围", scope || "按各接口的增量窗口"],
    ["已处理数据表", `${auditCount(audit.datasets_checked)} / ${auditCount(audit.datasets_total)}`],
    ["发现差异的数据表", hasComparedData ? auditCount(count) : "—"],
    ["发现缺失行", hasComparedData ? auditCount(audit.missing) : "—"],
    ["发现变更行", hasComparedData ? auditCount(audit.changed) : "—"],
  ]);

  const repairProgress = audit.repair;
  const measure = repairProgress?.total > 0 && Number.isInteger(repairProgress.processed)
    ? {done: repairProgress.processed, total: repairProgress.total, unit: "分片"}
    : audit.datasets_total > 0 && Number.isInteger(audit.datasets_checked)
    ? {done: audit.datasets_checked, total: audit.datasets_total, unit: "数据表"} : null;
  const progress = element("data-audit-progress");
  progress.setAttribute("aria-label", repairProgress ? "数据补齐进度" : "数据走查进度");
  element("data-audit-progress-line").hidden = !active && !measure;
  drawProgress(progress, element("data-audit-percent"), measure, repairing ? "running" : status);
  element("data-audit-message").textContent = audit.message || "";

  asTable(element("data-audit-results"), ["数据表", "核对状态", "日期范围", "缺失行", "变更行", "已核对上游行", "已核对分片", "失败分片", "说明"],
    results.map((row) => {
      const compared = row.checked_partitions > 0;
      return [
        node("code", row.dataset_id), badge(row.status, "待核对"), display(dateRange(row)),
        auditCount(compared ? row.missing : undefined), auditCount(compared ? row.changed : undefined),
        auditCount(compared ? row.source_rows : undefined), auditCount(row.checked_partitions),
        auditCount(row.failed_partitions), display(row.message),
      ];
    }), jobActive(status) ? "正在核对数据，结果将陆续显示。" : "本次没有可显示的走查明细。");

  const repair = element("data-audit-repair");
  const repairBlocked = audit.can_repair ? jobBlockedReason(state) : "";
  repair.disabled = Boolean(active || repairBlocked || audit.can_repair !== true);
  repair.textContent = repairing ? "补齐中" : "启动补齐";
  repair.title = repairBlocked;
  const repaired = repairProgress?.written ?? audit.repaired;
  const repairNote = [
    Number.isInteger(repaired) && `已写入 ${auditCount(repaired)} 行`,
    repairProgress?.skipped > 0 && `跳过 ${auditCount(repairProgress.skipped)} 个分片`,
    repairProgress?.failed > 0 && `失败 ${auditCount(repairProgress.failed)} 个分片`,
    repairProgress?.message,
  ].filter(Boolean).join(" · ");
  element("data-audit-repair-info").textContent = repairNote || repairBlocked
    || (audit.can_repair ? `确认后补齐${audit.category}已核对出的差异。` : "");
}

function codeMigrationActive(migration) {
  return ["starting", "running", "stopping"].includes(migration?.run?.status);
}

function selectedCodeMigration(state) {
  const list = state.code_migrations || [];
  const select = element("code-migration-select");
  const ids = list.map((item) => item.id);
  if (JSON.stringify(Array.from(select.options, (option) => option.value)) !== JSON.stringify(ids)) {
    const previous = select.value;
    select.replaceChildren(...list.map((item) => {
      const option = node("option", item.title);
      option.value = item.id;
      return option;
    }));
    if (ids.includes(previous)) select.value = previous;
  }
  return list.find((item) => item.id === select.value) || list[0];
}

function codeSpan(first, last) {
  return first || last ? `${displayDate(first)} 至 ${displayDate(last)}` : "—";
}

function renderCodeMigration(state) {
  const list = state.code_migrations || [];
  element("code-migration-panel").hidden = !list.length;
  if (!list.length) return;
  const migration = selectedCodeMigration(state);
  const {preview, run} = migration;
  const active = codeMigrationActive(migration);
  const busy = list.some(codeMigrationActive);
  const blocked = app.config.demo ? "演示环境仅供查看。"
    : !databaseReady(state) ? state.target?.error || "请先初始化或重新连接目标数据库。" : "";
  const pending = preview?.mapped?.length || 0;
  element("code-migration-select").disabled = Boolean(blocked || busy);
  element("code-migration-preview").disabled = Boolean(blocked || busy);
  const start = element("code-migration-start");
  start.disabled = Boolean(blocked || busy || !pending);
  start.title = blocked || (!preview ? "请先预览" : !pending ? "没有待迁移的旧代码" : "");
  const stop = element("code-migration-stop");
  stop.hidden = !active || app.config.demo;
  stop.disabled = !["starting", "running"].includes(run?.status);
  element("code-migration-description").textContent =
    `${migration.description}（数据表 ${migration.dataset_id}，映射 ${number.format(migration.mapping_size)} 条）`;
  element("code-migration-blocked").textContent = active ? "" : blocked;
  const label = active ? (run.status === "stopping" ? "正在停止" : "迁移中")
    : !preview ? "待预览" : pending ? "待迁移" : "已是新代码";
  pill("code-migration-state", label, active ? "busy" : preview && !pending ? "ok" : pending ? "warning" : "");

  element("code-migration-report").hidden = !preview && !run;
  if (!preview && !run) return;
  const unmapped = preview?.unmapped || [];
  kv(element("code-migration-metrics"), [
    ["预览时间", displayTime(preview?.created_at)],
    ["表内行数", preview ? number.format(preview.rows) : "—"],
    ["映射", preview ? `${number.format(preview.mapping_size)} 条，表里有 ${number.format(preview.legacy_codes)} 个待迁移的旧代码` : "—"],
    ["待迁移行", preview ? number.format(preview.pending_rows) : "—"],
    ["已是新代码的行", preview ? number.format(preview.current_rows) : "—"],
    ["新旧代码同日并存", preview ? `${number.format(preview.conflicts)} 行（值不同 ${number.format(preview.conflicts_differing)} 行）` : "—"],
    ["未映射的代码", preview ? `${number.format(unmapped.length)} 个，${number.format(preview.unmapped_rows)} 行` : "—"],
    ["上次迁移", run ? `${jobLabel(run.status)} · ${displayTime(run.finished_at || run.started_at)}` : "—"],
  ]);
  const progress = run?.progress;
  element("code-migration-progress-line").hidden = !active && !progress?.processed;
  drawProgress(element("code-migration-progress"), element("code-migration-percent"),
    progress?.total > 0 ? {done: progress.processed, total: progress.total, unit: "个代码"} : null, run?.status);
  const current = active && progress?.current_code ? `正在迁移：${progress.current_code}。` : "";
  element("code-migration-message").textContent = current + (run?.message || "");

  asTable(element("code-migration-mapped"), ["旧代码", "新代码", "行数", "日期范围", "同日并存", "其中值不同"],
    (preview?.mapped || []).map((item) => [
      node("code", item.legacy), node("code", item.code), number.format(item.rows), codeSpan(item.min_date, item.max_date),
      number.format(item.conflicts), number.format(item.conflicts_differing),
    ]), "没有待迁移的旧代码。");
  asTable(element("code-migration-unmapped"), ["代码", "行数", "日期范围", "行名"],
    unmapped.map((item) => [node("code", item.code), number.format(item.rows), codeSpan(item.min_date, item.max_date),
      (item.names || []).join("、")]), "没有未映射的代码。");
  asTable(element("code-migration-conflicts"), ["旧代码", "新代码", "日期", "不同的字段", "旧值", "保留的值"],
    (preview?.conflict_samples || []).map((item) => [
      node("code", item.old_code), node("code", item.new_code), displayDate(item.date), item.fields.join("、"),
      display(item.old), display(item.kept),
    ]), "没有值不同的同日冲突。");
  asTable(element("code-migration-mapping"), ["旧代码", "新代码", "新行名"],
    migration.mapping.map((item) => [node("code", item.legacy), node("code", item.code), item.name]), "");
}

function databaseStats(state, stat = {}) {
  if (state.status_refresh && !state.status_refresh.updated_at) return ["等待统计", "等待统计"];
  return [number.format(stat.row_count || 0), codeSpan(stat.min_date, stat.max_date)];
}

function renderFundSources(state) {
  const rows = state.fund_sources || [];
  element("fund-source-panel").hidden = !rows.length;
  if (!rows.length) return;
  const stats = new Map((state.database || []).map((item) => [item.dataset_id, item]));
  asTable(element("fund-sources"), ["数据表", "采集", "粒度", "采集范围", "已入库记录", "已入库日期范围", "来源与口径"],
    rows.map((row) => {
      return [freshnessTableName(row), row.enabled ? "已启用" : "未启用",
        row.strategy.endsWith("snapshot") ? "观察快照" : "历史",
        row.trial_codes?.length ? `限 ${row.trial_codes.length} 个代码` :
          row.strategy.startsWith("code_") ? "按主档逐代码" : "整批",
        ...databaseStats(state, stats.get(row.dataset_id)), row.description];
    }), "");
}

function renderRetiredDatasets(state) {
  const rows = state.retired_datasets || [];
  element("retired-panel").hidden = !rows.length;
  if (!rows.length) return;
  const stats = new Map((state.database || []).map((item) => [item.dataset_id, item]));
  asTable(element("retired-datasets"), ["数据表", "状态", "停用日期", "已入库记录", "已入库日期范围", "原因"],
    rows.map((row) => {
      const tag = node("span", undefined, "state-pill");
      pill(tag, "已停用");
      return [freshnessTableName(row), tag, displayDate(row.since),
        ...databaseStats(state, stats.get(row.dataset_id)), row.reason];
    }), "");
}

function jobHistoryTitle(entry) {
  if (entry.trigger === "dashboard_check") return "数据完整性检测";
  if (entry.trigger === "dashboard_fix") return "近期数据缺口修复";
  if (entry.trigger === "dashboard_repair") return "行情看板数据修复";
  if (entry.trigger === "table_refresh") return `单表刷新 · ${entry.title || entry.dataset_id}`;
  if (entry.trigger === "table_schedule" || entry.trigger === "table_manual") {
    const targets = Object.keys(entry.table_targets || {});
    const label = entry.trigger === "table_schedule" ? "定时更新" : "立即更新";
    return targets.length > 1 ? `${label} · ${number.format(targets.length)} 张表`
      : `${label} · ${entry.title || targets[0] || entry.dataset_id}`;
  }
  if (entry.trigger === "history_backfill" && entry.group) return `整组回刷 · ${entry.title}`;
  if (entry.trigger === "history_backfill") {
    const label = historyTableLabel(findHistoryTable(app.historyTree, entry.dataset_id)) || entry.dataset_id;
    return entry.codes?.length ? `单表回刷 · ${label}（${number.format(entry.codes.length)} 个代码）` : `单表回刷 · ${label}`;
  }
  if (entry.trigger === "category_schedule") {
    const categories = Object.keys(entry.scheduled_categories || {});
    if (categories.length === 1) return `${categories[0]} · 定时增量`;
    return `定时增量（${number.format(categories.length)} 类）`;
  }
  if (entry.category) return `${entry.category}增量`;
  return isFullJob(entry) ? "全库离线" : jobModes[entry.mode] || entry.mode;
}

const opsLog = {events: [], latestSeq: null, nextBefore: null, loaded: false, request: null, timer: null, open: new Set(),
  extra: {}};
const opsLogExtraFilters = {event: "事件", source: "来源", category: "分类"};
const opsLogLevels = {ERROR: ["错误", "error"], WARN: ["警告", "warning"], INFO: ["信息", ""], DEBUG: ["逐分片", ""]};
const opsLogInputs = [["kind", "ops-log-kind"], ["dataset_id", "ops-log-dataset"], ["run_id", "ops-log-run"],
  ["error_code", "ops-log-error"], ["q", "ops-log-query"], ["target", "ops-log-target"]];
const opsLogColumns = ["时间", "级别", "事件", "数据表", "分片", "状态", "错误分类", "行数", "耗时", "消息", ""];

function opsLogParams(extra = {}) {
  const params = new URLSearchParams();
  const hours = Number(element("ops-log-range").value) || 24;
  params.set("since", new Date(Date.now() - hours * 3600 * 1000).toISOString());
  for (const box of document.querySelectorAll("#ops-log-form input[name=level]:checked")) params.append("level", box.value);
  for (const [name, id] of opsLogInputs) {
    const value = element(id).value.trim();
    if (value) params.set(name, value);
  }
  for (const [name, value] of Object.entries({...opsLog.extra, ...extra})) {
    if (value !== undefined && value !== null) params.set(name, value);
  }
  return params;
}

function opsLogLink(filters, label = "日志") {
  const button = node("button", label, "link-button");
  button.type = "button";
  button.addEventListener("click", () => showOpsLog(filters));
  return button;
}

function showOpsLog(filters) {
  opsLog.extra = Object.fromEntries(Object.keys(opsLogExtraFilters).filter((name) => filters[name])
    .map((name) => [name, filters[name]]));
  for (const [name, id] of opsLogInputs) {
    if (name !== "target") element(id).value = filters[name] || "";
  }
  element("ops-log-range").value = filters.run_id ? "168" : element("ops-log-range").value;
  if (filters.run_id || filters.dataset_id) {
    for (const box of document.querySelectorAll("#ops-log-form input[name=level]")) {
      box.checked = box.value !== "DEBUG" || Boolean(filters.run_id);
    }
  }
  element("ops-log-panel").scrollIntoView({behavior: "smooth", block: "start"});
  void loadOpsLog();
}

function opsLogDuration(value) {
  if (value === null || value === undefined) return "—";
  return value >= 1000 ? `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)} 秒` : `${value} 毫秒`;
}

function opsLogDetail(event) {
  const shown = Object.fromEntries(Object.entries(event).filter(([, value]) => value !== null && value !== ""));
  const pre = node("pre");
  pre.textContent = JSON.stringify(shown, null, 2);
  return pre;
}

function renderOpsLog() {
  const target = element("ops-log-results");
  if (!opsLog.events.length) {
    target.replaceChildren(node("p", "当前筛选条件下没有日志。", "empty"));
    element("ops-log-more").hidden = true;
    return;
  }
  const table = node("table");
  const head = node("thead");
  const headings = node("tr");
  for (const label of opsLogColumns) {
    const cell = node("th", label);
    cell.scope = "col";
    headings.append(cell);
  }
  head.append(headings);
  const body = node("tbody");
  for (const event of opsLog.events) {
    const line = node("tr");
    line.dataset.level = event.level;
    const level = node("span", undefined, "state-pill");
    const [label, tone] = opsLogLevels[event.level] || [event.level, ""];
    pill(level, label, tone);
    const toggle = node("button", opsLog.open.has(event.event_id) ? "收起" : "详情", "link-button");
    toggle.type = "button";
    toggle.addEventListener("click", () => {
      if (opsLog.open.has(event.event_id)) opsLog.open.delete(event.event_id);
      else opsLog.open.add(event.event_id);
      renderOpsLog();
    });
    const cells = [displayTime(event.ts, "medium"), level, event.event, event.dataset_id, event.partition_id,
      event.status, event.error_code, event.rows_written ?? event.rows_source, opsLogDuration(event.duration_ms),
      event.message, toggle];
    cells.forEach((value, index) => {
      const cell = node("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = display(value);
      if (index === 9) cell.className = "ops-log-message";
      line.append(cell);
    });
    body.append(line);
    if (opsLog.open.has(event.event_id)) {
      const detail = node("tr", undefined, "ops-log-detail");
      const cell = node("td");
      cell.colSpan = opsLogColumns.length;
      cell.append(opsLogDetail(event));
      detail.append(cell);
      body.append(detail);
    }
  }
  table.append(head, body);
  target.replaceChildren(table);
  element("ops-log-more").hidden = !opsLog.nextBefore;
}

function renderOpsLogStatus(status) {
  if (!status) {
    pill("ops-log-state", "未启用", "");
  } else if (status.error) {
    pill("ops-log-state", "仅内存", "warning");
    element("ops-log-state").title = status.error;
  } else {
    pill("ops-log-state", status.queued ? `待写入 ${number.format(status.queued)} 条` : "记录中", "ok");
    element("ops-log-state").title = "";
  }
}

async function loadOpsLogSummary() {
  const params = new URLSearchParams({target: element("ops-log-target").value});
  try {
    const summary = await request(`/ops/logs/summary?${params}`);
    const target = element("ops-log-summary");
    if (!summary.day) {
      target.hidden = true;
      return;
    }
    const counts = (span) => `错误 ${number.format(span?.ERROR || 0)} · 警告 ${number.format(span?.WARN || 0)}`;
    const top = (rows) => rows?.length ? rows.map((row) => `${row.value} ${number.format(row.count)}`).join("、") : "—";
    kv(target, [["最近 1 小时", counts(summary.hour)], ["最近 24 小时", counts(summary.day)],
      ["24 小时内问题最多的表", top(summary.top_dataset_id)], ["错误分类", top(summary.top_error_code)]]);
    target.hidden = false;
  } catch {
    element("ops-log-summary").hidden = true;
  }
}

async function loadOpsLog({append = false, follow = false} = {}) {
  if (!app.config?.operations) return;
  if (opsLog.request && !follow) opsLog.request.abort();
  if (opsLog.request && follow) return;
  const controller = new AbortController();
  opsLog.request = controller;
  const extra = {limit: 100};
  if (append) extra.before_seq = opsLog.nextBefore;
  if (follow) extra.after_seq = opsLog.latestSeq ?? 0;
  if (!append && !follow) feedback("ops-log-feedback", "正在读取日志…");
  try {
    const result = await request(`/ops/logs?${opsLogParams(extra)}`, {signal: controller.signal});
    if (append) {
      opsLog.events = [...opsLog.events, ...result.events];
      opsLog.nextBefore = result.next_before;
    } else if (follow) {
      opsLog.events = [...result.events, ...opsLog.events].slice(0, 1000);
    } else {
      opsLog.events = result.events;
      opsLog.nextBefore = result.next_before;
      opsLog.open.clear();
      void loadOpsLogSummary();
    }
    if (result.latest_seq !== null && result.latest_seq !== undefined) {
      opsLog.latestSeq = Math.max(opsLog.latestSeq ?? 0, result.latest_seq);
    } else if (!append && !follow) {
      opsLog.latestSeq = null;
    }
    renderOpsLogStatus(result.status);
    renderOpsLog();
    const pinned = Object.entries(opsLog.extra).map(([name, value]) => `${opsLogExtraFilters[name]}=${value}`);
    if (!follow) feedback("ops-log-feedback", pinned.length ? `另按 ${pinned.join("、")} 筛选，点「清除筛选」取消。` : "");
  } catch (error) {
    if (!controller.signal.aborted) feedback("ops-log-feedback", error.message, true);
  } finally {
    if (opsLog.request === controller) opsLog.request = null;
  }
}

function setOpsLogFollow(enabled) {
  window.clearInterval(opsLog.timer);
  opsLog.timer = enabled ? window.setInterval(() => {
    if (!element("operations-view").hidden && !document.hidden) void loadOpsLog({follow: true});
  }, 5000) : null;
}

function exportOpsLog(format) {
  const params = opsLogParams({format});
  const link = node("a");
  link.href = `/ops/logs/export?${params}`;
  link.download = "";
  document.body.append(link);
  link.click();
  link.remove();
}

const opsAlerts = {signature: null, request: null};

function alertSignature(summary) {
  const latest = summary?.latest?.[0];
  return summary?.open ? `${summary.open}:${latest?.alert_id}:${latest?.count}:${latest?.last_ts}` : "";
}

function renderAlertBanner(state) {
  const summary = state.alerts;
  const banner = element("ops-alert-banner");
  banner.hidden = !summary?.open;
  if (!summary?.open) {
    element("ops-alerts").hidden = true;
    opsAlerts.signature = "";
    return;
  }
  const latest = summary.latest[0];
  banner.dataset.level = summary.error ? "ERROR" : "WARN";
  const levels = [summary.error && `错误 ${number.format(summary.error)}`, summary.warn && `警告 ${number.format(summary.warn)}`]
    .filter(Boolean).join("，");
  element("ops-alert-headline").textContent = `${number.format(summary.open)} 条告警待确认（${levels}）`;
  element("ops-alert-latest").textContent = latest
    ? `最近：${latest.title}${latest.subject && !["tushare", "target", "realtime"].includes(latest.subject) ? ` · ${latest.subject}` : ""}，${displayTime(latest.last_ts)}`
    : "";
  const signature = alertSignature(summary);
  if (signature !== opsAlerts.signature) {
    opsAlerts.signature = signature;
    void loadAlerts();
  }
}

async function loadAlerts() {
  opsAlerts.request?.abort();
  const controller = new AbortController();
  opsAlerts.request = controller;
  try {
    const result = await request("/ops/alerts", {signal: controller.signal});
    renderAlerts(result.alerts);
  } catch (error) {
    if (!controller.signal.aborted) feedback("ops-alerts-feedback", error.message, true);
  } finally {
    if (opsAlerts.request === controller) opsAlerts.request = null;
  }
}

function renderAlerts(alerts) {
  element("ops-alerts").hidden = !alerts.length;
  element("ops-alerts-ack-all").disabled = Boolean(app.config?.demo);
  asTable(element("ops-alerts-list"), ["最近发生", "级别", "告警", "对象", "次数", "说明", ""], alerts.map((alert) => {
    const level = node("span", undefined, "state-pill");
    const [label, tone] = opsLogLevels[alert.level] || [alert.level, ""];
    pill(level, label, tone);
    const actions = node("div", undefined, "ops-alert-actions");
    const acknowledge = node("button", "确认", "link-button");
    acknowledge.type = "button";
    acknowledge.disabled = Boolean(app.config?.demo);
    acknowledge.addEventListener("click", () => void acknowledgeAlerts(alert.alert_id));
    actions.append(acknowledge, opsLogLink(alert.filters || {}, "查看日志"));
    return [displayTime(alert.last_ts), level, alert.title, alert.subject, number.format(alert.count), alert.message, actions];
  }), "没有待确认的告警。");
}

async function acknowledgeAlerts(alertId) {
  feedback("ops-alerts-feedback");
  const path = alertId ? `/ops/alerts/${encodeURIComponent(alertId)}/acknowledge` : "/ops/alerts/acknowledge";
  try {
    const result = await request(path, {method: "POST"});
    if (app.ops) {
      app.ops.alerts = result.summary;
      renderAlertBanner(app.ops);
    }
    await loadAlerts();
    feedback("ops-alerts-feedback", `已确认 ${number.format(result.acknowledged)} 条告警。`);
  } catch (error) {
    feedback("ops-alerts-feedback", error.message, true);
  }
}

function renderRealtime(state) {
  const realtime = state.realtime || { status: "disabled", datasets: [] };
  const labels = { waiting: "待配置", disabled: "未启用", closed: "休市", queued: "待刷新", running: "更新中",
    complete: "已更新", partial: "部分完成", failed: "更新失败", empty: "暂无行情", unavailable: "待同步名录",
    calendar_unavailable: "待同步交易日历", quota_wait: "等待额度", interrupted: "已中断" };
  const tone = { queued: "busy", running: "busy", complete: "ok", partial: "warning", failed: "error",
    calendar_unavailable: "warning" };
  pill("realtime-state", labels[realtime.status] || "待检查", tone[realtime.status] || "");
  const button = element("realtime-refresh");
  const unavailable = collectionUnavailableReason(state) || (realtime.status === "disabled" ? "实时同步未启用。" : "");
  button.disabled = Boolean(unavailable) || app.targetSubmitting || ["queued", "running"].includes(realtime.status);
  button.title = unavailable;
  const summary = [];
  if (realtime.finished_at) summary.push(`上一轮 ${displayTime(realtime.finished_at)}`);
  if (realtime.message) summary.push(realtime.message);
  if (realtime.sector_flow_enabled === false) {
    summary.push("行业板块盘中资金流未开启（运营站 FINANCEDB_SECTOR_FLOW_REALTIME=1 后重启生效）");
  } else if (realtime.sector_flow_enabled) {
    const last = realtime.completed_at?.rt_sector_flow;
    summary.push(`行业板块盘中资金流开关已开启，${last ? `上次完整更新 ${displayTime(last)}` : "本次连接尚无完整更新"}`);
  }
  const status = element("realtime-status");
  status.textContent = summary.join(" · ");
  status.hidden = !summary.length;
  const results = element("realtime-results");
  results.hidden = !realtime.datasets.length;
  if (!results.hidden) {
    const staleAfter = 2 * (realtime.interval_seconds || 120) * 1000;
    const lastComplete = (item) => {
      const shown = displayTime(item.last_complete_at, "medium");
      if (!["partial", "failed"].includes(item.status)) return shown;
      const age = item.last_complete_at ? Date.now() - new Date(item.last_complete_at).getTime() : Infinity;
      return age > staleAfter ? `${shown}（快照可能已过期）` : shown;
    };
    asTable(results, ["数据表", "状态", "快照数", "上次完整更新", "结果", "日志"], realtime.datasets.map((item) => [
      `${item.title} (${item.id})`, labels[item.status] || item.status, number.format(item.rows || 0),
      lastComplete(item), item.message || "—",
      opsLogLink({kind: "realtime", dataset_id: item.id}),
    ]));
  }
}

function renderOperations(state, progressOnly = false) {
  const previousTarget = targetIdentity(app.ops?.target);
  const previousBackfill = app.ops?.history_backfill;
  const previousRefreshJobs = app.ops?.table_refresh_jobs || [];
  const previouslySavedToken = app.ops?.token_saved;
  const targetChanged = (previousTarget && previousTarget !== targetIdentity(state.target))
    || (app.ops?.ops_target_id && app.ops.ops_target_id !== state.ops_target_id);
  if (targetChanged) {
    resetForDatabaseTarget(state);
    opsLog.loaded = false;
  }
  app.ops = state;
  const backfill = state.history_backfill;
  if (!targetChanged && backfill?.finished_at && backfill.dataset_id === app.historyTable?.dataset_id
      && (backfill.id !== previousBackfill?.id || backfill.finished_at !== previousBackfill?.finished_at)) {
    void loadHistoryTableCoverage(state);
  }
  renderDatabaseTarget(state);
  pill("token-state", state.token_saved ? "已加密保存" : state.has_token ? "已配置" : "待配置", state.has_token ? "ok" : "");
  if (state.token_saved !== previouslySavedToken) element("remember-token").checked = Boolean(state.token_saved);
  const auditsRunning = dataAuditActive(state.data_audit);
  const jobRunning = collectionActive(state);
  element("clear-token").disabled = app.config.demo || !state.has_token || jobRunning || auditsRunning;
  for (const control of document.querySelectorAll("#token-form input, #token-form button[type=submit]")) {
    control.disabled = app.config.demo || jobRunning || auditsRunning;
  }
  if (!progressOnly || jobActive(state.dashboard_check?.status) || previouslySavedToken !== state.token_saved) {
    renderDashboardCheck(state);
  }
  renderDashboardRepair(state);
  renderRealtime(state);
  renderDataAudit(state);
  renderCodeMigration(state);
  renderFreshness(state);
  if (!targetChanged && app.freshness && state.table_refresh_jobs?.some((job) => job.finished_at
    && !previousRefreshJobs.some((prior) => prior.id === job.id && prior.finished_at === job.finished_at))) {
    void loadFreshness();
  }
  renderFullJob(state);
  renderHistoryBackfill(state);
  renderTableSchedules(state, progressOnly);
  renderScheduleCards(state);
  if (progressOnly) return;
  renderFundSources(state);
  renderRetiredDatasets(state);
  asTable(element("job-history"), ["任务", "开始时间", "结束时间", "状态", "结果", "日志"],
    (state.history || []).map((entry) => [
      jobHistoryTitle(entry),
      displayTime(entry.started_at), displayTime(entry.finished_at), badge(entry.status, "—"), entry.message,
      opsLogLink({run_id: entry.id}),
    ]), "暂无运行记录。");
  if (!opsLog.loaded) {
    opsLog.loaded = true;
    opsAlerts.signature = null;
    void loadOpsLog();
  }
  renderAlertBanner(state);
  asTable(element("ops-coverage"), ["分类", "目录条目", "已配置", "停止离线", "待适配", "其他交付"],
    Object.entries(state.catalog_coverage || {}).map(([name, value]) => [
      name, number.format(value.total), number.format(value.configured),
      number.format(value.offline_excluded || 0), number.format(value.pending_review), number.format(value.other),
    ]), "暂无目录覆盖信息。");
}

// A task entering or leaving the active set can change schedule eligibility and table metadata.
function activeOperations(state) {
  if (!state) return "";
  const ids = collectionJobs(state).filter(job => jobActive(job?.status))
    .map(job => `${job.id || job.lane || "job"}:${job.status}`);
  if (dataAuditActive(state.data_audit)) ids.push(`audit:${state.data_audit.id}`);
  if (jobActive(state.realtime?.status)) ids.push("realtime");
  for (const item of state.code_migrations || []) if (codeMigrationActive(item)) ids.push(`migration:${item.id}`);
  return ids.sort().join("|");
}

function invalidateOpsRead() {
  opsPoll.controller?.abort();
  opsPoll.controller = null;
  opsPoll.fullDue = 0;
}

function mergeProgress(previous, progress) {
  // The progress response sends a history cursor and short job aliases, not replacement records.
  const state = {...previous, ...progress, history: previous.history};
  if (!jobActive(progress.dashboard_check?.status)) state.dashboard_check = previous.dashboard_check;
  if (isFullJob(state.offline_job)) state.full_job = state.offline_job;
  const details = new Map([...incrementalJobs(state), state.offline_job, state.history_backfill,
    ...(state.table_refresh_jobs || [])].filter(Boolean).map(job => [job.id, job]));
  state.active_jobs = state.active_jobs?.map(job => details.get(job.id) || job);
  state.job = details.get(state.job?.id) || state.job;
  state.incremental_job = details.get(state.incremental_job?.id) || state.incremental_job;
  return state;
}

const UNCONFIRMED = "未收到提交结果，正在核对任务状态。请勿重复提交。";

function unknownSubmission(key, target) {
  const field = typeof target === "string" ? element(target) : target;
  opsPoll.submitted.set(key, field);
  feedback(field, UNCONFIRMED, true);
}

function applyOperations(state, progressOnly = false) {
  const firstStats = !app.ops?.status_refresh || app.ops.ops_target_id !== state.ops_target_id;
  if (!progressOnly) {
    for (const field of opsPoll.submitted.values()) {
      if (field?.textContent === UNCONFIRMED) {
        feedback(field, "状态已刷新。上次提交结果未知，请核对运行记录后再操作。", true);
      }
    }
    opsPoll.submitted.clear();
  }
  renderOperations(state, progressOnly);
  opsPoll.failures = opsPoll.retryAt = 0;
  feedback("ops-poll-status");
  const stats = state.status_refresh;
  const parts = [`上次刷新 ${displayTime(new Date(), "medium")}`];
  if (stats?.refreshing) parts.push("数据库统计更新中");
  else if (stats?.stale || (stats && !stats.updated_at)) parts.push("数据库统计待更新");
  if (stats?.updated_at) parts.push(`统计时间 ${displayTime(stats.updated_at, "medium")}`);
  element("ops-last-refresh").textContent = parts.join(" · ");
  if (!progressOnly) {
    opsPoll.fullDue = Date.now() + (firstStats && stats?.refreshing && !stats.updated_at ? OPS_PROGRESS_MS : OPS_FULL_MS);
  }
}

async function pollOperations(force = false) {
  if (!app.config?.operations || element("operations-view").hidden) return;
  if (force) opsPoll.fullDue = 0;
  if (opsPoll.controller || app.opsBusy || (!force && Date.now() < opsPoll.retryAt)) return;
  const active = activeOperations(app.ops);
  const fullDue = !app.ops || Date.now() >= opsPoll.fullDue;
  if (!fullDue && !active) return;
  const controller = new AbortController();
  opsPoll.controller = controller;
  const timeout = setTimeout(() => controller.abort(), 15000);
  try {
    if (!fullDue && app.ops.ops_target_id) {
      const progress = await request("/ops/progress", {signal: controller.signal});
      if (opsPoll.controller !== controller) return;
      if (opsPoll.fullDue && progress.ops_target_id === app.ops.ops_target_id
          && progress.dashboard_check?.id === app.ops.dashboard_check?.id
          && progress.dashboard_check?.status === app.ops.dashboard_check?.status
          && (progress.has_token === undefined || progress.has_token === app.ops.has_token)
          && activeOperations(progress) === active && progress.history?.[0]?.id === app.ops.history?.[0]?.id) {
        applyOperations(mergeProgress(app.ops, progress), true);
        return;
      }
    }
    const state = await request("/ops/state", {signal: controller.signal});
    if (opsPoll.controller === controller) applyOperations(state);
  } catch (error) {
    if (opsPoll.controller !== controller) return;
    const delay = Math.min(30000, OPS_PROGRESS_MS * 2 ** opsPoll.failures++);
    opsPoll.retryAt = Date.now() + delay;
    opsPoll.fullDue = 0;
    const reason = controller.signal.aborted ? "读取运营状态超时" : `读取运营状态失败（${error.message}）`;
    feedback("ops-poll-status", `${reason}，${delay / 1000} 秒后自动重试。`, true);
    if (!app.ops) {
      element("ops-last-refresh").textContent = "尚未取得运营状态";
      pill("realtime-state", "读取失败", "error");
    }
  } finally {
    clearTimeout(timeout);
    if (opsPoll.controller === controller) opsPoll.controller = null;
  }
}

function jobStartKey(path, body) {
  if (path.startsWith("/ops/jobs/dashboard-")) return "dashboard";
  if (path === "/ops/data-audits" || (path.startsWith("/ops/data-audits/") && path.endsWith("/repair"))) return "audit";
  if (path.startsWith("/ops/code-migrations/") && path.endsWith("/start")) return "migration";
  if (path === "/ops/jobs" || (path.startsWith("/ops/jobs/") && !path.startsWith("/ops/jobs/stop"))
      || ["/ops/category-jobs", "/ops/table-jobs", "/ops/table-jobs/batch", "/ops/realtime/refresh"].includes(path)) {
    return `${path}:${body?.dataset_id || body?.category || ""}`;
  }
  return null;
}

async function requestJobStart(path, options) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 30000);
  try {
    return await request(path, {...options, headers: {Prefer: "return=minimal"}, signal: controller.signal});
  } finally {
    clearTimeout(timeout);
  }
}

function acceptedMessage(result, message) {
  const ids = result.batch?.job_ids || (result.job_id ? [result.job_id] : []);
  const label = ids.length > 3 ? `${ids.slice(0, 3).join("、")} 等 ${ids.length} 个` : ids.join("、");
  return (message || "任务已受理。") + (label ? `任务编号 ${label}` : "");
}

async function performOperation(path, method, body, success, target = "ops-status") {
  const key = method === "POST" && jobStartKey(path, body);
  if (app.opsBusy || opsPoll.submitted.has(key)) return false;
  app.opsBusy = true;
  invalidateOpsRead();
  feedback(target, "正在提交…");
  let refresh = false;
  try {
    const options = {method};
    if (body !== undefined) options.body = JSON.stringify(body);
    const result = key ? await requestJobStart(path, options) : await request(path, options);
    const message = typeof success === "function" ? success(result) : success;
    if (result.accepted) {
      opsPoll.submitted.set(key, null);
      feedback(target, acceptedMessage(result, message));
      refresh = true;
    } else {
      // Older servers and configuration writes can still return a complete snapshot.
      if (result.has_token !== undefined) {
        app.opsBusy = false;
        if (path === "/ops/database-target") app.targetSubmitting = false;
        applyOperations(result);
      } else refresh = true;
      feedback(target, message);
    }
    return true;
  } catch (error) {
    if (key && (!error.status || error.status >= 500)) {
      unknownSubmission(key, target);
      refresh = true;
    } else feedback(target, error.message, true);
    return false;
  } finally {
    app.opsBusy = false;
    if (key === "dashboard" && refresh && app.ops) {
      renderDashboardCheck(app.ops);
      renderDashboardRepair(app.ops);
    }
    if (refresh) void pollOperations(true);
  }
}

const settingsUi = {state: null, drafts: new Map(), busy: false};
const settingSources = {ui: ["界面设置", "busy"], env: ["环境变量", "warning"], default: ["默认值", ""]};

function settingSource(source, envName) {
  const [label, tone] = settingSources[source] || [source, ""];
  const wrap = node("span", undefined, "setting-source");
  const badge = node("span", label, "state-pill");
  badge.dataset.state = tone;
  wrap.append(badge);
  if (source === "env" && envName) wrap.append(node("code", envName, "fine"));
  return wrap;
}

function settingDraft(row) {
  if (!settingsUi.drafts.has(row.key)) return {value: row.saved_value, changed: false};
  const draft = settingsUi.drafts.get(row.key);
  if (draft === null) return {value: row.env_value ?? row.default, changed: row.ui_value !== null, reset: true};
  return {value: draft, changed: draft !== row.saved_value};
}

function settingInvalid(row, value) {
  return !Number.isInteger(value) || value < row.minimum || value > row.maximum;
}

function renderSettingsRisks(risks) {
  const target = element("settings-risks");
  target.replaceChildren();
  if (!risks?.length) {
    target.append(node("p", "当前组合没有发现资源风险。", "fine muted"));
    return;
  }
  const list = node("ul");
  for (const risk of risks) list.append(node("li", risk.message, `settings-risk ${risk.level}`));
  target.append(list);
}

function renderSettings(state) {
  settingsUi.state = state;
  const editable = !app.config.demo && !settingsUi.busy;
  const resources = state.resources || {};
  const memory = resources.memory_bytes ? `${(resources.memory_bytes / 1024 ** 3).toFixed(1)} GB 内存` : "内存未知";
  element("settings-resources").textContent = `本机 ${resources.cpu_count || "?"} 核 CPU，${memory}。`
    + (state.discarded?.length ? ` 已忽略无效的界面设置：${state.discarded.join("、")}。` : "");
  pill("settings-state", state.restart_pending ? "有待重启项" : "已生效", state.restart_pending ? "warning" : "ok");

  const table = node("table", undefined, "settings-grid");
  const head = node("tr");
  for (const label of ["参数", "当前生效值", "来源", "默认值", "范围", "界面设置", "说明"]) {
    const cell = node("th", label);
    cell.scope = "col";
    head.append(cell);
  }
  const thead = node("thead");
  thead.append(head);
  const body = node("tbody");
  let group = "";
  for (const row of state.settings) {
    if (row.group !== group) {
      group = row.group;
      const line = node("tr", undefined, "settings-group");
      const cell = node("th", group);
      cell.colSpan = 7;
      cell.scope = "colgroup";
      line.append(cell);
      body.append(line);
    }
    const draft = settingDraft(row);
    const line = node("tr");
    line.dataset.key = row.key;
    if (draft.changed) line.classList.add("changed");

    const name = node("td");
    name.append(node("strong", row.label), node("code", row.env, "fine muted"));
    if (row.restart) name.append(node("span", "需重启生效", "setting-restart"));

    const current = node("td", undefined, "setting-value");
    current.append(node("strong", String(row.value)));
    if (row.pending) current.append(node("span", `已保存 ${row.saved_value}，重启后生效`, "setting-note warning"));
    if (row.applied_value !== undefined) {
      current.append(node("span", `受增量值限制，实际按 ${row.applied_value}`, "setting-note"));
    }

    const source = node("td");
    source.append(settingSource(row.source, row.source_env));
    if (row.pending) {
      source.append(node("span", "保存值来自", "fine muted"), settingSource(row.saved_source, row.saved_env));
    }

    const input = document.createElement("input");
    input.type = "number";
    input.min = String(row.minimum);
    input.max = String(row.maximum);
    input.step = "1";
    input.required = true;
    input.value = String(draft.value);
    input.disabled = !editable;
    input.setAttribute("aria-label", `${row.label}（${row.minimum}–${row.maximum}）`);
    input.addEventListener("input", () => {
      const value = input.value === "" ? NaN : Number(input.value);
      settingsUi.drafts.set(row.key, value);
      const invalid = settingInvalid(row, value);
      input.setAttribute("aria-invalid", String(invalid));
      line.classList.toggle("changed", value !== row.saved_value);
      line.classList.toggle("invalid", invalid);
    });
    const reset = node("button", "恢复默认", "link-button");
    reset.type = "button";
    reset.disabled = !editable || (row.ui_value === null && !settingsUi.drafts.has(row.key));
    reset.title = row.env_value === null ? `恢复为默认值 ${row.default}` : `恢复为环境变量值 ${row.env_value}`;
    reset.addEventListener("click", () => {
      if (row.ui_value === null) settingsUi.drafts.delete(row.key);
      else settingsUi.drafts.set(row.key, null);
      renderSettings(settingsUi.state);
    });
    const control = node("td", undefined, "setting-control");
    control.append(input, reset);
    if (draft.reset) control.append(node("span", "保存后清除界面设置", "setting-note"));

    line.append(name, current, source, node("td", String(row.default)), node("td", `${row.minimum}–${row.maximum}`),
      control, node("td", row.description, "fine"));
    body.append(line);
  }
  table.append(thead, body);
  element("settings-table").replaceChildren(table);
  renderSettingsRisks(state.risks);
  element("settings-save").disabled = !editable;
  element("settings-reset-all").disabled = !editable || !state.settings.some((row) => row.ui_value !== null);
}

function settingChanges() {
  const changes = {};
  for (const row of settingsUi.state?.settings || []) {
    if (!settingsUi.drafts.has(row.key)) continue;
    const draft = settingsUi.drafts.get(row.key);
    if (draft === null) {
      if (row.ui_value !== null) changes[row.key] = null;
    } else if (settingInvalid(row, draft)) {
      throw new Error(`「${row.label}」必须为 ${row.minimum} 至 ${row.maximum} 的整数`);
    } else if (draft !== row.saved_value) {
      changes[row.key] = draft;
    }
  }
  return changes;
}

async function loadSettings() {
  try {
    renderSettings(await request("/ops/settings"));
  } catch (error) {
    pill("settings-state", "读取失败", "error");
    feedback("settings-feedback", error.message, true);
  }
}

async function saveSettings(changes, success) {
  if (settingsUi.busy) return;
  if (!Object.keys(changes).length) {
    feedback("settings-feedback", "没有需要保存的修改。");
    return;
  }
  settingsUi.busy = true;
  renderSettings(settingsUi.state);
  feedback("settings-feedback", "正在保存…");
  let state = settingsUi.state;
  let proposedRisks = null;
  try {
    let result = await request("/ops/settings", {method: "PUT", body: JSON.stringify({values: changes})});
    if (!result.saved) {
      const warnings = result.risks.filter((risk) => risk.level === "warning").map((risk) => `· ${risk.message}`);
      if (!window.confirm(`这组参数有资源风险：\n${warnings.join("\n")}\n\n仍要保存吗？`)) {
        proposedRisks = result.risks;
        feedback("settings-feedback", "已取消保存，修改仍保留在表格中。");
        return;
      }
      result = await request("/ops/settings", {method: "PUT", body: JSON.stringify({values: changes, confirm: true})});
    }
    settingsUi.drafts.clear();
    state = result;
    const restart = result.changes.some((change) => change.restart);
    feedback("settings-feedback", result.changes.length
      ? `${success}（${result.changes.length} 项）${restart ? "，部分参数需重启服务后生效" : ""}。`
      : "参数没有变化。");
  } catch (error) {
    feedback("settings-feedback", error.message, true);
  } finally {
    settingsUi.busy = false;
    renderSettings(state);
    if (proposedRisks) renderSettingsRisks(proposedRisks);
  }
}

element("ops-settings-toggle").addEventListener("click", (event) => {
  const panel = element("settings-panel");
  panel.hidden = !panel.hidden;
  event.currentTarget.setAttribute("aria-expanded", String(!panel.hidden));
  if (panel.hidden) return;
  panel.scrollIntoView({behavior: "smooth", block: "start"});
  void loadSettings();
});
element("settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  let changes;
  try {
    changes = settingChanges();
  } catch (error) {
    feedback("settings-feedback", error.message, true);
    return;
  }
  void saveSettings(changes, "参数已保存，新任务将使用新值");
});
element("settings-reset-all").addEventListener("click", () => {
  const rows = (settingsUi.state?.settings || []).filter((row) => row.ui_value !== null);
  if (!rows.length || !window.confirm(`清除 ${rows.length} 项界面设置，恢复为环境变量或默认值？`)) return;
  void saveSettings(Object.fromEntries(rows.map((row) => [row.key, null])), "已恢复默认");
});
element("refresh").addEventListener("click", loadCatalog);
element("ops-refresh").addEventListener("click", () => {
  void pollOperations(true);
  if (!element("settings-panel").hidden) void loadSettings();
});
element("ops-log-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void loadOpsLog();
});
element("ops-log-reset").addEventListener("click", () => {
  opsLog.extra = {};
  element("ops-log-form").reset();
  setOpsLogFollow(false);
  void loadOpsLog();
});
element("ops-log-target").addEventListener("change", () => void loadOpsLog());
element("ops-log-follow").addEventListener("change", (event) => setOpsLogFollow(event.currentTarget.checked));
element("ops-log-more").addEventListener("click", () => void loadOpsLog({append: true}));
element("ops-log-export-csv").addEventListener("click", () => exportOpsLog("csv"));
element("ops-log-export-jsonl").addEventListener("click", () => exportOpsLog("jsonl"));
element("ops-alerts-ack-all").addEventListener("click", () => void acknowledgeAlerts());
element("ops-alert-view").addEventListener("click", () => {
  element("ops-alerts").hidden = false;
  element("ops-alerts").scrollIntoView({behavior: "smooth", block: "start"});
});
element("realtime-refresh").addEventListener("click", async (event) => {
  if (event.currentTarget.disabled || app.opsBusy) return;
  event.currentTarget.disabled = true;
  await performOperation("/ops/realtime/refresh", "POST", undefined, "已提交实时数据刷新。", "realtime-feedback");
  if (app.ops) renderRealtime(app.ops);
});
element("table-schedule-category").addEventListener("change", () => renderTableSchedules(app.ops));
element("table-schedule-kind").addEventListener("change", () => renderTableSchedules(app.ops));
element("table-schedule-search").addEventListener("input", () => renderTableSchedules(app.ops));
element("table-schedule-kind").value = app.tableFilter.kind;
element("table-schedule-search").value = app.tableFilter.search;
element("table-schedule-run-all").addEventListener("click", openTableBatchConfirm);
element("table-schedule-confirm").addEventListener("close", () => {
  const dialog = element("table-schedule-confirm");
  if (dialog.returnValue === "confirm" && dialog.datasetIds?.length) void submitTableBatch(dialog.datasetIds);
  dialog.datasetIds = null;
});
element("history-backfill-retry").addEventListener("click", loadHistoryDatasets);
element("search").addEventListener("input", renderList);
element("category").addEventListener("change", () => {
  renderList();
  const category = element("category").value;
  if (!category || !app.sourceCatalog) return;
  const entries = app.sourceCatalog.entries;
  const current = entries.find((item) => String(item.doc_id) === app.selectedSource);
  const preferred = entries.find((item) => item.category === category);
  if (preferred && current?.category !== category) {
    openSourceAncestors(preferred);
    renderList();
    selectSource(preferred);
  }
});
element("profile-picker").addEventListener("change", () => {
  const entry = app.sourceCatalog?.entries.find((item) => String(item.doc_id) === app.selectedSource);
  if (entry) selectSource(entry, element("profile-picker").value);
});
element("table-tab").addEventListener("click", () => showDictionary(false));
element("dictionary-tab").addEventListener("click", () => showDictionary(true));
element("query-form").addEventListener("submit", (event) => {
  event.preventDefault();
  beginQuery();
});
element("previous").addEventListener("click", () => viewPage(app.page - 1));
element("next").addEventListener("click", () => viewPage(app.page + 1));
element("csv").addEventListener("click", async () => {
  if (!app.details?.can_export) return;
  const filename = `${app.details.id}.csv`;
  try {
    const file = await request(rowsPath(app.cursors[app.page], "csv"), {}, "blob");
    const url = URL.createObjectURL(file);
    const download = node("a");
    download.href = url;
    download.download = filename;
    document.body.append(download);
    download.click();
    download.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    feedback("query-status", error.message, true);
  }
});
element("reconnect-key").addEventListener("click", () => {
  disconnectQueryKey();
});
element("key-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = element("access-key");
  const key = field.value.trim();
  field.value = "";
  if (key) {
    app.key = key;
    await loadCatalog();
  }
});
queryKeyStorage.listen((key) => {
  if (!app.config?.api_key_required || app.key === key) return;
  if (!key) {
    disconnectQueryKey();
    return;
  }
  revealKey();
  ++app.catalogRequest;
  app.key = key;
  app.keyPrompt = false;
  app.catalogStarted = false;
  connectCatalog();
});
element("token-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = element("token");
  const token = input.value.trim();
  input.value = "";
  if (token) await performOperation("/ops/token", "POST", {token, remember: element("remember-token").checked}, "Tushare Token 已配置。");
});
element("clear-token").addEventListener("click", () => performOperation("/ops/token", "DELETE", undefined, "Tushare Token 已清除。"));
element("database-target-form").addEventListener("input", () => {
  app.targetDirty = true;
  if (!element("database-target-mysql").checked) element("database-mysql-password").value = "";
  feedback("database-target-feedback");
  updateDatabaseTargetControls(app.ops);
});
element("database-target-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (app.opsBusy || element("database-target-submit").disabled) return;
  const previousTarget = targetIdentity(app.ops?.target);
  const mysql = element("database-target-mysql").checked;
  const body = {kind: mysql ? "mysql" : "sqlite"};
  const password = element("database-mysql-password");
  if (mysql) {
    body.mysql = {
      host: element("database-mysql-host").value.trim(),
      port: element("database-mysql-port").valueAsNumber,
      database: element("database-mysql-name").value.trim(),
      username: element("database-mysql-user").value.trim(),
      ...(password.value ? {password: password.value} : {}),
      tls: element("database-mysql-tls").checked,
      remember_password: element("database-mysql-remember").checked,
    };
  }
  password.value = "";
  app.targetSubmitting = true;
  void loadHistoryTableCoverage();
  updateDatabaseTargetControls(app.ops);
  renderFreshness(app.ops);
  try {
    const saved = await performOperation("/ops/database-target", "POST", body,
      `已初始化并使用${mysql ? " MySQL" : "本地 SQLite"}。`, "database-target-feedback");
    if (saved) {
      app.targetDirty = false;
      if (previousTarget && previousTarget === targetIdentity(app.ops?.target)) {
        resetForDatabaseTarget(app.ops);
        renderOperations(app.ops);
      }
    }
  } finally {
    app.targetSubmitting = false;
    void loadHistoryTableCoverage();
    renderFreshness(app.ops);
    if (app.ops) renderDatabaseTarget(app.ops);
  }
});
element("job-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (element("job-submit").disabled) return;
  await performOperation("/ops/jobs", "POST", {mode: "history"}, "最近 1 年离线任务已提交。");
});
element("job-initialization-submit").addEventListener("click", async () => {
  const categories = pendingInitializationBatch(app.ops);
  if (!categories.length || element("job-initialization-submit").disabled) return;
  await performOperation("/ops/full-history/initialized-categories", "PUT", {categories},
    `已标记 ${categories.join("、")}，后续全库离线将跳过这些分类。`, "job-initialization-feedback");
});
function bindDashboardAction(id, render, submit) {
  const button = element(id);
  button.addEventListener("click", async () => {
    if (button.disabled || app.opsBusy) return;
    button.disabled = true;
    if (!await submit()) render(app.ops);
  });
}
bindDashboardAction("dashboard-check-start", renderDashboardCheck, () =>
  performOperation("/ops/jobs/dashboard-check", "POST", undefined, "", "dashboard-check-feedback"));
bindDashboardAction("dashboard-check-fix", renderDashboardCheck, () =>
  performOperation("/ops/jobs/dashboard-fix", "POST", {check_id: app.ops.dashboard_check.check_id}, "", "dashboard-check-feedback"));
bindDashboardAction("dashboard-check-stop", renderDashboardCheck, () =>
  stopCollection(app.ops.dashboard_check, "", "dashboard-check-feedback"));
bindDashboardAction("dashboard-repair-start", renderDashboardRepair, () =>
  performOperation("/ops/jobs/dashboard-repair", "POST", undefined, "", "dashboard-repair-feedback"));
bindDashboardAction("dashboard-repair-stop", renderDashboardRepair, () =>
  stopCollection(app.ops.dashboard_repair, "", "dashboard-repair-feedback"));
element("history-backfill-start").addEventListener("input", updateHistoryBackfillControls);
element("history-backfill-end").addEventListener("input", updateHistoryBackfillControls);
element("history-backfill-codes").addEventListener("input", updateHistoryBackfillControls);
element("history-backfill-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (element("history-backfill-submit").disabled) return;
  const {dataset_id, group} = app.historyTable;
  const start = element("history-backfill-start").value;
  const end = element("history-backfill-end").value;
  const target = group ? {group} : {dataset_id};
  const {codes, active} = updateBackfillCodeInput();
  if (active) target.codes = codes;
  await performOperation("/ops/jobs/history-backfill", "POST", {...target, start, end},
    group ? "整组历史回刷任务已提交。" : active ? `单表历史回刷任务已提交（${number.format(codes.length)} 个代码）。`
      : "单表历史回刷任务已提交。", "history-backfill-feedback");
});
element("date-reset-open").addEventListener("click", () => void openDateReset());
element("date-reset-input").addEventListener("input", () => {
  const plan = element("date-reset-confirm").plan;
  element("date-reset-submit").disabled = !plan || element("date-reset-input").value !== plan.confirm_phrase;
});
element("date-reset-confirm").addEventListener("close", () => {
  const dialog = element("date-reset-confirm");
  if (dialog.returnValue === "confirm" && dialog.plan
      && element("date-reset-input").value === dialog.plan.confirm_phrase) void submitDateReset(dialog.plan);
  dialog.plan = null;
});
element("history-backfill-stop").addEventListener("click", () => {
  const job = app.ops?.history_backfill;
  if (element("history-backfill-stop").disabled) return;
  stopCollection(job, "已请求停止回刷。", "history-backfill-feedback");
});
element("data-audit-category").addEventListener("change", () => {
  if (app.ops) renderDataAudit(app.ops);
});
element("data-audit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const category = element("data-audit-category").value;
  if (!category || element("data-audit-submit").disabled) return;
  await performOperation("/ops/data-audits", "POST", {category}, "数据走查已启动。", "data-audit-feedback");
});
element("data-audit-repair").addEventListener("click", async () => {
  const id = app.ops?.data_audit?.id;
  if (!id || element("data-audit-repair").disabled) return;
  await performOperation(`/ops/data-audits/${encodeURIComponent(id)}/repair`, "POST", undefined,
    "补齐任务已启动。", "data-audit-feedback");
});
element("data-audit-stop").addEventListener("click", async () => {
  const audit = app.ops?.data_audit;
  if (!audit?.id || element("data-audit-stop").disabled) return;
  await performOperation(`/ops/data-audits/${encodeURIComponent(audit.id)}/stop`, "POST", undefined,
    audit.status === "repairing" ? "已请求停止补齐。" : "已请求停止走查。", "data-audit-feedback");
});
function chosenCodeMigration() {
  return (app.ops?.code_migrations || []).find((item) => item.id === element("code-migration-select").value);
}
element("code-migration-select").addEventListener("change", () => {
  if (app.ops) renderCodeMigration(app.ops);
});
element("code-migration-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const migration = chosenCodeMigration();
  if (!migration || element("code-migration-preview").disabled) return;
  await performOperation(`/ops/code-migrations/${encodeURIComponent(migration.id)}/preview`, "POST", undefined,
    "预览已更新，核对后再开始迁移。", "code-migration-feedback");
});
element("code-migration-start").addEventListener("click", async () => {
  const migration = chosenCodeMigration();
  const preview = migration?.preview;
  if (!preview?.fingerprint || element("code-migration-start").disabled) return;
  const prompt = `按 ${displayTime(preview.created_at)} 的预览迁移 ${number.format(preview.legacy_codes)} 个旧代码、`
    + `${number.format(preview.pending_rows)} 行。其中 ${number.format(preview.conflicts)} 行与新代码同日并存，`
    + "这些旧行会删除、保留新代码的值。确定开始吗？";
  if (!window.confirm(prompt)) return;
  await performOperation(`/ops/code-migrations/${encodeURIComponent(migration.id)}/start`, "POST",
    {preview_id: preview.fingerprint}, "代码迁移已启动。", "code-migration-feedback");
});
element("code-migration-stop").addEventListener("click", async () => {
  const migration = chosenCodeMigration();
  if (!migration || element("code-migration-stop").disabled) return;
  await performOperation(`/ops/code-migrations/${encodeURIComponent(migration.id)}/stop`, "POST", undefined,
    "已请求停止迁移。", "code-migration-feedback");
});
element("job-stop").addEventListener("click", () => {
  const job = collectionJob(app.ops, "offline");
  if (!element("job-stop").disabled && isFullJob(job)) stopCollection(job, "已请求停止。");
});
window.addEventListener("hashchange", switchView);
window.addEventListener("resize", () => drawChart(app.rows));
window.setInterval(() => { if (!document.hidden) void pollOperations(); }, OPS_PROGRESS_MS);

async function initialize() {
  try {
    app.config = await request("/app-config");
    if (app.config.api_key_required) app.key = queryKeyStorage.read();
    element("ops-nav").hidden = !app.config.operations;
    if (app.config.user) {
      const accountNav = element("account-nav");
      accountNav.href = "/account";
      accountNav.textContent = "我的";
    }
    element("mode-text").textContent = app.config.mode === "published" ? "数据发布服务" : app.config.demo ? "SQLite 模拟演示" : "本地数据库";
    element("catalog-demo").hidden = !app.config.demo;
    element("ops-demo").hidden = !app.config.demo;
    if (app.config.demo) {
      for (const control of document.querySelectorAll("#token-form input, #token-form button, #job-form button")) {
        control.disabled = true;
      }
    }
    switchView();
  } catch (error) {
    element("mode-text").textContent = "连接失败";
    feedback("catalog-status", error.message, true);
  }
}

initialize();
