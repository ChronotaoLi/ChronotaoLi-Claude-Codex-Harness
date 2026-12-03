"""Behavior of the dashboard presentation under the simulated DOM (Node, no real browser).

These tests execute the shipped APP_JS against the minimal fake DOM from test_dashboard,
with controlled fetch completions, SSE sources and timers from test_dashboard_page_events.
They check progressive disclosure, tab keyboard navigation, UI-state retention across
same-run event refreshes, prominence of actionable problems and projection semantics.
"""
import copy
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import contracts, observe, quota
from harness.cli import status_summary
from harness.dashboard_page import APP_CSS, APP_JS, INDEX_HTML
from harness.util import HarnessError, write_json
from harness.versions import RUN_SCHEMA_VERSION
from test_dashboard_page_events import BROWSER_JS
from test_harness import RepoCase
from test_runtime_changes import ScriptedBackend, finding, finding_key, set_review
import test_review_batches as batches   # by module: a TestCase imported by name is collected again here
import test_rework as rework_cases

WORKER = "0b7e6d3c-1f0a-4c55-9d43-2f6f0b1c9a01"
REVIEWER = "6a0f8e2d-77b1-4e0c-8f7c-3b5d2a9e4c02"
LATER = "9c4d1e7a-0b2f-4a8e-b6d5-1e3f7a2c8d03"
ENV_DISPATCH = "2d8e4f6a-3c1b-4e7d-9a0f-5b6c7d8e9f04"
# Names a plain object inherits: a ledger value equal to one of them is not an entry of any table.
INHERITED = ("constructor", "toString", "__proto__", "hasOwnProperty")

HELPERS = r'''
function walk(node, fn) { fn(node); node.childNodes.forEach(function (c) { walk(c, fn); }); }
function all(pred, root) { const out = []; walk(root || byId.main, function (n) { if (pred(n)) { out.push(n); } }); return out; }
function one(pred, root) { const found = all(pred, root); assert.equal(found.length, 1, "expected exactly one match, got " + found.length); return found[0]; }
function attrIs(name, value) { return function (n) { return typeof n.getAttribute === "function" && n.getAttribute(name) === value; }; }
function tagIs(tag) { return function (n) { return n.tagName === tag; }; }
function attached(node) { while (node) { if (node === byId.main) { return true; } node = node.parentNode; } return false; }
// Text a sighted user sees without interacting: skips hidden panels and closed disclosure bodies.
function visibleText(node) {
  if (node.hidden) { return ""; }
  if (node.tagName === "details" && !node.open) {
    const summary = node.childNodes.find(function (c) { return c.tagName === "summary"; });
    return node.ownText + (summary ? visibleText(summary) : "");
  }
  return node.ownText + node.childNodes.map(visibleText).join("");
}
function toggle(details, open) { details.open = open; fire(details, "toggle"); }
function key(name) { return {key: name, preventDefault: function () {}}; }
// Resolve the oldest unresolved request for this path with a JSON body.
async function respond(path, body, ok = true, status = ok ? 200 : 404) {
  const entry = pending.find(function (p) { return !p.done && p.url.split("?")[0] === path; });
  assert.ok(entry, "no pending request for " + path + "; requested: " + JSON.stringify(requested));
  entry.done = true;
  entry.resolve({ok: ok, status: status, text: function () { return Promise.resolve(JSON.stringify(body)); }});
  await flush();
}
// Resolve the oldest unresolved request for this path with a failed non-JSON body.
async function respondText(path, status, text) {
  const entry = pending.find(function (p) { return !p.done && p.url.split("?")[0] === path; });
  assert.ok(entry, "no pending request for " + path + "; requested: " + JSON.stringify(requested));
  entry.done = true;
  entry.resolve({ok: false, status: status, text: function () { return Promise.resolve(text); }});
  await flush();
}
const D = fixture.data;
const scrolls = [];
window.scrollY = 0;
window.scrollTo = function (x, y) { scrolls.push(y); window.scrollY = y; };
// Model element scroll offsets as a browser does: without a box (detached, in a hidden panel or in a
// closed disclosure) reads return 0 and writes are ignored, while an element that is merely hidden
// keeps its own offset for when it is shown again.
function hasBox(node) {
  let child = null;
  for (let n = node; n; child = n, n = n.parentNode) {
    if (n.hidden) { return false; }
    if (child && n.tagName === "details" && !n.open && child.tagName !== "summary") { return false; }
    if (n === byId.main) { return true; }
  }
  return false;
}
["scrollTop", "scrollLeft"].forEach(function (name) {
  const slot = Symbol(name);
  Object.defineProperty(Node.prototype, name, {
    configurable: true,
    get() { return hasBox(this) ? (this[slot] || 0) : 0; },
    set(value) { if (hasBox(this)) { this[slot] = Math.max(0, Number(value) || 0); } }
  });
});
// A user scroll: set the offset and deliver the non-bubbling scroll event to capture listeners on main.
function userScroll(node, top, left) {
  if (top !== null) { node.scrollTop = top; }
  if (left !== null) { node.scrollLeft = left; }
  fire(byId.main, "scroll", {target: node});
}
'''


def dispatch(ident, role="worker", task="t2", status="completed", outcome="completed", error=None,
             cost=None, provider="claude", invoked_at=1000.0):
    usage = {"provider": provider, "reported_cost_usd": cost, "input_tokens": 10} if cost is not None else None
    return {"id": ident, "role": role, "kind": "implement" if role == "worker" else "review", "task_id": task,
            "status": status, "process_state": "exited", "invoked": True, "invoked_at": invoked_at,
            "finished_at": invoked_at + 60, "pgid": 4242, "exit_confirmed": True, "error": error,
            "worker_outcome": outcome if role == "worker" else None, "phase": None, "provider": provider,
            "model_id": "model-under-test", "provider_usage": usage,
            "invocation_class": "usage_recorded" if usage else "invoked_no_usage", "invocation_reason": None,
            "startup_unconfirmed": False, "files": ["prompt.txt", "process.stdout"]}


def event(time, name, task="t2", dispatch_id=None, **extra):
    record = {"time": time, "event": name, "run_id": "run_x", "task_id": task}
    if dispatch_id:
        record["dispatch_id"] = dispatch_id
    record.update(extra)
    return record


def stop_value(detail_text, kind="unclassified", reason="untyped_harness_error", title="未分类的停止；不推测恢复动作",
               exit_code=1, exits=()):
    """A stop projection as cli.status_summary() reports it."""
    return {"kind": kind, "reason": reason, "title": title, "exit_code": exit_code, "exits": list(exits),
            "data": {}, "source": {}, "detail": detail_text}


def quota_block(samples=(), *, truncated=False, damaged=0, omitted=0):
    """The run detail's quota block, as observe.Observer.quota_block() builds it from saved samples."""
    view = quota.quota_view(list(samples), truncated)
    return {"notes": view["notes"], "damaged_count": damaged, "omitted": omitted, "providers": view["providers"]}


def observed_at(state, checkout=None):
    """An `observed` value as observe.location() builds it for a state directory that resolved to itself."""
    return observe.location(state, Path(state), checkout=checkout)


OBSERVED = observed_at("/tmp/repo/.harness", "/tmp/repo")


def projected(ledger):
    """The ledger stage as cli.status_summary() projects it from a hand-written ledger."""
    return {"ledger_stage": status_summary(ledger)["ledger_stage"]}


def review_id(attempt, batch=1):
    return f"{attempt}{attempt}{attempt}e2d40-77b1-4e0c-8f7c-3b5d2a9e4c0{attempt}" + (f"-{batch}" if batch > 1 else "")


def sixth_attempt_ledger(task="t2", process_state="starting"):
    """The sixth worker call of a task recorded, for the ledger stage it projects."""
    return {"status": "running", "accepted": {}, "attempts": {task: 6},
            "dispatches": [{"id": WORKER, "role": "worker", "kind": "implement", "task_id": task, "status": "running",
                            "process_state": process_state, "worker_receipt": {"attempt": 6}}]}


# Hand-written rework records in the shape rework.status_view() gives; RecordedRunTests checks they carry the fields
# of a real run's records.
def size(added, deleted=0, *, base="a" * 40, binary=0):
    return {"added_lines": added, "deleted_lines": deleted, "diff_bytes": 100 * added, "binary_files": binary,
            "base_commit": base}


def change(since, added, deleted=0):
    return {"from_attempt": since, "added_lines": added, "deleted_lines": deleted, "diff_bytes": 100 * added}


def batch(attempt, number=1, approved=False, *, status=None, usable=True, round_number=1):
    row = {"batch": number, "review_dispatch_id": review_id(attempt, number), "approved": approved, "usable": usable,
           "status": status}
    if round_number is not None:
        row["round"] = round_number
    return row


def decision(attempt, reason="Keep the gate; drop the extra recovery steps", action="implement"):
    return {"dispatch_id": f"{attempt}d0c1de-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "action": action, "reason": reason}


def attempt_row(attempt, outcome="rejected", *, sized=None, changed=None, decided=None, reviews=None, exempt=False, **counts):
    row = {"attempt": attempt, "worker_dispatch_id": f"worker-{attempt}", "exempt": exempt, "worker_outcome": "completed",
           "outcome": outcome, "termination_reason": None, "operator_choice": None, "decision": decided,
           "snapshot_digest": f"s{attempt}", "size": sized,
           "change": changed, "reviews": [batch(attempt)] if reviews is None else reviews, "new_blocking": 0, "new_by_basis": {},
           "resolved": 0, "reopened": 0, "still_open": 0, "unobserved": 0, "waived": 0, "open_after": 0}
    return {**row, **counts}


def finding_row(label, raised=1, index=0, *, status="open", streak=0, since=None, unobserved=0, reopened=0, latest=None,
                judgments=(), **fields):
    row = {"review_dispatch_id": review_id(raised), "finding_index": index, "label": label, "location": "hello.py:1",
           "message": f"Defect {label}", "basis": {"kind": "task", "ref": "t2", "quote": "the gate holds"},
           "artifact": f"/tmp/repo/.harness/runs/run_x/dispatches/{review_id(raised)}/returned-result.json",
           "artifact_digest": "0" * 64, "raised_attempt": raised, "status": status, "judgments": list(judgments),
           "open_judgments": streak, "open_streak": streak, "open_streak_since_attempt": since,
           "unobserved_in_streak": unobserved, "reopened": reopened, "latest": latest}
    return {**row, **fields}


def owner_choice(choice, attempt, **fields):
    """An operator_choice: the reference on the approval's review dispatch entry; a rejection adds its conflict and reason."""
    return {"choice": choice, "review_dispatch_id": review_id(attempt),
            "artifact": f"/tmp/repo/.harness/runs/run_x/review-conflicts/choices/{attempt}{'c' * 63}.json",
            "artifact_digest": f"{attempt}{'c' * 63}", **fields}


def latest(attempt, evidence=("still fails",), written="open"):
    return {"attempt": attempt, "review_dispatch_id": review_id(attempt), "written": written, "evidence": list(evidence)}


def task_record(attempts, findings=(), *, used=None, limit=5, accepted=False):
    used = len(attempts) if used is None else used
    findings = list(findings)
    return {"accepted": accepted, "work_attempts": {"used": used, "limit": limit, "remaining": max(limit - used, 0)},
            "attempts": list(attempts), "findings": findings, "advisory": [],
            "open_findings": [row for row in findings if row["status"] == "open"]}


def final_row(attempt, outcome="rejected", **counts):
    row = {"attempt": attempt, "head": f"{attempt}" * 40, "outcome": outcome, "operator_choice": None,
           "rereview_of": None, "reviews": [batch(attempt, round_number=None)],
           "new_blocking": 0, "new_by_basis": {}, "resolved": 0, "reopened": 0, "still_open": 0, "unobserved": 0,
           "waived": 0, "open_after": 0}
    return {**row, **counts}


def final_record(attempts, findings=()):
    attempts = list(attempts)
    findings = list(findings)
    used = sum(row["outcome"] in ("rejected", "left_rejected") and not row["operator_choice"] for row in attempts)
    return {"attempts": attempts, "findings": findings, "advisory": [],
            "open_findings": [row for row in findings if row["status"] == "open"],
            "final_rejections": {"used": used, "limit": 3, "remaining": max(0, 3 - used)}}


def rework_view(tasks=(), final=None):
    return {"source": "ledger", "tasks": dict(tasks), "final": final}


def rejected_task(task="t2", count=5, **fields):
    """``count`` rejected attempts of a task, the first finding open since the second; a sixth recorded running."""
    rows = [attempt_row(n, sized=size(10 * n), changed=change(n - 1, 10) if n > 1 else None,
                        decided=decision(n) if n > 1 else None, new_blocking=int(n == 1), new_by_basis={"task": 1} if n == 1 else {},
                        still_open=int(n > 1), open_after=1) for n in range(1, count + 1)]
    rows.append(attempt_row(count + 1, "running", reviews=[], decided=decision(count + 1)))
    open_row = finding_row(fields.pop("label", "ds1-write-gate"), streak=count - 1, since=2, unobserved=1, latest=latest(count),
                           judgments=[{"attempt": n, "written": "open", "counted": True} for n in range(2, count + 1)])
    return {task: task_record(rows, [open_row], used=count + 1, **fields)}


def count_budget(used, limit, *, initial=None):
    initial = limit if initial is None else initial
    return {"used": used, "limit": limit, "initial": initial, "added": limit - initial,
            "remaining": max(0, limit - used)}


def detail(run_id, goal, *, status="running", summary=None, dispatches=(), events=(), stop=None, quota_view=None,
           observed=OBSERVED):
    rows = list(dispatches)
    records = list(events)
    last = records[-1]["time"] if records else None
    base = {"id": run_id, "status": status, "goal": goal, "branch": "harness/" + run_id, "worktree": "/tmp/wt",
            "current_task": "t2", "accepted_tasks": ["t1"],
            "budgets": {"tasks": {"t1": {**count_budget(1, 4), "accepted": True, "exempt": 0, "interrupted": 0},
                                  "t2": {**count_budget(2, 6, initial=4), "accepted": False, "exempt": 1, "interrupted": 1}},
                        "final_rejections": count_budget(4, 3), "agent_dispatches": count_budget(5, 40),
                        "limits": {"context_chars": {"initial": 120000, "limit": 240000},
                                   "agent_timeout_seconds": {"initial": 600, "limit": 600},
                                   "verify_timeout_seconds": {"initial": 300, "limit": 300},
                                   "claude_max_turns": {"initial": 50, "limit": 50},
                                   "claude_max_turns_by_role": {"worker": {"initial": 200, "limit": 200}}},
                        "raises": 1, "worker_invocations": 4},
            "rework": rework_view(),
            "worker_outcomes": {"completed": 1, "task_blocked": 0, "environment_blocked": 0, "operator_blocked": 0,
                                "continuation_blocked": 0, "runtime_failed": 0, "unknown": 0}}
    if stop is not None:
        base["stop"] = stop
    base.update(summary or {})
    run = {"id": run_id, "status": status, "goal": goal, "branch": "harness/" + run_id, "worktree": "/tmp/wt",
           "repo": "/tmp/repo", "commander": "fable", "current_task": "t2",
           "created_by_operation": "op_1", "config_path": "/tmp/harness.toml", "expected_head": "abc",
           "base_commit": "def", "worktree_removed": False}
    return {"id": run_id, "sampled_at": 2000.0, "sampled_at_utc": "2026-11-09T00:00:00Z", "ledger_error": None,
            "summary": base, "summary_error": None, "schema_version": RUN_SCHEMA_VERSION, "unavailable": [], "run": run,
            "tasks": [{"id": "t1", "title": "Prepare schema", "depends_on": [], "accepted": True},
                      {"id": "t2", "title": "Build service", "depends_on": ["t1"], "accepted": False}],
            "invalid_tasks": 0, "dispatches": rows, "invalid_dispatches": 0,
            "invocations": observe.invocation_summary(rows),
            "quota": quota_view if quota_view is not None else quota_block(),
            "timing": {"first_event_time": 900.0, "last_event_time": last, "basis": "events"},
            "events": {"exists": True, "tail_bytes": 65536, "size": 4096, "truncated": False,
                       "changed_while_reading": False, "records": records, "unparsed_tail": False,
                       "invalid_lines": 0, "last_time": last},
            "operations": {"records": [], "scanned": 0, "invalid": 0, "truncated": False},
            "notes": {"invoked": "invoked-note", "process": "process-note"}, "observed": observed}


def file_index(run_id, *paths, observed=OBSERVED):
    return {"id": run_id, "sampled_at": 2000.0, "truncated": False, "limit": 2000,
            "skipped": {"symlink": 0, "other": 0, "excluded": 0, "unaddressable": 0},
            "files": [{"path": path, "size": 10, "mtime": 1000.0} for path in paths], "observed": observed}


def class_rules(css):
    """Declarations of the stylesheet's rules outside media queries whose selector is a bare `.class`, per class."""
    rules = {}
    unconditional = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css)
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", unconditional):
        declarations = {name.strip(): value.strip() for name, _, value in
                        (item.partition(":") for item in body.split(";")) if value.strip()}
        for selector in selectors.split(","):
            if re.fullmatch(r"\.[\w-]+", selector.strip()):
                rules.setdefault(selector.strip()[1:], {}).update(declarations)
    return rules


LONG_GOAL = ("Migrate the billing service <img src=x onerror=alert(1)><script>alert(2)</script>\n"
             + "详细要求" * 900 + "\nGOAL-END-MARKER")


