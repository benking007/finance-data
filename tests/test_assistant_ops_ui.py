"""Exercise the real workbench actions against local mock responses."""

import re
import shutil
import subprocess
import unittest

from financedb.agent_config import PROVIDERS, Settings
from tests.test_repair_panel import DOM_FIXTURE, STATIC


PANEL = DOM_FIXTURE + r"""
const html = fs.readFileSync(assets + "/index.html", "utf8");
const get = name => element("agent-" + name);
const toggle = element("ops-agent-toggle");
const form = get("form");
const markup = html.split('id="agent-form"')[1].split("</form>")[0];
form.elements = [...markup.matchAll(/<(input|textarea|select)\b([^>]*?)name="(\w+)"([^>]*)>/g)]
  .map(([, tagName, prefix, name]) => Object.assign(tag(), {
    name, type: prefix.includes('type="number"') ? "number" : tagName,
    setCustomValidity(message) {this.error = message;},
  })).map(input => Object.defineProperty(input, "value", {
    get() {return this.text || "";}, set(value) {this.text = String(value);},
  }));
const field = form.elements.namedItem = key => form.elements.find(input => input.name === key);
form.reportValidity = () => !field("top_p").error;
const edit = (name, value) => {
  const input = field(name);
  input.value = String(value);
  input.valueAsNumber = input.value ? Number(value) : NaN;
  form.input({target: input});
};
const question = message => {get("question").value = message;get("question").input();};
const press = name => get(name).click();
const initializeState = JSON.parse(process.argv[2]);
const state = {
  ...initializeState, published: null,
  usage: {requests: 0, completed: 0, successes: 0, errors: 0, tokens: 0, avg_ms: 0, logs: []},
  version: 0, revision: 0, can_rollback: false,
};
toggle.hidden = false;
get("panel").hidden = get("content").hidden = true;
get("question").value = "";
location.pathname = "/operations";
document.createDocumentFragment = tag;
window.marked = require(assets + "/marked-18.4.4.umd.js");
require("node:vm").runInThisContext(fs.readFileSync(assets + "/agent-markdown.js", "utf8"));
require("node:vm").runInThisContext(fs.readFileSync(assets + "/agent-settings.js", "utf8"));
request = async (path, options = {}) => {
  const body = options.body ? JSON.parse(options.body) : {};
  calls.push({path, body});
  if (!options.method) return structuredClone(state);
  assert.equal(options.method, "POST");
  if (body.revision !== state.revision) throw Object.assign(new Error("请重新打开行情助手"), {status:409});
  if (path.endsWith("/save")) {
    const {api_key, ...config} = body.config;
    config.api_key_set = !!api_key || state.draft.provider === config.provider && state.draft.api_key_set;
    state.draft = config;
    state.revision++;
  } else if (path.endsWith("/publish") || path.endsWith("/rollback")) {
    const next = path.endsWith("/rollback") ? state.previous : state.draft;
    state.can_rollback = !!state.published;
    state.previous = state.published;
    state.draft = state.published = next;
    state.version++;
    state.revision++;
  } else if (path.endsWith("/test")) {
    return {text:"连接正常"};
  } else if (path.endsWith("/preview")) {
    return {text: "**回答** <img>", ms: 81, tokens: 5, sources: [{title:"行业估值", detail:"近 5 年"}]};
  } else throw new Error("Unexpected request");
  return structuredClone(state);
};
const paths = () => calls.map(c => c.path);
(async () => {
"""


