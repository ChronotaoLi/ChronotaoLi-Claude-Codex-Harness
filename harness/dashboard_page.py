"""Static page for the local read-only dashboard, shipped as module strings.

The HTML carries no inline script or style; the JS renders every value through
textContent/createElement and never assigns markup. No external resources.
"""

from .contracts import WORK

INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Harness 观察台</title>
<link rel="stylesheet" href="/app.css">
</head>
<body>
<header class="appbar">
  <div class="appbar-inner">
    <h1 class="brand"><a href="#/"><span class="brand-mark" aria-hidden="true"></span>Harness 观察台</a></h1>
    <p id="binding" class="binding small"></p>
    <div class="controls">
      <span id="connection" class="conn" role="status" aria-live="polite"></span>
      <span id="sampled" class="muted small"></span>
      <label class="toggle"><input id="auto" type="checkbox" checked> 跟随运行变化</label>
      <button id="refresh" type="button" class="button">刷新</button>
    </div>
  </div>
</header>
<main id="main" class="page"><p class="muted">载入中…</p></main>
<footer class="page footnote muted small">只读本地视图：各文件分别读取，不是原子快照；事件连接在线不代表模型仍在工作。</footer>
<script src="/app.js"></script>
</body>
</html>
"""

APP_CSS = """:root {
  color-scheme: light dark;
  --bg: #f6f4f0; --surface: #ffffff; --surface-2: #f1ede7; --fg: #23211d; --muted: #6d675e; --line: #e3ddd4;
  --accent: #2f5f8a; --focus: #2f6fb0; --shadow: 0 1px 2px rgba(40, 32, 20, .06), 0 1px 1px rgba(40, 32, 20, .04);
  --ok: #276c45; --ok-bg: #e4f1e8; --warn: #845400; --warn-bg: #faefd8; --bad: #ad2318; --bad-bg: #fbe6e3;
  --info: #2f5f8a; --info-bg: #e3edf7; --neutral: #5f5950; --neutral-bg: #eeeae3;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #171614; --surface: #201f1c; --surface-2: #2a2824; --fg: #ece8e1; --muted: #a59d91; --line: #3a3732;
    --accent: #8db5df; --focus: #8db5df; --shadow: none;
    --ok: #79c795; --ok-bg: #1f3428; --warn: #e3b55c; --warn-bg: #3a2f18; --bad: #f19185; --bad-bg: #3f211d;
    --info: #8db5df; --info-bg: #1e2c3c; --neutral: #c3bbaf; --neutral-bg: #2d2b27;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; font: 14px/1.6 -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei",
  "Helvetica Neue", Arial, sans-serif; color: var(--fg); background: var(--bg); }
a { color: var(--accent); text-underline-offset: 2px; }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; border-radius: 4px; }
.page { max-width: 1180px; margin: 0 auto; padding: 0 20px; }
main.page { padding-top: 20px; padding-bottom: 32px; }
.footnote { padding-bottom: 28px; }
.muted { color: var(--muted); }
.small { font-size: 12px; }
.mono { font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; }
.appbar { position: sticky; top: 0; z-index: 5; background: var(--surface); border-bottom: 1px solid var(--line); }
.appbar-inner { max-width: 1180px; margin: 0 auto; padding: 10px 20px; display: flex; flex-wrap: wrap; gap: 10px 16px;
  align-items: center; justify-content: space-between; }
.brand { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: .01em; }
.brand a { color: inherit; text-decoration: none; display: inline-flex; align-items: center; gap: 8px; }
.brand-mark { width: 14px; height: 14px; border-radius: 4px; background: var(--accent); display: inline-block; }
.binding { margin: 0; flex: 1 1 260px; min-width: 0; color: var(--muted); overflow-wrap: anywhere; line-height: 1.5;
  max-height: 4.5em; overflow-y: auto; }
.binding:empty { display: none; }
.breakable { overflow-wrap: anywhere; }
.controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; }
.conn { font-size: 12px; color: var(--muted); display: inline-flex; align-items: center; gap: 6px; }
.conn::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--line); display: inline-block; }
.conn.tone-ok::before { background: var(--ok); } .conn.tone-warn::before { background: var(--warn); }
.conn.tone-bad::before { background: var(--bad); } .conn.tone-info::before { background: var(--info); }
.toggle { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.button, button { font: inherit; font-size: 13px; padding: 5px 14px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--surface); color: var(--fg); cursor: pointer; }
.button:hover, button:hover { background: var(--surface-2); }
.linkbutton { border: 0; background: none; padding: 0; color: var(--accent); text-decoration: underline;
  text-underline-offset: 2px; font-size: 13px; }
.linkbutton:hover { background: none; }
input[type=number], input[type=search] { font: inherit; font-size: 13px; padding: 5px 8px; border: 1px solid var(--line);
  border-radius: 8px; background: var(--surface); color: var(--fg); }
input[type=number] { width: 9em; }
input[type=search] { width: min(320px, 100%); }
h2, h3 { line-height: 1.35; }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; box-shadow: var(--shadow);
  padding: 16px 18px; margin: 0 0 16px; }
.card > h2, .card-head h2 { font-size: 15px; margin: 0; }
.card-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 6px 12px;
  margin-bottom: 10px; }