class DashboardPresentationTests(unittest.TestCase):
    def run_browser(self, data, scenario):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "app.js").write_text(APP_JS, encoding="utf-8")
            (folder / "browser.js").write_text(BROWSER_JS.replace("SCENARIO", HELPERS + scenario), encoding="utf-8")
            (folder / "fixture.json").write_text(json.dumps({"initial_hash": "#/", "responses": {}, "data": data}),
                                                 encoding="utf-8")
            result = subprocess.run(
                [node, str(folder / "browser.js"), str(folder / "app.js"), str(folder / "fixture.json")],
                capture_output=True, text=True, timeout=20,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_long_goal_is_bounded_by_default_with_full_text_on_demand(self):
        data = {"goal": LONG_GOAL,
                "list": {"sampled_at": 2000.0, "runs": [{"id": "run_long", "status": "running", "goal": LONG_GOAL,
                                                         "branch": "b", "run_dir": "run_long",
                                                         "schema_version": RUN_SCHEMA_VERSION,
                                                         "last_event_time": 1990.0}],
                         "skipped": [], "incomplete": [], "unsupported": []},
                "detail": detail("run_long", LONG_GOAL, events=[event(1990.0, "dispatch_started")]),
                "files": file_index("run_long", "state.json")}
        self.run_browser(data, r'''
  await respond("/api/runs", D.list);
  for (const view of ["list", "detail"]) {
    if (view === "detail") {
      navigate("#/runs/run_long");
      await respond("/api/runs/run_long", D.detail);
      await respond("/api/runs/run_long/files", D.files);
    }
    const before = visibleText(byId.main);
    assert.ok(before.includes("Migrate the billing service"), view + ": excerpt is visible");
    assert.ok(!before.includes("GOAL-END-MARKER"), view + ": full goal is not shown by default");
    assert.ok(before.length < 2000, view + ": default view stays bounded, got " + before.length);
    // The original text is kept intact, unparsed, behind a native keyboard-operable disclosure.
    const full = one(function (n) { return n.tagName === "pre" && n.textContent === D.goal; });
    let box = full.parentNode;
    assert.equal(box.tagName, "details");
    assert.ok(!box.open, view + ": disclosure starts closed");
    assert.equal(box.childNodes[0].tagName, "summary");
    assert.equal(all(tagIs("img")).length + all(tagIs("script")).length, 0, "goal text is never parsed as markup");
    toggle(box, true);
    assert.ok(visibleText(byId.main).includes("GOAL-END-MARKER"), view + ": opened disclosure shows full text");
  }
''')

    def test_tabs_keyboard_and_view_state_survive_same_run_refresh_only(self):
        first = detail("run_one", LONG_GOAL, dispatches=[dispatch(WORKER)],
                       events=[event(1990.0, "dispatch_started", dispatch_id=WORKER)])
        second = detail("run_one", LONG_GOAL, dispatches=[dispatch(WORKER), dispatch(LATER, invoked_at=1995.0)],
                        events=[event(1990.0, "dispatch_started", dispatch_id=WORKER),
                                event(1995.0, "task_accepted", task="t1", marker="SECOND-REFRESH")])
        other = detail("run_two", "Other goal", dispatches=[dispatch(REVIEWER, role="reviewer")])
        data = {"first": first, "second": second, "other": other,
                "files": file_index("run_one", "state.json", "events.jsonl", "plans/replan-1.json"),
                "other_files": file_index("run_two", "state.json")}
        self.run_browser(data, r'''
  follow(true);
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.first);
  await respond("/api/runs/run_one/files", D.files);
  const source = sources.at(-1);
  let tabs = all(attrIs("role", "tab"));
  assert.ok(tabs.length >= 5, "secondary detail is grouped into tabs");
  const panels = all(attrIs("role", "tabpanel"));
  assert.equal(panels.length, tabs.length);
  assert.equal(panels.filter(function (p) { return !p.hidden; }).length, 1, "one panel visible at a time");
  assert.equal(tabs.filter(function (t) { return t.getAttribute("aria-selected") === "true"; }).length, 1);
  assert.deepEqual(tabs.map(function (t) { return t.tabIndex; }).filter(function (i) { return i === 0; }), [0], "roving tabindex");
  // Keyboard navigation moves selection and focus.
  fire(tabs[0], "keydown", key("ArrowRight"));
  assert.equal(tabs[1].getAttribute("aria-selected"), "true");
  assert.equal(document.activeElement, tabs[1]);
  fire(tabs[1], "keydown", key("End"));
  assert.equal(document.activeElement, tabs.at(-1));
  fire(tabs.at(-1), "keydown", key("ArrowRight"));
  assert.equal(document.activeElement, tabs[0], "arrow navigation wraps");
  fire(tabs[0], "keydown", key("Home"));
  const cost = one(attrIs("data-tab", "budget"));
  fire(cost, "click");
  const costPanel = one(attrIs("data-panel", "budget"));
  assert.equal(costPanel.hidden, false);
  assert.equal(cost.getAttribute("aria-controls"), costPanel.id);
  // Open disclosures, type a file filter, scroll, and keep focus on a tab.
  toggle(one(attrIs("data-ui-key", "dispatch:" + D.first.dispatches[0].id)), true);
  toggle(one(attrIs("data-ui-key", "goal")), true);
  const filter = one(attrIs("data-ui-key", "files:filter"));
  filter.value = "replan"; fire(filter, "input");
  assert.ok(one(attrIs("data-panel", "files")).textContent.includes("plans/replan-1.json"));
  assert.ok(!one(attrIs("data-panel", "files")).textContent.includes("events.jsonl"));
  window.scrollY = 640;
  cost.focus();
  // A same-run change event refreshes in place.
  const before = requested.length;
  source.emit("change");
  await advance(100);
  assert.equal(requested.length, before + 1);
  await respond("/api/runs/run_one", D.second);
  assert.equal(attached(cost), false, "content was re-rendered");
  assert.ok(visibleText(byId.main).includes("任务已接受"), "new activity is visible");
  const cost2 = one(attrIs("data-tab", "budget"));
  assert.equal(cost2.getAttribute("aria-selected"), "true", "selected tab retained");
  assert.equal(one(attrIs("data-panel", "budget")).hidden, false);
  assert.equal(document.activeElement, cost2, "keyboard focus retained");
  assert.equal(one(attrIs("data-ui-key", "dispatch:" + D.first.dispatches[0].id)).open, true, "open disclosure retained");
  assert.equal(one(attrIs("data-ui-key", "goal")).open, true);
  assert.notEqual(one(attrIs("data-ui-key", "dispatch:" + D.second.dispatches[1].id)).open, true, "new rows start closed");
  assert.equal(scrolls.at(-1), 640, "scroll position retained");
  // The cached file index renders immediately with the retained filter, then the fresh one replaces it.
  assert.equal(one(attrIs("data-ui-key", "files:filter")).value, "replan");
  await respond("/api/runs/run_one/files", D.files);
  assert.equal(one(attrIs("data-ui-key", "files:filter")).value, "replan");
  assert.ok(!one(attrIs("data-panel", "files")).textContent.includes("events.jsonl"));
  // Another run never inherits this run's view state, and stale content is not shown while loading.
  navigate("#/runs/run_two");
  assert.ok(!byId.main.textContent.includes("run_one"), "previous run content cleared on route change");
  await respond("/api/runs/run_two", D.other);
  await respond("/api/runs/run_two/files", D.other_files);
  assert.equal(scrolls.at(-1), 0, "new run starts at top");
  const selected = one(function (n) { return n.getAttribute && n.getAttribute("role") === "tab" && n.getAttribute("aria-selected") === "true"; });
  assert.equal(selected, all(attrIs("role", "tab"))[0], "default tab for another run");
  assert.equal(all(function (n) { return n.tagName === "details" && n.open; }).length, 0, "no disclosure carried over");
  assert.equal(one(attrIs("data-ui-key", "files:filter")).value, "");
''')

    def test_refresh_preserves_offscreen_focus_selection_and_missing_file_fallback(self):
        data = {"detail": detail("run_one", "Goal"),
                "files": file_index("run_one", "state.json", "events.jsonl"),
                "removed": file_index("run_one", "state.json")}
        self.run_browser(data, r'''
  // Model the browser's default focus scrolling, which the basic DOM omits.
  let focusCalls = 0;
  Node.prototype.focus = function (options) {
    focusCalls++;
    document.activeElement = this;
    if (!options || !options.preventScroll) { window.scrollY = 900; }
  };
  Node.prototype.setSelectionRange = function (start, end, direction) {
    this.selectionStart = start; this.selectionEnd = end; this.selectionDirection = direction;
  };
  follow(true); navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail);
  await respond("/api/runs/run_one/files", D.files);
  const source = sources.at(-1);
  async function refreshDetail() {
    source.emit("change"); await advance(100);
    await respond("/api/runs/run_one", D.detail);
  }
  fire(one(attrIs("data-tab", "files")), "click");
  one(attrIs("data-panel", "files")).focus();
  window.scrollY = 0;
  await refreshDetail();
  assert.equal(document.activeElement, one(attrIs("data-panel", "files")), "panel focus retained");
  assert.equal(window.scrollY, 0, "restoring offscreen focus does not move reading position");
  const beforeIndex = focusCalls;
  await respond("/api/runs/run_one/files", D.files);
  assert.equal(focusCalls, beforeIndex, "index update does not refocus outside its replaced region");

  one(attrIs("data-ui-key", "file:events.jsonl")).focus();
  window.scrollY = 123;
  await refreshDetail();
  assert.equal(document.activeElement, one(attrIs("data-ui-key", "file:events.jsonl")), "file link focus retained");
  assert.equal(window.scrollY, 123);
  await respond("/api/runs/run_one/files", D.removed);
  assert.equal(document.activeElement, one(attrIs("data-panel", "files")), "removed file falls back to its panel");
  assert.equal(window.scrollY, 123);

  let filter = one(attrIs("data-ui-key", "files:filter"));
  filter.value = "state"; fire(filter, "input"); filter.focus();
  filter.setSelectionRange(1, 3, "backward"); window.scrollY = 45;
  await refreshDetail();
  filter = one(attrIs("data-ui-key", "files:filter"));
  assert.equal(document.activeElement, filter);
  assert.deepEqual([filter.selectionStart, filter.selectionEnd, filter.selectionDirection], [1, 3, "backward"]);
  await respond("/api/runs/run_one/files", D.files);
  filter = one(attrIs("data-ui-key", "files:filter"));
  assert.equal(document.activeElement, filter);
  assert.deepEqual([filter.selectionStart, filter.selectionEnd, filter.selectionDirection], [1, 3, "backward"]);
  assert.equal(window.scrollY, 45);
  await refreshDetail();
  await respond("/api/runs/run_one/files", {error: "unavailable"}, false);
  assert.equal(document.activeElement, one(attrIs("data-panel", "files")), "index error keeps focus in a visible panel");
  assert.equal(window.scrollY, 45);
''')

    def test_nested_scroll_survives_refresh_and_delayed_index_without_cross_run_leak(self):
        data = {"detail": detail("run_one", LONG_GOAL),
                "other": detail("run_two", LONG_GOAL),
                "files": file_index("run_one", "state.json", "events.jsonl"),
                "other_files": file_index("run_two", "state.json")}
        self.run_browser(data, r'''
  follow(true); navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail);
  await respond("/api/runs/run_one/files", D.files);
  toggle(one(attrIs("data-ui-key", "goal")), true);
  fire(one(attrIs("data-tab", "files")), "click");
  const original = one(attrIs("data-scroll-key", "text:goal"));
  original.scrollTop = 540;
  one(attrIs("data-scroll-key", "tabs")).scrollLeft = 137;
  one(attrIs("data-scroll-key", "table:files")).scrollLeft = 83;
  window.scrollY = 260;
  sources.at(-1).emit("change"); await advance(100);
  await respond("/api/runs/run_one", D.detail);
  assert.equal(attached(original), false, "new content replaced the old scroller");
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop, 540);
  assert.equal(one(attrIs("data-scroll-key", "tabs")).scrollLeft, 137);
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 83);
  assert.equal(window.scrollY, 260);
  // Use the user's latest position when the deferred index replaces the cached table.
  one(attrIs("data-scroll-key", "table:files")).scrollLeft = 94;
  await respond("/api/runs/run_one/files", D.files);
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 94);
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop, 540);
  assert.equal(one(attrIs("data-scroll-key", "tabs")).scrollLeft, 137);
  navigate("#/runs/run_two");
  await respond("/api/runs/run_two", D.other);
  await respond("/api/runs/run_two/files", D.other_files);
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop || 0, 0);
  assert.equal(one(attrIs("data-scroll-key", "tabs")).scrollLeft || 0, 0);
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft || 0, 0);
''')

    def test_hidden_panel_and_closed_disclosure_positions_survive_refresh_until_shown(self):
        data = {"detail": detail("run_one", LONG_GOAL),
                "other": detail("run_two", LONG_GOAL),
                "files": file_index("run_one", "state.json", "events.jsonl"),
                "other_files": file_index("run_two", "state.json")}
        self.run_browser(data, r'''
  follow(true); navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail);
  await respond("/api/runs/run_one/files", D.files);
  // Read the file table sideways, then leave its tab: the hidden table has no box and reads 0.
  fire(one(attrIs("data-tab", "files")), "click");
  userScroll(one(attrIs("data-scroll-key", "table:files")), null, 70);
  fire(one(attrIs("data-tab", "events")), "click");
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 0, "hidden container reads 0");
  // Read into the full goal, then close it again.
  toggle(one(attrIs("data-ui-key", "goal")), true);
  userScroll(one(attrIs("data-scroll-key", "text:goal")), 300, null);
  toggle(one(attrIs("data-ui-key", "goal")), false);
  // A same-run change and the deferred index rebuild both containers while they are not shown.
  sources.at(-1).emit("change"); await advance(100);
  await respond("/api/runs/run_one", D.detail);
  await respond("/api/runs/run_one/files", D.files);
  assert.equal(one(attrIs("data-panel", "events")).hidden, false, "selected tab retained");
  fire(one(attrIs("data-tab", "files")), "click");
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 70, "tab shows its last position");
  toggle(one(attrIs("data-ui-key", "goal")), true);
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop, 300, "disclosure shows its last position");
  // A newer position read while shown replaces the remembered one across the next refresh.
  userScroll(one(attrIs("data-scroll-key", "text:goal")), 120, null);
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail);
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop, 120);
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 70);
  await respond("/api/runs/run_one/files", D.files);
  // Another run starts fresh even when the same tab and disclosure are opened there.
  navigate("#/runs/run_two");
  await respond("/api/runs/run_two", D.other);
  await respond("/api/runs/run_two/files", D.other_files);
  fire(one(attrIs("data-tab", "files")), "click");
  toggle(one(attrIs("data-ui-key", "goal")), true);
  assert.equal(one(attrIs("data-scroll-key", "table:files")).scrollLeft, 0);
  assert.equal(one(attrIs("data-scroll-key", "text:goal")).scrollTop, 0);
''')

    def test_same_file_refresh_keeps_content_scroll_and_focus_but_other_file_resets(self):
        data = {"file": {"source": "state.json", "size": 12000, "tail_bytes": 12000,
                         "sampled_at": 2000, "truncated": False, "changed_while_reading": False,
                         "text": "line\n" * 1000}}
        self.run_browser(data, r'''
  navigate("#/runs/run_one/files/state.json");
  await respond("/api/runs/run_one/files/state.json", D.file);
  const old = one(attrIs("data-scroll-key", "file-body"));
  old.focus(); old.scrollTop = 430; old.scrollLeft = 17; window.scrollY = 100;
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one/files/state.json", D.file);
  const refreshed = one(attrIs("data-scroll-key", "file-body"));
  assert.notEqual(refreshed, old);
  assert.equal(document.activeElement, refreshed);
  assert.equal(refreshed.scrollTop, 430); assert.equal(refreshed.scrollLeft, 17);
  assert.equal(window.scrollY, 100);
  navigate("#/runs/run_one/files/events.jsonl");
  await respond("/api/runs/run_one/files/events.jsonl", Object.assign({}, D.file, {source: "events.jsonl"}));
  const other = one(attrIs("data-scroll-key", "file-body"));
  assert.equal(other.scrollTop || 0, 0); assert.equal(other.scrollLeft || 0, 0);
  assert.equal(window.scrollY, 0);
''')

    def test_actionable_problems_lead_the_detail_and_vanish_when_none(self):
        question = "是否允许扩大到 config 目录？" + "背景说明" * 200 + "QUESTION-END-MARKER"
        # Two rejected attempts, F-17 open since the second; a third work attempt has started since. The record is
        # the same for a blocked ledger, which status_summary() accepts only with a stop record.
        problems = detail("run_bad", "Ship it", status="blocked", stop=stop_value("boom: provider failure"),
                          dispatches=[dispatch(WORKER, status="failed", outcome=None, error="worker crashed")],
                          summary={
                              "pending_decisions": [{"id": "req-1", "task_id": "t2", "kind": "operator",
                                                     "question": question, "artifact": "/x/decisions/req-1.json",
                                                     "artifact_digest": "0" * 64}],
                              "last_environment_blocker": {"task_id": "t2", "dispatch_id": ENV_DISPATCH,
                                                           "blockers": ["缺少 DATABASE_URL"], "stale": False},
                              "rework": rework_view(rejected_task(count=2, label="F-17"))})
        calm = detail("run_ok", "Ship it", summary={
            "last_environment_blocker": {"task_id": "t1", "dispatch_id": ENV_DISPATCH,
                                         "blockers": ["HISTORIC-BLOCKER"], "stale": True}})
        data = {"problems": problems, "calm": calm, "question": question, "reviews": [review_id(1), review_id(2)]}
        self.run_browser(data, r'''
  navigate("#/runs/run_bad");
  await respond("/api/runs/run_bad", D.problems);
  const attention = one(attrIs("data-attention", "true"));
  const rework = one(attrIs("data-rework", "true"));
  const order = byId.main.childNodes;
  const tabsSection = order.find(function (n) { return all(attrIs("role", "tablist"), n).length; });
  assert.deepEqual([order.indexOf(attention), order.indexOf(rework)], [1, 2],
    "the run header, then what needs the operator, then the rework history");
  assert.ok(order.indexOf(rework) < order.indexOf(tabsSection), "both come before secondary detail");
  const shown = visibleText(attention);
  for (const expected of ["boom: provider failure", "缺少 DATABASE_URL", "req-1", "run_bad"]) {
    assert.ok(shown.includes(expected), "visible without interaction: " + expected);
  }
  const history = visibleText(rework);
  for (const expected of ["F-17"].concat(D.reviews.map(function (id) { return id.slice(0, 8) + "…"; }))) {
    assert.ok(history.includes(expected), "the rework section shows " + expected);
    assert.ok(!shown.includes(expected), "the attention section does not show " + expected);
  }
  const failure = one(attrIs("data-call-error", "true"));
  assert.ok(attached(failure) && one(attrIs("data-task", "t2")) === failure.parentNode, "the error is beside its call");
  assert.ok(visibleText(failure).includes("worker crashed"));
  assert.ok(!shown.includes("worker crashed") && !history.includes("worker crashed"), "the call error is shown once");
  assert.ok(shown.includes("是否允许扩大到 config 目录？"), "question excerpt visible");
  assert.ok(!shown.includes("QUESTION-END-MARKER"), "long question bounded");
  one(function (n) { return n.tagName === "pre" && n.textContent === D.question; }, attention);
  const tones = attention.childNodes.at(-1).childNodes.map(function (n) { return n.className; });
  const firstWarn = tones.findIndex(function (c) { return c.includes("tone-warn"); });
  assert.ok(firstWarn > 0 && tones.slice(firstWarn).every(function (c) { return c.includes("tone-warn"); }),
    "errors and active blockers precede advisories: " + tones.join(","));
  navigate("#/runs/run_ok");
  await respond("/api/runs/run_ok", D.calm);
  assert.equal(all(attrIs("data-attention", "true")).length, 0, "no empty problem section");
  assert.equal(all(attrIs("data-rework", "true")).length, 0, "no empty rework section");
  one(attrIs("data-pending-count", "0"));
  assert.ok(byId.main.textContent.includes("HISTORIC-BLOCKER"), "historic blocker stays discoverable");
  assert.ok(!visibleText(byId.main).includes("HISTORIC-BLOCKER"), "historic blocker is secondary");
''')

    def test_rework_record_is_an_observation_outside_attention(self):
        summary = {**projected(sixth_attempt_ledger()), "rework": rework_view(rejected_task())}
        data = {"detail": detail("run_six", "Ship it", summary=summary,
                                 dispatches=[dispatch(WORKER, status="running", outcome=None)]), "worker": WORKER}
        self.run_browser(data, r'''
  navigate("#/runs/run_six");
  await respond("/api/runs/run_six", D.detail);
  assert.equal(all(attrIs("data-attention", "true")).length, 0, "a rework record alone asks nothing of the operator");
  one(attrIs("data-pending-count", "0"));
  const order = byId.main.childNodes;
  const rework = one(attrIs("data-rework", "true"));
  const tabsSection = order.find(function (n) { return all(attrIs("role", "tablist"), n).length; });
  assert.equal(order.indexOf(rework), 1, "without attention items the rework record follows the run header");
  assert.ok(order.indexOf(rework) < order.indexOf(tabsSection), "and precedes secondary detail");
  one(attrIs("data-rework-item", "task:t2"), rework);
  // The run header names the recorded step on the status line, next to the run ID.
  const stage = one(attrIs("data-stage", "dispatch"));
  assert.equal(stage.parentNode.className, "hero-top");
  assert.equal(stage.parentNode.parentNode, order[0]);
  assert.ok(visibleText(stage.parentNode).includes("run_six"));
  assert.deepEqual(["data-stage-task", "data-stage-attempt", "data-stage-process"].map(function (name) {
    return stage.getAttribute(name); }), ["t2", "6", "starting"]);
  const marker = visibleText(stage);
  for (const value of ["t2", "6", D.worker.slice(0, 8) + "…"]) { assert.ok(marker.includes(value), value + " in " + marker); }
''')

    def test_stage_marker_follows_the_recorded_step(self):
        from harness.diagnostics import ledger_stage
        worker = {"id": WORKER, "role": "worker", "kind": "implement", "task_id": "t2", "status": "running",
                  "worker_receipt": {"attempt": 2}}
        reviewer = {"id": REVIEWER, "role": "reviewer", "kind": "review", "task_id": "t2", "status": "running",
                    "process_state": "running"}
        verifier = {"id": LATER, "role": "verification", "task_id": "t2", "status": "running", "process_state": "prepared"}
        verifying, reviewing = ({"task_id": "t2", "attempt": 2, "stage": stage} for stage in ("verifying", "reviewing"))
        ledgers = {
            "between": {}, "verify": {"pending_task": verifying}, "review": {"pending_task": reviewing},
            "accept": {"pending_acceptance": {"task_id": "t2", "attempt": 2}},
            "post_accept": {"pending_post_accept": {"payload": {"task_id": "t2"}}},
            "final_verify": {"final_history": [{"attempt": 4, "status": "running", "phase": "verifying"}]},
            "final_review": {"final_history": [{"attempt": 4, "status": "running", "phase": "reviewing"}]},
            **{f"worker_{state}": {"dispatches": [{**worker, "process_state": state}]}
               for state in ("prepared", "starting", "running", "exited", None)},
            "reviewer": {"pending_task": reviewing, "dispatches": [worker, reviewer]},
            "verification": {"pending_task": verifying, "dispatches": [verifier]},
            "quota": {"pending_task": verifying, "dispatches": [worker], "quota_wait": {"role": "worker", "dispatch_id": WORKER}}}
        stages = {name: ledger_stage({"status": "running", **fields}) for name, fields in ledgers.items()}
        stages["blocked"] = ledger_stage({"status": "blocked", "dispatches": [worker]})
        self.assertEqual({value["step"] for value in stages.values() if value}, {
            "between_steps", "task_verification", "task_review", "task_acceptance", "final_verification",
            "final_review", "dispatch", "quota_wait"})
        self.assertIsNone(stages["blocked"])
        wait = {"source_dispatch_id": WORKER, "role": "worker", "window": "session", "until": "2026-11-09T01:00:00Z",
                "resets_at": "2026-11-09T00:55:00Z", "recorded_at": "2026-11-09T00:10:00Z", "limit_seconds": 3600}
        # Every page also carries a rework record whose latest attempts the ledger records in their stages: neither it
        # nor the marker claims a live process.
        rework = rework_view({**rejected_task(), **{task: task_record([attempt_row(1), attempt_row(2, stage, reviews=[])])
                                                    for task, stage in (("t3", "verifying"), ("t4", "reviewing"))}},
                             final_record([final_row(1), final_row(2, "running", reviews=[])]))
        details = {name: detail("run_" + name, "Ship it", status="blocked" if name == "blocked" else "running",
                                summary={"ledger_stage": value, "rework": rework,
                                         **({"quota_wait": wait} if name == "quota" else {})})
                   for name, value in stages.items()}
        self.run_browser({"stages": stages, "details": details, "wait": wait}, r'''
  const liveness = ["调用中", "运行中", "执行中", "正在", "进行中"];
  for (const name of Object.keys(D.stages)) {
    const value = D.stages[name];
    navigate("#/runs/run_" + name);
    await respond("/api/runs/run_" + name, D.details[name]);
    const record = one(attrIs("data-rework", "true"));
    assert.equal(all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-item") !== null; },
      record).length, 4, name);
    const history = visibleText(record);
    for (const word of liveness.concat(["此刻"])) {
      assert.ok(!history.includes(word), name + ": the rework section says " + word + ": " + history);
    }
    const markers = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-stage") !== null; });
    if (value === null) { assert.equal(markers.length, 0, name + ": no marker without a recorded stage"); continue; }
    assert.equal(markers.length, 1, name);
    const marker = markers[0];
    assert.equal(marker.parentNode.className, "hero-top", name);
    assert.deepEqual(["data-stage", "data-stage-task", "data-stage-attempt", "data-stage-process"].map(function (attribute) {
      return marker.getAttribute(attribute); }), [value.step, value.task_id, value.attempt, value.process_state].map(function (v) {
      return v === null ? "" : String(v); }), name);
    const text = visibleText(marker);
    const expected = [value.task_id, value.attempt === null ? null : String(value.attempt),
                      value.dispatch_id === null ? null : value.dispatch_id.slice(0, 8) + "…"];
    if (value.step === "quota_wait") { expected.push(D.wait.window, D.wait.until); }
    for (const part of expected.filter(function (v) { return v !== null; })) {
      assert.ok(text.includes(part), name + ": " + part + " in " + text);
    }
    // A record of the ledger, never a claim that a process is alive now.
    for (const word of liveness) { assert.ok(!(text + marker.title).includes(word), name + " says " + word + ": " + text); }
  }
''')

    def test_quota_wait_and_call_errors_are_not_attention_items(self):
        error = "invalid output: missing result.json\nTraceback (most recent call last): SECOND-LINE"
        rows = [dispatch(WORKER, status="failed", outcome=None, error=error)]
        wait = {"source_dispatch_id": REVIEWER, "role": "worker", "window": "weekly", "until": "2026-11-10T08:00:00Z",
                "resets_at": "2026-11-10T07:59:00Z", "recorded_at": "2026-11-09T00:10:00Z", "limit_seconds": 3600}
        data = {"running": detail("run_live", "Ship it", dispatches=rows),
                "blocked": detail("run_dead", "Ship it", status="blocked", dispatches=rows,
                                  stop=stop_value("STOP-DETAIL-MARKER", exits=["resume run_dead"])),
                "waiting": detail("run_wait", "Ship it", summary={"quota_wait": wait}), "wait": wait, "worker": WORKER}
        self.run_browser(data, r'''
  async function open(runId, body) { navigate("#/runs/" + runId); await respond("/api/runs/" + runId, body); }
  function callError() {
    const failure = one(attrIs("data-call-error", "true"));
    assert.equal(failure.parentNode, one(attrIs("data-task", "t2")), "the error is in the task card, at its call");
    const text = visibleText(failure);
    assert.ok(text.includes("invalid output: missing result.json") && !text.includes("SECOND-LINE"), "its first line: " + text);
    one(function (n) { return n.className === "mono" && n.textContent === D.worker; }, failure);
    return failure;
  }
  await open("run_live", D.running);
  assert.equal(all(attrIs("data-attention", "true")).length, 0, "a call error of a running run asks nothing of the operator");
  one(attrIs("data-pending-count", "0"));
  callError();
  await open("run_dead", D.blocked);
  const attention = one(attrIs("data-attention", "true"));
  assert.equal(all(tagIs("h3"), attention).length, 1, "the stop is the only attention item");
  assert.ok(visibleText(attention).includes("STOP-DETAIL-MARKER"));
  assert.ok(!attention.textContent.includes("invalid output"), "the call error is not repeated as an item");
  one(attrIs("data-pending-count", "1"));
  callError();
  await open("run_wait", D.waiting);
  assert.equal(all(attrIs("data-attention", "true")).length, 0, "a recorded quota wait asks nothing of the operator");
  one(attrIs("data-pending-count", "0"));
  const wait = one(attrIs("data-quota-wait", "true"));
  assert.equal(wait.parentNode, byId.main.childNodes[0], "the wait is in the run header");
  const shown = visibleText(wait);
  for (const value of [D.wait.window, D.wait.until, D.wait.resets_at, D.wait.source_dispatch_id, D.wait.recorded_at]) {
    assert.ok(shown.includes(value), value + " in " + shown);
  }
''')

    def test_rework_and_stage_values_are_inserted_as_text(self):
        task = 't<img src=x onerror=alert(1)>"&amp;'
        label = 'L<script>alert(2)</script>"&lt;'
        markup = '<b onclick=x()>bold</b>&nbsp;'
        record = rejected_task(task=task, label=label)
        record[task]["findings"][0].update(message="M" + markup, basis={"kind": "task", "ref": "R" + markup, "quote": markup},
                                           artifact="/tmp/A" + markup, latest=latest(5, ["E" + markup]))
        record[task]["attempts"][1]["decision"]["reason"] = "W" + markup
        summary = {**projected(sixth_attempt_ledger(task=task)), "rework": rework_view(record)}
        data = {"detail": detail("run_text", "Ship it", summary=summary), "task": task, "label": label, "markup": markup}
        self.run_browser(data, r'''
  navigate("#/runs/run_text");
  await respond("/api/runs/run_text", D.detail);
  const item = one(attrIs("data-rework-item", "task:" + D.task));
  assert.ok(visibleText(one(tagIs("h3"), item)).includes(D.task));
  one(function (n) { return n.className === "mono" && n.textContent === D.label; }, item);
  one(function (n) { return n.className === "mono" && n.textContent === "/tmp/A" + D.markup; }, item);
  const shown = visibleText(item);
  for (const prefix of ["M", "R", "E", "W"]) { assert.ok(shown.includes(prefix + D.markup), prefix + " in " + shown); }
  const stage = one(attrIs("data-stage", "dispatch"));
  assert.equal(stage.getAttribute("data-stage-task"), D.task);
  assert.ok(visibleText(stage).includes(D.task));
  assert.equal(all(tagIs("img")).length + all(tagIs("script")).length + all(tagIs("b")).length, 0, "no value is parsed as markup");
''')

    def test_inherited_property_names_in_the_stage_are_shown_as_recorded(self):
        # The marker looks the role, the process record and the step up in tables; a ledger value naming an
        # inherited member of a plain object is not an entry. role, kind and process_state are projected verbatim;
        # step has a fixed vocabulary in ledger_stage, so a summary carrying another one is written by hand.
        cases = []
        for name in INHERITED:
            role = projected({"status": "running", "dispatches": [
                {"id": WORKER, "role": name, "kind": name, "task_id": "t2", "status": "running",
                 "process_state": "running"}]})["ledger_stage"]
            process = projected({"status": "running", "dispatches": [
                {"id": WORKER, "role": "worker", "kind": "implement", "task_id": "t2", "status": "running",
                 "process_state": name, "worker_receipt": {"attempt": 2}}]})["ledger_stage"]
            verifying = projected({"status": "running", "pending_task": {"task_id": "t2", "attempt": 2, "stage": "verifying"}})
            step = {**verifying["ledger_stage"], "step": name}
            self.assertEqual((role["role"], role["kind"], process["process_state"]), (name, name, name))
            for lookup, stage, count in (("role", role, 2), ("process", process, 1), ("step", step, 1)):
                run_id = f"run_{lookup}_{len(cases)}"
                cases.append({"run": run_id, "name": name, "stage": stage, "count": count,
                              "detail": detail(run_id, "Ship it", summary={"ledger_stage": stage})})
        self.run_browser({"cases": cases}, r'''
  for (const item of D.cases) {
    navigate("#/runs/" + item.run);
    await respond("/api/runs/" + item.run, item.detail);
    one(attrIs("data-overview", "true"));
    const marker = one(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-stage") !== null; });
    assert.deepEqual(["data-stage", "data-stage-task", "data-stage-attempt", "data-stage-process"].map(function (name) {
      return marker.getAttribute(name); }), [item.stage.step, item.stage.task_id, item.stage.attempt,
      item.stage.process_state].map(function (v) { return v === null ? "" : String(v); }), item.run);
    const text = visibleText(marker) + " " + marker.title;
    assert.equal(text.split(item.name).length - 1, item.count, item.run + ": the value as recorded: " + text);
    assert.ok(!/function|native code|\[object /.test(text), item.run + ": no inherited member: " + text);
  }
''')

    def test_inherited_property_names_in_the_rework_record_are_shown_as_recorded(self):
        # The page looks an outcome up in its own table; one naming an inherited member of a plain object is not an
        # entry there and is shown as recorded, like a source kind named so.
        cases = []
        for index, name in enumerate(INHERITED):
            tasks = {"t2": task_record([attempt_row(1, new_blocking=1, new_by_basis={name: 1}), attempt_row(2, name)])}
            final = final_record([final_row(1), final_row(2, name)])
            cases.append({"run": f"run_record_{index}", "name": name,
                          "detail": detail(f"run_record_{index}", "Ship it", summary={"rework": rework_view(tasks, final)})})
        self.run_browser({"cases": cases}, r'''
  for (const item of D.cases) {
    navigate("#/runs/" + item.run);
    await respond("/api/runs/" + item.run, item.detail);
    const rework = one(attrIs("data-rework", "true"));
    for (const key of ["task:t2", "final"]) {
      const outcome = one(attrIs("data-outcome", item.name), one(attrIs("data-rework-item", key), rework));
      assert.equal(outcome.textContent, item.name, item.run + " " + key);
    }
    const kinds = one(function (n) { return n.tagName === "td" && n.textContent === "1（" + item.name + " 1）"; }, rework);
    assert.ok(attached(kinds));
    assert.ok(!/function|native code|\[object /.test(visibleText(rework)), item.run + ": " + visibleText(rework));
  }
''')

    def test_inherited_property_names_in_the_other_lookups_are_shown_as_recorded(self):
        # Every other place the page looks a ledger or projection value up, each given all four names: run, call and
        # process status, role, invocation class, worker outcome, event name and field name, HTTP status state, quota
        # segment markers, outcome counts. Each shows what it shows for an ordinary unknown value: the value itself.
        from test_quota_view import T, WEEK, codex
        lists = {"sampled_at": 2000.0, "skipped": [], "incomplete": [], "unsupported": [], "observed": OBSERVED,
                 "runs": [{"id": f"run_list_{index}", "status": name, "goal": "Goal", "branch": "b",
                           "run_dir": f"run_list_{index}", "schema_version": RUN_SCHEMA_VERSION,
                           "last_event_time": 1000.0 + index} for index, name in enumerate(INHERITED)]}
        cases = []
        for index, name in enumerate(INHERITED):
            other = INHERITED[(index + 1) % len(INHERITED)]
            # Role, status, process state and worker outcome are projected verbatim from ledger entries.
            rows, invalid, _ = observe.dispatch_rows({"commander": "fable", "dispatches": [
                {"id": WORKER, "role": name, "kind": "implement", "task_id": "t2", "status": name, "process_state": name,
                 "invoked": True, "pgid": 4242, "exit_confirmed": True},
                {"id": REVIEWER, "role": "worker", "kind": "implement", "task_id": "t2", "status": "completed",
                 "process_state": "exited", "invoked": True, "pgid": 4243, "exit_confirmed": True,
                 "worker_outcome": name}]})
            self.assertEqual((invalid, rows[0]["role"], rows[0]["status"], rows[0]["process_state"],
                              rows[1]["worker_outcome"]), (0, name, name, name, name))
            view = quota_block([codex(T, [("primary", WEEK, 70, T + 90000)]), codex(T + 60, [("primary", WEEK, 73, T + 90000)])])
            for variant, current in (("role", 0), ("outcome", 1)):
                start, end = (name, other) if current == 0 else (other, name)
                segments = view["providers"]["codex"]["buckets"][0]["segments"]
                segments[0].update(incomplete_start=start, incomplete_end=end, flags=[start, end])
                facts = {"role": "worker", "provider": "claude", "http_status_state": name,
                         **({"http_status": 503} if current == 0 else {})}
                stop = stop_value("CLI-EXCERPT-MARKER", kind="provider_failure", reason="transport",
                                  title="与供应商的连接失败", exit_code=3, exits=["resume run"])
                stop["data"] = facts
                run_id = f"run_{variant}_{index}"
                ordered = [dict(row) for row in (rows[1 - current], rows[current])]
                data = detail(run_id, "Ship it", status=name, stop=stop, dispatches=ordered, quota_view=copy.deepcopy(view),
                              summary={"worker_outcomes": {name: 3, "completed": 1}},
                              events=[event(1980.0, "dispatch_prepared", **{name: "V"}),
                                      event(1990.0, name, dispatch_id=WORKER)])
                # The invocation class has a fixed vocabulary in observe; a projection carrying another is written by hand.
                outcome_row = next(row for row in data["dispatches"] if row["id"] == REVIEWER)
                outcome_row.update(invocation_class=name, invocation_reason=None, startup_unconfirmed=True)
                cases.append({"run": run_id, "name": name, "current": current, "start": start, "end": end,
                              "detail": data})
        self.run_browser({"list": lists, "cases": cases, "worker": WORKER, "reviewer": REVIEWER}, r'''
  function clean(text, where) { assert.ok(!/function|native code|\[object /.test(text), where + ": " + text); }
  function badgeOf(node, name, cls) {
    assert.deepEqual([node.className, node.textContent, node.title], [cls + " tone-neutral",
      cls === "chip" ? name + "（启动未确认）" : name, "原始值：" + name]);
  }
  function after(node) { const siblings = node.parentNode.childNodes; return siblings[siblings.indexOf(node) + 1]; }
  function described(label, root) { return after(one(function (n) { return n.tagName === "dt" && n.textContent === label; }, root)); }
  await respond("/api/runs", D.list);
  D.list.runs.forEach(function (run) {
    const card = one(attrIs("data-status", run.status));
    badgeOf(card.childNodes[0].childNodes[0], run.status, "badge");
  });
  clean(byId.main.textContent, "list");
  for (const item of D.cases) {
    const name = item.name, where = item.run;
    navigate("#/runs/" + item.run);
    await respond("/api/runs/" + item.run, item.detail);
    // Run status: the header and the overview.
    badgeOf(one(function (n) { return n.className === "hero-top"; }).childNodes[0], name, "badge");
    badgeOf(one(attrIs("data-overview", "true")).childNodes[0].childNodes[1].childNodes[0], name, "badge");
    // The current task's latest call, as the task card summarizes it.
    const summary = one(function (n) { return n.className === "item-sub" && n.ownText.startsWith("最近调用："); });
    assert.equal(summary.textContent, "最近调用：" + (item.current === 0
      ? name + " · implement · 调用状态 " + name + " · 进程记录 " + name
      : "worker · implement · 调用状态 已返回 · 进程记录 已退出 · " + name + "（尚未接受）"), where);
    // Call records: role and status of one call; outcome and invocation class of the other.
    const role = one(attrIs("data-ui-key", "dispatch:" + D.worker));
    assert.equal(one(function (n) { return n.className === "item-title"; }, role).textContent, name + " · implement", where);
    badgeOf(one(function (n) { return n.className === "badge tone-neutral"; }, role), name, "badge");
    const outcome = one(attrIs("data-ui-key", "dispatch:" + D.reviewer));
    one(function (n) { return n.className === "chip" && n.textContent === name + "（尚未接受）"; }, outcome);
    badgeOf(one(function (n) { return n.className === "chip tone-neutral"; }, outcome), name, "chip");
    assert.equal(described("调用分类", outcome).textContent, name + " (" + name + ")", where);
    // Event name in the overview, the recent activity and the log; a field of that name in the log.
    const latest = one(function (n) { return n.className === "metric" && n.childNodes[0].textContent === "最近观测"; });
    assert.equal(one(function (n) { return n.className === "metric-note"; }, latest).textContent, name + " · t2", where);
    const activity = one(function (n) { return n.tagName === "h2" && n.textContent === "最近活动"; }).parentNode.parentNode;
    assert.equal(all(function (n) { return n.className === "item-title"; }, activity)[0].textContent, name, where);
    const log = one(attrIs("data-panel", "events"));
    assert.equal(one(function (n) { return n.tagName === "span" && n.title === name; }, log).textContent, name, where);
    one(function (n) { return n.tagName === "td" && n.textContent === JSON.stringify({[name]: "V"}); }, log);
    // HTTP status state: the number when there is one, otherwise no HTTP part.
    const attention = one(attrIs("data-attention", "true"));
    const excerpt = one(function (n) { return n.textContent === "CLI-EXCERPT-MARKER"; }, attention);
    if (item.current === 0) { assert.equal(after(excerpt).textContent, "HTTP 状态：503", where); }
    else { assert.ok(after(excerpt).textContent.startsWith("出口：") && !attention.textContent.includes("HTTP 状态"), where); }
    // Quota segment markers and flags.
    const cells = all(tagIs("td"), one(attrIs("data-quota-provider", "codex")));
    assert.ok(cells[cells.length - 1].textContent.endsWith("（不完整：" + item.start + "／" + item.end + "）［" + item.start + "、" +
      item.end + "］"), where + ": " + cells[cells.length - 1].textContent);
    // Worker outcome counts by outcome.
    assert.equal(described(name + "（" + name + "）", one(attrIs("data-panel", "meta"))).textContent, "3", where);
    clean(byId.main.textContent, where);
  }
''')

    def test_a_task_named_like_an_inherited_member_is_accepted_as_the_ledger_records(self):
        cases = []
        for name in ("constructor", "__proto__"):
            for accepted in (False, True):
                tasks, _ = observe.task_rows({"tasks": [{"id": "t1", "title": "Prepare"}, {"id": name, "title": "Named"}],
                                              "accepted": {name: {"attempt": 1}} if accepted else {}})
                self.assertEqual([task["accepted"] for task in tasks], [False, accepted])
                run_id = f"run_{len(cases)}"
                data = detail(run_id, "Ship it", dispatches=[dispatch(WORKER, task=name)])
                data["tasks"] = tasks
                cases.append({"run": run_id, "name": name, "accepted": accepted, "detail": data})
        self.run_browser({"cases": cases, "worker": WORKER}, r'''
  for (const item of D.cases) {
    navigate("#/runs/" + item.run);
    await respond("/api/runs/" + item.run, item.detail);
    const where = item.name + (item.accepted ? " accepted" : " pending");
    assert.equal(one(attrIs("data-task", item.name)).getAttribute("data-state"), item.accepted ? "accepted" : "pending", where);
    const call = one(attrIs("data-ui-key", "dispatch:" + D.worker));
    const chips = all(function (n) { return n.className === "chip" && n.textContent.startsWith("worker 报告完成"); }, call);
    assert.deepEqual(chips.map(function (n) { return n.textContent; }),
      [item.accepted ? "worker 报告完成" : "worker 报告完成（尚未接受）"], where);
  }
''')

    def test_pending_count_and_order_with_a_decision_a_rework_record_and_a_quota_wait(self):
        wait = {"dispatch_id": WORKER, "role": "worker", "window": "session", "resets_at": 1762650000,
                "until": 1762650300, "recorded_at": 1762640000, "limit_seconds": 3600, "sample": None}
        request = {"id": "req-7", "task_id": "t2", "kind": "scope", "question": "QUESTION-7",
                   "artifact": "/tmp/repo/.harness/request.json", "artifact_digest": "0" * 64}
        def summary(ledger):
            value = status_summary(ledger)
            return {"rework": rework_view(rejected_task()), **{
                key: value[key] for key in ("ledger_stage", "quota_wait", "pending_decisions") if key in value}}
        busy = summary({**sixth_attempt_ledger(), "quota_wait": wait, "decision_requests": [request]})
        quiet = summary({**sixth_attempt_ledger(), "quota_wait": wait})
        self.assertEqual((len(busy["pending_decisions"]), "pending_decisions" in quiet, busy["ledger_stage"]["step"]),
                         (1, False, "quota_wait"))
        data = {"run_busy": detail("run_busy", "Ship it", summary=busy), "run_quiet": detail("run_quiet", "Ship it",
                summary=quiet)}
        self.run_browser(data, r'''
  for (const [runId, pending] of [["run_busy", 1], ["run_quiet", 0]]) {
    navigate("#/runs/" + runId);
    await respond("/api/runs/" + runId, D[runId]);
    const order = byId.main.childNodes;
    const attention = all(attrIs("data-attention", "true"));
    assert.equal(attention.length, pending, runId);
    one(attrIs("data-pending-count", String(pending)));
    if (pending) {
      assert.equal(all(tagIs("h3"), attention[0]).length, 1, "the decision is the only attention item");
      assert.ok(visibleText(attention[0]).includes("req-7"));
      assert.equal(order.indexOf(attention[0]), 1);
    }
    const rework = one(attrIs("data-rework", "true"));
    assert.deepEqual([order.indexOf(rework), order.indexOf(one(attrIs("data-overview", "true")))], [1 + pending, 2 + pending],
      runId + ": the rework record directly precedes the overview");
    const closing = rework.childNodes[rework.childNodes.length - 1];
    assert.equal(closing.className, "hint", runId + ": a note closes the rework section");
    let holder = one(attrIs("data-quota-wait", "true"));
    while (holder.parentNode !== byId.main) { holder = holder.parentNode; }
    assert.equal(holder, order[0], runId + ": the wait is in the run header");
    assert.equal(one(attrIs("data-stage", "quota_wait")).getAttribute("data-stage-attempt"), "6");
  }
''')

    def test_stop_attention_item_and_meta(self):
        interrupted = detail("run_int", "Ship it", status="interrupted", stop=stop_value(
            "STOP-DETAIL-MARKER", kind="interrupted", reason="signal", title="运行被中断", exit_code=130,
            exits=["resume run_int", "abandon run_int"]))
        request_id = "proposal_" + "a" * 64
        waiting = detail("run_wait", "Ship it", status="awaiting_approval", stop=stop_value(
            None, kind="plan_approval", reason="initial_plan", title="计划等待明确批准", exit_code=0,
            exits=["status run_wait", f"resume run_wait --approve-plan {request_id}"]))
        waiting["summary"]["pending_plan"] = {
            "kind": "model", "request_id": request_id, "reason": "Draft rationale", "approved": False,
            "tasks": [{"id": "ready", "allowed_paths": ["src/**"]}],
        }
        damaged = detail("run_damaged", "Ship it", status="awaiting_approval", stop=waiting["summary"]["stop"])
        damaged["summary"]["pending_plan"] = {"error": "原件摘要不符"}
        damaged["unavailable"] = ["pending_plan", "scope_summary"]
        self.run_browser({"interrupted": interrupted, "waiting": waiting, "damaged": damaged}, r'''
  navigate("#/runs/run_int");
  await respond("/api/runs/run_int", D.interrupted);
  const attention = one(attrIs("data-attention", "true"));
  const shown = visibleText(attention);
  for (const expected of ["停止：运行被中断（interrupted/signal）", "STOP-DETAIL-MARKER", "resume run_int", "abandon run_int"]) {
    assert.ok(shown.includes(expected), "stop item shows: " + expected);
  }
  // One interrupt, one attention item: the typed stop replaces the generic interrupted notice.
  assert.equal(all(tagIs("h3"), attention).length, 1, "an interrupt is shown once");
  assert.ok(!shown.includes("运行已中断"), "no second, untyped interrupt item");
  assert.ok(byId.main.textContent.includes("停止类型"), "meta panel names the stop type");
  assert.ok(byId.main.textContent.includes("interrupted/signal"), "meta panel shows kind/reason");
  navigate("#/runs/run_wait");
  await respond("/api/runs/run_wait", D.waiting);
  const waitingText = visibleText(one(attrIs("data-attention", "true")));
  assert.ok(waitingText.includes("计划等待批准"), "the approval item stays");
  assert.ok(!waitingText.includes("停止："), "plan approval is not shown twice");
  for (const expected of ["Draft rationale", "src/**", "--approve-plan " + D.waiting.summary.pending_plan.request_id]) {
    assert.ok(waitingText.includes(expected), "approval shows: " + expected);
  }
  navigate("#/runs/run_damaged");
  await respond("/api/runs/run_damaged", D.damaged);
  const damagedText = visibleText(one(attrIs("data-attention", "true")));
  assert.ok(damagedText.includes("原件摘要不符"));
  assert.ok(damagedText.includes("计划等待批准"));
  assert.ok(!damagedText.includes("--approve-plan"));
''')

    def test_call_failure_stop_shows_its_facts_after_the_excerpt(self):
        def failure(run_id, reason, data, title="与供应商的连接失败"):
            value = stop_value("CLI-EXCERPT-MARKER", kind="provider_failure", reason=reason, title=title,
                               exit_code=3, exits=["resume " + run_id])
            value["data"] = {"role": "worker", "provider": "claude", **data}
            return detail(run_id, "Ship it", status="blocked", stop=value)
        transport = failure("run_net", "transport", {
            "api_error": "connection_failed", "terminal_reason": "api_error", "http_status_state": "null",
            "exit_confirmed": True, "attempt_charged": False})
        hidden = failure("run_odd", "invocation_failed", {
            "api_error": "brand_new_kind", "unrecognized_labels": ["api_error_type", "terminal_reason"],
            "http_status_state": "valid", "http_status": 503, "exit_confirmed": False, "attempt_charged": True},
            title="模型调用失败（CLI 报告错误）")
        # Facts could not be read again: the judged status and the ledger's count still show.
        judged = failure("run_old", "invocation_failed", {"http_status": 429, "attempt_charged": True},
                         title="模型调用失败（CLI 报告错误）")
        plain = failure("run_bare", "unknown", {}, title="模型调用失败（原因未识别）")
        self.run_browser({"transport": transport, "hidden": hidden, "judged": judged, "plain": plain}, r'''
  async function facts(runId, body) {
    navigate("#/runs/" + runId);
    await respond("/api/runs/" + runId, body);
    const attention = one(attrIs("data-attention", "true"));
    const shown = visibleText(attention);
    const excerpt = one(function (n) { return n.textContent === "CLI-EXCERPT-MARKER"; }, attention);
    const row = excerpt.parentNode.childNodes;
    const next = row[row.indexOf(excerpt) + 1];
    return {shown: shown, next: next ? next.textContent : ""};
  }
  let seen = await facts("run_net", D.transport);
  for (const part of ["api_error：connection_failed", "terminal_reason：api_error", "HTTP 状态：null",
                      "进程退出：已确认", "工作尝试：未计"]) {
    assert.ok(seen.next.includes(part), "the line after the excerpt shows " + part + ": " + seen.next);
  }
  assert.ok(!seen.next.includes("api_error_type"), "an absent label is not shown");
  seen = await facts("run_odd", D.hidden);
  for (const part of ["api_error：brand_new_kind", "api_error_type：未识别", "terminal_reason：未识别",
                      "HTTP 状态：503", "进程退出：未确认", "工作尝试：已计"]) {
    assert.ok(seen.next.includes(part), "shows " + part + ": " + seen.next);
  }
  seen = await facts("run_old", D.judged);
  assert.equal(seen.next, "HTTP 状态：429 · 工作尝试：已计");
  seen = await facts("run_bare", D.plain);
  assert.ok(seen.next.startsWith("出口："), "no facts line without facts: " + seen.next);
  for (const word of ["HTTP 状态", "进程退出", "工作尝试", "api_error"]) {
    assert.ok(!seen.shown.includes(word), "nothing of the facts line: " + word);
  }
''')

    def test_damaged_ledger_and_pending_grants_stay_prominent_with_diagnostics_reachable(self):
        damaged = detail("run_dmg", "unused")
        damaged.update(run=None, summary=None, tasks=[], dispatches=[], schema_version=None,
                       ledger_error="state.json 无法解析：JSONDecodeError: LEDGER-BROKEN",
                       events={"exists": True, "tail_bytes": 65536, "size": 10, "truncated": False,
                               "changed_while_reading": False, "records": [], "unparsed_tail": True,
                               "invalid_lines": 0, "last_time": None})
        grants = detail("run_cmd", "Needs grants", summary={
            "missing_command_requirements": {"t2": [{"cwd": "APP-DIR", "argv": ["make", "MISSING-ARGV"]}]},
            "continuation": {"state": "awaiting_requirements", "task_id": "t2", "continuation_id": "c-1",
                             "request": {"kind": "commands", "reason": "CONTINUATION-REASON"}}})
        data = {"damaged": damaged, "grants": grants}
        self.run_browser(data, r'''
  navigate("#/runs/run_dmg");
  await respond("/api/runs/run_dmg", D.damaged);
  const attention = one(attrIs("data-attention", "true"));
  assert.ok(visibleText(attention).includes("LEDGER-BROKEN"), "ledger error is visible without interaction");
  assert.equal(all(attrIs("role", "tabpanel")).filter(function (p) { return !p.hidden; }).length, 1);
  // Secondary diagnostics still render behind tabs and the file index stays reachable.
  fire(one(attrIs("data-tab", "files")), "click");
  await respond("/api/runs/run_dmg/files", {id: "run_dmg", sampled_at: 2000.0, truncated: false, limit: 2000,
    skipped: {symlink: 0, other: 0, excluded: 0, unaddressable: 0}, files: [{path: "state.json", size: 9, mtime: 1}],
    observed: D.damaged.observed});
  assert.ok(all(function (n) { return n.tagName === "a" && n.href === "#/runs/run_dmg/files/state.json"; }).length >= 1);
  navigate("#/runs/run_cmd");
  await respond("/api/runs/run_cmd", D.grants);
  const shown = visibleText(one(attrIs("data-attention", "true")));
  for (const expected of ["APP-DIR", "MISSING-ARGV", "CONTINUATION-REASON", "--reject-request"]) {
    assert.ok(shown.includes(expected), "visible without interaction: " + expected);
  }
''')

    def test_grant_hints_name_the_project_file_and_the_key_the_request_needs(self):
        commands = [{"cwd": "APP-DIR", "argv": ["make", "MISSING-ARGV"]}]

        def projected_grant(request=None):
            ledger = {"status": "running", "accepted": {}, "attempts": {"t2": 1}}
            if request is None:
                ledger["command_requirements"] = {"missing": {"t2": commands}}
            else:
                ledger.update(pending_continuation="c-1", continuation_history=[
                    {"id": "c-1", "task_id": "t2", "source": {"dispatch_id": WORKER}, "snapshot_digest": "0" * 64,
                     "request": request}])
            summary = status_summary(ledger)
            return detail("run_" + (request or {}).get("kind", "missing"), "Needs grants", summary={
                key: summary[key] for key in ("continuation", "missing_command_requirements") if key in summary})

        cases = [projected_grant(), projected_grant({"kind": "commands", "commands": commands, "minimum_timeout_seconds": 0,
                                                     "reason": "focused tests"}),
                 projected_grant({"kind": "budget", "commands": [], "minimum_timeout_seconds": 5400, "reason": "long build"}),
                 projected_grant({"kind": "constructor", "commands": [], "minimum_timeout_seconds": 0, "reason": "other"})]
        project, grant, timeout = ".harness/project.toml", "permissions.worker_commands", "runtime.agent_timeout_seconds"
        # Per case: identifiers the hint names and identifiers it must not name.
        expected = [([project, grant], [timeout]), ([project, grant], [timeout]), (["resume run_budget --limit agent_timeout_seconds=5400"], [project, grant, timeout]),
                    (["续作请求的类型或内容无法识别"], [project, grant, timeout, "--limit"])]
        self.run_browser({"cases": cases, "expected": expected}, r'''
  for (let i = 0; i < D.cases.length; i++) {
    const item = D.cases[i], names = D.expected[i][0], absent = D.expected[i][1];
    navigate("#/runs/" + item.id);
    await respond("/api/runs/" + item.id, item);
    // The plain hint of the single attention item, apart from the command line of its exit.
    const hint = one(function (n) { return n.className === "hint" && !n.childNodes.length; },
      one(attrIs("data-attention", "true"))).textContent;
    for (const name of names) { assert.ok(hint.includes(name), item.id + " names " + name + ": " + hint); }
    for (const name of absent) { assert.ok(!hint.includes(name), item.id + " does not name " + name + ": " + hint); }
  }
''')

    @staticmethod
    def continuation_detail(run_id, request=None, has_request=True):
        """A pending continuation as status_summary projects it from the ledger, without the request when asked."""
        row = {"id": "c-1", "task_id": "t2", "source": {"dispatch_id": WORKER}, "snapshot_digest": "0" * 64}
        if has_request:
            row["request"] = request
        summary = status_summary({"status": "running", "accepted": {}, "attempts": {"t2": 1},
                                  "pending_continuation": "c-1", "continuation_history": [row]})
        return detail(run_id, "Needs grants", summary={"continuation": summary["continuation"]})

    CONTINUATION_HINT = r'''
  async function hintOf(item) {
    navigate("#/runs/" + item.id);
    await respond("/api/runs/" + item.id, item);
    return one(function (n) { return n.className === "hint" && !n.childNodes.length; },
      one(attrIs("data-attention", "true"))).textContent;
  }
'''

    def test_current_task_constraints_show_in_the_detail_with_their_full_text_on_demand(self):
        current = "CURRENT-START " + "删去自拟的推送预检 " * 30 + "CURRENT-END"
        record = lambda letter, sequence, task, summary: {"id": "task-constraints_" + letter * 64, "sequence": sequence,
                                                          "task_id": task, "summary": summary}
        rows = [record("a", 1, "t1", "ACCEPTED-CONSTRAINT"), record("b", 2, "t2", "REPLACED-CONSTRAINT"),
                record("c", 3, "t3", "WITHDRAWN-CONSTRAINT"), record("d", 4, "t2", current), record("e", 5, "t3", None),
                "damaged", {"task_id": 7, "summary": "UNATTRIBUTED"}]
        ledger = {"status": "running", "accepted": {"t1": {}}, "attempts": {"t2": 1}, "task_constraints": rows}
        summary = status_summary(ledger)
        # Only an unaccepted task's last record, and only while it is not a withdrawal.
        self.assertEqual(summary["task_constraints"], {"t2": {"id": rows[3]["id"], "sequence": 4, "summary": current}})
        for damaged in ({}, "rows", None):
            self.assertNotIn("task_constraints", status_summary({**ledger, "task_constraints": damaged}))
        data = detail("run_tc", "Constrained", summary={"task_constraints": summary["task_constraints"]})
        self.run_browser({"detail": data, "current": current, "record": rows[3]["id"]}, r'''
  navigate("#/runs/run_tc");
  await respond("/api/runs/run_tc", D.detail);
  fire(one(attrIs("data-tab", "meta")), "click");
  const shown = visibleText(byId.main);
  assert.ok(shown.includes("CURRENT-START"), "the current constraint is visible: " + shown);
  assert.ok(!shown.includes("CURRENT-END"), "its excerpt stays bounded");
  for (const absent of ["ACCEPTED-CONSTRAINT", "REPLACED-CONSTRAINT", "WITHDRAWN-CONSTRAINT", "UNATTRIBUTED"]) {
    assert.ok(!byId.main.textContent.includes(absent), "not shown: " + absent);
  }
  assert.equal(all(function (n) { return n.title === D.record; }).length, 1, "the record ID is available in full");
  const full = one(function (n) { return n.tagName === "pre" && n.textContent === D.current; });
  assert.ok(!full.parentNode.open, "the full text starts behind a closed disclosure");
  toggle(full.parentNode, true);
  assert.ok(visibleText(byId.main).includes("CURRENT-END"), "the opened disclosure shows the full text");
''')

    def test_a_budget_request_without_valid_seconds_names_the_key_but_no_target(self):
        budget = {"kind": "budget", "commands": [], "reason": "long build"}
        values = {"null": None, "true": True, "false": False, "text": "5400", "object": {"seconds": 5400}, "list": [5400]}
        cases = [self.continuation_detail("run_missing", budget)]
        cases += [self.continuation_detail("run_" + name, {**budget, "minimum_timeout_seconds": value})
                  for name, value in values.items()]
        valid = self.continuation_detail("run_valid", {**budget, "minimum_timeout_seconds": 5400})
        self.run_browser({"cases": cases, "valid": valid}, self.CONTINUATION_HINT + r'''
  assert.ok((await hintOf(D.valid)).includes("5400"));
  const hints = [];
  for (const item of D.cases) { hints.push(await hintOf(item)); }
  for (let i = 0; i < hints.length; i++) {
    for (const name of ["minimum_timeout_seconds", "agent_timeout_seconds"]) {
      assert.ok(hints[i].includes(name), D.cases[i].id + " names " + name + ": " + hints[i]);
    }
    assert.ok(!hints[i].includes("permissions.worker_commands"), D.cases[i].id + ": " + hints[i]);
    // No value stands in for the seconds as a target, and no plain resume is promised.
    assert.ok(!/\d/.test(hints[i]), D.cases[i].id + ": " + hints[i]);
    assert.ok(!hints[i].includes("resume"), D.cases[i].id + ": " + hints[i]);
  }
''')

    def test_a_budget_target_is_offered_only_for_seconds_the_worker_request_contract_accepts(self):
        budget = {"kind": "budget", "commands": [], "reason": "long build"}
        maximum = contracts.WORK["properties"]["continuation_request"]["properties"]["minimum_timeout_seconds"]["maximum"]
        values = {"zero": 0, "negative": -1, "one": 1, "typical": 5400, "fraction": 5400.5, "maximum": maximum,
                  "above": maximum + 1}
        schema = contracts.envelope(contracts.WORK, "t2", WORKER)
        cases = []
        for name, seconds in values.items():
            request = {**budget, "minimum_timeout_seconds": seconds}
            result = {"task_id": "t2", "dispatch_id": WORKER, "status": "blocked", "blocker_kind": "continuation",
                      "summary": "needs time", "evidence": [], "blockers": ["needs time"], "proposed_memories": [],
                      "continuation_request": request}
            accepted = contracts.judge_work(result, schema, Path("/nonexistent/.harness")).state == "valid"
            cases.append({"item": self.continuation_detail("run_" + name, request), "seconds": seconds,
                          "accepted": accepted})
        # The samples straddle both bounds of the contract: a fraction, the maximum and one past it included.
        self.assertEqual([name for name, case in zip(values, cases) if case["accepted"]], ["one", "typical", "maximum"])
        self.run_browser({"cases": cases}, self.CONTINUATION_HINT + r'''
  for (const entry of D.cases) {
    const hint = await hintOf(entry.item), label = entry.item.id + ": " + hint;
    assert.ok(hint.includes("agent_timeout_seconds"), label);
    if (entry.accepted) {
      assert.ok(hint.includes("resume " + entry.item.id + " --limit agent_timeout_seconds=" + entry.seconds), label);
    } else {
      assert.ok(!hint.includes("resume") && !/\d/.test(hint), label);
    }
  }
''')

    def test_an_unrecognized_continuation_request_offers_diagnosis_without_a_grant_or_limit(self):
        cases = [self.continuation_detail("run_" + name, request) for name, request in {
            "scope": {"kind": "scope", "commands": [], "minimum_timeout_seconds": 0, "reason": "other"},
            "nokind": {"commands": [], "minimum_timeout_seconds": 0, "reason": "other"},
            "null": None, "text": "commands"}.items()]
        cases.append(self.continuation_detail("run_absent", has_request=False))
        self.run_browser({"cases": cases}, self.CONTINUATION_HINT + r'''
  for (const item of D.cases) {
    const hint = await hintOf(item);
    assert.ok(hint.includes("续作请求的类型或内容无法识别"), item.id + ": " + hint);
    for (const name of [".harness/project.toml", "permissions.worker_commands", "agent_timeout_seconds", "--limit", "resume"]) {
      assert.ok(!hint.includes(name), item.id + " offers no " + name + ": " + hint);
    }
  }
''')

    def test_ledger_and_quota_semantics_are_not_overstated(self):
        from test_quota_view import T, WEEK, claude, codex
        rows = [dispatch(WORKER, cost=0.25, provider="claude"),
                dispatch(REVIEWER, role="reviewer", provider="codex")]
        samples = [codex(T, [("primary", WEEK, 70, T + 90000)], (False, "41.25")),
                   claude(T + 1, [("weekly_all", 42, T + 90000), ("weekly_scoped", 100, T + 90000, "Model Y")]),
                   codex(T + 60, [("primary", WEEK, 73, T + 90000)], (False, "38.75")),
                   claude(T + 61, [("weekly_all", 47, T + 90000), ("weekly_scoped", 100, T + 90000, "Model Y")])]
        data = {"detail": detail("run_cost", "Cost goal", dispatches=rows, quota_view=quota_block(samples),
                                 events=[event(1995.0, "dispatch_finished", dispatch_id=REVIEWER)])}
        self.run_browser(data, r'''
  navigate("#/runs/run_cost");
  await respond("/api/runs/run_cost", D.detail);
  // A worker that completed its turn does not make the task accepted.
  assert.equal(one(attrIs("data-task", "t2")).getAttribute("data-state"), "current");
  assert.equal(one(attrIs("data-task", "t1")).getAttribute("data-state"), "accepted");
  const progress = one(attrIs("data-progress", "tasks"));
  assert.deepEqual([progress.value, progress.max], [1, 2]);
  // The quota lives in its tab, not in the default view; no money anywhere.
  assert.ok(!visibleText(byId.main).includes("运行期间账号额度的观测变化"));
  fire(one(attrIs("data-tab", "budget")), "click");
  const panel = visibleText(one(attrIs("data-panel", "budget")));
  assert.ok(!byId.main.textContent.includes("$"), "no currency anywhere");
  // Codex first, its credits balance change first in its card, as the decimal strings given.
  const cards = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-quota-provider"); });
  assert.deepEqual(cards.map(function (n) { return n.getAttribute("data-quota-provider"); }), ["codex", "claude"]);
  const credits = one(attrIs("data-credits", "codex"));
  assert.equal(cards[0].childNodes[1], credits, "credits lead the Codex card");
  assert.ok(credits.textContent.includes("38.75") && credits.textContent.includes("41.25 → 38.75"));
  one(attrIs("data-net-change", "-2.50"));
  assert.ok(credits.textContent.includes("-2.50"));
  // Latest observation, never "current"; percentage points per bucket, never summed.
  assert.ok(panel.includes("最近观测"));
  assert.ok(!panel.includes("当前"));
  assert.ok(panel.includes("42% → 47%（增加 5 个百分点）"));
  assert.ok(panel.includes("weekly_scoped（Model Y）"), "an unrelated model's full window is its own row");
  for (const word of ["合计", "总计", "total"]) { assert.ok(!panel.includes(word), word); }
  for (const note of D.detail.quota.notes) { assert.ok(panel.includes(note), note); }
  // Invocation classes stay; the CLI's nominal cost is not summed.
  assert.ok(one(attrIs("data-provider", "claude")).textContent.includes("已调用 1"));
''')

    def test_quota_empty_states_and_unknown_changes(self):
        from test_quota_view import T, claude, codex
        unknown = quota_block([codex(T, credits=(False, "5.00")), codex(T + 10, credits=(False, "4.00"))])
        unknown["providers"]["codex"]["credits"]["codex"]["runs"][0]["net_change"] = None   # a trapped difference
        cases = {
            "none": quota_block(),
            "codex_only": quota_block([codex(T, [("primary", 300, 10, T + 600)])]),
            "all_unavailable": quota_block([codex(T, available=False, reason="timeout"),
                                            codex(T + 1, available=False, reason="timeout"),
                                            codex(T + 2, available=False, reason="exited"),
                                            claude(T + 3, [("session", 5, T + 600)])], damaged=2, omitted=3,
                                           truncated=True),
            "unknown": unknown,
        }
        data = {name: detail("run_" + name.replace("_", ""), "Quota", quota_view=value) for name, value in cases.items()}
        self.run_browser(data, r'''
  async function panelOf(name) {
    const id = "run_" + name.replace(/_/g, "");
    navigate("#/runs/" + id);
    await respond("/api/runs/" + id, D[name]);
    fire(one(attrIs("data-tab", "budget")), "click");
    return one(attrIs("data-quota", "panel"));
  }
  let section = await panelOf("none");
  assert.ok(visibleText(section).includes("没有额度样本"));
  section = await panelOf("codex_only");
  assert.ok(visibleText(one(attrIs("data-quota-provider", "claude"))).includes("没有样本"));
  assert.ok(visibleText(one(attrIs("data-quota-provider", "codex"))).includes("10%（只有一个观测）"));
  // No available sample reported credits: the card says so instead of leaving it blank.
  assert.equal(visibleText(one(attrIs("data-credits", "unreported"))), "credits：余额未报告");
  section = await panelOf("all_unavailable");
  const text = visibleText(section);
  assert.ok(text.includes("全部 3 个样本不可用：timeout×2、exited×1"));
  assert.ok(text.includes("2 个样本损坏或超大，已跳过") && text.includes("较早的 3 个样本未读取"));
  assert.ok(text.includes("较早样本未读取"), "the first segment's start is incomplete");
  section = await panelOf("unknown");
  const change = one(attrIs("data-net-change", "unknown"));
  assert.equal(one(attrIs("data-balance", "net"), change).textContent, "变化未知", "unknown is never shown as zero");
  assert.equal(all(attrIs("data-credits", "unreported")).length, 0, "credits were reported here");
''')

    def test_high_precision_balances_are_shown_verbatim_element_by_element(self):
        from test_quota_view import T, codex
        small = "0.123456789012345678901234567891"                                  # 30 decimals
        negative = "-999999999999999999999999999999.999999999999999999999999999999"  # 30 + 30 digits, other sign
        large = "123456789012345678901234567890.000000000000000000000000000001"
        view = quota_block([codex(T, credits=(False, small)), codex(T + 10, credits=(False, negative)),
                            codex(T + 20, credits=(True, "5")), codex(T + 30, credits=(False, large))])
        runs = view["providers"]["codex"]["credits"]["codex"]["runs"]
        expected = {"latest": large, "first": small, "last": negative, "net": runs[0]["net_change"], "single": large}
        self.assertEqual(expected["net"], "-1000000000000000000000000000000.123456789012345678901234567890")
        self.assertEqual([(run["observations"], run["net_change"]) for run in runs], [(2, expected["net"]), (1, None)])
        data = {"detail": detail("run_precise", "Precise", quota_view=view), "expected": expected}
        self.run_browser(data, r'''
  navigate("#/runs/run_precise");
  await respond("/api/runs/run_precise", D.detail);
  fire(one(attrIs("data-tab", "budget")), "click");
  const credits = one(attrIs("data-credits", "codex"));
  // Each value is compared verbatim in its own element, never searched for in the card's text.
  assert.equal(one(attrIs("data-balance", "latest"), credits).textContent, D.expected.latest);
  const rows = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-net-change") !== null; },
                   credits);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].getAttribute("data-net-change"), D.expected.net);
  assert.equal(one(attrIs("data-balance", "net"), rows[0]).textContent, D.expected.net);
  assert.equal(one(attrIs("data-balance", "first"), rows[0]).textContent, D.expected.first);
  assert.equal(one(attrIs("data-balance", "last"), rows[0]).textContent, D.expected.last);
  // A run of one observation shows that balance and no change.
  assert.equal(rows[1].getAttribute("data-net-change"), "unknown");
  assert.equal(one(attrIs("data-balance", "first"), rows[1]).textContent, D.expected.single);
  assert.equal(all(attrIs("data-balance", "net"), rows[1]).length, 0);
  assert.ok(visibleText(rows[1]).startsWith("运行期间只有一个余额观测："));
''')

    def test_balances_stay_text_in_the_page_script(self):
        # The quota part of the page never turns a balance or a change into a number.
        start = APP_JS.index("var QUOTA_START")
        script = APP_JS[start:APP_JS.index("function budgetPanel")]
        for conversion in ("Number(", "parseFloat(", "parseInt(", "+run.", "+latest.", "toFixed("):
            self.assertNotIn(conversion, script)
        # A supplement only: the element-by-element test above is what catches any conversion.
        self.assertIsNone(re.search(r"(Number|parseFloat|parseInt)\s*\(|(balance|first|last|net_change)\s*[-*/]", script))

    def test_budget_panel_shows_effective_counts_and_scoped_damage(self):
        current = detail("run_new", "Current")
        budget = current["summary"]["budgets"]
        damaged = detail("run_partial", "Partial", summary={"budgets": {
            **budget, "tasks": {**budget["tasks"], "t1": {"unavailable": "bad attempt"}},
            "final_rejections": {"unavailable": "bad final"},
            "worker_invocations": {"unavailable": "bad attempt"}}})
        unavailable = detail("run_bad", "Bad", summary={"budgets": {"unavailable": "bad raise"}})
        self.run_browser({"current": current, "damaged": damaged, "unavailable": unavailable}, r'''
  async function budgetPanel(item) {
    navigate("#/runs/" + item.id);
    await respond("/api/runs/" + item.id, item);
    fire(one(attrIs("data-tab", "budget")), "click");
    return one(attrIs("data-panel", "budget"));
  }
  const panel = await budgetPanel(D.current);
  const taskTable = one(attrIs("data-scroll-key", "table:budget-tasks"), panel);
  const rows = all(tagIs("tr"), taskTable).slice(1);
  assert.deepEqual(rows.map(row => all(tagIs("td"), row).map(visibleText)), [
    ["t1", "已接受", "1 / 4", "4", "0", "3", "0", "0"],
    ["t2", "未接受", "2 / 6", "4", "2", "4", "1", "1"]
  ]);
  const final = one(attrIs("aria-label", "整体否决 4 / 3"), panel);
  assert.deepEqual([final.value, final.max], [3, 3]);
  assert.equal(one(attrIs("aria-label", "模型派发 5 / 40"), panel).value, 5);
  const values = all(tagIs("dt"), panel).map((term, i) => [visibleText(term), visibleText(all(tagIs("dd"), panel)[i])]);
  const byName = Object.fromEntries(values);
  assert.equal(byName["提高次数"], "1");
  assert.equal(byName["worker 调用总数"], "4");
  assert.equal(byName.context_chars, "120000 → 240000");
  const partial = await budgetPanel(D.damaged);
  assert.ok(visibleText(partial).includes("预算不可用：bad attempt"));
  assert.ok(visibleText(partial).includes("预算不可用：bad final"));
  assert.equal(one(attrIs("aria-label", "模型派发 5 / 40"), partial).value, 5);
  assert.ok(visibleText(await budgetPanel(D.unavailable)).includes("预算不可用：bad raise"));
''')

    def test_other_ledger_versions_are_listed_by_path_and_refused_in_detail(self):
        unsupported = [{"path": "runs/run_old", "schema_version": 18,
                        "reason": f"台账版本 18 不支持（当前版本 {RUN_SCHEMA_VERSION}）"}]
        data = {"list": {"sampled_at": 2000.0, "runs": [], "skipped": [], "incomplete": [], "unsupported": unsupported},
                "refusal": {"error": unsupported[0]["reason"], "status": 409}}
        self.run_browser(data, r'''
  await respond("/api/runs", D.list);
  const box = one(attrIs("data-ui-key", "list:diagnostics"));
  assert.ok(visibleText(box).includes("不支持的台账版本 1 个"));
  toggle(box, true);
  const shown = visibleText(byId.main);
  assert.ok(shown.includes("runs/run_old：" + D.list.unsupported[0].reason));
  assert.ok(!all(function (n) { return n.tagName === "a" && (n.href || "").includes("run_old"); }).length,
            "an unsupported run is not linked to a detail view");
  navigate("#/runs/run_old");
  await respond("/api/runs/run_old", D.refusal, false, 409);
  const refused = visibleText(byId.main);
  assert.ok(refused.includes("HTTP 409：" + D.refusal.error));
  assert.ok(refused.includes("当前版本不解释该 run 的台账"));
  assert.ok(!refused.includes("可稍后点击刷新重试"));
''')

    def test_dispatch_event_meanings_review_batches_and_lower_bound_are_projected(self):
        tasks = {"t2": task_record([
            attempt_row(1, reviews=[batch(1, 1, True), batch(1, 2)], snapshot_digest="a" * 64),
            attempt_row(2, "invalidated", reviews=[batch(2, approved=None, usable=False, status="invalidated")],
                        snapshot_digest="b" * 64)], [finding_row("OLD-001", review_dispatch_id=review_id(1, 2))])}
        remaining = {"lower_bound": 2, "tasks": {"t2": 1}, "final_review": 1,
                     "message": "如果之后全部一次通过，至少还需 2 次模型调用（下界：BOUND-TEXT）"}
        records = [event(1990.0, "dispatch_prepared", dispatch_id=WORKER),
                   event(1991.0, "dispatch_prepared", dispatch_id=LATER),
                   event(1992.0, "dispatch_finished", dispatch_id=LATER, invoked=False),
                   event(1993.0, "dispatch_started", dispatch_id=REVIEWER, invoked=True),
                   event(1994.0, "dispatch_finished", dispatch_id=REVIEWER, invoked=True)]
        data = {"detail": detail("run_obs", "Observe", dispatches=[dispatch(WORKER)], events=records,
                                 summary={"rework": rework_view(tasks), "remaining_model_calls": remaining}),
                "reviews": [review_id(1), review_id(1, 2), review_id(2)]}
        self.run_browser(data, r'''
  navigate("#/runs/run_obs");
  await respond("/api/runs/run_obs", D.detail);
  fire(one(attrIs("data-tab", "events")), "click");
  const shown = visibleText(byId.main);
  for (const label of ["准备派发", "派发结束（未调用）", "开始调用", "调用结束"]) {
    assert.ok(shown.includes(label), "event label shown: " + label);
  }
  fire(one(attrIs("data-tab", "budget")), "click");
  const bound = one(attrIs("data-remaining-calls", "2"));
  assert.ok(visibleText(bound).includes("BOUND-TEXT"));
  fire(one(attrIs("data-tab", "meta")), "click");
  const meta = visibleText(byId.main);
  for (const expected of D.reviews.concat(["invalidated", "b".repeat(64)])) {
    assert.ok(meta.includes(expected), "review batch shown: " + expected);
  }
''')

    def test_rework_record_lists_unaccepted_tasks_with_a_rejection_until_the_run_ends(self):
        # t2 rejected, t5 without a review record and t6 invalidated, each in its second attempt now; t3 rejected once
        # but accepted; t4 never rejected. The whole run's attempt left a rejection behind when its candidate changed.
        tasks = {"t2": task_record([attempt_row(1, reviews=[batch(1, 1, True), batch(1, 2)]), attempt_row(2, "reviewing")],
                                   [finding_row("F-2", review_dispatch_id=review_id(1, 2))]),
                 "t3": task_record([attempt_row(1), attempt_row(2, "approved")], accepted=True),
                 "t4": task_record([attempt_row(1, "approval_not_accepted"), attempt_row(2, "verifying", reviews=[])]),
                 "t5": task_record([attempt_row(1, "no_review", reviews=[], termination_reason="cancelled"),
                                    attempt_row(2, "approved")]),
                 "t6": task_record([attempt_row(1, "invalidated", reviews=[batch(1, approved=None, usable=False,
                                                                                   status="invalidated")]),
                                    attempt_row(2, "running", reviews=[])])}
        final = final_record([final_row(1, "verification_failed", reviews=[]), final_row(2, "left_rejected")])
        rework = rework_view(tasks, final)
        calm = rework_view({"t4": tasks["t4"]}, final_record([final_row(1, "verification_failed", reviews=[]),
                                                              final_row(2, "approved")]))
        stop = stop_value("STOP", kind="budget", reason="task_attempts", exit_code=3)
        data = {"runs": {status: detail("run_" + status, "Ship it", status=status, stop=stop if status == "blocked" else None,
                                        summary={"rework": rework}) for status in ("blocked", "running", "completed", "abandoned")},
                "calm": detail("run_calm", "Ship it", summary={"rework": calm}),
                "batches": [[task, row["attempt"], item["batch"], item["review_dispatch_id"]] for task, record in tasks.items()
                            for row in record["attempts"] for item in row["reviews"]]}
        self.run_browser(data, r'''
  function items() {
    return all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-item") !== null; })
      .map(function (n) { return n.getAttribute("data-rework-item"); });
  }
  for (const status of Object.keys(D.runs)) {
    navigate("#/runs/run_" + status);
    await respond("/api/runs/run_" + status, D.runs[status]);
    const ended = status === "completed" || status === "abandoned";
    assert.deepEqual(items(), ended ? [] : ["task:t2", "task:t5", "task:t6", "final"], status);
    assert.equal(all(attrIs("data-rework", "true")).length, ended ? 0 : 1, status);
    if (!ended) {
      const task = one(attrIs("data-rework-item", "task:t5"));
      const taskTable = one(attrIs("data-scroll-key", "table:rework-task:t5"), task);
      const attemptCells = all(tagIs("tr"), taskTable).slice(1).map(row => visibleText(row.childNodes[0]));
      assert.deepEqual(attemptCells, ["1 · 这次调用期间 Harness 被中断（已计一次）", "2"]);
      const final = one(attrIs("data-rework-item", "final"));
      assert.equal(visibleText(one(tagIs("h3"), final)), "整体否决 已用 1 / 上限 3（剩余 2）");
    }
    // Every batch of every task, accepted ones included, whether or not the run has ended.
    fire(one(attrIs("data-tab", "meta")), "click");
    const table = one(attrIs("data-scroll-key", "table:review-batches"));
    const rows = all(tagIs("tr"), table).slice(1).map(function (row) { return row.childNodes.map(function (cell) {
      return cell.textContent; }); });
    assert.deepEqual(rows.map(function (cells) { return [cells[0], Number(cells[1]), Number(cells[2]), cells[5]]; }), D.batches, status);
    // The first batch of t2's first attempt approved and raised nothing; its second raised F-2.
    assert.deepEqual(rows.slice(0, 2).map(function (cells) { return cells[7]; }), ["0", "1"], status);
    assert.deepEqual(all(attrIs("data-approved", "null"), table).length, 1, status);
    assert.ok(rows.some(function (cells) { return cells[3].includes("invalidated") && cells[4] === "不可用"; }), status);
  }
  navigate("#/runs/run_calm");
  await respond("/api/runs/run_calm", D.calm);
  assert.equal(all(attrIs("data-rework", "true")).length, 0, "no rejection: no rework section");
''')

    def test_globally_unavailable_rework_shows_the_diagnostic_on_run_details(self):
        problem = "config_snapshot：<runtime.max_attempts>"
        data = {"detail": detail("run_damage", "Ship it", status="completed",
                                 summary={"rework": {**rework_view({}), "unavailable": problem}}),
                "problem": problem}
        self.run_browser(data, r'''
  navigate("#/runs/run_damage");
  await respond("/api/runs/run_damage", D.detail);
  const message = one(attrIs("data-rework", "true"));
  assert.equal(visibleText(message), "返工记录不可用：" + D.problem);
  assert.equal(all(tagIs("runtime.max_attempts")).length, 0);
''')

    def test_size_line_compares_first_and_latest_on_one_base_and_marks_a_changed_base(self):
        other = "b" * 40
        rows = [attempt_row(1, sized=size(10)), attempt_row(2, "no_review", reviews=[]),
                attempt_row(3, sized=size(30, 2), changed=change(1, 20, 2)),
                attempt_row(4, sized=size(5, base=other)),
                attempt_row(5, sized=size(8, base=other, binary=1), changed=change(4, 3)),
                attempt_row(6, sized=size(12, base=other), changed=change(5, 4))]
        tasks = {"t2": task_record(rows), "t3": task_record([attempt_row(1), attempt_row(2)]),
                 "t4": task_record([attempt_row(1, sized=size(7, 1))])}
        data = {"detail": detail("run_size", "Ship it", summary={"rework": rework_view(tasks)}), "sizes": {
            str(row["attempt"]): row["size"] for row in rows}}
        self.run_browser(data, r'''
  navigate("#/runs/run_size");
  await respond("/api/runs/run_size", D.detail);
  function sizes(task) { return one(attrIs("data-rework-sizes", "true"), one(attrIs("data-rework-item", "task:" + task))); }
  function text(size) { return "+" + size.added_lines + "/−" + size.deleted_lines; }
  // The latest candidate against the earliest on its own base, which changed after attempt 3.
  const head = one(attrIs("data-size-first", "4"), sizes("t2"));
  assert.equal(head.getAttribute("data-size-latest"), "6");
  const shown = visibleText(head);
  assert.ok(shown.indexOf(text(D.sizes["4"])) >= 0 && shown.indexOf(text(D.sizes["4"])) < shown.indexOf(text(D.sizes["6"])), shown);
  assert.ok(!shown.includes(text(D.sizes["1"])), "a candidate on another base is not compared: " + shown);
  // The latest five attempts, one by one.
  const recent = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-size-attempt") !== null; }, sizes("t2"));
  assert.deepEqual(recent.map(function (n) { return n.getAttribute("data-size-attempt"); }), ["2", "3", "4", "5", "6"]);
  assert.deepEqual(recent.filter(function (n) { return n.getAttribute("data-base-changed") === "true"; }).map(function (n) {
    return n.getAttribute("data-size-attempt"); }), ["4"]);
  assert.ok(visibleText(recent[0]).includes("无候选测量") && !visibleText(recent[0]).includes("+"),
    "attempt 2 is marked as having no measurement: " + visibleText(recent[0]));
  assert.ok(visibleText(recent[3]).includes(text(D.sizes["5"]) + "（") && visibleText(recent[3]).includes("1"), visibleText(recent[3]));
  for (const n of [1, 2, 4]) { assert.ok(!visibleText(recent[n]).includes("（另有"), visibleText(recent[n])); }
  // The table shows the same facts per attempt.
  const table = one(attrIs("data-scroll-key", "table:rework-task:t2"));
  const cells = {};
  all(tagIs("tr"), table).slice(1).forEach(function (row) { cells[row.childNodes[0].textContent] = row.childNodes.map(function (c) { return c.textContent; }); });
  assert.ok(cells["3"][1].startsWith(text(D.sizes["3"])) && cells["3"][2].includes("1") && cells["3"][2].includes("+20"), cells["3"].join("|"));
  assert.equal(cells["4"][2], visibleText(recent[2]).split("（")[1].replace("）", ""), "the table marks the changed base too");
  assert.equal(cells["1"][2], "—");
  // No measurement at all; one measured attempt is compared with nothing.
  assert.equal(all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-size-first") !== null; }, sizes("t3")).length, 0);
  const single = one(attrIs("data-size-first", "1"), sizes("t4"));
  assert.equal(single.getAttribute("data-size-latest"), "1");
  assert.ok(!visibleText(single).includes("→"), visibleText(single));
''')

    def test_the_latest_five_attempts_are_listed_whether_or_not_they_were_measured(self):
        # t2's candidates all failed verification, so none was measured; only some of t3's were.
        unmeasured = [attempt_row(n, "no_review", reviews=[]) for n in range(1, 7)]
        mixed = [attempt_row(1, "no_review", reviews=[]), attempt_row(2, sized=size(20, 1)),
                 attempt_row(3, "no_review", reviews=[]), attempt_row(4, "no_review", reviews=[]),
                 attempt_row(5, sized=size(50, 2), changed=change(2, 30, 1)), attempt_row(6, "no_review", reviews=[]),
                 attempt_row(7, sized=size(70, 3), changed=change(5, 20, 1))]
        tasks = {"t2": task_record(unmeasured, limit=10), "t3": task_record(mixed, limit=10)}
        data = {"detail": detail("run_unmeasured", "Ship it", summary={"rework": rework_view(tasks)}), "tasks": tasks}
        self.run_browser(data, r'''
  navigate("#/runs/run_unmeasured");
  await respond("/api/runs/run_unmeasured", D.detail);
  function marked(name) { return function (n) { return typeof n.getAttribute === "function" && n.getAttribute(name) !== null; }; }
  for (const task of ["t2", "t3"]) {
    const sizes = one(attrIs("data-rework-sizes", "true"), one(attrIs("data-rework-item", "task:" + task)));
    const rows = D.tasks[task].attempts.slice(-5), shown = all(marked("data-size-attempt"), sizes);
    assert.deepEqual(shown.map(function (n) { return [n.getAttribute("data-size-attempt"), n.getAttribute("data-size-measured")]; }),
      rows.map(function (row) { return [String(row.attempt), String(row.size !== null)]; }), task);
    shown.forEach(function (n, index) {
      const size = rows[index].size, text = visibleText(n);
      // A measured attempt gives its lines; an unmeasured one is marked so on the page, with no lines.
      assert.ok(size ? text.includes("+" + size.added_lines + "/−" + size.deleted_lines)
        : text.includes("无候选测量") && !text.includes("+"), task + ": " + text);
    });
    assert.equal(all(marked("data-base-changed"), sizes).length, 0, task);
  }
  // Nothing measured, nothing compared; t3's first and latest measurement on the one base.
  assert.equal(all(marked("data-size-first"), one(attrIs("data-rework-item", "task:t2"))).length, 0);
  const head = one(attrIs("data-size-first", "2"), one(attrIs("data-rework-item", "task:t3")));
  assert.equal(head.getAttribute("data-size-latest"), "7");
''')

    def test_the_owners_choice_on_a_review_conflict_is_noted_in_its_attempt_row(self):
        # t2: rejected first; the owner returned the second attempt's approval with a reason and accepted the third's,
        # which awaits acceptance. t3's one concluded attempt is the owner's return. t4's approval the owner accepted
        # was voided by a candidate change before its commit. The whole run: the owner returned the first attempt's
        # approval with a reason and accepted the second's.
        markup = '<b onclick=x()>bold</b>&nbsp;'
        returned = {"conflict_id": "conflict_" + "d" * 64, "reason": "R" + markup}
        tasks = {"t2": task_record([attempt_row(1), attempt_row(2, "rejected_by_operator",
                                                                operator_choice=owner_choice("reject", 2, **returned)),
                                    attempt_row(3, "approved", operator_choice=owner_choice("accept", 3))]),
                 "t3": task_record([attempt_row(1, "rejected_by_operator",
                                                operator_choice=owner_choice("reject", 1, artifact="/tmp/C" + markup, **returned)),
                                    attempt_row(2, "reviewing", reviews=[])]),
                 "t4": task_record([attempt_row(1, "invalidated", operator_choice=owner_choice("accept", 1))])}
        final = final_record([final_row(1, operator_choice=owner_choice("reject", 1, **returned)),
                              final_row(2, "approved", operator_choice=owner_choice("accept", 2))])
        keys = ("task:t2", "task:t3", "task:t4")
        data = {"detail": detail("run_choice", "Ship it", summary={"rework": rework_view(tasks, final)}),
                "rows": {**{key: tasks[key[5:]]["attempts"] for key in keys}, "final": final["attempts"]},
                "tables": {**{key: "table:rework-" + key for key in keys}, "final": "table:rework-final"}}
        self.run_browser(data, r'''
  navigate("#/runs/run_choice");
  await respond("/api/runs/run_choice", D.detail);
  // t3 is listed for the owner's return alone, t4 for its approval voided after the owner accepted it.
  assert.deepEqual(all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-item") !== null; })
    .map(function (n) { return n.getAttribute("data-rework-item"); }), Object.keys(D.rows));
  const shown = {};
  for (const key of Object.keys(D.rows)) {
    const rows = all(tagIs("tr"), one(attrIs("data-scroll-key", D.tables[key]), one(attrIs("data-rework-item", key)))).slice(1);
    assert.equal(rows.length, D.rows[key].length, key);
    rows.forEach(function (tr, index) {
      const row = D.rows[key][index], chosen = row.operator_choice;
      one(attrIs("data-outcome", row.outcome), tr);
      const notes = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-operator-choice") !== null; }, tr);
      assert.deepEqual(notes.map(function (n) { return n.getAttribute("data-operator-choice"); }), chosen ? [chosen.choice] : [], key + " " + row.attempt);
      if (!chosen) { return; }
      // The choice file by its path, and a rejection's reason in either scope, as text.
      one(function (n) { return n.className === "mono" && n.textContent === chosen.artifact; }, notes[0]);
      const text = visibleText(notes[0]);
      assert.equal(text.includes(chosen.reason), chosen.choice === "reject", key + ": " + text);
      shown[key + ":" + row.attempt] = text.replace(chosen.artifact, "");
    });
  }
  assert.notEqual(shown["task:t2:2"], shown["task:t2:3"], "a return and an acceptance are told apart");
  assert.equal(shown["task:t2:2"], shown["task:t3:1"]);
  assert.equal(shown["task:t4:1"], shown["task:t2:3"], "an acceptance is noted as one whatever its attempt concluded");
  assert.equal(all(tagIs("b")).length, 0, "no value is parsed as markup");
''')

    def test_open_findings_follow_their_open_streak_with_sources_and_the_pending_attempt_noted(self):
        long = "The gate refuses a push once the remote moved " + "and then " * 40 + "MESSAGE-END-MARKER"
        judged = [{"attempt": n, "written": "open", "counted": True} for n in (2, 3, 4, 5)]
        findings = [finding_row("low", 1, 0, streak=1, since=4, unobserved=1, latest=latest(4)),
                    finding_row("high", 1, 1, streak=4, since=2, reopened=1, judgments=judged, message=long,
                                latest=latest(5, ["evidence one", "evidence two"])),
                    finding_row("fixed", 1, 2, status="resolved", latest=latest(3, written="resolved")),
                    finding_row("mid", 2, 0, streak=2, since=3, unobserved=1),
                    finding_row("tie", 3, 0, streak=2, since=4, unobserved=0, judgments=judged[2:])]
        rows = [attempt_row(n, unobserved=0) for n in (1, 2, 3, 4)] + [
            attempt_row(5, "reviewing", reviews=[batch(5, 1, True)], unobserved=2)]
        data = {"detail": detail("run_open", "Ship it", summary={"rework": rework_view({"t2": task_record(rows, findings)})}),
                "findings": {row["label"]: row for row in findings}}
        self.run_browser(data, r'''
  navigate("#/runs/run_open");
  await respond("/api/runs/run_open", D.detail);
  const item = one(attrIs("data-rework-item", "task:t2"));
  const box = one(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-open") !== null; }, item);
  assert.equal(box.getAttribute("data-rework-open"), "4");
  const shown = all(tagIs("li"), box);
  function identity(row) { return row.review_dispatch_id + "#" + row.finding_index; }
  assert.deepEqual(shown.map(function (n) { return n.getAttribute("data-finding"); }),
    ["high", "mid", "tie", "low"].map(function (label) { return identity(D.findings[label]); }), "by open streak, then as raised");
  const high = shown[0], row = D.findings.high;
  one(function (n) { return n.className === "mono" && n.textContent === "high"; }, high);
  assert.equal(high.getAttribute("data-open-streak"), "4");
  const text = visibleText(high);
  assert.ok(text.includes("The gate refuses a push") && !text.includes("MESSAGE-END-MARKER"), "an excerpt: " + text);
  assert.equal(all(tagIs("pre"), item).length + all(tagIs("details"), box).length, 0, "the page never unfolds the full text");
  // Every excerpt with its source: the review original and the dispatch that raised it, the one that judged it last.
  one(function (n) { return n.className === "mono" && n.textContent === row.artifact; }, high);
  one(function (n) { return n.title === row.review_dispatch_id; }, high);
  one(function (n) { return n.title === row.latest.review_dispatch_id; }, high);
  assert.ok(text.includes("evidence one") && text.includes("evidence two") && text.includes(row.basis.kind) && text.includes(row.basis.ref), text);
  for (const value of [row.raised_attempt, row.open_streak, row.open_streak_since_attempt, row.reopened, row.latest.attempt]) {
    assert.ok(text.includes(String(value)), value + " in " + text);
  }
  // Attempt 5 is still in review per the ledger: where it counts among a finding's unjudged candidates, that is noted.
  assert.deepEqual(shown.map(function (n) { return n.getAttribute("data-unobserved-pending"); }), [null, "5", null, "5"]);
  const inStage = all(attrIs("data-pending", "true"), item);
  assert.equal(inStage.length, 1);
  assert.equal(inStage[0].getAttribute("data-unobserved"), "2");
  assert.ok(!visibleText(item).includes("fixed"), "a resolved finding is not listed");
''')

    def test_the_latest_evidence_names_the_original_of_the_review_that_judged_it(self):
        # Raised by the first attempt's review and judged open last by the third's: two originals, each beside its excerpt.
        row = finding_row("gate", 1, streak=2, since=2, latest=latest(3, ["LATEST-EVIDENCE"]),
                          judgments=[{"attempt": n, "written": "open", "counted": True} for n in (2, 3)])
        rows = [attempt_row(n) for n in (1, 2, 3)]
        data = {"detail": detail("run_sources", "Ship it", summary={"rework": rework_view({"t2": task_record(rows, [row])})}),
                "row": row, "judged": f"dispatches/{row['latest']['review_dispatch_id']}/returned-result.json"}
        self.run_browser(data, r'''
  navigate("#/runs/run_sources");
  await respond("/api/runs/run_sources", D.detail);
  const item = one(attrIs("data-finding", D.row.review_dispatch_id + "#" + D.row.finding_index));
  // The line holding a source path, which also names the review dispatch that wrote that original.
  function source(path, dispatch) {
    const holder = one(function (n) { return n.className === "mono" && n.textContent === path; }, item).parentNode;
    one(function (n) { return n.title === dispatch; }, holder);
    return holder;
  }
  const raised = source(D.row.artifact, D.row.review_dispatch_id);
  const judged = source(D.judged, D.row.latest.review_dispatch_id);
  assert.notEqual(raised, judged);
  assert.ok(!D.judged.includes(D.row.review_dispatch_id) && !D.row.artifact.includes(D.row.latest.review_dispatch_id));
  assert.ok(visibleText(judged).includes("LATEST-EVIDENCE") && !visibleText(raised).includes("LATEST-EVIDENCE"), visibleText(judged));
''')

    def test_attempt_table_shows_the_latest_ten_rows_and_the_rest_on_demand(self):
        rows = [attempt_row(n, sized=size(n), decided=decision(n) if n > 1 else None, exempt=n == 2) for n in range(1, 14)]
        data = {"detail": detail("run_many", "Ship it", summary={"rework": rework_view({
            "t2": task_record(rows, used=12, limit=30)})}), "rows": rows}
        self.run_browser(data, r'''
  navigate("#/runs/run_many");
  await respond("/api/runs/run_many", D.detail);
  const item = one(attrIs("data-rework-item", "task:t2"));
  assert.deepEqual(visibleText(one(tagIs("h3"), item)).match(/\d+/g), ["2", "12", "30", "18"], "task, used, limit, remaining");
  function attempts(key) {
    return all(tagIs("tr"), one(attrIs("data-scroll-key", "table:" + key), item)).slice(1).map(function (row) {
      return row.childNodes[0].textContent; });
  }
  assert.deepEqual(attempts("rework-task:t2"), ["4", "5", "6", "7", "8", "9", "10", "11", "12", "13"]);
  const earlier = one(attrIs("data-ui-key", "rework-task:t2:earlier"), item);
  assert.equal(earlier.tagName, "details");
  assert.ok(!earlier.open);
  assert.deepEqual(attempts("rework-task:t2:earlier"), ["1", "2（豁免）", "3"]);
  assert.ok(!visibleText(item).includes("2（豁免）"), "the earlier rows are behind the disclosure");
  toggle(earlier, true);
  assert.ok(visibleText(item).includes("2（豁免）"));
  // The commander's decision: its action, an excerpt of its reason and the decide dispatch.
  const last = D.rows[12].decision;
  const row = all(tagIs("tr"), one(attrIs("data-scroll-key", "table:rework-task:t2"), item)).at(-1);
  one(function (n) { return n.title === last.dispatch_id; }, row);
  assert.ok(visibleText(row).includes(last.reason) && visibleText(row).includes(last.action), visibleText(row));
''')

    def test_an_unavailable_item_is_shown_alone_and_the_others_as_usual(self):
        reason = "关联字段 attempt 的类型无效"
        tasks = {"t1": {"unavailable": "accepted 任务的记录损坏"}, "t2": {"unavailable": reason}, **rejected_task("t3")}
        data = {"detail": detail("run_damaged", "Ship it", summary={"rework": rework_view(tasks, {"unavailable": "整体历史损坏"})}),
                "tasks": tasks}
        self.run_browser(data, r'''
  navigate("#/runs/run_damaged");
  await respond("/api/runs/run_damaged", D.detail);
  const rework = one(attrIs("data-rework", "true"));
  const items = all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-item") !== null; }, rework);
  assert.deepEqual(items.map(function (n) { return [n.getAttribute("data-rework-item"), n.getAttribute("data-unavailable")]; }),
    [["task:t2", "true"], ["task:t3", null], ["final", "true"]], "the accepted t1 is left out");
  assert.ok(visibleText(items[0]).includes(D.tasks.t2.unavailable));
  assert.equal(all(tagIs("table"), items[0]).length, 0);
  one(attrIs("data-scroll-key", "table:rework-task:t3"), items[1]);
  fire(one(attrIs("data-tab", "meta")), "click");
  const meta = one(attrIs("data-panel", "meta"));
  assert.equal(all(tagIs("tr"), one(attrIs("data-scroll-key", "table:review-batches"), meta)).length - 1,
    D.tasks.t3.attempts.reduce(function (sum, row) { return sum + row.reviews.length; }, 0));
  for (const task of ["t1", "t2"]) { assert.ok(visibleText(meta).includes(D.tasks[task].unavailable), task); }
''')

    def test_stale_detail_and_index_responses_never_render_on_newer_views(self):
        data = {"one": detail("run_one", "GOAL-ONE"), "two": detail("run_two", "GOAL-TWO"),
                "stale_index": file_index("run_two", "STALE-INDEX-PATH.json"),
                "fresh_index": file_index("run_two", "FRESH-INDEX-PATH.json"),
                "file": {"source": "state.json", "size": 4, "tail_bytes": 65536, "truncated": False,
                         "changed_while_reading": False, "sampled_at": 2000.0, "text": "FILE-BODY"}}
        self.run_browser(data, r'''
  navigate("#/runs/run_one");
  navigate("#/runs/run_two");
  await respond("/api/runs/run_one", D.one);
  assert.ok(!byId.main.textContent.includes("GOAL-ONE"), "stale detail ignored");
  await respond("/api/runs/run_two", D.two);
  assert.ok(byId.main.textContent.includes("GOAL-TWO"));
  // Manual refresh of the same run: the older index response must not overwrite the newer one.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_two", D.two);
  await respond("/api/runs/run_two/files", D.stale_index);
  assert.ok(!byId.main.textContent.includes("STALE-INDEX-PATH"));
  await respond("/api/runs/run_two/files", D.fresh_index);
  assert.ok(byId.main.textContent.includes("FRESH-INDEX-PATH"));
  // A pending index from the detail view cannot leak into the file view.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_two", D.two);
  navigate("#/runs/run_two/files/state.json");
  await respond("/api/runs/run_two/files", D.stale_index);
  assert.ok(!byId.main.textContent.includes("STALE-INDEX-PATH"));
  await respond("/api/runs/run_two/files/state.json", D.file);
  assert.ok(byId.main.textContent.includes("FILE-BODY"));
  assert.ok(!byId.main.textContent.includes("GOAL-TWO"));
  assert.equal(sources.length, 0, "follow is off: no subscription was opened");
''')

    def test_header_and_title_follow_the_current_response(self):
        a = observed_at("/work/a/project/.harness", "/work/a/project")
        b = observed_at("/work/b/project/.harness", "/work/b/project")
        inferred = observed_at("/archive/copy/.harness")
        unknown = observed_at("/archive/state-copy")
        self.assertEqual((a["name"], b["name"], inferred["checkout_basis"], unknown["checkout"]),
                         ("a/project", "b/project", "path", None))
        listing = {"sampled_at": 2000.0, "runs": [], "skipped": [], "incomplete": [], "unsupported": []}
        data = {"a": a, "b": b, "inferred": inferred, "unknown": unknown,
                "list_a": dict(listing, observed=a),
                "detail_a": detail("run_one", "Goal", observed=a), "files_a": file_index("run_one", "state.json", observed=a),
                "detail_b": detail("run_one", "Goal", observed=b), "files_b": file_index("run_one", "state.json", observed=b),
                "detail_unknown": detail("run_one", "STALE-GOAL", observed=unknown),
                "file_inferred": {"source": "state.json", "size": 4, "tail_bytes": 65536, "truncated": False,
                                  "changed_while_reading": False, "sampled_at": 2000.0, "text": "FILE-BODY",
                                  "observed": inferred}}
        self.run_browser(data, r'''
  function header(o) {
    const shown = byId.binding;
    assert.equal(shown.getAttribute("data-state"), o.state);
    assert.equal(shown.getAttribute("data-checkout"), o.checkout === null ? "" : o.checkout);
    assert.equal(shown.getAttribute("data-checkout-basis"), o.checkout_basis === null ? "" : o.checkout_basis);
    assert.ok(shown.textContent.includes(o.state), shown.textContent);
    if (o.checkout !== null) { assert.ok(shown.textContent.includes(o.checkout), shown.textContent); }
    assert.ok(String(document.title).startsWith(o.name + " "), String(document.title));
  }
  // List, detail and file views each take the header and the title from their own response.
  await respond("/api/runs", D.list_a);
  header(D.a);
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail_a);
  await respond("/api/runs/run_one/files", D.files_a);
  header(D.a);
  const titleA = document.title;
  // The port's server now reads another checkout whose last segment is the same: the next render follows it.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_b);
  header(D.b);
  assert.notEqual(document.title, titleA, "same last segment, different title prefix");
  await respond("/api/runs/run_one/files", D.files_b);
  header(D.b);
  navigate("#/runs/run_one/files/state.json");
  await respond("/api/runs/run_one/files/state.json", D.file_inferred);
  assert.ok(byId.main.textContent.includes("FILE-BODY"));
  header(D.inferred);
  // Of two navigations, the earlier one's late response (a third directory) changes nothing.
  navigate("#/runs/run_one");
  navigate("#/");
  await respond("/api/runs", D.list_a);
  header(D.a);
  await respond("/api/runs/run_one", D.detail_unknown);
  assert.ok(!byId.main.textContent.includes("STALE-GOAL"));
  header(D.a);
  // A 404 JSON error body names its directory; the hint says the run is not in it.
  navigate("#/runs/run_gone");
  await respond("/api/runs/run_gone", {error: "run 不存在：run_gone", status: 404, observed: D.unknown}, false, 404);
  header(D.unknown);
  const locatedDetail = one(attrIs("data-not-found", "true")).textContent;
  navigate("#/runs/run_gone/files/state.json");
  await respond("/api/runs/run_gone/files/state.json", {error: "run 不存在：run_gone", status: 404, observed: D.b}, false, 404);
  header(D.b);
  const locatedFile = one(attrIs("data-not-found", "true")).textContent;
  // A plain-text 500 names no directory: the header keeps the last one shown.
  navigate("#/runs/run_one");
  await respondText("/api/runs/run_one", 500, "500 internal error\n");
  assert.ok(byId.main.textContent.includes("HTTP 500"));
  assert.equal(all(attrIs("data-not-found", "true")).length, 0);
  header(D.b);
  // A 404 that names no directory keeps the earlier header, so its hint does not place the miss in that directory.
  navigate("#/runs/run_lost");
  await respond("/api/runs/run_lost", {error: "missing", status: 404}, false, 404);
  header(D.b);
  assert.notEqual(one(attrIs("data-not-found", "true")).textContent, locatedDetail);
  navigate("#/runs/run_lost/files/state.json");
  await respond("/api/runs/run_lost/files/state.json", {error: "missing", status: 404}, false, 404);
  header(D.b);
  assert.notEqual(one(attrIs("data-not-found", "true")).textContent, locatedFile);
''')

    def test_file_index_is_attached_only_to_a_detail_of_the_same_state_directory(self):
        a = observed_at("/work/a/project/.harness", "/work/a/project")
        b = observed_at("/work/b/project/.harness", "/work/b/project")
        data = {"detail_a": detail("run_one", "Goal", observed=a), "files_a": file_index("run_one", "a-only.txt", observed=a),
                "detail_b": detail("run_one", "Goal", observed=b),
                "files_b": file_index("run_one", "b-only.txt", "b-second.txt", observed=b)}
        self.run_browser(data, r'''
  function linked(path) {
    return all(function (n) { return n.tagName === "a" && n.href === "#/runs/run_one/files/" + path; }).length > 0;
  }
  function count() { return one(function (n) { return n.className === "count"; }, one(attrIs("data-tab", "files"))).textContent; }
  function mismatched() { return all(attrIs("data-files-mismatch", "true")).length; }
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail_a);
  await respond("/api/runs/run_one/files", D.files_a);
  assert.ok(linked("a-only.txt"));
  assert.equal(count(), "1");
  // Order one: after a refresh the same run ID comes from B first; A's cached index is not shown meanwhile.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_b);
  assert.ok(!linked("a-only.txt"), "the cached index of another state directory is dropped");
  assert.equal(count(), "…");
  await respond("/api/runs/run_one/files", D.files_b);
  assert.ok(linked("b-only.txt"));
  assert.equal(count(), "2");
  assert.equal(mismatched(), 0);
  // Order two: the detail comes from A, its index from B; the index is not attached and not cached.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  assert.ok(!linked("b-only.txt"));
  await respond("/api/runs/run_one/files", D.files_b);
  assert.ok(!linked("b-only.txt"), "an index of another state directory is never attached");
  assert.equal(count(), "…");
  assert.equal(mismatched(), 1);
  const note = one(attrIs("data-files-mismatch", "true")).textContent;
  assert.ok(note.includes(D.detail_a.observed.state) && note.includes(D.files_b.observed.state), note);
  // The refused index was not cached: once the detail comes from B as well, nothing of B is listed or counted
  // until B's own index arrives.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_b);
  assert.ok(!linked("b-only.txt"), "the refused index was not cached");
  assert.equal(count(), "…");
  await respond("/api/runs/run_one/files", D.files_b);
  assert.ok(linked("b-only.txt"));
  assert.equal(count(), "2");
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  assert.ok(!linked("b-only.txt"));
  await respond("/api/runs/run_one/files", D.files_a);
  assert.ok(linked("a-only.txt"));
  assert.equal(count(), "1");
  assert.equal(mismatched(), 0);
''')

    def test_files_badge_and_panel_always_show_the_same_index_outcome(self):
        a = observed_at("/work/a/project/.harness", "/work/a/project")
        b = observed_at("/work/b/project/.harness", "/work/b/project")
        data = {"a": a, "b": b, "detail_a": detail("run_one", "Goal", observed=a),
                "files_a": file_index("run_one", "a-only.txt", observed=a),
                "files_a2": file_index("run_one", "a-only.txt", "a-second.txt", observed=a),
                "files_b": file_index("run_one", "b-only.txt", observed=b)}
        self.run_browser(data, r'''
  const prefix = "#/runs/run_one/files/";
  // What the files tab shows; the badge counts exactly the files the panel lists, and shows "…" when it lists none.
  function outcome(expected) {
    const panel = one(attrIs("data-panel", "files"));
    const shown = {
      count: one(function (n) { return n.className === "count"; }, one(attrIs("data-tab", "files"))).textContent,
      links: all(function (n) { return n.tagName === "a" && String(n.href).indexOf(prefix) === 0; }, panel)
        .map(function (n) { return n.href.slice(prefix.length); }),
      failed: all(function (n) { return n.className === "error-text"; }, panel).length > 0,
      mismatched: all(attrIs("data-files-mismatch", "true"), panel).length > 0
    };
    assert.equal(shown.count, shown.links.length ? String(shown.links.length) : "…", JSON.stringify(shown));
    assert.deepEqual(shown, expected);
  }
  const loading = {count: "…", links: [], failed: false, mismatched: false};
  const listedA = {count: "1", links: ["a-only.txt"], failed: false, mismatched: false};
  const failed = {count: "…", links: [], failed: true, mismatched: false};
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail_a);
  outcome(loading);
  await respond("/api/runs/run_one/files", D.files_a);
  outcome(listedA);
  // The review's order: the detail still comes from A and shows A's cached index; the index request then reaches
  // a server restarted on B, which answers 404 naming its own directory.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  outcome(listedA);
  await respond("/api/runs/run_one/files", {error: "run 不存在：run_one", status: 404, observed: D.b}, false, 404);
  outcome(failed);
  assert.equal(byId.binding.getAttribute("data-state"), D.a.state, "an index response never moves the header");
  // A failure that names no directory.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  outcome(listedA);
  await respondText("/api/runs/run_one/files", 500, "500 internal error\n");
  outcome(failed);
  // An index read from another directory.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  await respond("/api/runs/run_one/files", D.files_b);
  outcome({count: "…", links: [], failed: false, mismatched: true});
  // Superseded: the older render's index fails after a newer render has shown its detail; the newer render keeps
  // its own panel and badge until its own index arrives.
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  fire(byId.refresh, "click");
  await respond("/api/runs/run_one", D.detail_a);
  outcome(listedA);
  await respond("/api/runs/run_one/files", {error: "run 不存在：run_one", status: 404, observed: D.b}, false, 404);
  outcome(listedA);
  await respond("/api/runs/run_one/files", D.files_a2);
  outcome({count: "2", links: ["a-only.txt", "a-second.txt"], failed: false, mismatched: false});
''')

    def test_long_paths_wrap_in_the_files_note_and_the_header_is_bounded_with_full_paths_kept(self):
        def segment(tag):
            # One legal path segment of 249 characters with no break opportunity, as in the review.
            return (tag + "Segment0123456789" * 20)[:249]
        checkouts = {name: "/work/" + segment(name + "1") + "/" + segment(name + "2") + "/project" for name in "AB"}
        a = observed_at(checkouts["A"] + "/.harness", checkouts["A"])
        b = observed_at(checkouts["B"] + "/.harness", checkouts["B"])
        rules = class_rules(APP_CSS)
        header = re.search(r'<p id="binding" class="([^"]*)"', INDEX_HTML).group(1).split()
        # The header wraps anywhere and its height is bounded; what does not fit scrolls or is cut, not pushed down.
        self.assertTrue(any(rules.get(name, {}).get("overflow-wrap") == "anywhere" for name in header), header)
        self.assertTrue(any(rules.get(name, {}).get("max-height", "none") != "none" and
                            rules[name].get("overflow-y", rules[name].get("overflow")) in ("auto", "scroll", "hidden")
                            for name in header), header)
        breaking = sorted(name for name, declarations in rules.items()
                          if declarations.get("overflow-wrap") == "anywhere" or declarations.get("word-break") == "break-all")
        data = {"a": a, "b": b, "breaking": breaking, "detail_a": detail("run_one", "Goal", observed=a),
                "files_b": file_index("run_one", "b-only.txt", observed=b)}
        self.run_browser(data, r'''
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail_a);
  // The full paths stay reachable from the bounded header: its tooltip is the whole text, its attributes the values.
  const shown = byId.binding;
  assert.equal(shown.getAttribute("title"), shown.textContent);
  assert.ok(shown.textContent.includes(D.a.checkout) && shown.textContent.includes(D.a.state), shown.textContent);
  assert.equal(shown.getAttribute("data-checkout"), D.a.checkout);
  assert.equal(shown.getAttribute("data-state"), D.a.state);
  await respond("/api/runs/run_one/files", D.files_b);
  const note = one(attrIs("data-files-mismatch", "true"));
  assert.ok(note.textContent.includes(D.a.state) && note.textContent.includes(D.b.state), note.textContent);
  assert.ok(note.className.split(" ").some(function (name) { return D.breaking.indexOf(name) >= 0; }),
            "the note naming both paths breaks long words: " + note.className);
''')

    def test_longest_task_id_and_a_long_file_name_break_inside_their_chip_and_title(self):
        # The longest task ID the plan admits and the longest file name the file view serves, neither with a break
        # opportunity: each must break inside its own node instead of widening the page.
        task = ("long_task_identifier_" * 4)[:64]
        source = "dispatches/" + WORKER + "/" + ("LongFileName" * 8)[:96]
        self.assertRegex(task, contracts.TASK_ID["pattern"])
        observe.validate_path(source)
        rules = class_rules(APP_CSS)
        data = {"task": task, "source": source,
                "anywhere": sorted(name for name, found in rules.items() if found.get("overflow-wrap") == "anywhere"),
                "nowrap": sorted(name for name, found in rules.items() if found.get("white-space") == "nowrap"),
                "detail": detail("run_one", "Goal", dispatches=[dispatch(WORKER, task=task)],
                                 events=[event(1990.0, "dispatch_started", task=task, dispatch_id=WORKER)]),
                "file": {"source": source, "size": 12, "tail_bytes": 65536, "sampled_at": 2000,
                         "truncated": False, "changed_while_reading": False, "text": "content\n"}}
        self.run_browser(data, r'''
  function breaksInside(node) {
    const names = node.className.split(" ");
    assert.ok(names.some(function (name) { return D.anywhere.indexOf(name) >= 0; }), "no class breaks anywhere: " + node.className);
    assert.ok(!names.some(function (name) { return D.nowrap.indexOf(name) >= 0; }), "a class forbids wrapping: " + node.className);
  }
  navigate("#/runs/run_one");
  await respond("/api/runs/run_one", D.detail);
  const chips = all(function (n) { return n.className.split(" ").indexOf("chip") >= 0 && n.textContent === D.task; });
  // One in the call record line and one in the recent activity list.
  assert.deepEqual(chips.map(function (n) { return n.parentNode.className; }).sort(), ["dispatch-line", "item-head"]);
  chips.forEach(breaksInside);
  navigate("#/runs/run_one/files/" + D.source);
  await respond("/api/runs/run_one/files/" + D.source, D.file);
  breaksInside(one(function (n) { return n.tagName === "h2" && n.textContent.indexOf(D.source) >= 0; }));
''')



class RecordedRunTests(RepoCase):
    """The page over the detail observe.run_detail() serves for offline runs; the hand-written records above carry the
    fields of these real ones."""
    run_browser = DashboardPresentationTests.run_browser

    def test_waived_finding_in_rework_detail_degraded_detail_and_completion(self):
        self.config.data["runtime"]["max_attempts"] = 1
        engine = self.engine(batches.scripted((1,)))
        with self.assertRaises(HarnessError) as caught:
            engine.start("Implement greet", batches.plan())
        self.assertEqual(caught.exception.stop["reason"], "task_attempts")
        run_id = engine.run["id"]
        source = engine.run["review_history"]["greet"][-1]["review_source"]["dispatch_id"]
        registered = engine.waive(run_id, {"scope": "greet", "reason": "Owner permits this identified issue.",
                                           "findings": [{"review_dispatch_id": source, "finding_index": 0}]})
        waiver_id = registered["waiver"]["id"]
        state = self.repo / ".harness"
        active = observe.run_detail(state, run_id)
        record = active["summary"]["rework"]["tasks"]["greet"]
        [waived] = record["findings"]
        self.assertEqual((waived["status"], waived["waiver_id"]), ("waived", waiver_id))
        self.assertEqual(record["open_findings"], task_record([], [waived])["open_findings"])
        self.assertEqual(record["open_findings"], [])
        original = batches.state(engine)
        damaged = copy.deepcopy(original)
        damaged["accepted"] = []
        damaged["finding_waivers"].append(None)
        write_json(engine.directory / "state.json", damaged)
        degraded = observe.run_detail(state, run_id)
        self.assertIsNone(degraded["summary"])
        self.assertEqual([row["state"] for row in degraded["finding_waivers"]], ["in_force", "unavailable"])
        write_json(engine.directory / "state.json", original)
        self.assertEqual(engine.resume(run_id)["status"], "completed")
        finished = observe.run_detail(state, run_id)

        self.run_browser({"id": run_id, "waiver": waiver_id, "identity": source + "#0",
                          "active": active, "degraded": degraded, "finished": finished}, r"""
  navigate("#/runs/" + D.id);
  await respond("/api/runs/" + D.id, D.active);
  const waived = one(attrIs("data-rework-waived", "1"));
  one(attrIs("data-finding", D.identity), waived);
  one(attrIs("data-rework-open", "0"));
  fire(one(attrIs("data-tab", "meta")), "click");
  function confirmWaiver(marker) {
    const list = one(attrIs(marker, "true"));
    const row = one(attrIs("data-waiver-state", "in_force"), list);
    one(n => n.title === D.waiver, row);
    one(attrIs("data-finding", D.identity), row);
    return list;
  }
  confirmWaiver("data-finding-waivers");
  navigate("#/");
  navigate("#/runs/" + D.id);
  await respond("/api/runs/" + D.id, D.degraded);
  fire(one(attrIs("data-tab", "meta")), "click");
  one(attrIs("data-waiver-state", "unavailable"), confirmWaiver("data-finding-waivers"));
  navigate("#/");
  navigate("#/runs/" + D.id);
  await respond("/api/runs/" + D.id, D.finished);
  assert.equal(all(attrIs("data-rework", "true")).length, 0);
  fire(one(attrIs("data-tab", "meta")), "click");
  confirmWaiver("data-result-finding-waivers");
""")

    def test_a_task_stopped_at_its_attempt_limit_shows_its_record_and_its_batches(self):
        self.config.data["runtime"]["max_attempts"] = 3

        def script(backend, kwargs, packet, result):
            number = len(batches.calls(backend, kind="review"))
            if kwargs["role"] == "worker":
                batches.touch(kwargs, backend)
            elif kwargs["kind"] == "review" and number == 1:
                set_review(result, [finding(id="a"), finding("advisory", id="n")])
            elif kwargs["kind"] == "review":
                result["finding_dispositions"][finding_key(packet, "a")] = {"status": "open", "evidence": [f"review {number}: still fails"]}
                if number == 2:
                    set_review(result, [finding(id="b")])
        engine = self.engine(ScriptedBackend(script))
        with self.assertRaises(HarnessError):
            engine.start("Implement greet", batches.plan())
        served = observe.run_detail(self.repo / ".harness", engine.run["id"])
        self.assertEqual((served["summary"]["stop"]["kind"], served["summary"]["stop"]["reason"]), ("budget", "task_attempts"))
        record = served["summary"]["rework"]["tasks"]["greet"]
        rows, (a, b) = record["attempts"], record["findings"]
        self.assertEqual(([row["outcome"] for row in rows], a["status"], a["open_streak"], b["status"]),
                         (["rejected"] * 3, "open", 2, "resolved"))
        fixture = task_record([], [a, b])
        self.assertEqual(fixture["open_findings"], [a])
        self.assertEqual(record["open_findings"], fixture["open_findings"])
        for written, real in ((fixture, record), (attempt_row(1), rows[0]), (batch(1), rows[0]["reviews"][0]),
                              (size(1), rows[0]["size"]), (change(1, 1), rows[1]["change"]), (decision(2), rows[1]["decision"]),
                              (finding_row("a"), a), (latest(2), a["latest"])):
            self.assertEqual(set(written), set(real))
        # a was raised by the first review and judged last by the third: the page names that original by its dispatch.
        judged = Path("dispatches", a["latest"]["review_dispatch_id"], "returned-result.json")
        self.assertNotEqual(a["latest"]["review_dispatch_id"], a["review_dispatch_id"])
        self.assertEqual(a["artifact"], str(engine.directory / "dispatches" / a["review_dispatch_id"] / "returned-result.json"))
        self.assertTrue((engine.directory / judged).is_file())
        self.run_browser({"detail": served, "record": record, "judged": judged.as_posix()}, r"""
  navigate("#/runs/" + D.detail.id);
  await respond("/api/runs/" + D.detail.id, D.detail);
  const item = one(attrIs("data-rework-item", "task:greet"));
  const budget = D.record.work_attempts, rows = D.record.attempts, a = D.record.findings[0];
  assert.deepEqual(visibleText(one(tagIs("h3"), item)).match(/\d+/g), [budget.used, budget.limit, budget.remaining].map(String));
  const head = one(attrIs("data-size-first", String(rows[0].attempt)), item);
  assert.equal(head.getAttribute("data-size-latest"), String(rows[2].attempt));
  const open = all(tagIs("li"), one(attrIs("data-rework-open", "1"), item));
  assert.deepEqual(open.map(function (n) { return n.getAttribute("data-finding"); }), [a.review_dispatch_id + "#" + a.finding_index]);
  assert.equal(open[0].getAttribute("data-open-streak"), String(a.open_streak));
  for (const value of [a.label, a.artifact, D.judged]) { one(function (n) { return n.className === "mono" && n.textContent === value; }, open[0]); }
  for (const value of [a.review_dispatch_id, a.latest.review_dispatch_id]) { one(function (n) { return n.title === value; }, open[0]); }
  const table = all(tagIs("tr"), one(attrIs("data-scroll-key", "table:rework-task:greet"), item)).slice(1);
  assert.deepEqual(table.map(function (row) { return row.childNodes[0].textContent; }), rows.map(function (row) { return String(row.attempt); }));
  assert.deepEqual(table.map(function (row) {
    return one(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-outcome") !== null; }, row)
      .getAttribute("data-outcome"); }), rows.map(function (row) { return row.outcome; }));
  rows.slice(1).forEach(function (row, index) { one(function (n) { return n.title === row.decision.dispatch_id; }, table[index + 1]); });
  fire(one(attrIs("data-tab", "meta")), "click");
  const batches = all(tagIs("tr"), one(attrIs("data-scroll-key", "table:review-batches"))).slice(1);
  assert.deepEqual(batches.map(function (row) { return row.childNodes[5].textContent; }),
    rows.map(function (row) { return row.reviews[0].review_dispatch_id; }));
  // The blocking findings each batch raised: a, then b, then none (the advisory one is no blocking finding).
  assert.deepEqual(batches.map(function (row) { return row.childNodes[7].textContent; }), ["1", "1", "0"]);
""")

    def test_a_rejected_whole_run_shows_its_record_and_no_accepted_task(self):
        _, saved = rework_cases.stopped_run(self)
        served = observe.run_detail(self.repo / ".harness", saved["id"])
        final = served["summary"]["rework"]["final"]
        fixture = final_record([], final["findings"])
        self.assertEqual(fixture["open_findings"], final["findings"])
        self.assertEqual(final["open_findings"], fixture["open_findings"])
        for written, real in ((fixture, final), (final_row(1), final["attempts"][0]),
                              (batch(1, round_number=None), final["attempts"][0]["reviews"][0]),
                              (finding_row("g"), final["findings"][0])):
            self.assertEqual(set(written), set(real))
        self.run_browser({"detail": served, "final": final}, r"""
  navigate("#/runs/" + D.detail.id);
  await respond("/api/runs/" + D.detail.id, D.detail);
  const rework = one(attrIs("data-rework", "true"));
  assert.deepEqual(all(function (n) { return typeof n.getAttribute === "function" && n.getAttribute("data-rework-item") !== null; },
    rework).map(function (n) { return n.getAttribute("data-rework-item"); }), ["final"], "greet and polish are accepted");
  one(attrIs("data-outcome", D.final.attempts[0].outcome), rework);
  const g = D.final.findings[0];
  one(attrIs("data-finding", g.review_dispatch_id + "#" + g.finding_index), rework);
  one(function (n) { return n.className === "mono" && n.textContent === D.final.attempts[0].head; }, rework);
""")

    def test_a_whole_run_approval_the_owner_rejected_shows_the_choice_in_its_row(self):
        reason = "The whole-run veto stands."
        engine, saved, source = rework_cases.owner_rejected_whole_run(self, reason)
        served = observe.run_detail(self.repo / ".harness", saved["id"])
        final = served["summary"]["rework"]["final"]
        chosen = final["attempts"][0]["operator_choice"]
        self.assertEqual((final["attempts"][0]["outcome"], chosen["choice"], chosen["reason"]), ("rejected", "reject", reason))
        self.assertEqual(set(owner_choice("reject", 1, conflict_id=source["request_id"], reason=reason)), set(chosen))
        self.run_browser({"detail": served, "chosen": chosen}, r"""
  navigate("#/runs/" + D.detail.id);
  await respond("/api/runs/" + D.detail.id, D.detail);
  const row = one(attrIs("data-outcome", "rejected"), one(attrIs("data-rework-item", "final"))).parentNode;
  const note = one(attrIs("data-operator-choice", "reject"), row);
  one(function (n) { return n.className === "mono" && n.textContent === D.chosen.artifact; }, note);
  assert.ok(visibleText(note).includes(D.chosen.reason), visibleText(note));
""")

    def test_a_task_approval_the_owner_rejected_or_accepted_shows_the_choice_in_its_row(self):
        """The ledger saved with a task's rejection: the row gives the owner's reason, as a whole-run one does. The one
        saved when a candidate change voided an approval the owner accepted: the row is invalidated and notes the
        acceptance."""
        reason = "The task veto stands."
        fixtures = ((lambda: rework_cases.owner_rejected_task(self, reason), "rejected_by_operator", "reject", reason),
                    (lambda: rework_cases.accepted_then_changed(self), "invalidated", "accept", None))
        for index, (fixture, outcome, choice, written) in enumerate(fixtures):
            with self.subTest(choice=choice):
                if index:
                    self.setUp()
                engine, _, ledger, _ = fixture()
                write_json(engine.directory / "state.json", ledger)
                served = observe.run_detail(self.repo / ".harness", ledger["id"])
                [row] = served["summary"]["rework"]["tasks"]["greet"]["attempts"]
                chosen = row["operator_choice"]
                self.assertEqual((row["outcome"], chosen["choice"], chosen.get("reason")), (outcome, choice, written))
                self.run_browser({"detail": served, "row": row}, r"""
  navigate("#/runs/" + D.detail.id);
  await respond("/api/runs/" + D.detail.id, D.detail);
  const chosen = D.row.operator_choice;
  const row = one(attrIs("data-outcome", D.row.outcome), one(attrIs("data-rework-item", "task:greet"))).parentNode;
  const note = one(attrIs("data-operator-choice", chosen.choice), row);
  one(function (n) { return n.className === "mono" && n.textContent === chosen.artifact; }, note);
  if (chosen.reason) { assert.ok(visibleText(note).includes(chosen.reason), visibleText(note)); }
""")


if __name__ == "__main__":
    unittest.main()