class AssistantOpsTests(unittest.TestCase):
    def test_form_settings_match_server(self):
        html = (STATIC / "index.html").read_text()
        self.assertLess(html.index("/assets/app.js"), html.index("/assets/agent-settings.js"))
        form = html.split('id="agent-form"')[1].split("</form>")[0]
        self.assertEqual(set(re.findall(r'name="(\w+)"', form)), set(Settings.model_fields) - {"api_key_set"})
        self.assertEqual(dict(re.findall(r'value="(\w+)" data-url="([^"]+)"', form)), PROVIDERS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def run_panel(self, checks):
        source = PANEL + checks + r"""
console.log("done");
})().catch(error => {console.error(error);process.exitCode = 1;});
"""
        fixture = '{"draft":' + Settings().model_dump_json() + '}'
        result = subprocess.run(["node", "-e", source, str(STATIC), fixture],
                                text=True, capture_output=True, timeout=12)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"), result.stderr)

    def test_admin_only_load_save_test_publish_preview_and_rollback(self):
        self.run_panel(r"""
await toggle.click();
app.config = {demo: true, operations: true};
await toggle.click();
assert.equal(calls.length, 0);
app.config.demo = false;
await toggle.click();
assert.deepEqual(paths(), ["/ops/agent"]);
assert.equal(get("compare").hidden, true);
assert.equal(field("base_url").readOnly, true);
edit("model", "model-a"); edit("api_key", "fixture-value");
await press("test");
assert.deepEqual(paths().slice(-2), ["/ops/agent/save", "/ops/agent/test"]);
assert.equal(calls.at(-2).body.config.api_key, "fixture-value");
assert.equal(calls.at(-2).body.config.top_p, null);
assert.deepEqual(calls.at(-1).body, {revision:1});
assert.equal(get("feedback").textContent, "连接正常");
assert.equal(field("api_key").value, "");
assert.match(field("api_key").placeholder, /已配置/);
edit("mode", "public");
await press("publish");
assert.deepEqual(paths().slice(-2), ["/ops/agent/save", "/ops/agent/publish"]);
assert(!("api_key" in calls.at(-2).body.config));
assert.equal(get("compare").hidden, false);
assert.match(get("state").textContent, /v1.*访客/);
edit("model", "model-b");
question("近五年的分位？");
await press("compare");
assert.equal(state.draft.model, "model-a");
assert.deepEqual(calls.at(-1).body, {revision:3, message:"近五年的分位？", published:true});
await press("preview");
assert.equal(state.draft.model, "model-b");
assert.equal(calls.at(-1).body.published, false);
for (const id of ["draft-answer", "live-answer"]) {
  const result = get(id).children;
  const paragraph = result[1].children[0].children[0];
  assert.deepEqual(paragraph.children[0].children, ["回答"]);
  assert.deepEqual(paragraph.children.slice(1).join(""), " <img>");
  assert.match(result[2].children[1].children[0].textContent, /行业估值.*5 年/);
}
question("换问题");
assert.equal(get("draft-answer").children.length, 0);
await press("publish");
assert.equal(get("rollback").hidden, false);
await press("rollback");
assert.equal(get("model").textContent, "model-a");
""")

    def test_provider_change_conflict_and_usage_preserve_edits(self):
        self.run_panel(r"""
app.config = {operations:true};
await toggle.click();
edit("model", "m1");
edit("api_key", "old-value");
field("provider").selectedOptions = [{dataset:{}}];
edit("provider", "custom");
field("provider").change();
assert.equal(field("api_key").value, "");
assert.equal(field("base_url").readOnly, false);
assert.equal(field("model").value, "");
edit("base_url", "https://example.invalid/v1");
edit("model", "m2");
Object.assign(state.usage, {tokens:210, requests:4, completed:3, successes:2, errors:1,
  logs:[{time:"2026-12-24T14:30:00+08:00", version:1, ms:33, tokens:40, datasets:["daily"],
    error:"", warning:"catalog", trace_id:"local"}]});
await press("reload");
assert.match(get("usage").textContent, /210 tokens/);
assert.match(get("usage").textContent, /成功率 66.7%/);
assert.equal(get("logs").children[0].children[1].children[0].children[5].textContent, "成功 · catalog");
assert.equal(field("model").value, "m2");
edit("top_p", "0");
await press("publish");
assert.deepEqual(paths(), ["/ops/agent", "/ops/agent"]);
edit("top_p", "0.5");
state.revision = 8;
await press("publish");
assert.equal(paths().at(-1), "/ops/agent/save");
assert.match(get("feedback").textContent, /重新打开/);
await toggle.click(); await toggle.click();
assert.equal(paths().at(-1), "/ops/agent");
assert.equal(field("provider").value, "deepseek");
""")