.crumbs { font-size: 13px; margin: 0 0 10px; }
.hero { padding: 20px 22px; }
.hero-top { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
.hero h2 { font-size: 20px; margin: 0 0 6px; font-weight: 650; overflow-wrap: anywhere; }
.hero > .alert { margin: 0 0 10px; }
.stage { display: inline-block; min-width: 0; max-width: 100%; padding: 0 7px; border: 1px dashed var(--line);
  border-radius: 6px; font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
.meta-line { display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: 12px; color: var(--muted); }
.badge { display: inline-flex; align-items: center; gap: 4px; padding: 1px 9px; border-radius: 999px; font-size: 12px;
  font-weight: 600; line-height: 1.7; white-space: nowrap; }
.chip { display: inline-block; max-width: 100%; padding: 0 7px; border-radius: 6px; font-size: 12px;
  background: var(--surface-2); color: var(--muted); overflow-wrap: anywhere; }
.tone-ok { color: var(--ok); } .badge.tone-ok, .chip.tone-ok { background: var(--ok-bg); }
.tone-warn { color: var(--warn); } .badge.tone-warn, .chip.tone-warn { background: var(--warn-bg); }
.tone-bad { color: var(--bad); } .badge.tone-bad, .chip.tone-bad { background: var(--bad-bg); }
.tone-info { color: var(--info); } .badge.tone-info, .chip.tone-info { background: var(--info-bg); }
.tone-neutral { color: var(--neutral); } .badge.tone-neutral, .chip.tone-neutral { background: var(--neutral-bg); }
.metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin: 0 0 16px; }
.metric { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px;
  box-shadow: var(--shadow); min-width: 0; }
.metric-label { font-size: 12px; color: var(--muted); margin: 0 0 4px; }
.metric-value { font-size: 18px; font-weight: 650; margin: 0; overflow-wrap: anywhere; }
.metric-note { font-size: 12px; color: var(--muted); margin: 4px 0 0; overflow-wrap: anywhere; }
progress { width: 100%; height: 6px; border: 0; border-radius: 999px; background: var(--surface-2); overflow: hidden;
  -webkit-appearance: none; appearance: none; margin-top: 6px; display: block; }
progress::-webkit-progress-bar { background: var(--surface-2); border-radius: 999px; }
progress::-webkit-progress-value { background: var(--accent); border-radius: 999px; }
progress::-moz-progress-bar { background: var(--accent); border-radius: 999px; }
progress.tone-ok::-webkit-progress-value { background: var(--ok); } progress.tone-ok::-moz-progress-bar { background: var(--ok); }
progress.tone-warn::-webkit-progress-value { background: var(--warn); } progress.tone-warn::-moz-progress-bar { background: var(--warn); }
progress.tone-bad::-webkit-progress-value { background: var(--bad); } progress.tone-bad::-moz-progress-bar { background: var(--bad); }
.attention { border-color: var(--warn); }
.attention.has-bad { border-color: var(--bad); }
.alerts { display: grid; gap: 10px; }
.alert { border-left: 4px solid var(--line); background: var(--surface-2); border-radius: 8px; padding: 10px 12px; min-width: 0; }
.alert.tone-bad { border-left-color: var(--bad); background: var(--bad-bg); color: var(--fg); }
.alert.tone-warn { border-left-color: var(--warn); background: var(--warn-bg); color: var(--fg); }
.alert.tone-info { border-left-color: var(--info); background: var(--info-bg); color: var(--fg); }
.alert h3 { font-size: 14px; margin: 0 0 4px; overflow-wrap: anywhere; }
.alert.tone-bad h3 { color: var(--bad); } .alert.tone-warn h3 { color: var(--warn); }
.alert.tone-info h3 { color: var(--info); }
.alert p { margin: 4px 0; overflow-wrap: anywhere; }
.hint { font-size: 12px; color: var(--muted); }
.hint code { font-family: var(--mono); background: var(--surface); padding: 0 4px; border-radius: 4px; }
.split { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: 16px; }
.split > .card { margin-bottom: 16px; }
ul.items { list-style: none; margin: 0; padding: 0; }
ul.items > li { padding: 9px 0; border-top: 1px solid var(--line); min-width: 0; }
ul.items > li:first-child { border-top: 0; padding-top: 2px; }
.item-head { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; }
.item-title { font-weight: 600; overflow-wrap: anywhere; }
.item-sub { font-size: 12px; color: var(--muted); margin-top: 2px; overflow-wrap: anywhere; }
li[data-state=current] { background: linear-gradient(90deg, var(--info-bg), transparent 70%); border-radius: 6px;
  padding-left: 8px; padding-right: 8px; }
.excerpt { margin: 0; overflow-wrap: anywhere; }
details.disclosure { margin: 6px 0 0; }
details.disclosure > summary { cursor: pointer; color: var(--accent); font-size: 13px; width: fit-content; max-width: 100%; }
details.disclosure > summary:hover { text-decoration: underline; text-underline-offset: 2px; }
details.block { border: 1px solid var(--line); border-radius: 10px; padding: 8px 12px; margin: 10px 0 0; }
details.block > summary { color: var(--fg); font-weight: 600; }
details.block[open] > summary { margin-bottom: 8px; }
pre.fulltext, pre.log { font-family: var(--mono); font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere;
  background: var(--surface-2); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; margin: 8px 0 0;
  max-height: 60vh; overflow: auto; }
pre.log { max-height: 70vh; margin: 0; }
.tablist { display: flex; gap: 2px; overflow-x: auto; border-bottom: 1px solid var(--line); margin: -4px -4px 14px;
  padding: 0 4px; scrollbar-width: thin; }
.tab { border: 0; border-bottom: 2px solid transparent; border-radius: 6px 6px 0 0; background: none; padding: 8px 12px;
  color: var(--muted); white-space: nowrap; display: inline-flex; align-items: center; gap: 6px; }
.tab:hover { background: var(--surface-2); color: var(--fg); }
.tab.selected { color: var(--fg); border-bottom-color: var(--accent); font-weight: 600; }
.count { font-size: 11px; padding: 0 6px; border-radius: 999px; background: var(--surface-2); color: var(--muted);
  font-weight: 600; }
.count.tone-bad { background: var(--bad-bg); color: var(--bad); } .count.tone-warn { background: var(--warn-bg); color: var(--warn); }
.tabpanel:focus-visible { outline-offset: 4px; }
.wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { text-align: left; vertical-align: top; padding: 6px 10px; border-bottom: 1px solid var(--line); }
th { font-weight: 600; color: var(--muted); font-size: 12px; background: var(--surface); }
tbody tr:hover { background: var(--surface-2); }
dl.kv { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 4px 18px; margin: 0; }
dl.kv dt { color: var(--muted); }
dl.kv dd { margin: 0; overflow-wrap: anywhere; }
.grid-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.mini { border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; min-width: 0; }
.mini h3 { font-size: 13px; margin: 0 0 4px; }
.mini .metric-value { font-size: 16px; }
details.dispatch { margin: 0; }
details.dispatch > summary { list-style: none; cursor: pointer; padding: 8px 4px; border-top: 1px solid var(--line);
  color: var(--fg); font-size: 13px; width: auto; }
details.dispatch > summary:hover { text-decoration: none; }
.dispatch > summary::-webkit-details-marker { display: none; }
.dispatch:first-child > summary { border-top: 0; }
.dispatch > summary:hover { background: var(--surface-2); }
.dispatch > summary::before { content: "▸"; color: var(--muted); display: inline-block; width: 1em; }
.dispatch[open] > summary::before { content: "▾"; }
.dispatch-line { display: inline-flex; flex-wrap: wrap; gap: 4px 10px; align-items: center; vertical-align: top;
  max-width: calc(100% - 1.2em); }
.dispatch-body { padding: 4px 4px 12px 1.2em; }
.error-line { color: var(--bad); font-size: 12px; overflow-wrap: anywhere; display: block; width: 100%; }
.runs { display: grid; gap: 12px; }
.run-card { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px;
  box-shadow: var(--shadow); min-width: 0; }
.run-card h3 { font-size: 15px; margin: 6px 0 4px; font-weight: 600; overflow-wrap: anywhere; }
.run-card h3 a { color: inherit; text-decoration: none; }
.run-card h3 a:hover { color: var(--accent); text-decoration: underline; }
.stats { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 14px; }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin: 10px 0; }
.empty { text-align: center; padding: 28px 12px; color: var(--muted); }
.error-text { color: var(--bad); white-space: pre-wrap; overflow-wrap: anywhere; }
@media (max-width: 860px) { .split { grid-template-columns: 1fr; } }
@media (max-width: 600px) {
  .page, .appbar-inner { padding-left: 12px; padding-right: 12px; }
  .card, .hero { padding: 14px; border-radius: 10px; }
  .hero h2 { font-size: 17px; }
  dl.kv { grid-template-columns: 1fr; } dl.kv dt { margin-top: 6px; }
  .metrics { grid-template-columns: 1fr 1fr; }
  .controls { width: 100%; justify-content: space-between; }
}
@media (max-width: 380px) { .metrics { grid-template-columns: 1fr; } }
@media (prefers-reduced-motion: reduce) { * { scroll-behavior: auto !important; transition: none !important; } }
"""

APP_JS = r""""use strict";
(function () {
  var UNAVAILABLE = "不可用";
  var DEFAULT_TAIL = 65536;
  var MAX_TAIL = 1048576;
  // The worker request contract's bound on a budget request's seconds, filled in from contracts.WORK below.
  var MAX_REQUEST_SECONDS = __MAX_REQUEST_SECONDS__;
  var GOAL_EXCERPT = 180;
  var TEXT_EXCERPT = 140;
  var RECENT_EVENTS = 8;
  var main = document.getElementById("main");
  var sampledLabel = document.getElementById("sampled");
  var connectionLabel = document.getElementById("connection");
  var bindingLabel = document.getElementById("binding");
  var stream = null;
  var streamRun = null;
  var refreshTimer = null;
  var renderSequence = 0;
  // Identity of the view currently shown in main; same identity means an in-place refresh.
  var shownKey = null;
  // Disclosure/tab/filter state for one run only; replaced when another run is shown.
  var ui = freshUi(null);
  // Focusable controls of the latest render, by stable key, for focus restoration.
  var keyed = {};
  // Inner scroll positions of the shown view by data-scroll-key; reset whenever another view is shown.
  var scrollMemory = Object.create(null);

  var RUN_STATUS = {
    planning: ["规划中", "info"], running: ["运行中（台账）", "info"], awaiting_approval: ["等待批准计划", "warn"],
    paused: ["已暂停", "warn"], blocked: ["已阻断", "bad"], interrupted: ["已中断", "warn"],
    completed: ["已完成", "ok"], abandoned: ["已放弃", "neutral"]
  };
  var DISPATCH_STATUS = {
    prepared: ["准备中", "neutral"], running: ["调用中（台账）", "info"], completed: ["已返回", "info"],
    failed: ["失败", "bad"], invalidated: ["已作废", "neutral"], interrupted: ["已中断", "warn"]
  };
  var PROCESS_STATE = {
    prepared: "未启动", starting: "启动未确认", running: "运行中（台账）", exited: "已退出"
  };
  var INVOCATION = {
    usage_recorded: ["有用量记录", "neutral"], invoked_no_usage: ["已调用无用量", "neutral"],
    known_not_invoked: ["已知未调用", "neutral"], unknown: ["调用阶段未知", "warn"], verification: ["验证进程", "neutral"]
  };
  var ROLE = { commander: "指挥", worker: "worker", reviewer: "审阅", verification: "验证" };
  var OUTCOME = {
    completed: "worker 报告完成", task_blocked: "任务阻断", environment_blocked: "环境阻断",
    operator_blocked: "等待操作者", continuation_blocked: "等待续作授权", runtime_failed: "运行失败", unknown: "未知"
  };
  var EVENT = {
    dispatch_prepared: "准备派发", dispatch_started: "开始调用", dispatch_finished: "派发结束", task_accepted: "任务已接受",
    review_rejected: "审阅要求修改", review_batch_approved: "审阅分批通过", verification_failed: "验证失败",
    run_completed: "运行完成", run_paused: "运行暂停", run_stopped: "运行停止", run_abandoned: "运行已放弃",
    quota_sampled: "额度样本", quota_wait_started: "开始等待额度", quota_wait_finished: "额度等待结束",
    plan_awaiting_approval: "计划等待批准", plan_approved: "计划已批准", plan_revised: "计划已修订",
    revision_edits_archived: "修订前已归档未接受修改", commander_candidate_changed: "指挥调用期间候选已变化",
    final_verification_failed: "整体验证失败", final_review_rejected: "整体审阅拒绝",
    final_review_batch_approved: "整体审阅分批通过", final_attempt_left: "整体尝试因候选变化离开",
    final_reverification_requested: "请求重新整体验证", environment_update_recorded: "登记环境更新",
    verification_checkout_reclaimed: "已回收验证检出", verification_checkout_reclaim_failed: "验证检出回收失败",
    environment_checked: "环境检查", command_requirements_checked: "命令授权检查",
    task_checkpoint_recorded: "记录检查点", output_invalid: "输出无效", candidate_preflight_failed: "候选预检失败",
    pending_task_invalidated: "待处理任务作废", pending_acceptance_invalidated: "待接受结果作废",
    broad_scope_warning: "范围过宽提示", scope_extended: "范围边界已扩大", proposal_rejected: "指挥提案已拒绝",
    proposal_plan_archived: "已归档被拒提案的计划文件",
    resume_config_changed: "恢复时调整配置"
  };

  function freshUi(runId) {
    return { runId: runId, tab: "dispatches", open: {}, fileFilter: "", files: null };
  }

  function connectionText(text, tone) {
    if (connectionLabel) {
      connectionLabel.textContent = text;
      connectionLabel.className = "conn" + (tone ? " tone-" + tone : "");
    }
  }

  // The server can be restarted on another state directory behind the same port: each response names its own,
  // so the header and the tab title follow the response whose content is shown.
  function located(observed) {
    return !!observed && typeof observed === "object" && typeof observed.state === "string";
  }
  function showBinding(observed) {
    if (!located(observed)) { return; }
    var basis = typeof observed.checkout === "string" && (observed.checkout_basis === "git" ||
      observed.checkout_basis === "path") ? observed.checkout_basis : null;
    var checkout = basis ? observed.checkout : null;
    var name = typeof observed.name === "string" && observed.name ? observed.name : observed.state;
    document.title = name + " · Harness 观察台";
    if (!bindingLabel) { return; }
    var text = (basis === "git" ? "检出 " + checkout : basis === "path" ? "检出（按路径推定）" + checkout
      : "检出 未知") + " · 状态目录 " + observed.state;
    bindingLabel.textContent = text;
    // The header shows at most three lines; the full text stays reachable by scrolling it or hovering.
    attr(bindingLabel, "title", text);
    attr(bindingLabel, "data-checkout", checkout === null ? "" : checkout);
    attr(bindingLabel, "data-checkout-basis", basis === null ? "" : basis);
    attr(bindingLabel, "data-state", observed.state);
  }
  // A file index depends only on the directory it was read from, so only the state paths are compared.
  function sameState(a, b) {
    return !!(a && b && a.observed && b.observed && typeof a.observed.state === "string" &&
      a.observed.state === b.observed.state);
  }

  function closeStream() {
    if (stream) { stream.close(); stream = null; }
    streamRun = null;
    if (refreshTimer) { clearTimeout(refreshTimer); refreshTimer = null; }
  }

  function subscription(current) {
    if (!document.getElementById("auto").checked || current.view !== "detail") {
      closeStream();
      connectionText(current.view === "detail" ? "自动更新已关闭" : "列表与文件使用手动刷新");
      return;
    }
    if (typeof EventSource === "undefined") {
      connectionText("浏览器不支持事件订阅，请手动刷新", "warn");
      return;
    }
    if (stream && streamRun === current.runId) { return; }
    closeStream();
    var source = new EventSource("/api/runs/" + encodeURIComponent(current.runId) + "/stream");
    stream = source;
    streamRun = current.runId;
    connectionText("正在连接观察台…", "info");
    function changed() {
      if (stream !== source) { return; }
      connectionText("已连接，等待运行变化", "ok");
      if (!refreshTimer) {
        refreshTimer = setTimeout(function () { refreshTimer = null; render(); }, 100);
      }
    }
    // ready arrives after registration; this reread closes the initial fetch race.
    source.addEventListener("ready", changed);
    source.addEventListener("change", changed);
    function unavailable() {
      if (stream !== source) { return; }
      closeStream();
      connectionText("事件订阅已断开；点击刷新重新连接", "bad");
    }
    source.addEventListener("unavailable", unavailable);
    source.onerror = unavailable;
  }

  // ----- DOM helpers (textContent/createElement only) -----

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }
  // Missing values render as UNAVAILABLE; callers skip optional parts explicitly.
  function put(parent, child) {
    if (child instanceof Node) { parent.appendChild(child); } else { parent.appendChild(document.createTextNode(show(child))); }
    return parent;
  }
  function optional(value) {
    return value === null || value === undefined || value === "" ? el("span", "muted", "—") : value;
  }
  // Bounded single-line excerpt; returns null when the text already fits on one line.
  function clip(value, limit) {
    var flat = value.replace(/\s+/g, " ").trim();
    var characters = Array.from(flat);
    var cut = characters.length > limit;
    return { text: cut ? characters.slice(0, limit).join("") + "…" : flat, more: cut || /\n/.test(value.trim()) };
  }
  function attr(node, name, value) { node.setAttribute(name, String(value)); return node; }
  function show(value) {
    if (value === null || value === undefined || value === "") { return UNAVAILABLE; }
    if (typeof value === "boolean") { return value ? "是" : "否"; }
    if (typeof value === "object") { return JSON.stringify(value); }
    return String(value);
  }
  function fmtTime(value) {
    if (typeof value !== "number" || !isFinite(value)) { return UNAVAILABLE; }
    var date = new Date(value * 1000);
    if (isNaN(date.getTime())) { return UNAVAILABLE; }
    return date.toLocaleString("zh-CN", { hour12: false });
  }
  function fmtAgo(value, base) {
    if (typeof value !== "number" || typeof base !== "number" || !isFinite(value) || !isFinite(base)) { return UNAVAILABLE; }
    var seconds = Math.max(0, base - value);
    if (seconds < 60) { return Math.floor(seconds) + " 秒前"; }
    if (seconds < 3600) { return Math.floor(seconds / 60) + " 分钟前"; }
    if (seconds < 86400) { return Math.floor(seconds / 3600) + " 小时前"; }
    return Math.floor(seconds / 86400) + " 天前";
  }
  function fmtBytes(value) {
    if (typeof value !== "number") { return UNAVAILABLE; }
    if (value < 1024) { return value + " B"; }
    if (value < 1048576) { return (value / 1024).toFixed(1) + " KiB"; }
    return (value / 1048576).toFixed(2) + " MiB";
  }
  function fmtDuration(start, end) {
    if (typeof start !== "number" || typeof end !== "number") { return UNAVAILABLE; }
    var seconds = Math.max(0, end - start);
    if (seconds < 60) { return seconds.toFixed(1) + " 秒"; }
    if (seconds < 3600) { return Math.floor(seconds / 60) + " 分 " + Math.round(seconds % 60) + " 秒"; }
    return Math.floor(seconds / 3600) + " 小时 " + Math.floor((seconds % 3600) / 60) + " 分";
  }
  function shortId(value) {
    return typeof value === "string" && value.length > 12 ? value.slice(0, 8) + "…" : show(value);
  }
  function link(text, hash) {
    var node = el("a", null, text);
    node.href = hash;
    return node;
  }
  function runHash(runId) { return "#/runs/" + encodeURIComponent(runId); }
  function fileHash(runId, path) { return runHash(runId) + "/files/" + path; }
  function table(headers, rows, scrollKey) {
    var wrap = el("div", "wrap");
    if (scrollKey) { attr(wrap, "data-scroll-key", "table:" + scrollKey); }
    var node = el("table");
    var thead = el("thead");
    var tr = el("tr");
    headers.forEach(function (name) { attr(tr.appendChild(el("th", null, name)), "scope", "col"); });
    thead.appendChild(tr);
    node.appendChild(thead);
    var tbody = el("tbody");
    rows.forEach(function (cells) {
      var row = el("tr");
      cells.forEach(function (value) { put(row.appendChild(el("td")), value); });
      tbody.appendChild(row);
    });
    node.appendChild(tbody);
    wrap.appendChild(node);
    return wrap;
  }
  function kv(pairs) {
    var dl = el("dl", "kv");
    pairs.forEach(function (pair) {
      dl.appendChild(el("dt", null, pair[0]));
      put(dl.appendChild(el("dd")), pair[1]);
    });
    return dl;
  }
  function card(title, cls, extra) {
    var node = el("section", "card" + (cls ? " " + cls : ""));
    var head = el("div", "card-head");
    head.appendChild(el("h2", null, title));
    if (extra) { put(head, extra); }
    node.appendChild(head);
    return node;
  }
  function notice(text, cls) {
    return el("p", cls || "muted", text);
  }
  function mono(text) {
    return el("span", "mono", show(text));
  }
  function list(items) {
    var ul = el("ul", "items");
    items.forEach(function (item) { put(ul.appendChild(el("li")), item); });
    return ul;
  }
  function badge(value, map, cls) {
    var entry = own(map, value);
    var node = el("span", (cls || "badge") + " tone-" + (entry ? entry[1] : "neutral"), entry ? entry[0] : show(value));
    if (typeof value === "string") { node.title = "原始值：" + value; }
    return node;
  }
  function chip(text, tone) { return el("span", "chip" + (tone ? " tone-" + tone : ""), text); }
  function line(cls) {
    var node = el("div", cls);
    for (var i = 1; i < arguments.length; i++) {
      if (arguments[i] === null || arguments[i] === undefined) { continue; }
      put(node, arguments[i]);
    }
    return node;
  }

  // A disclosure whose open state is remembered per run under a stable key.
  function disclosure(key, title, cls) {
    var state = ui;
    var node = el("details", "disclosure" + (cls ? " " + cls : ""));
    attr(node, "data-ui-key", key);
    var summary = el("summary");
    if (title !== null) { put(summary, title); }
    attr(summary, "data-ui-key", "summary:" + key);
    keyed["summary:" + key] = summary;
    node.appendChild(summary);
    if (state.open[key]) { node.open = true; }
    node.addEventListener("toggle", function () {
      state.open[key] = !!node.open;
      // Content rebuilt while closed could not take its position; apply it once it has a box.
      if (node.open) { restoreScroll(node); }
    });
    return node;
  }

  // Bounded excerpt by default; the original text stays available, unmodified, behind a disclosure.
  function longText(key, value, limit, cls) {
    var wrap = el("div", "longtext");
    if (typeof value !== "string" || value === "") {
      wrap.appendChild(el("p", (cls || "excerpt") + " muted", UNAVAILABLE));
      return wrap;
    }
    var cut = clip(value, limit);
    wrap.appendChild(el("p", cls || "excerpt", cut.text));
    if (cut.more) { wrap.appendChild(fullText(key, "查看完整原文", value)); }
    return wrap;
  }
  function fullText(key, title, value) {
    var box = disclosure(key, title + "（共 " + Array.from(value).length + " 字）", "fulltext");
    var pre = el("pre", "fulltext");
    attr(pre, "data-scroll-key", "text:" + key);
    pre.textContent = value;
    box.appendChild(pre);
    return box;
  }

  function getJSON(url) {
    return fetch(url, { cache: "no-store", credentials: "omit" }).then(function (response) {
      return response.text().then(function (text) {
        var body = null;
        try { body = JSON.parse(text); } catch (error) { body = null; }
        if (!response.ok) {
          var message = body && body.error ? body.error : text.slice(0, 200);
          var failure = new Error("HTTP " + response.status + "：" + message);
          failure.status = response.status;
          failure.observed = body && body.observed;
          throw failure;
        }
        return body;
      });
    });
  }

  function route() {
    var hash = location.hash || "#/";
    // "#", "#/" and "#//" all normalize to the list; addressable path components are never empty.
    var parts = hash.slice(1).split("/").filter(function (part) { return part !== ""; });
    if (parts.length === 0) { return { view: "list" }; }
    if (parts[0] === "runs" && parts.length === 2) { return { view: "detail", runId: parts[1] }; }
    if (parts[0] === "runs" && parts.length >= 4 && parts[2] === "files") {
      var rest = parts.slice(3).join("/");
      var tail = DEFAULT_TAIL;
      var query = rest.indexOf("?");
      if (query >= 0) {
        var value = parseInt(rest.slice(query + 1).replace(/^tail=/, ""), 10);
        rest = rest.slice(0, query);
        if (isFinite(value) && value >= 1 && value <= MAX_TAIL) { tail = value; }
      }
      return { view: "file", runId: parts[1], path: rest, tail: tail };
    }
    return { view: "unknown" };
  }

  function viewKey(current) {
    if (current.view === "detail") { return "detail:" + current.runId; }
    if (current.view === "file") { return "file:" + current.runId + "/" + current.path + "?" + current.tail; }
    return current.view;
  }

  function scrollY() { return typeof window.scrollY === "number" ? window.scrollY : 0; }
  function scrollTo(y) { if (typeof window.scrollTo === "function") { window.scrollTo(0, y); } }
  function within(node, parent) {
    while (node) { if (node === parent) { return true; } node = node.parentNode; }
    return false;
  }
  function captureFocus(region) {
    var active = document.activeElement;
    if (!active || typeof active.getAttribute !== "function" || (region && !within(active, region))) { return null; }
    var panel = active;
    while (panel && !(panel.getAttribute && panel.getAttribute("data-panel"))) { panel = panel.parentNode; }
    var saved = { key: active.getAttribute("data-ui-key"),
      fallback: panel ? "panel:" + panel.getAttribute("data-panel") : null };
    if (typeof active.selectionStart === "number" && typeof active.selectionEnd === "number") {
      saved.selection = [active.selectionStart, active.selectionEnd, active.selectionDirection || "none"];
    }
    return saved;
  }
  function refocus(saved) {
    if (!saved) { return; }
    var node = saved.key ? keyed[saved.key] : null;
    if (!node || !within(node, main)) { node = keyed[saved.fallback]; }
    if (!node || typeof node.focus !== "function") { return; }
    node.focus({ preventScroll: true });
    if (saved.selection && node.getAttribute("data-ui-key") === saved.key && typeof node.setSelectionRange === "function") {
      var length = String(node.value).length;
      try { node.setSelectionRange(Math.min(saved.selection[0], length), Math.min(saved.selection[1], length),
        saved.selection[2]); } catch (error) { /* unsupported type */ }
    }
  }

  function scrollContainers(root, visit) {
    var key = root.getAttribute && root.getAttribute("data-scroll-key");
    if (key) { visit(root, key); }
    Array.prototype.forEach.call(root.childNodes, function (child) { scrollContainers(child, visit); });
  }
  function tagOf(node) { return String(node.tagName || "").toLowerCase(); }
  // Only a box shown inside main has a real scroll position; hidden panels and closed disclosures read 0.
  function rendered(node) {
    var child = null;
    for (var n = node; n; child = n, n = n.parentNode) {
      if (n.hidden) { return false; }
      if (child && tagOf(n) === "details" && !n.open && tagOf(child) !== "summary") { return false; }
      if (n === main) { return typeof node.getClientRects !== "function" || node.getClientRects().length > 0; }
    }
    return false;
  }
  // Last known positions of the shown view's containers by stable key. Values of containers that are
  // currently hidden are kept, so a refresh or a deferred rebuild does not discard them.
  function captureScroll(root) {
    scrollContainers(root, function (node, key) {
      if (rendered(node)) { scrollMemory[key] = { top: node.scrollTop || 0, left: node.scrollLeft || 0 }; }
    });
  }
  function restoreScroll(root) {
    scrollContainers(root, function (node, key) {
      var saved = scrollMemory[key];
      if (saved && rendered(node)) { node.scrollTop = saved.top; node.scrollLeft = saved.left; }
    });
  }
  // Scroll events do not bubble; listen in the capture phase to track the user's latest position.
  main.addEventListener("scroll", function (event) {
    var node = event && event.target;
    var key = node && node.getAttribute ? node.getAttribute("data-scroll-key") : null;
    if (key && rendered(node)) { scrollMemory[key] = { top: node.scrollTop || 0, left: node.scrollLeft || 0 }; }
  }, true);

  // Preserve the reading position of the page and its independent scroll containers.
  function replaceMain(nodes, key) {
    var same = key !== undefined && key === shownKey;
    var y = scrollY();
    var focused = same ? captureFocus() : null;
    if (same) { captureScroll(main); } else if (key !== undefined) { scrollMemory = Object.create(null); }
    while (main.firstChild) { main.removeChild(main.firstChild); }
    nodes.forEach(function (node) { main.appendChild(node); });
    if (key !== undefined) {
      shownKey = key;
      scrollTo(same ? y : 0);
    }
    refocus(focused);
    if (same) { restoreScroll(main); }
  }

  function render() {
    var current = route();
    var sequence = ++renderSequence;
    var key = viewKey(current);
    subscription(current);
    if (key !== shownKey) {
      // A different view: never leave the previous route's content looking current.
      replaceMain([notice("载入中…")]);
      shownKey = "loading:" + key;
    }
    function currentResult(callback) {
      return function (data) { if (sequence === renderSequence) { callback(data); } };
    }
    var promise;
    if (current.view === "list") {
      promise = getJSON("/api/runs").then(currentResult(function (data) { renderList(data, key); }));
    } else if (current.view === "detail") {
      promise = getJSON("/api/runs/" + encodeURIComponent(current.runId)).then(currentResult(function (data) {
        renderDetail(current, data, sequence, key);
      }));
    } else if (current.view === "file") {
      var url = "/api/runs/" + encodeURIComponent(current.runId) + "/files/" + current.path +
        "?format=json&tail=" + current.tail;
      promise = getJSON(url).then(currentResult(function (data) { renderFile(current, data, key); }));
    } else {
      promise = Promise.resolve().then(currentResult(function () {
        replaceMain([errorCard("未知视图", "地址不是运行列表、运行详情或文件查看。")], key);
      }));
    }
    promise.catch(function (error) {
      if (sequence !== renderSequence) { return; }
      showBinding(error.observed);
      // This page reads one state directory; a run missing here may live in another checkout. A 404 that names no
      // directory leaves an earlier header in place, so its hint says only that nothing was found.
      var missing = error.status === 404 && (current.view === "detail" || current.view === "file");
      var hint = notice(!missing ? (error.status === 409 ? "当前版本不解释该 run 的台账；原始文件可用文件工具查看。" : "可稍后点击刷新重试。")
        : !located(error.observed) ? (current.view === "detail" ? "未找到这个 run。" : "未找到该 run 或文件。")
        : current.view === "detail" ? "本页只读取页首所示的状态目录，这个 run 不在其中，可能属于另一个检出。"
        : "该 run 或文件不在本页页首所示的状态目录里。", "hint");
      if (missing) { attr(hint, "data-not-found", "true"); }
      replaceMain([errorCard("读取失败：" + error.message, hint)], "error:" + key);
    });
  }

  function errorCard(message, hint) {
    var node = el("section", "card");
    attr(node, "role", "alert");
    node.appendChild(el("p", "error-text", message));
    if (hint) { node.appendChild(hint instanceof Node ? hint : notice(hint, "hint")); }
    node.appendChild(link("返回运行列表", "#/"));
    return node;
  }

  // ----- list -----

  function statusGroup(status) {
    if (status === "planning" || status === "running") { return "active"; }
    if (status === "blocked" || status === "interrupted" || status === "awaiting_approval" || status === "paused") {
      return "attention";
    }
    if (status === "completed" || status === "abandoned") { return "ended"; }
    return "other";
  }

  function renderList(data, key) {
    keyed = {};
    sampledLabel.textContent = "采样时间 " + fmtTime(data.sampled_at);
    showBinding(data.observed);
    var nodes = [];
    var runs = data.runs.slice().sort(function (a, b) {
      var x = typeof a.last_event_time === "number" ? a.last_event_time : -Infinity;
      var y = typeof b.last_event_time === "number" ? b.last_event_time : -Infinity;
      return y - x;
    });
    var head = el("section", "card");
    var top = el("div", "card-head");
    top.appendChild(el("h2", null, "运行列表（" + runs.length + "）"));
    top.appendChild(el("span", "small muted", "按最近事件排序；状态为台账记录值"));
    head.appendChild(top);
    if (runs.length === 0) {
      var empty = el("div", "empty");
      empty.appendChild(el("p", null, "还没有可读取的运行。"));
      empty.appendChild(el("p", "small", "在目标项目执行 run 后会出现在这里。"));
      head.appendChild(empty);
      nodes.push(head);
    } else {
      var counts = { attention: 0, active: 0, ended: 0, other: 0 };
      runs.forEach(function (run) { counts[statusGroup(run.status)] += 1; });
      var stats = el("div", "stats");
      stats.appendChild(chip("需要关注 " + counts.attention, counts.attention ? "warn" : null));
      stats.appendChild(chip("进行中（台账） " + counts.active, counts.active ? "info" : null));
      stats.appendChild(chip("已结束 " + counts.ended));
      if (counts.other) { stats.appendChild(chip("其他状态 " + counts.other)); }
      head.appendChild(stats);
      var grid = el("div", "runs");
      runs.forEach(function (run) { grid.appendChild(runCard(run, data.sampled_at)); });
      head.appendChild(grid);
      nodes.push(head);
    }
    if (data.skipped.length || data.incomplete.length || data.unsupported.length) {
      var diag = el("section", "card");
      var box = disclosure("list:diagnostics", "台账诊断：跳过 " + data.skipped.length + " 个，字段不完整 " +
        data.incomplete.length + " 个，不支持的台账版本 " + data.unsupported.length + " 个", "block");
      if (data.unsupported.length) {
        // Another ledger version: only its path and version, never its fields.
        box.appendChild(el("h3", null, "不支持的台账版本"));
        box.appendChild(list(data.unsupported.map(function (item) { return item.path + "：" + item.reason; })));
      }
      if (data.skipped.length) {
        box.appendChild(el("h3", null, "已跳过的台账"));
        box.appendChild(list(data.skipped.map(function (item) { return item.path + "：" + item.reason; })));
      }
      if (data.incomplete.length) {
        box.appendChild(el("h3", null, "字段不完整的台账"));
        box.appendChild(list(data.incomplete));
      }
      diag.appendChild(box);
      nodes.push(diag);
    }
    replaceMain(nodes, key);
  }

  function runCard(run, sampled) {
    var node = el("article", "run-card");
    attr(node, "data-status", typeof run.status === "string" ? run.status : "");
    node.appendChild(line("item-head", badge(run.status, RUN_STATUS), mono(run.id)));
    var title = el("h3");
    var goal = typeof run.goal === "string" && run.goal.trim() ? run.goal : null;
    var cut = goal ? clip(goal, TEXT_EXCERPT) : null;
    title.appendChild(link(cut ? cut.text : "（目标不可用）" + show(run.id), runHash(run.run_dir)));
    node.appendChild(title);
    var meta = el("div", "meta-line");
    var when = el("span", null, "最近事件 " + fmtAgo(run.last_event_time, sampled));
    when.title = fmtTime(run.last_event_time);
    meta.appendChild(when);
    meta.appendChild(line(null, "分支 ", mono(run.branch)));
    meta.appendChild(el("span", null, "台账版本 " + show(run.schema_version)));
    node.appendChild(meta);
    if (cut && cut.more) { node.appendChild(fullText("list:goal:" + run.run_dir, "查看完整目标", goal)); }
    return node;
  }

  // ----- detail -----

  function lastDispatchFor(dispatches, taskId) {
    for (var i = dispatches.length - 1; i >= 0; i--) {
      if (dispatches[i].task_id === taskId && dispatches[i].role !== "verification") { return dispatches[i]; }
    }
    return null;
  }

  function dispatchSummary(row, accepted) {
    var parts = [(own(ROLE, row.role) || show(row.role)) + (row.kind ? " · " + row.kind : "")];
    var status = own(DISPATCH_STATUS, row.status);
    parts.push("调用状态 " + (status ? status[0] : show(row.status)));
    if (row.process_state) { parts.push("进程记录 " + (own(PROCESS_STATE, row.process_state) || row.process_state)); }
    if (row.role === "worker" && row.worker_outcome) {
      parts.push((own(OUTCOME, row.worker_outcome) || row.worker_outcome) + (accepted ? "" : "（尚未接受）"));
    }
    return parts.join(" · ");
  }

  function resumeHint(runId, args) {
    var node = el("p", "hint", "常用出口：");
    node.appendChild(el("code", null, "resume " + runId + " " + args));
    return node;
  }

  // A call failure's facts (display only): labels, HTTP status, process exit, work attempt; null when it has none.
  var HTTP_STATE = { missing: "缺失", "null": "null", invalid: "无效" };
  function callFacts(data) {
    var parts = [], hidden = Array.isArray(data.unrecognized_labels) ? data.unrecognized_labels : [];
    ["api_error", "api_error_type", "terminal_reason"].forEach(function (name) {
      if (hidden.indexOf(name) >= 0) { parts.push(name + "：未识别"); }
      else if (typeof data[name] === "string") { parts.push(name + "：" + data[name]); }
    });
    var http = own(HTTP_STATE, data.http_status_state);
    if (http) { parts.push("HTTP 状态：" + http); }
    else if (typeof data.http_status === "number") { parts.push("HTTP 状态：" + data.http_status); }
    if (typeof data.exit_confirmed === "boolean") { parts.push("进程退出：" + (data.exit_confirmed ? "已确认" : "未确认")); }
    if (typeof data.attempt_charged === "boolean") { parts.push("工作尝试：" + (data.attempt_charged ? "已计" : "未计")); }
    return parts.length ? el("div", "item-sub", parts.join(" · ")) : null;
  }

  // Show the applicable grant or limit only when the request has a recognized kind and a usable target.
  function continuationHint(request, runId) {
    var kind = request ? request.kind : null;
    if (kind === "commands") { return "在目标仓库的 .harness/project.toml 的 permissions.worker_commands 追加请求的精确命令（目录与 argv）后普通 resume 继续；需要先修正时可拒绝该请求。"; }
    if (kind === "budget") {
      var seconds = request.minimum_timeout_seconds;
      if (Number.isInteger(seconds) && seconds > 0 && seconds <= MAX_REQUEST_SECONDS) {
        return "运行 resume " + runId + " --limit agent_timeout_seconds=" + seconds + " 继续；需要先修正时可拒绝该请求。";
      }
      return "请求所需的时限不可用；请核对请求原文的 minimum_timeout_seconds，再确定 agent_timeout_seconds 的目标值。";
    }
    return "续作请求的类型或内容无法识别。请核对保存的请求，再决定是否拒绝该请求。";
  }

  // Only what needs the operator now; a recorded quota wait, the rework record and call errors are shown where they belong.
  function attentionItems(data, run, summary) {
    var items = [];
    function add(tone, title, body) { items.push({ tone: tone, title: title, body: body }); }
    if (data.ledger_error) { add("bad", "台账无法读取", [notice(data.ledger_error, "error-text")]); }
    if (data.summary_error) {
      add("bad", "状态摘要失败", [notice(data.summary_error, "error-text"), notice("其余区块按原始字段尽量给出。", "hint")]);
    }
    var stop = summary.stop;
    if (stop && stop.kind !== "plan_approval") {
      add(stop.exit_code === 130 ? "warn" : "bad", "停止：" + stop.title + "（" + stop.kind + "/" + stop.reason + "）",
        [stop.detail ? notice(stop.detail, "error-text") : null, callFacts(stop.data || {})].concat((stop.exits || []).map(function (command) {
          var node = el("p", "hint", "出口：");
          node.appendChild(el("code", null, command));
          return node;
        })).filter(function (node) { return node !== null; }));
    } else if (run.status === "blocked") {
      add("bad", "运行已阻断", [notice("台账状态为 blocked，可在调用记录和事件日志中查看原因。")]);
    }
    if (run.status === "interrupted" && !(stop && stop.kind === "interrupted")) {
      add("warn", "运行已中断", [notice("不会自动继续，需要显式恢复。")]);
    }
    if (run.status === "paused") { add("warn", "运行已暂停", [notice("不会自动继续，需要显式恢复。")]); }
    var pendingPlan = summary.pending_plan;
    if (pendingPlan) {
      var planRows = pendingPlan.error
        ? [notice("待定首版不可用：" + pendingPlan.error, "error-text")]
        : [line("item-sub", pendingPlan.kind === "supplied" ? "供给计划" : "指挥计划", " · 请求 ",
          mono(pendingPlan.request_id), pendingPlan.approved ? " · 已登记批准" : null),
          pendingPlan.reason ? notice(pendingPlan.reason) : null,
          longText("plan:" + pendingPlan.request_id, JSON.stringify(pendingPlan.tasks, null, 2), TEXT_EXCERPT)];
      add(pendingPlan.error ? "warn" : "info", "待定首版计划", planRows.filter(function (node) { return node !== null; }));
    }
    if (run.status === "awaiting_approval") {
      var bounds = summary.scope;
      add("warn", "计划等待批准", [notice("普通恢复不会批准计划。"),
        bounds ? notice(bounds.declared ? "范围边界：" + bounds.entries.join("、") +
          "；计划模式是否在边界内见 status 的 scope_summary（分组只做导航）" : "范围边界未声明：首版计划不受边界约束", "hint") : null,
        pendingPlan && !pendingPlan.error
          ? resumeHint(data.id, "--approve-plan " + pendingPlan.request_id) : null].filter(function (node) { return node !== null; }));
    }
    (summary.pending_decisions || []).forEach(function (item, index) {
      add("warn", "等待操作者决定" + (item.task_id ? "：" + item.task_id : ""), [
        longText("decision:" + show(item.id), item.question, TEXT_EXCERPT),
        line("item-sub", "请求 ", mono(item.id), " · 类型 " + show(item.kind) + " · 产物 ", mono(item.artifact)),
        resumeHint(data.id, "--operator-decision FILE")]);
    });
    var blocker = summary.last_environment_blocker;
    if (blocker && !blocker.stale) {
      add("bad", "当前环境阻断" + (blocker.task_id ? "：" + blocker.task_id : ""), [
        blocker.blockers && blocker.blockers.length ? list(blocker.blockers.map(function (text, index) {
          return longText("env:" + show(blocker.dispatch_id) + ":" + index, text, TEXT_EXCERPT);
        })) : notice("阻断项不可用"),
        line("item-sub", "来源调用 ", mono(blocker.dispatch_id),
          blocker.latest_update_id ? " · 最新环境更新 " + blocker.latest_update_id : null),
        resumeHint(data.id, "--environment-update FILE")]);
    }
    if (summary.missing_command_requirements) {
      add("warn", "缺失命令授权", [list(Object.keys(summary.missing_command_requirements).map(function (task) {
        return line(null, task + "：", mono(summary.missing_command_requirements[task]));
      })), notice("在目标仓库的 .harness/project.toml 的 permissions.worker_commands 追加这些精确命令（目录与 argv）后，普通 resume 即可重检。", "hint")]);
    }
    if (summary.continuation) {
      var cont = summary.continuation;
      add("warn", cont.state === "revision_pending" ? "续作请求已拒绝，等待修订" : "worker 请求续作授权", [
        line("item-sub", "任务 " + show(cont.task_id) + " · 状态 " + show(cont.state)),
        cont.request ? longText("continuation:request", JSON.stringify(cont.request), TEXT_EXCERPT) : null,
        cont.state === "revision_pending" ? null : notice(continuationHint(cont.request, data.id), "hint"),
        cont.state === "revision_pending" ? null : resumeHint(data.id, "--reject-request FILE")]);
    }
    items.sort(function (a, b) { return (a.tone === "bad" ? 0 : 1) - (b.tone === "bad" ? 0 : 1); });
    return items;
  }

  function present(value) { return value === null || value === undefined ? "" : value; }
  // A table's own entry for a ledger value, so that "constructor" or "__proto__" is shown as written.
  function own(table, key) { return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined; }
  function idMono(value) {
    var node = mono(shortId(value));
    if (typeof value === "string") { node.title = value; }
    return node;
  }

  // The step the ledger last recorded, in wording of its own: DISPATCH_STATUS and PROCESS_STATE say "running",
  // which next to the run ID reads as a live process; the page never probes one.
  var STAGE_PROCESS = { prepared: "已登记，未启动", starting: "启动未确认", running: "已记录启动", exited: "已记录退出" };
  var STAGE_STEP = {
    task_verification: "记录的阶段：任务验证", task_review: "记录的阶段：任务审阅",
    task_acceptance: "记录的阶段：任务接受与接受后的收尾", final_verification: "记录的阶段：整体验证",
    final_review: "记录的阶段：整体审阅", between_steps: "台账未记录更具体的阶段"
  };
  function stageMarker(stage, wait) {
    var node = el("span", "stage");
    attr(node, "data-stage", present(stage.step));
    attr(node, "data-stage-task", present(stage.task_id));
    attr(node, "data-stage-attempt", present(stage.attempt));
    attr(node, "data-stage-process", present(stage.process_state));
    node.title = "台账最后记录的阶段；页面不探测进程，不说明进程此刻是否仍在执行";
    if (stage.step === "dispatch") {
      put(node, "最后记录的派发：" + (own(ROLE, stage.role) || show(stage.role)) + (stage.kind ? " · " + stage.kind : "") +
        " · 进程记录 " + (stage.process_state ? own(STAGE_PROCESS, stage.process_state) || stage.process_state : UNAVAILABLE) + " · ");
      node.appendChild(idMono(stage.dispatch_id));
    } else if (stage.step === "quota_wait") {
      wait = wait || {};
      put(node, "等待记录：额度 " + show(wait.window) + "，等到 " + show(wait.until));
      if (stage.dispatch_id) { put(node, " · "); node.appendChild(idMono(stage.dispatch_id)); }
    } else {
      put(node, own(STAGE_STEP, stage.step) || show(stage.step));
    }
    if (stage.task_id) { put(node, " · 任务 " + stage.task_id); }
    if (typeof stage.attempt === "number") { put(node, " · 第 " + stage.attempt + " 次尝试"); }
    return node;
  }

  // A record, not a liveness proof: a killed process leaves it behind until the next resume.
  function quotaWaitNote(wait) {
    var box = el("div", "alert tone-info");
    attr(box, "data-quota-wait", "true");
    box.appendChild(el("h3", null, "额度等待记录：" + show(wait.window)));
    box.appendChild(line("item-sub", "等到 " + show(wait.until) + " · 重置时刻 " + show(wait.resets_at) + " · 来源调用 ",
      mono(wait.source_dispatch_id)));
    box.appendChild(notice("记录于 " + show(wait.recorded_at) + "；台账不证明 Harness 进程仍在等待（被强杀时遗留，下一次进入执行时清除）。", "hint"));
    box.appendChild(notice("要取消等待：中断该进程（Ctrl-C 或 SIGTERM），之后普通 resume。", "hint"));
    return box;
  }

  // The rework record (status RUN's rework) states ledger facts: history to judge by, not an item to act on now.
  // Its outcomes are the ledger's words; an attempt in flight is named as recorded, never as a live process.
  var REWORK_OUTCOME = {
    running: "未结束（台账）", verifying: "验证阶段（台账）", reviewing: "审阅阶段（台账）", rejected: "否决",
    invalidated: "审阅记录已失效", approved: "批准", approval_not_accepted: "批准未被接受", no_review: "无审阅记录",
    rejected_by_operator: "批准被所有者退回", verification_failed: "整体验证失败", left_rejected: "拒绝后候选已变化"
  };
  var OWNER_CHOICE = { accept: "所有者接受了这份批准", reject: "所有者退回了这份批准" };
  var IN_FLIGHT = ["running", "verifying", "reviewing"];
  var REWORKED = ["rejected", "invalidated", "no_review", "rejected_by_operator"];
  var ATTEMPT_ROWS = 10;
  var RECENT_SIZES = 5;
  function objects(value) { return Array.isArray(value) ? value.filter(function (item) { return item && typeof item === "object"; }) : []; }
  function sizeOf(row) { return row.size && typeof row.size === "object" ? row.size : null; }
  function lines(size) {
    return "+" + show(size.added_lines) + "/−" + show(size.deleted_lines) +
      (typeof size.binary_files === "number" && size.binary_files > 0 ? "（另有 " + size.binary_files + " 个二进制文件）" : "");
  }
  function signed(value) { return typeof value === "number" && value > 0 ? "+" + value : show(value); }
  function excerpt(value) {
    if (Array.isArray(value)) { value = value.join("；"); }
    return typeof value === "string" && value.trim() ? clip(value, TEXT_EXCERPT).text : "（空）";
  }
  function outcomeNode(outcome) {
    var node = el("span", null, own(REWORK_OUTCOME, outcome) || show(outcome));
    attr(node, "data-outcome", present(outcome));
    return node;
  }
  // An attempt's conclusion, and the owner's choice on a review conflict where the ledger records one: the choice
  // file is named, not read; a rejection keeps its reason on the record it voided.
  function conclusion(row) {
    var choice = row.operator_choice && typeof row.operator_choice === "object" ? row.operator_choice : null;
    if (!choice) { return outcomeNode(row.outcome); }
    var note = line("item-sub", own(OWNER_CHOICE, choice.choice) || "所有者的选择：" + show(choice.choice),
      typeof choice.reason === "string" ? "，理由：" + excerpt(choice.reason) : null, " · 选择文件 ", mono(choice.artifact));
    attr(note, "data-operator-choice", present(choice.choice));
    return line(null, outcomeNode(row.outcome), note);
  }
  // The attempt still in its stage per the ledger: its unjudged findings are unobserved, not left unjudged.
  function pendingAttempt(attempts) {
    var last = attempts[attempts.length - 1];
    return last && IN_FLIGHT.indexOf(last.outcome) >= 0 ? last.attempt : null;
  }
  function reworkSizes(attempts) {
    var sized = attempts.filter(sizeOf);
    var box = el("div");
    attr(box, "data-rework-sizes", "true");
    if (sized.length) {
      var last = sized[sized.length - 1];
      var first = sized.filter(function (row) { return row.size.base_commit === last.size.base_commit; })[0];
      var head = el("p", null, "候选规模（相对任务基线）：" + (first === last ? "" : "第 " + show(first.attempt) + " 次 " +
        lines(first.size) + " → ") + "第 " + show(last.attempt) + " 次 " + lines(last.size));
      attr(head, "data-size-first", present(first.attempt));
      attr(head, "data-size-latest", present(last.attempt));
      box.appendChild(head);
    } else {
      box.appendChild(el("p", null, "候选规模：无候选测量"));
    }
    var recent = el("p", "item-sub", "最近 " + Math.min(RECENT_SIZES, attempts.length) + " 次：");
    attempts.slice(-RECENT_SIZES).forEach(function (row, index) {
      var size = sizeOf(row);
      var item = el("span", null, (index ? "；" : "") + "第 " + show(row.attempt) + " 次 " + (size ? lines(size) : "无候选测量"));
      attr(item, "data-size-attempt", present(row.attempt));
      attr(item, "data-size-measured", !!size);
      if (size && !row.change && sized.indexOf(row) > 0) {
        put(item, "（基线变了，不比较）");
        attr(item, "data-base-changed", "true");
      }
      recent.appendChild(item);
    });
    box.appendChild(recent);
    return box;
  }
  function reworkFindings(record, attempts) {
    var pending = pendingAttempt(attempts);
    var open = objects(record.findings).filter(function (row) { return row.status === "open"; });
    var streak = function (row) { return typeof row.open_streak === "number" ? row.open_streak : 0; };
    open.sort(function (a, b) { return streak(b) - streak(a); });
    var box = el("div");
    attr(box, "data-rework-open", open.length);
    box.appendChild(el("p", null, "仍开着的问题：" + (open.length ? open.length + " 条" : "无")));
    if (!open.length) { return box; }
    var ul = el("ul", "items");
    open.forEach(function (row) {
      var li = el("li");
      attr(li, "data-finding", show(row.review_dispatch_id) + "#" + show(row.finding_index));
      attr(li, "data-open-streak", present(row.open_streak));
      var basis = row.basis && typeof row.basis === "object" ? row.basis : {};
      li.appendChild(line("item-head", mono(row.label), el("span", "item-sub", "出处 " + show(basis.kind) +
        (basis.ref ? " · " + show(basis.ref) : ""))));
      li.appendChild(el("p", "excerpt", excerpt(row.message)));
      var since = row.open_streak_since_attempt, judged = objects(row.judgments).some(function (item) {
        return item.attempt === pending && item.counted === true; });
      var counted = el("div", "item-sub", "第 " + show(row.raised_attempt) + " 次提出 · 连续 " + show(row.open_streak) + " 个候选判 open");
      if (since !== null && since !== undefined) {
        put(counted, "（自第 " + show(since) + " 次；其间 " + show(row.unobserved_in_streak) + " 个候选未判定");
        if (pending !== null && !judged) {
          put(counted, "，含台账中尚无结论的第 " + show(pending) + " 次");
          attr(li, "data-unobserved-pending", present(pending));
        }
        put(counted, "）");
      }
      put(counted, " · 重开 " + show(row.reopened) + " 次");
      li.appendChild(counted);
      li.appendChild(line("item-sub", "来源：审阅原件 ", mono(row.artifact), " · 审阅 ", idMono(row.review_dispatch_id)));
      var latest = row.latest && typeof row.latest === "object" ? row.latest : null;
      // The judging review's original lies where every returned result does: under its dispatch in the run directory.
      var original = latest && typeof latest.review_dispatch_id === "string" ? "dispatches/" + latest.review_dispatch_id +
        "/returned-result.json" : null;
      li.appendChild(latest ? line("item-sub", "最新判定：第 " + show(latest.attempt) + " 次 " + show(latest.written) +
        " · 来源：审阅原件（运行目录下） ", mono(original), " · 审阅 ", idMono(latest.review_dispatch_id), "：" + excerpt(latest.evidence))
        : el("div", "item-sub", "尚无计入的判定"));
      ul.appendChild(li);
    });
    box.appendChild(ul);
    return box;
  }
  function findingStatement(row) {
    var item = el("li");
    attr(item, "data-finding", show(row.review_dispatch_id) + "#" + show(row.finding_index));
    item.appendChild(line("item-head", mono(row.label), mono(row.location)));
    item.appendChild(el("p", "excerpt", excerpt(row.message)));
    item.appendChild(line("item-sub", idMono(row.review_dispatch_id), " #", show(row.finding_index)));
    return item;
  }
  function waivedRework(record) {
    var rows = objects(record.findings).filter(function (row) { return row.status === "waived"; });
    if (!rows.length) { return null; }
    var box = el("div");
    attr(box, "data-rework-waived", rows.length);
    box.appendChild(el("p", null, "已裁定的问题：" + rows.length + " 条"));
    var list = el("ul", "items");
    rows.forEach(function (row) {
      var item = findingStatement(row);
      item.appendChild(line("item-sub", "裁定 ", idMono(row.waiver_id)));
      list.appendChild(item);
    });
    box.appendChild(list);
    return box;
  }
  function newBlocking(row) {
    var kinds = row.new_by_basis && typeof row.new_by_basis === "object" ? row.new_by_basis : {};
    var parts = Object.keys(kinds).map(function (kind) { return kind + " " + show(kinds[kind]); });
    return show(row.new_blocking) + (parts.length ? "（" + parts.join("、") + "）" : "");
  }
  function unobserved(row) {
    var pending = IN_FLIGHT.indexOf(row.outcome) >= 0;
    var node = el("span", null, show(row.unobserved) + (pending ? "（这次尝试尚无结论）" : ""));
    attr(node, "data-unobserved", present(row.unobserved));
    if (pending) { attr(node, "data-pending", "true"); }
    return node;
  }
  // The latest rows in a table, the earlier ones behind a disclosure.
  function attemptTable(key, attempts, headers, cells) {
    var holder = el("div");
    holder.appendChild(table(headers, attempts.slice(-ATTEMPT_ROWS).map(cells), key));
    var earlier = attempts.slice(0, -ATTEMPT_ROWS);
    if (earlier.length) {
      var more = disclosure(key + ":earlier", "展开更早的 " + earlier.length + " 次尝试");
      more.appendChild(table(headers, earlier.map(cells), key + ":earlier"));
      holder.appendChild(more);
    }
    return holder;
  }
  function taskRework(id, record) {
    var attempts = objects(record.attempts), sized = attempts.filter(sizeOf);
    var budget = record.work_attempts && typeof record.work_attempts === "object" ? record.work_attempts : {};
    var box = el("div", "alert tone-info");
    attr(box, "data-rework-item", "task:" + id);
    box.appendChild(el("h3", null, "任务 " + id + " · 工作尝试 已用 " + show(budget.used) + " / 上限 " + show(budget.limit) +
      "（剩余 " + show(budget.remaining) + "）"));
    box.appendChild(reworkSizes(attempts));
    box.appendChild(reworkFindings(record, attempts));
    var waived = waivedRework(record);
    if (waived) { box.appendChild(waived); }
    box.appendChild(attemptTable("rework-task:" + id, attempts, ["尝试", "规模", "相对变化", "新阻断（按出处）", "解决", "重开",
      "仍 open", "未判定", "结论", "指挥决定", "已裁定"], function (row) {
      var size = sizeOf(row), change = row.change && typeof row.change === "object" ? row.change : null;
      var decision = row.decision && typeof row.decision === "object" ? row.decision : null;
      var interrupted = !row.exempt && (row.termination_reason === "cancelled" || row.termination_reason === "interrupted");
      return [show(row.attempt) + (row.exempt ? "（豁免）" : interrupted ? " · 这次调用期间 Harness 被中断（已计一次）" : ""), size ? lines(size) + " · " + fmtBytes(size.diff_bytes) : "无候选测量",
        change ? "相对第 " + show(change.from_attempt) + " 次：新增 " + signed(change.added_lines) + "，删除 " + signed(change.deleted_lines)
          : size && sized.indexOf(row) > 0 ? "基线变了，不比较" : optional(null),
        newBlocking(row), row.resolved, row.reopened, row.still_open, unobserved(row), conclusion(row),
        decision ? line(null, show(decision.action) + " · " + excerpt(decision.reason) + " · ", idMono(decision.dispatch_id)) : optional(null),
        row.waived];
    }));
    return box;
  }
  function finalRework(record) {
    var attempts = objects(record.attempts);
    var box = el("div", "alert tone-info");
    attr(box, "data-rework-item", "final");
    var budget = record.final_rejections || {};
    box.appendChild(el("h3", null, "整体否决 已用 " + show(budget.used) + " / 上限 " + show(budget.limit) +
      "（剩余 " + show(budget.remaining) + "）"));
    box.appendChild(reworkFindings(record, attempts));
    var waived = waivedRework(record);
    if (waived) { box.appendChild(waived); }
    box.appendChild(attemptTable("rework-final", attempts, ["整体尝试", "HEAD", "审阅批数", "新阻断（按出处）", "解决", "重开",
      "仍 open", "未判定", "结论", "已裁定", "重审来源"], function (row) {
      return [show(row.attempt), mono(row.head), objects(row.reviews).length, newBlocking(row), row.resolved, row.reopened,
        row.still_open, unobserved(row), conclusion(row), row.waived, optional(row.rereview_of)];
    }));
    return box;
  }
  function unavailableItem(key, title, reason) {
    var box = el("div", "alert tone-info");
    attr(box, "data-rework-item", key);
    attr(box, "data-unavailable", "true");
    box.appendChild(el("h3", null, title));
    box.appendChild(el("p", null, "返工记录不可用：" + show(reason)));
    return box;
  }
  // Until the run ends: each unaccepted task with a rejected, invalidated, unreviewed or owner-returned attempt, and
  // the whole run once it was rejected; an item that cannot be computed is shown as unavailable on its own.
  function reworkSection(rework, run, accepted) {
    if (!rework || typeof rework !== "object") { return null; }
    if (rework.unavailable !== undefined) {
      var unavailable = el("p", "alert tone-info", "返工记录不可用：" + show(rework.unavailable));
      attr(unavailable, "data-rework", "true");
      return unavailable;
    }
    if (run.status === "completed" || run.status === "abandoned") { return null; }
    var tasks = rework.tasks && typeof rework.tasks === "object" ? rework.tasks : {};
    var items = [];
    Object.keys(tasks).forEach(function (id) {
      var record = tasks[id];
      if (!record || typeof record !== "object") { return; }
      if (record.unavailable !== undefined) {
        if (accepted.indexOf(id) < 0) { items.push(unavailableItem("task:" + id, "任务 " + id, record.unavailable)); }
      } else if (!record.accepted && objects(record.attempts).some(function (row) { return REWORKED.indexOf(row.outcome) >= 0; })) {
        items.push(taskRework(id, record));
      }
    });
    var final = rework.final && typeof rework.final === "object" ? rework.final : null;
    if (final && final.unavailable !== undefined) { items.push(unavailableItem("final", "整体验收", final.unavailable)); }
    else if (final && objects(final.attempts).some(function (row) { return row.outcome === "rejected" || row.outcome === "left_rejected"; })) {
      items.push(finalRework(final));
    }
    if (!items.length) { return null; }
    var section = card("返工记录");
    attr(section, "data-rework", "true");
    var alerts = el("div", "alerts");
    items.forEach(function (item) { alerts.appendChild(item); });
    section.appendChild(alerts);
    section.appendChild(notice("只读台账；不改变预算、权限或验收。", "hint"));
    return section;
  }

  function metric(label, value, note, extra) {
    var node = el("div", "metric");
    node.appendChild(el("p", "metric-label", label));
    var holder = el("div", "metric-value");
    put(holder, value);
    node.appendChild(holder);
    if (extra) { node.appendChild(extra); }
    if (note) { put(node.appendChild(el("p", "metric-note")), note); }
    return node;
  }

  // Event names are observations; invoked comes from the ledger write they follow.
  function eventLabel(record) {
    if (record.event === "dispatch_finished" && record.invoked === true) { return "调用结束"; }
    if (record.event === "dispatch_finished" && record.invoked === false) { return "派发结束（未调用）"; }
    return own(EVENT, record.event) || show(record.event);
  }

  function renderDetail(current, data, sequence, key) {
    if (ui.runId !== current.runId) { ui = freshUi(current.runId); }
    var state = ui;
    keyed = {};
    sampledLabel.textContent = "采样时间 " + fmtTime(data.sampled_at);
    showBinding(data.observed);
    var nodes = [];
    var run = data.run || {};
    var summary = data.summary || {};
    var tasks = data.tasks || [];
    var dispatches = data.dispatches || [];
    var records = data.events && data.events.records ? data.events.records : [];
    var acceptedCount = tasks.filter(function (task) { return task.accepted; }).length;
    var currentTask = null;
    tasks.forEach(function (task) { if (task.id === run.current_task) { currentTask = task; } });
    var currentDispatch = run.current_task ? lastDispatchFor(dispatches, run.current_task) : null;
    if (currentDispatch) {
      currentDispatch = Object.assign({}, currentDispatch, { accepted: !!(currentTask && currentTask.accepted) });
    }

    // Hero: what this run is, in one glance.
    var hero = el("section", "card hero");
    var crumbs = el("p", "crumbs");
    crumbs.appendChild(link("← 全部运行", "#/"));
    hero.appendChild(crumbs);
    var stage = summary.ledger_stage && typeof summary.ledger_stage === "object" ? summary.ledger_stage : null;
    hero.appendChild(line("hero-top", data.run ? badge(run.status, RUN_STATUS) : chip("台账不可用", "bad"),
      mono(data.id), stage ? stageMarker(stage, summary.quota_wait) : null));
    if (summary.quota_wait) { hero.appendChild(quotaWaitNote(summary.quota_wait)); }
    var goal = typeof run.goal === "string" && run.goal.trim() ? run.goal : null;
    var goalCut = goal ? clip(goal, GOAL_EXCERPT) : null;
    hero.appendChild(el("h2", null, goalCut ? goalCut.text : "运行 " + data.id));
    if (goalCut && goalCut.more) { hero.appendChild(fullText("goal", "查看完整目标原文", goal)); }
    var meta = el("div", "meta-line");
    meta.appendChild(line(null, "分支 ", mono(run.branch)));
    meta.appendChild(el("span", null, "指挥 " + show(run.commander)));
    meta.appendChild(el("span", null, "运行时长（按事件） " + fmtDuration(data.timing && data.timing.first_event_time,
      data.timing && data.timing.last_event_time)));
    hero.appendChild(meta);
    nodes.push(hero);

    // Attention first: errors, decisions and active blockers are never behind a closed control.
    var items = attentionItems(data, run, summary);
    if (items.length) {
      var attention = card("需要处理（" + items.length + "）", "attention" +
        (items.some(function (item) { return item.tone === "bad"; }) ? " has-bad" : ""));
      attr(attention, "data-attention", "true");
      attr(attention, "aria-label", "需要处理的问题");
      var alerts = el("div", "alerts");
      items.forEach(function (item) {
        var box = el("div", "alert tone-" + item.tone);
        box.appendChild(el("h3", null, item.title));
        item.body.forEach(function (part) { if (part !== null && part !== undefined) { put(box, part); } });
        alerts.appendChild(box);
      });
      attention.appendChild(alerts);
      nodes.push(attention);
    }
    var rework = reworkSection(summary.rework, run, Array.isArray(summary.accepted_tasks) ? summary.accepted_tasks : []);
    if (rework) { nodes.push(rework); }

    // Overview metrics.
    var metrics = el("div", "metrics");
    attr(metrics, "data-overview", "true");
    metrics.appendChild(metric("台账状态", data.run ? badge(run.status, RUN_STATUS) : UNAVAILABLE,
      "台账记录值，未探测进程"));
    var bar = el("progress", tasks.length && acceptedCount === tasks.length ? "tone-ok" : null);
    bar.max = Math.max(1, tasks.length);
    bar.value = acceptedCount;
    attr(bar, "aria-label", "已接受任务 " + acceptedCount + " / " + tasks.length);
    attr(bar, "data-progress", "tasks");
    metrics.appendChild(metric("任务进度", acceptedCount + " / " + tasks.length + " 已接受",
      tasks.length ? null : "台账中还没有任务", bar));
    metrics.appendChild(metric("当前任务", run.current_task ? run.current_task : "无",
      currentTask ? (currentTask.title ? clip(currentTask.title, 60).text : null) : (run.current_task ? "任务不在列表中" : null)));
    var last = records.length ? records[records.length - 1] : null;
    var lastNode = metric("最近观测", fmtAgo(data.timing && data.timing.last_event_time, data.sampled_at),
      last ? eventLabel(last) + (last.task_id ? " · " + last.task_id : "") : "events.jsonl 中没有可读事件");
    lastNode.title = fmtTime(data.timing && data.timing.last_event_time);
    metrics.appendChild(lastNode);
    metrics.appendChild(attr(metric("待处理", items.length ? el("span", items.some(function (item) {
      return item.tone === "bad"; }) ? "tone-bad" : "tone-warn", items.length + " 项") : el("span", "tone-ok", "无"),
      items.length ? "见上方“需要处理”" : null), "data-pending-count", items.length));
    nodes.push(metrics);

    var explain = disclosure("explain", "如何理解这些状态", "small");
    explain.appendChild(list([
      data.notes && data.notes.process ? data.notes.process : "台账状态与进程是否仍在工作是两回事。",
      "本页不探测进程，只显示 process_state、exit_confirmed、pgid 与事件时间；没有新日志不等于卡死。",
      "worker completed 只表示 worker 返回了结果，不等于任务 accepted；接受以任务进度为准。",
      data.notes && data.notes.invoked ? data.notes.invoked : "invoked=true 不证明供应商已收到请求。",
      data.notes && data.notes.events ? data.notes.events : "事件只是观察，调用计数以台账为准。",
      "各文件分别读取，显示采样时间而不是原子快照。"]));
    nodes.push(explain);

    // Tasks and recent activity side by side.
    var split = el("div", "split");
    var taskCard = card("任务", null, chip(acceptedCount + " / " + tasks.length + " 已接受", acceptedCount && acceptedCount === tasks.length ? "ok" : null));
    if (!tasks.length) {
      taskCard.appendChild(notice(data.run ? "台账中还没有任务。" : "台账不可用，无法列出任务。"));
    } else {
      var ul = el("ul", "items");
      tasks.forEach(function (task) {
        var stateName = task.accepted ? "accepted" : (task.id === run.current_task ? "current" : "pending");
        var li = el("li");
        attr(li, "data-state", stateName);
        attr(li, "data-task", task.id);
        li.appendChild(line("item-head",
          stateName === "accepted" ? chip("已接受", "ok") : stateName === "current" ? chip("当前", "info") : chip("未接受"),
          el("span", "item-title", task.title || task.id)));
        li.appendChild(line("item-sub", mono(task.id),
          task.depends_on && task.depends_on.length ? " · 依赖 " + task.depends_on.join("、") : null));
        if (stateName === "current" && currentDispatch) {
          li.appendChild(el("div", "item-sub", "最近调用：" + dispatchSummary(currentDispatch, false)));
          // The call's own record, beside the call: a stop that follows from it carries the diagnosis and exits.
          if (currentDispatch.error) {
            var failure = line("error-line", "错误：" + (typeof currentDispatch.error === "string" ?
              currentDispatch.error.trim().split("\n")[0] : show(currentDispatch.error)) + " · ", mono(currentDispatch.id));
            li.appendChild(attr(failure, "data-call-error", "true"));
          }
        }
        ul.appendChild(li);
      });
      taskCard.appendChild(ul);
    }
    if (data.invalid_tasks) { taskCard.appendChild(notice("跳过 " + data.invalid_tasks + " 个非对象任务项", "tone-warn small")); }
    split.appendChild(taskCard);

    var selectTab = null;
    var activity = card("最近活动");
    if (!records.length) {
      activity.appendChild(notice(data.events && data.events.exists === false ? "events.jsonl 不存在。" : "暂无可读事件。"));
    } else {
      activity.appendChild(list(records.slice(-RECENT_EVENTS).reverse().map(function (record) {
        var row = el("div");
        row.appendChild(line("item-head", el("span", "item-title", eventLabel(record)),
          record.task_id ? chip(record.task_id) : null));
        var sub = line("item-sub", fmtTime(record.time));
        if (record.dispatch_id) { sub.appendChild(document.createTextNode(" · 调用 ")); sub.appendChild(mono(shortId(record.dispatch_id))); }
        row.appendChild(sub);
        return row;
      })));
      var more = el("button", "linkbutton", "查看完整事件日志");
      more.type = "button";
      more.addEventListener("click", function () { if (selectTab) { selectTab("events", true); } });
      activity.appendChild(line("toolbar", more));
    }
    split.appendChild(activity);
    nodes.push(split);

    // Secondary detail grouped into tabs. A cached index read from another state directory (the same run ID
    // behind a restarted server) is never shown, not even until the fresh one arrives.
    if (!sameState(state.files, data)) { state.files = null; }
    var filesCount = el("span", "count", "…");
    var filesPanel = el("div");
    var errored = dispatches.filter(function (row) { return row.error; }).length;
    var tabNode = tabs(state, [
      { id: "dispatches", label: "调用记录", badge: errored ? dispatches.length + " · " + errored + " 错误" : dispatches.length,
        tone: errored ? "bad" : null, node: dispatchPanel(data, dispatches, tasks) },
      { id: "events", label: "事件日志", badge: records.length, node: eventsPanel(data, records) },
      { id: "budget", label: "预算与额度", node: budgetPanel(data, summary) },
      { id: "operations", label: "操作记录", badge: data.operations ? data.operations.records.length : 0,
        node: operationsPanel(data) },
      { id: "meta", label: "运行信息", node: metaPanel(data, run, summary) },
      { id: "files", label: "文件", badgeNode: filesCount, node: filesPanel }
    ]);
    selectTab = tabNode.select;
    nodes.push(tabNode.node);

    function fillFiles(index, error) {
      captureScroll(filesPanel);
      Object.keys(keyed).forEach(function (name) {
        if (name.indexOf("file:") === 0 || name === "files:filter") { delete keyed[name]; }
      });
      while (filesPanel.firstChild) { filesPanel.removeChild(filesPanel.firstChild); }
      // The count and the panel always show one and the same outcome: only an attached index has a count.
      var attached = !error && index && sameState(index, data);
      filesCount.textContent = attached ? String(index.files.length) : "…";
      if (error) {
        filesPanel.appendChild(notice("文件索引读取失败：" + error, "error-text"));
        return;
      }
      if (index && !attached) {
        var mismatch = notice("文件索引与本页详情不是从同一个状态目录读取的，未显示：详情来自 " +
          show(data.observed && data.observed.state) + "，索引来自 " + show(index.observed && index.observed.state) +
          "。请刷新。", "hint tone-warn breakable");
        attr(mismatch, "data-files-mismatch", "true");
        filesPanel.appendChild(mismatch);
        return;
      }
      if (!index) { filesPanel.appendChild(notice("载入中…")); return; }
      filesPanel.appendChild(filesView(data.id, index, state));
      restoreScroll(filesPanel);
    }
    fillFiles(state.files);
    replaceMain(nodes, key);
    getJSON("/api/runs/" + encodeURIComponent(data.id) + "/files").then(function (index) {
      if (sequence !== renderSequence || state !== ui) { return; }
      if (sameState(index, data)) { state.files = index; }
      var focused = captureFocus(filesPanel);
      fillFiles(index);
      refocus(focused);
    }).catch(function (error) {
      if (sequence !== renderSequence || state !== ui) { return; }
      var focused = captureFocus(filesPanel);
      fillFiles(null, error.message);
      refocus(focused);
    });
  }

  // Accessible tabs: roving tabindex, arrow/Home/End navigation, selection remembered per run.
  function tabs(state, panels) {
    var wrap = el("section", "card tabs");
    var bar = el("div", "tablist");
    attr(bar, "data-scroll-key", "tabs");
    attr(bar, "role", "tablist");
    attr(bar, "aria-label", "运行详细信息");
    var ids = panels.map(function (panel) { return panel.id; });
    if (ids.indexOf(state.tab) < 0) { state.tab = ids[0]; }
    var buttons = {};
    var bodies = {};
    panels.forEach(function (panel) {
      var button = el("button", "tab");
      button.type = "button";
      button.id = "tab-" + panel.id;
      attr(button, "role", "tab");
      attr(button, "aria-controls", "panel-" + panel.id);
      attr(button, "data-ui-key", "tab:" + panel.id);
      attr(button, "data-tab", panel.id);
      keyed["tab:" + panel.id] = button;
      button.appendChild(el("span", null, panel.label));
      if (panel.badgeNode) { button.appendChild(panel.badgeNode); }
      else if (panel.badge !== undefined) { button.appendChild(el("span", "count" + (panel.tone ? " tone-" + panel.tone : ""), panel.badge)); }
      button.addEventListener("click", function () { select(panel.id, false); });
      button.addEventListener("keydown", function (event) {
        var index = ids.indexOf(panel.id);
        var next = null;
        if (event.key === "ArrowRight") { next = ids[(index + 1) % ids.length]; }
        else if (event.key === "ArrowLeft") { next = ids[(index - 1 + ids.length) % ids.length]; }
        else if (event.key === "Home") { next = ids[0]; }
        else if (event.key === "End") { next = ids[ids.length - 1]; }
        if (next === null) { return; }
        if (event.preventDefault) { event.preventDefault(); }
        select(next, true);
      });
      bar.appendChild(button);
      var body = el("div", "tabpanel");
      body.id = "panel-" + panel.id;
      attr(body, "role", "tabpanel");
      attr(body, "aria-labelledby", button.id);
      attr(body, "tabindex", "0");
      attr(body, "data-panel", panel.id);
      attr(body, "data-ui-key", "panel:" + panel.id);
      keyed["panel:" + panel.id] = body;
      body.appendChild(panel.node);
      buttons[panel.id] = button;
      bodies[panel.id] = body;
    });
    wrap.appendChild(bar);
    ids.forEach(function (id) { wrap.appendChild(bodies[id]); });
    function select(id, focus) {
      if (!buttons[id]) { return; }
      // Remember the panel being hidden while it still has a box; reapply on the one being shown.
      if (bodies[state.tab] && state.tab !== id) { captureScroll(bodies[state.tab]); }
      state.tab = id;
      ids.forEach(function (other) {
        var on = other === id;
        attr(buttons[other], "aria-selected", on ? "true" : "false");
        buttons[other].tabIndex = on ? 0 : -1;
        buttons[other].className = "tab" + (on ? " selected" : "");
        bodies[other].hidden = !on;
      });
      restoreScroll(bodies[id]);
      if (focus && typeof buttons[id].focus === "function") { buttons[id].focus(); }
    }
    select(state.tab, false);
    return { node: wrap, select: select };
  }

  function dispatchPanel(data, dispatches, tasks) {
    var panel = el("div");
    // Task IDs are ledger values: without a prototype, "constructor" or "__proto__" is an ID like any other.
    var accepted = Object.create(null);
    tasks.forEach(function (task) { if (task.accepted) { accepted[task.id] = true; } });
    if (data.invalid_dispatches) { panel.appendChild(notice("跳过 " + data.invalid_dispatches + " 个没有字符串 ID 的 dispatch 项", "tone-warn")); }
    if (!dispatches.length) {
      panel.appendChild(notice("台账中还没有调用记录。"));
      return panel;
    }
    panel.appendChild(notice("最新在上；展开一行查看进程、用量与产物文件。" + (data.notes && data.notes.invoked ? data.notes.invoked + "。" : ""), "hint"));
    var holder = el("div", "dispatches");
    dispatches.slice().reverse().forEach(function (row) {
      var box = disclosure("dispatch:" + row.id, null, "dispatch");
      var summary = box.firstChild;
      var head = el("span", "dispatch-line");
      head.appendChild(el("span", "item-title", (own(ROLE, row.role) || show(row.role)) + (row.kind ? " · " + row.kind : "")));
      if (row.task_id) { head.appendChild(chip(row.task_id)); }
      head.appendChild(badge(row.status, DISPATCH_STATUS));
      if (row.invocation_class === "unknown" || row.startup_unconfirmed) {
        var klass = badge(row.invocation_class, INVOCATION, "chip");
        if (row.startup_unconfirmed) { klass.textContent = klass.textContent + "（启动未确认）"; }
        if (row.invocation_reason) { klass.title = row.invocation_reason; }
        head.appendChild(klass);
      }
      if (row.role === "worker" && row.worker_outcome) {
        head.appendChild(chip((own(OUTCOME, row.worker_outcome) || row.worker_outcome) +
          (row.task_id && accepted[row.task_id] ? "" : "（尚未接受）")));
      }
      head.appendChild(el("span", "small muted", fmtTime(row.invoked_at)));
      head.appendChild(mono(shortId(row.id)));
      if (row.error) { head.appendChild(el("span", "error-line", "错误：" + row.error)); }
      summary.appendChild(head);
      var body = el("div", "dispatch-body");
      var files = el("span");
      row.files.forEach(function (name, index) {
        if (index) { files.appendChild(document.createTextNode(" ")); }
        files.appendChild(link(name, fileHash(data.id, "dispatches/" + row.id + "/" + name)));
      });
      var invocation = own(INVOCATION, row.invocation_class);
      var klassText = (invocation ? invocation[0] : show(row.invocation_class)) +
        " (" + show(row.invocation_class) + ")" + (row.invocation_reason ? "：" + row.invocation_reason : "");
      body.appendChild(kv([
        ["dispatch", mono(row.id)], ["角色 / 类型", show(row.role) + " / " + show(row.kind)], ["任务", row.task_id],
        ["台账状态", row.status], ["进程状态", row.process_state], ["阶段", row.phase], ["invoked", row.invoked],
        ["调用时间", fmtTime(row.invoked_at)], ["结束事件时间", fmtTime(row.finished_at)],
        ["耗时（按台账与事件）", fmtDuration(row.invoked_at, row.finished_at)],
        ["pgid", row.pgid], ["退出已确认", row.exit_confirmed], ["调用分类", klassText],
        ["worker 结果", row.worker_outcome], ["供应商", row.provider], ["模型", row.model_id],
        ["用量（原字段；reported_cost_usd 是 CLI 的名义估算，不汇总）", usageText(row.provider_usage)],
        ["错误", row.error],
        ["文件", row.files.length ? files : "无"]
      ]));
      box.appendChild(body);
      holder.appendChild(box);
    });
    panel.appendChild(holder);
    return panel;
  }

  function usageText(usage) {
    if (!usage || typeof usage !== "object") { return UNAVAILABLE; }
    var parts = [];
    Object.keys(usage).forEach(function (key) {
      if (key === "provider" || key === "source") { return; }
      parts.push(key + "=" + show(usage[key]));
    });
    return parts.length ? parts.join("; ") : UNAVAILABLE;
  }

  function eventsPanel(data, records) {
    var panel = el("div");
    var events = data.events || {};
    if (events.error) { panel.appendChild(notice("事件读取失败：" + events.error, "error-text")); }
    if (!events.exists) {
      panel.appendChild(notice("events.jsonl 不存在。"));
      return panel;
    }
    panel.appendChild(notice("最新在上；读取尾部 " + fmtBytes(events.tail_bytes) + "，文件 " + fmtBytes(events.size) +
      (events.truncated ? "，较早事件未包含" : "") +
      (events.unparsed_tail ? "；最后一行未完成或无法解析（运行中属正常）" : "") +
      (events.invalid_lines ? "；无法解析 " + events.invalid_lines + " 行" : ""), "hint"));
    panel.appendChild(table(["时间", "事件", "任务", "dispatch", "其他字段"], records.slice().reverse().map(function (record) {
      // Field names come from the record: on a plain object a field named "__proto__" would drop out of the text.
      var extra = Object.create(null);
      Object.keys(record).forEach(function (key) {
        if (["time", "event", "run_id", "task_id", "dispatch_id"].indexOf(key) < 0) { extra[key] = record[key]; }
      });
      var extraText = JSON.stringify(extra);
      var name = el("span", null, eventLabel(record));
      name.title = show(record.event);
      var eventKey = "event:" + show(record.event_id || (String(record.time) + ":" + record.event + ":" + show(record.dispatch_id)));
      return [fmtTime(record.time), name, optional(record.task_id),
        record.dispatch_id ? mono(shortId(record.dispatch_id)) : optional(null),
        extraText === "{}" ? optional(null) : longText(eventKey, extraText, 160, "excerpt mono")];
    }), "events"));
    panel.appendChild(line("toolbar", link("查看 events.jsonl 原文（有界尾部）", fileHash(data.id, "events.jsonl"))));
    return panel;
  }

  function budgetUnavailable(reason) {
    return "预算不可用：" + show(reason);
  }

  function budgetMeter(label, budget) {
    var node = el("div", "mini");
    node.appendChild(el("h3", null, label));
    if (budget.unavailable !== undefined) {
      node.appendChild(notice(budgetUnavailable(budget.unavailable)));
      return node;
    }
    var used = budget.used, limit = budget.limit, ratio = used / limit;
    node.appendChild(el("div", "metric-value", show(used) + " / " + show(limit)));
    var bar = el("progress", ratio >= 1 ? "tone-bad" : ratio >= 0.8 ? "tone-warn" : null);
    bar.max = limit;
    bar.value = Math.min(used, limit);
    attr(bar, "aria-label", label + " " + used + " / " + limit);
    node.appendChild(bar);
    node.appendChild(el("p", "metric-note", "起始 " + show(budget.initial) + " · 追加 " + show(budget.added) +
      " · 剩余 " + show(budget.remaining)));
    return node;
  }

  function groupRow(name, group) {
    return [name, group.dispatches, group.invoked, group.usage_recorded, group.invoked_no_usage,
      group.known_not_invoked, group.unknown];
  }

  // Account quota observed during the run. Balances and their changes are the decimal strings
  // the view computed; they are shown as text and never converted to numbers here.
  var QUOTA_START = { first_available_observation: "首个可用观测", older_samples_not_read: "较早样本未读取",
    after_reset: "重置之后" };
  var QUOTA_END = { before_reset: "重置之前", later_samples_missing_bucket_or_unavailable: "之后的样本不可用或未报告" };
  var QUOTA_FLAGS = { decrease: "下降（修正或异常）", resets_at_unknown: "重置时刻未知",
    reset_already_passed: "报告的重置时刻已过期", reset_changed_within_cycle: "重置时刻在周期内改变" };

  function quotaSegment(segment) {
    var text;
    if (segment.observations === 1) {
      text = show(segment.first.used_percent) + "%（只有一个观测）";
    } else {
      text = show(segment.first.used_percent) + "% → " + show(segment.last.used_percent) + "%";
      var points = segment.change_points;
      text += points === null || points === undefined ? "（变化未知）" :
        points > 0 ? "（增加 " + points + " 个百分点）" : points < 0 ? "（减少 " + (-points) + " 个百分点）" : "（无变化）";
    }
    var missing = [];
    if (segment.incomplete_start) { missing.push(own(QUOTA_START, segment.incomplete_start) || segment.incomplete_start); }
    if (segment.incomplete_end) { missing.push(own(QUOTA_END, segment.incomplete_end) || segment.incomplete_end); }
    if (missing.length) { text += "（不完整：" + missing.join("／") + "）"; }
    if (segment.flags && segment.flags.length) {
      text += "［" + segment.flags.map(function (flag) { return own(QUOTA_FLAGS, flag) || flag; }).join("、") + "］";
    }
    return text;
  }

  function quotaReasons(unavailable) {
    return Object.keys(unavailable || {}).map(function (reason) { return reason + "×" + unavailable[reason]; }).join("、");
  }

  function quotaCredits(limit, credits) {
    var latest = credits.latest || {};
    var node = el("div", "quota-credits");
    attr(node, "data-credits", limit);
    // Each balance is its own element holding the reported decimal string as it is.
    function amount(role, text) { return attr(el("span", "mono", text), "data-balance", role); }
    var head = el("p", "metric-value");
    if (latest.unlimited === true) {
      put(head, "credits（" + limit + "）：unlimited，不计算差值");
    } else if (typeof latest.balance !== "string") {
      put(head, "credits（" + limit + "）：余额未报告");
    } else {
      put(head, "credits 余额（" + limit + "，最近观测 " + show(latest.observed_at) + "）：");
      head.appendChild(amount("latest", latest.balance));
    }
    node.appendChild(head);
    (credits.runs || []).forEach(function (run) {
      var item = el("p", "metric-note");
      if (run.observations === 1) {
        put(item, "运行期间只有一个余额观测：");
        item.appendChild(amount("first", run.first));
      } else {
        put(item, "运行期间净变化 ");
        item.appendChild(amount("net", typeof run.net_change === "string" ? run.net_change : "变化未知"));
        put(item, "（");
        item.appendChild(amount("first", run.first));
        put(item, " → ");
        item.appendChild(amount("last", run.last));
        put(item, "，含充值、赠送、过期；不是消费账单）");
      }
      attr(item, "data-net-change", typeof run.net_change === "string" ? run.net_change : "unknown");
      node.appendChild(item);
    });
    return node;
  }

  function quotaProvider(name, entry) {
    var box = el("div", "mini quota-provider");
    attr(box, "data-quota-provider", name);
    box.appendChild(el("h3", null, name === "codex" ? "Codex" : "Claude"));
    if (!entry || entry.state === "no_samples") {
      box.appendChild(notice("没有样本"));
      return box;
    }
    if (name === "codex") {
      var limits = Object.keys(entry.credits || {});
      limits.forEach(function (limit) { box.appendChild(quotaCredits(limit, entry.credits[limit])); });
      if (!limits.length && entry.state === "available") {
        // No available sample reported credits at all: say so instead of leaving a blank.
        box.appendChild(attr(el("p", "metric-value", "credits：余额未报告"), "data-credits", "unreported"));
      }
    }
    var reasons = quotaReasons(entry.unavailable);
    if (entry.state === "all_unavailable") {
      box.appendChild(notice("全部 " + entry.samples + " 个样本不可用：" + reasons, "warn"));
    } else if (reasons) {
      box.appendChild(notice("不可用的样本：" + reasons, "hint"));
    }
    if (entry.unavailable && entry.unavailable.probe_disabled) {
      box.appendChild(notice("本次调用中已停用该探测，原因见更早的样本", "hint"));
    }
    if (entry.clock_rollback) {
      box.appendChild(notice("样本时刻出现回拨，先后按台账修订排序", "warn"));
    }
    if ((entry.buckets || []).length) {
      box.appendChild(table(["额度桶", "最近观测", "观测时间", "下次重置", "运行期间变化"],
        entry.buckets.map(function (bucket) {
          return [bucket.bucket, show(bucket.latest.used_percent) + "%", show(bucket.latest.observed_at),
            bucket.latest.resets_at ? bucket.latest.resets_at : "未知",
            (bucket.segments || []).map(quotaSegment).join("；")];
        }), "quota:" + name));
    }
    if (name === "codex" && entry.state === "available") {
      box.appendChild(notice("普通用量允许（最近观测）：" + show(entry.ordinary_usage_allowed), "metric-note"));
    }
    if (name === "claude" && entry.state === "available") {
      var extra = entry.extra_usage;
      box.appendChild(notice(!extra ? "额外用量：未报告" : extra.is_enabled === false ? "额外用量：未启用" :
        "额外用量：monthly_limit=" + show(extra.monthly_limit) + "；used_credits=" + show(extra.used_credits) +
        "；utilization=" + show(extra.utilization) + "；currency=" + show(extra.currency), "metric-note"));
    }
    return box;
  }

  function quotaSection(quota) {
    var section = el("div", "quota-section");
    attr(section, "data-quota", "panel");
    section.appendChild(el("h3", null, "运行期间账号额度的观测变化"));
    if (!quota) {
      section.appendChild(notice("额度样本未读取（台账不可读）"));
      return section;
    }
    if (quota.error) {
      section.appendChild(notice("额度样本读取失败：" + quota.error, "warn"));
      return section;
    }
    (quota.notes || []).forEach(function (text) { section.appendChild(notice(text, "hint")); });
    if (quota.damaged_count) { section.appendChild(notice(quota.damaged_count + " 个样本损坏或超大，已跳过", "warn")); }
    if (quota.omitted) { section.appendChild(notice("较早的 " + quota.omitted + " 个样本未读取", "hint")); }
    var providers = quota.providers || {};
    if (["codex", "claude"].every(function (name) { return !providers[name] || providers[name].state === "no_samples"; })) {
      section.appendChild(notice("没有额度样本：本 run 没有经过真实 CLI 的调用，或样本尚未写入"));
      return section;
    }
    var cards = el("div", "grid-cards");
    // Codex first: its credits balance change is the one money-like figure the account reports.
    ["codex", "claude"].forEach(function (name) { cards.appendChild(quotaProvider(name, providers[name])); });
    section.appendChild(cards);
    return section;
  }

  function runBudgets(budget, reason, plannedTasks) {
    var node = el("div");
    node.appendChild(el("h3", null, "预算"));
    if (!budget || budget.unavailable !== undefined) {
      node.appendChild(notice(budgetUnavailable(budget ? budget.unavailable : reason)));
      return node;
    }
    var rows = [];
    objects(plannedTasks).forEach(function (task) {
      var id = task.id, row = own(budget.tasks, id);
      if (!row) { return; }
      if (row.unavailable !== undefined) {
        rows.push([id, budgetUnavailable(row.unavailable), "", "", "", "", "", ""]);
      } else {
        rows.push([id, row.accepted ? "已接受" : "未接受", show(row.used) + " / " + show(row.limit), row.initial,
          row.added, row.remaining, row.exempt, row.interrupted]);
      }
    });
    if (rows.length) {
      node.appendChild(table(["任务", "验收", "已用 / 上限", "起始", "追加", "剩余", "豁免", "被中断"], rows, "budget-tasks"));
    }
    var meters = el("div", "grid-cards");
    meters.appendChild(budgetMeter("整体否决", budget.final_rejections));
    meters.appendChild(budgetMeter("模型派发", budget.agent_dispatches));
    node.appendChild(meters);
    var limits = budget.limits, roles = limits.claude_max_turns_by_role;
    var keys = ["context_chars", "agent_timeout_seconds", "verify_timeout_seconds", "claude_max_turns"];
    var pairs = keys.map(function (key) { return [key, limitChange(limits[key])]; });
    Object.keys(roles).forEach(function (role) {
      pairs.push(["claude_max_turns_by_role." + role, limitChange(roles[role])]);
    });
    pairs.push(["提高次数", budget.raises]);
    var total = budget.worker_invocations;
    pairs.push(["worker 调用总数", typeof total === "number" ? total : budgetUnavailable(total.unavailable)]);
    node.appendChild(kv(pairs));
    return node;
  }

  function limitChange(row) {
    return show(row.initial) + " → " + show(row.limit);
  }

  function budgetPanel(data, summary) {
    var panel = el("div");
    panel.appendChild(runBudgets(summary.budgets, data.summary_error, data.tasks));
    var remaining = summary.remaining_model_calls;
    if (remaining && typeof remaining.message === "string") {
      var bound = notice(remaining.message + "；只读投影，不改变预算。", "hint");
      attr(bound, "data-remaining-calls", show(remaining.lower_bound));
      panel.appendChild(bound);
    }
    panel.appendChild(quotaSection(data.quota));

    var calls = data.invocations;
    panel.appendChild(el("h3", null, "调用分类（按供应商）"));
    panel.appendChild(notice("以台账 dispatch ID 为唯一计数单位；token 与 CLI 报告的名义费用只在调用记录里逐条显示，不汇总。", "hint"));
    var providers = el("div", "grid-cards");
    ["claude", "codex", "unknown"].forEach(function (name) {
      var item = calls.by_provider[name];
      var box = el("div", "mini");
      attr(box, "data-provider", name);
      box.appendChild(el("h3", null, name === "unknown" ? "未知供应商" : name));
      box.appendChild(el("p", "metric-note", "已调用 " + item.invoked + " · 有用量 " + item.usage_recorded +
        " · 无用量 " + item.invoked_no_usage));
      providers.appendChild(box);
    });
    panel.appendChild(providers);
    panel.appendChild(kv([["已知未调用", calls.known_not_invoked], ["调用阶段未知", calls.unknown_invocation],
      ["启动未确认（starting）", calls.startup_unconfirmed], ["计入 dispatch 数", calls.counted_dispatches],
      ["重复 dispatch ID", calls.duplicate_dispatch_ids.length ? calls.duplicate_dispatch_ids.join("、") : "无"],
      ["验证进程", calls.by_group.verification.dispatches + " 次，不是模型调用"]]));
    var groups = disclosure("budget:groups", "按组明细（协调与各任务）", "block");
    var rows = [groupRow("协调（指挥）", calls.by_group.coordination)];
    Object.keys(calls.by_group.tasks).sort().forEach(function (task) {
      rows.push(groupRow("任务 " + (task || "（无 task_id）"), calls.by_group.tasks[task]));
    });
    groups.appendChild(table(["组", "dispatch", "已调用", "有用量", "无用量", "已知未调用", "未知"], rows, "budget-groups"));
    panel.appendChild(groups);
    if (summary.budget_explanation) {
      var explanation = disclosure("budget:dimensions", "调用与候选事实（独立计数维度）", "block");
      var dimensions = summary.budget_explanation.dimensions || {};
      explanation.appendChild(notice("计数来自台账关联；完成调用不代表接受，来源缺失保留未知。无效输出与失败分开计数。", "hint"));
      explanation.appendChild(kv(Object.keys(dimensions).map(function (key) {
        return [key, typeof dimensions[key] === "object" ? JSON.stringify(dimensions[key]) : dimensions[key]];
      })));
      panel.appendChild(explanation);
    }
    return panel;
  }

  function operationsPanel(data) {
    var panel = el("div");
    var operations = data.operations || { records: [], scanned: 0, invalid: 0, truncated: false };
    if (!operations.records.length) {
      panel.appendChild(notice("没有关联到本 run 的操作记录。"));
    } else {
      panel.appendChild(table(["操作", "类型", "状态", "开始", "耗时", "结果", "错误", "详情"],
        operations.records.map(function (op) {
          var more = disclosure("operation:" + show(op.file), "技术字段");
          more.appendChild(kv([["记录文件", mono(op.file)], ["退出码", op.exit_status],
            ["停止类型", op.stop ? op.stop.kind + "/" + op.stop.reason : null], ["结束", fmtTime(op.finished_at)],
            ["Harness 修订", op.harness && op.harness.revision], ["参数", op.arguments]]));
          return [mono(op.operation_id), op.kind, op.status, fmtTime(op.started_at), fmtDuration(op.started_at, op.finished_at),
            op.result_status, op.error ? el("span", "error-text", op.error) : optional(null), more];
        }), "operations"));
    }
    if (operations.invalid || operations.truncated) {
      panel.appendChild(notice("扫描 " + operations.scanned + " 个文件，非法 " + operations.invalid + " 个" +
        (operations.truncated ? "，已达扫描上限" : ""), "tone-warn"));
    }
    return panel;
  }

  function waiverList(rows, marker) {
    var list = el("ul", "items");
    attr(list, marker, "true");
    rows.forEach(function (row) {
      var item = el("li");
      attr(item, "data-waiver-state", row.state);
      item.appendChild(line("item-head", idMono(row.id), " · 序号 ", show(row.sequence), " · ", show(row.scope)));
      if (row.state === "unavailable") {
        item.appendChild(el("p", null, "裁定记录不可用"));
      } else {
        item.appendChild(el("p", null, row.state === "withdrawn" ? "已撤回" : "有效"));
        item.appendChild(line("item-sub", "撤回记录 ", row.withdrawn_by ? idMono(row.withdrawn_by) : "无",
          " · 首次绑定 ", row.bound_by ? idMono(row.bound_by) : "无"));
        item.appendChild(el("p", "excerpt", row.reason));
        var findings = el("ul", "items");
        objects(row.findings).forEach(function (finding) { findings.appendChild(findingStatement(finding)); });
        item.appendChild(findings);
      }
      list.appendChild(item);
    });
    return list;
  }

  function metaPanel(data, run, summary) {
    var panel = el("div");
    var unavailable = data.unavailable || [];
    var result = summary.result;
    var recordedWaivers = objects(summary.finding_waivers || data.finding_waivers);
    panel.appendChild(kv([
      ["run", mono(data.id)], ["台账状态（原始值）", run.status], ["分支", mono(run.branch)], ["工作树（仅显示）", mono(run.worktree)], ["工作树已删除", run.worktree_removed],
      ["仓库（仅显示）", mono(run.repo)], ["配置（仅显示）", mono(run.config_path)], ["指挥", run.commander],
      ["当前任务", run.current_task],
      ["范围边界", Array.isArray(run.scope) ? (run.scope.length ? run.scope.join("、") : "未声明") : UNAVAILABLE],
      ["已接受任务", summary.accepted_tasks ? summary.accepted_tasks.join("、") || "无" : UNAVAILABLE],
      ["基线提交", mono(run.base_commit)], ["期望 HEAD", mono(run.expected_head)],
      ...(result ? [
        ["结果提交", mono(result.commit)],
        ["结果树", mono(result.tree)],
        ["批准它的整体尝试", Array.isArray(result.attempts) ? result.attempts.join("、") : UNAVAILABLE],
        ["验证模式", result.verification_mode],
        ["完成时的忽略文件", completionIgnoredFiles(result.ignored_files)]
      ] : []),
      ["台账版本", data.schema_version],
      ["创建该 run 的操作记录", run.created_by_operation],
      ["首个事件时间", fmtTime(data.timing && data.timing.first_event_time)],
      ["最后事件时间", fmtTime(data.timing && data.timing.last_event_time)],
      ["事件时间跨度", fmtDuration(data.timing && data.timing.first_event_time, data.timing && data.timing.last_event_time)],
      ["停止类型", summary.stop ? summary.stop.kind + "/" + summary.stop.reason : null],
      ["停止详情", summary.stop ? summary.stop.detail : null],
      ["不可用区块", unavailable.length ? unavailable.join("、") : "无"]
    ]));
    if (result) {
      panel.appendChild(notice("结果来自台账记录，分支之后可能已移动。"));
      if (Array.isArray(result.finding_waivers) && result.finding_waivers.length) {
        var completedWaivers = result.finding_waivers.map(function (id) {
          return recordedWaivers.find(function (item) { return item.id === id; }) || {id: id, state: "unavailable"};
        });
        panel.appendChild(el("h3", null, "完成时有效的问题裁定"));
        panel.appendChild(waiverList(completedWaivers, "data-result-finding-waivers"));
      }
    }
    if (recordedWaivers.length) {
      panel.appendChild(el("h3", null, "问题裁定"));
      panel.appendChild(waiverList(recordedWaivers, "data-finding-waivers"));
    }
    if (summary.worker_outcomes) {
      panel.appendChild(el("h3", null, "worker 结果计数（观测值，不等于接受）"));
      panel.appendChild(kv(Object.keys(summary.worker_outcomes).map(function (key) {
        return [(own(OUTCOME, key) || key) + "（" + key + "）", summary.worker_outcomes[key]];
      })));
    }
    var blocker = summary.last_environment_blocker;
    if (blocker && blocker.stale) {
      panel.appendChild(el("h3", null, "历史环境阻断（已不再是当前阻断）"));
      panel.appendChild(kv([["任务", blocker.task_id], ["dispatch", mono(blocker.dispatch_id)],
        ["阻断项", blocker.blockers && blocker.blockers.length ? blocker.blockers.join("；") : UNAVAILABLE],
        ["最新环境更新", blocker.latest_update_id]]));
    }
    if (summary.continuation) {
      panel.appendChild(el("h3", null, "续作绑定"));
      panel.appendChild(kv(Object.keys(summary.continuation).map(function (key) { return [key, summary.continuation[key]]; })));
    }
    var constraints = summary.task_constraints;
    if (constraints) {
      panel.appendChild(el("h3", null, "任务约束（未接受任务的当前值）"));
      panel.appendChild(kv(Object.keys(constraints).map(function (task) {
        var item = constraints[task] || {};
        return [task, line(null, longText("constraint:" + task, item.summary, TEXT_EXCERPT),
          line("item-sub", "记录 ", idMono(item.id), " · 序号 " + show(item.sequence)))];
      })));
    }
    // Every batch of every task attempt, ended runs included; a batch's new blocking findings are the record's
    // findings it raised (their identity names the raising review).
    var records = summary.rework && summary.rework.tasks && typeof summary.rework.tasks === "object" ? summary.rework.tasks : {};
    var batches = [], missing = [];
    Object.keys(records).forEach(function (task) {
      var record = records[task];
      if (!record || typeof record !== "object") { return; }
      if (record.unavailable !== undefined) { missing.push("任务 " + task + " 的返工记录不可用：" + show(record.unavailable)); return; }
      var raised = objects(record.findings);
      objects(record.attempts).forEach(function (row) {
        objects(row.reviews).forEach(function (item) {
          var verdict = el("span", null, (item.approved === true ? "批准" : item.approved === false ? "未批准" : "无审阅原文") +
            (typeof item.status === "string" ? "（" + item.status + "）" : ""));
          attr(verdict, "data-approved", String(item.approved));
          batches.push([task, row.attempt, item.batch, verdict, item.usable === true ? "可用" : "不可用", mono(item.review_dispatch_id),
            mono(row.snapshot_digest), raised.filter(function (finding) { return finding.review_dispatch_id === item.review_dispatch_id; }).length,
            item.round]);
        });
      });
    });
    if (batches.length || missing.length) {
      panel.appendChild(el("h3", null, "审阅批次（只读台账）"));
      if (batches.length) {
        panel.appendChild(table(["任务", "尝试", "批", "结论", "可用性", "审阅 dispatch", "候选摘要", "新阻断数", "轮次"], batches, "review-batches"));
      }
      missing.forEach(function (text) { panel.appendChild(notice(text, "tone-warn")); });
    }
    return panel;
  }
  function completionIgnoredFiles(observation) {
    if (!observation) return UNAVAILABLE;
    if (observation.status === "unavailable") return "不可用：" + observation.error;
    var summary = observation.entry_count + " 个（显示 " + observation.entries.length +
      " 个，按大小降序；观察于 " + observation.observed_at + "）";
    var content = el("div", null, summary);
    if (observation.entries.length) {
      content.appendChild(list(observation.entries.map(function (entry) {
        var item = put(el("span"), mono(entry.path));
        put(item, entry.bytes === null ? "（大小未知）" : "（" + entry.bytes + " 字节）");
        return item;
      })));
    }
    return content;
  }

  function filesView(runId, index, state) {
    var view = el("div");
    view.appendChild(notice("共 " + index.files.length + " 个可读文件" + (index.truncated ? "（已达 " + index.limit + " 上限）" : "") +
      "；跳过符号链接 " + index.skipped.symlink + "、排除 " + index.skipped.excluded + "、不可寻址 " +
      index.skipped.unaddressable + "、其他 " + index.skipped.other, "hint"));
    var tools = el("div", "toolbar");
    var label = el("label", null, "筛选路径 ");
    var input = el("input");
    input.type = "search";
    input.value = state.fileFilter;
    attr(input, "data-ui-key", "files:filter");
    attr(input, "aria-label", "按路径筛选文件");
    keyed["files:filter"] = input;
    label.appendChild(input);
    tools.appendChild(label);
    var count = el("span", "small muted");
    tools.appendChild(count);
    view.appendChild(tools);
    var holder = el("div");
    view.appendChild(holder);
    function draw() {
      var needle = state.fileFilter.trim().toLowerCase();
      var shown = index.files.filter(function (file) { return !needle || file.path.toLowerCase().indexOf(needle) >= 0; });
      count.textContent = needle ? "匹配 " + shown.length + " 个" : "";
      while (holder.firstChild) { holder.removeChild(holder.firstChild); }
      if (!shown.length) { holder.appendChild(notice(needle ? "没有匹配的文件。" : "没有可读文件。")); return; }
      holder.appendChild(table(["路径", "大小", "修改时间"], shown.map(function (file) {
        var anchor = link(file.path, fileHash(runId, file.path));
        attr(anchor, "data-ui-key", "file:" + file.path);
        keyed["file:" + file.path] = anchor;
        return [anchor, fmtBytes(file.size), fmtTime(file.mtime)];
      }), "files"));
    }
    input.addEventListener("input", function () { state.fileFilter = String(input.value || ""); draw(); });
    draw();
    return view;
  }

  // ----- file -----

  function renderFile(current, data, key) {
    keyed = {};
    sampledLabel.textContent = "采样时间 " + fmtTime(data.sampled_at);
    showBinding(data.observed);
    var nodes = [];
    var head = el("section", "card");
    var crumbs = el("p", "crumbs");
    crumbs.appendChild(link("← 全部运行", "#/"));
    crumbs.appendChild(document.createTextNode(" / "));
    crumbs.appendChild(link("返回运行 " + current.runId, runHash(current.runId)));
    head.appendChild(crumbs);
    var title = el("h2", "breakable", "文件 " + data.source);
    head.appendChild(title);
    head.appendChild(line("meta-line", "大小 " + fmtBytes(data.size), "　读取尾部 " + fmtBytes(data.tail_bytes),
      "　采样时间 " + fmtTime(data.sampled_at)));
    if (data.truncated) { head.appendChild(notice("只显示文件末尾 " + fmtBytes(data.tail_bytes) + "，较早内容未包含；可调大尾部字节数。", "hint tone-warn")); }
    if (data.changed_while_reading) { head.appendChild(notice("读取期间文件发生变化，内容可能不完整一致。", "hint tone-warn")); }
    var controls = el("div", "toolbar");
    var label = el("label", null, "尾部字节数 ");
    var input = el("input");
    input.type = "number";
    input.min = "1";
    input.max = String(MAX_TAIL);
    input.value = String(current.tail);
    label.appendChild(input);
    controls.appendChild(label);
    var apply = el("button", "button", "重新读取");
    apply.type = "button";
    apply.addEventListener("click", function () {
      var value = parseInt(input.value, 10);
      if (!isFinite(value) || value < 1 || value > MAX_TAIL) { value = DEFAULT_TAIL; }
      location.hash = fileHash(current.runId, current.path) + "?tail=" + value;
    });
    controls.appendChild(apply);
    head.appendChild(controls);
    head.appendChild(kv([["来源", mono(data.source)], ["已截断", data.truncated], ["读取期间文件变化", data.changed_while_reading]]));
    nodes.push(head);
    var body = card("内容", null, el("span", "small muted", "text/plain，按 UTF-8 解码，无法解码的字节已替换"));
    var pre = el("pre", "log");
    attr(pre, "data-scroll-key", "file-body");
    attr(pre, "data-ui-key", "file-body");
    keyed["file-body"] = pre;
    attr(pre, "tabindex", "0");
    attr(pre, "aria-label", "文件内容");
    pre.textContent = data.text;
    body.appendChild(pre);
    nodes.push(body);
    replaceMain(nodes, key);
  }

  document.getElementById("refresh").addEventListener("click", render);
  document.getElementById("auto").addEventListener("change", function (event) {
    subscription(route());
  });
  window.addEventListener("pagehide", closeStream);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) { render(); }
  });
  window.addEventListener("hashchange", render);
  render();
})();
"""
# The page judges a budget request's seconds by the contract's own bound, so the two cannot drift apart.
APP_JS = APP_JS.replace("__MAX_REQUEST_SECONDS__", str(
    WORK["properties"]["continuation_request"]["properties"]["minimum_timeout_seconds"]["maximum"]))
