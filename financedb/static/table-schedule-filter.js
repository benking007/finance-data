"use strict";

const tableScheduleFilter = (() => {
  const states = [
    {id: "success", label: "成功", tone: "ok"},
    {id: "partial", label: "部分成功", tone: "warning"},
    {id: "failed", label: "失败", tone: "error"},
    {id: "stopped", label: "已停止或中断", tone: "error"},
    {id: "running", label: "运行中", tone: "busy"},
    {id: "queued", label: "排队中", tone: "busy"},
    {id: "never", label: "从未运行", tone: ""},
  ];
  const known = new Set(states.map((state) => state.id));
  const kinds = new Set(["", "daily", "history", "current"]);
  const params = {category: "tables_category", kind: "tables_kind", search: "tables_q", states: "tables_status"};

  function stateOf(schedule) {
    return known.has(schedule?.run_state) ? schedule.run_state : "never";
  }

  // A missing category (null) lets the page pick its default; an empty string means every category.
  function parse(search) {
    const query = new URLSearchParams(search);
    const kind = query.get(params.kind) || "";
    const chosen = (query.get(params.states) || "").split(",").filter((state) => known.has(state));
    return {
      category: query.has(params.category) ? query.get(params.category) : null,
      kind: kinds.has(kind) ? kind : "",
      search: query.get(params.search) || "",
      states: states.map((state) => state.id).filter((state) => chosen.includes(state)),
    };
  }

  function serialize(filter, search = "") {
    const query = new URLSearchParams(search);
    for (const name of Object.values(params)) query.delete(name);
    if (filter.category !== null && filter.category !== undefined) query.set(params.category, filter.category);
    if (filter.kind) query.set(params.kind, filter.kind);
    if (filter.search) query.set(params.search, filter.search);
    if (filter.states?.length) query.set(params.states, filter.states.join(","));
    const text = query.toString();
    return text ? `?${text}` : "";
  }

  function matchesBase(schedule, filter) {
    const term = (filter.search || "").trim().toLowerCase();
    return (!filter.category || filter.category === schedule.category)
      && (!filter.kind || filter.kind === schedule.kind)
      && (!term || `${schedule.title || ""} ${schedule.dataset_id}`.toLowerCase().includes(term));
  }

  // Counts follow the category, kind and search filters so each number matches what a click would show.
  function apply(schedules, filter) {
    const base = schedules.filter((schedule) => matchesBase(schedule, filter));
    const counts = Object.fromEntries(states.map((state) => [state.id, 0]));
    for (const schedule of base) counts[stateOf(schedule)] += 1;
    const chosen = new Set(filter.states || []);
    const visible = chosen.size ? base.filter((schedule) => chosen.has(stateOf(schedule))) : base;
    return {base, visible, counts};
  }

  function toggle(filter, state) {
    if (state === null) return {...filter, states: []};
    const chosen = new Set(filter.states || []);
    if (chosen.has(state)) chosen.delete(state);
    else chosen.add(state);
    return {...filter, states: states.map((item) => item.id).filter((id) => chosen.has(id))};
  }

  // Tables already in a job (or whose lane is busy) are left to the server's queue; only the rest are submitted.
  function runnable(schedules) {
    return schedules.filter((schedule) => !schedule.active_job_id && !schedule.start_blocked);
  }

  function label(state) {
    return states.find((item) => item.id === state)?.label || state;
  }

  return {states, params, stateOf, parse, serialize, apply, toggle, runnable, label};
})();

if (typeof module !== "undefined") module.exports = tableScheduleFilter;
