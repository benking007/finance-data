"use strict";

// Reuse the workbench's authenticated request and rendering helpers. No polling.
(() => {
  if (location.pathname !== "/operations") return;
  const get = id => element("agent-" + id);
  const toggle = element("ops-agent-toggle");
  const form = get("form");
  const inputs = [...form.elements].filter(field => field.name);
  const field = name => form.elements.namedItem(name);
  const modes = {off: "已关闭", preview: "仅后台试用", public: "已向访客开放"};
  let state = null;
  let busy = false;
  let dirty = false;
  let conflict = false;

  function controls() {
    get("fields").disabled = busy;
    for (const id of ["save", "publish", "rollback", "question", "preview", "compare", "reload"]) {
      get(id).disabled = busy;
    }
    get("save").disabled = busy || !dirty;
    get("compare").hidden = !state?.published;
    get("rollback").hidden = !state?.can_rollback;
    get("preview").disabled = busy || !get("question").value.trim();
    get("compare").disabled = get("preview").disabled;
  }

  function credentialHint() {
    const draft = state.draft;
    const keep = draft.api_key_set && draft.provider === field("provider").value
      && draft.base_url === field("base_url").value.trim().replace(/\/+$/, "");
    field("api_key").placeholder = keep ? "已配置，留空沿用原密钥" : "填写模型服务密钥";
    field("base_url").readOnly = field("provider").value !== "custom";
  }

  function usage({requests, completed, successes, errors, tokens, avg_ms, logs}) {
    const rate = completed ? (100 * successes / completed).toFixed(1) + "%" : "—";
    get("usage").textContent = [
      number.format(requests) + " 次提问", "成功率 " + rate, "失败 " + number.format(errors) + " 次",
      number.format(tokens) + " tokens", "平均 " + number.format(avg_ms) + " 毫秒",
    ].join(" · ");
    asTable(get("logs"), ["时间（北京）", "版本", "耗时（毫秒）", "Tokens", "查询数据集", "结果", "追踪编号"],
      logs.map(log => [displayTime(log.time, "medium"), log.version ? "v" + log.version : "草稿",
        number.format(log.ms), number.format(log.tokens), log.datasets.join("、"),
        log.error || (log.warning ? "成功 · " + log.warning : "成功"), log.trace_id]),
      "暂无调用记录");
  }

  function render(data) {
    state = data;
    dirty = conflict = false;
    for (const input of inputs) {
      input.value = input.name === "api_key" ? "" : data.draft[input.name] ?? "";
    }
    field("top_p").setCustomValidity("");
    credentialHint();
    const live = data.published;
    pill("agent-state", live ? "v" + data.version + " · " + modes[live.mode] : "尚未发布",
      live?.mode === "public" ? "ok" : "");
    get("model").textContent = live?.model || "";
    get("content").hidden = get("actions").hidden = false;
    usage(data.usage);
  }

  function readConfig() {
    const config = {};
    for (const input of inputs) {
      const value = input.value.trim();
      if (input.name === "api_key" && !value) continue;
      config[input.name] = input.type === "number" ? (value ? Number(value) : null) : value;
    }
    return config;
  }

  function post(action, payload = {}) {
    return request("/ops/agent/" + action, {
      method: "POST", body: JSON.stringify({revision: state.revision, ...payload}),
    });
  }

  function showAnswer(published, reply) {
    const output = get(published ? "live-answer" : "draft-answer");
    const title = (published ? "线上 v" + state.version : "草稿") + " · "
      + number.format(reply.tokens) + " tokens · " + number.format(reply.ms) + " 毫秒";
    const answer = node("div", undefined, "agent-markdown");
    window.renderAgentAnswer(answer, reply.text);
    output.replaceChildren(node("strong", title, "fine"), answer);
    if (reply.sources?.length) {
      const details = node("details");
      const list = node("ul", undefined, "fine muted");
      for (const source of reply.sources) list.append(node("li", [source.title, source.detail].filter(Boolean).join(" · ")));
      details.append(node("summary", "查看依据"), list);
      output.append(details);
    }
  }

  function clearAnswers() {
    get("draft-answer").replaceChildren();
    get("live-answer").replaceChildren();
  }

  async function run(action) {
    if (busy) return;
    const usesDraft = ["save", "publish", "test", "preview"].includes(action);
    if (usesDraft && !form.reportValidity()) return;
    const trial = action === "preview" || action === "compare";
    const progress = trial ? "正在试问…" : {
      load: "正在读取…", save: "正在保存…", test: "正在测试连接…", publish: "正在发布…",
      rollback: "正在回退…", reload: "正在刷新…",
    }[action];
    busy = true;
    controls();
    feedback("agent-feedback");
    feedback("agent-trial-feedback");
    const notice = trial ? "agent-trial-feedback" : "agent-feedback";
    feedback(notice, progress);
    try {
      if (usesDraft && dirty) render(await post("save", {config: readConfig()}));
      let message = "";
      if (action === "load") {
        render(await request("/ops/agent"));
        clearAnswers();
      } else if (action === "reload") {
        usage((await request("/ops/agent")).usage);
      } else if (action === "save") {
        message = "草稿已保存";
      } else if (action === "test") {
        message = (await post("test")).text;
      } else if (trial) {
        const published = action === "compare";
        showAnswer(published, await post("preview", {message: get("question").value.trim(), published}));
      } else {
        render(await post(action));
        clearAnswers();
        message = action === "rollback" ? "已回退到上一版配置" : "已发布 v" + state.version;
      }
      feedback(notice, message);
    } catch (error) {
      if (error.status === 409) conflict = true;
      if (!state) pill("agent-state", "未连接");
      feedback(notice, error.message, true);
    } finally {
      busy = false;
      controls();
    }
  }

  toggle.addEventListener("click", () => {
    if (app.config?.demo || !app.config?.operations) return;
    const panel = get("panel");
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
    if (panel.hidden) {
      field("api_key").value = "";
      return;
    }
    if (!dirty || conflict) return run("load");
  });
  field("provider").addEventListener("change", () => {
    field("base_url").value = field("provider").selectedOptions[0].dataset.url || "";
    field("model").value = "";
    field("api_key").value = "";
    credentialHint();
  });
  form.addEventListener("input", event => {
    dirty = true;
    if (event.target.name === "base_url") {
      field("api_key").value = "";
      credentialHint();
    }
    field("top_p").setCustomValidity(field("top_p").valueAsNumber === 0 ? "Top P 必须大于 0" : "");
    get("draft-answer").replaceChildren();
    feedback("agent-feedback");
    controls();
  });
  form.addEventListener("invalid", event => {
    const details = event.target.closest("details");
    if (details) details.open = true;
  }, true);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (dirty) return run("save");
  });
  get("question").addEventListener("input", () => {
    feedback("agent-trial-feedback");
    clearAnswers();
    controls();
  });
  for (const action of ["publish", "rollback", "test", "preview", "compare", "reload"]) {
    get(action).addEventListener("click", () => run(action));
  }
})();
