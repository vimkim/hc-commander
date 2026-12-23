// Stands in for the hcc-web server on the public demo page.
// scripts/build_demo.py loads this file ahead of the unmodified UI. Every task, terminal and
// number below is made up, and nothing is sent anywhere.
(function () {
  "use strict";

  const TICK_MS = 9000; // one task moves on per tick
  const AGENT_LIMIT = 15;
  const MAX_QUESTIONS = 2;
  const LINK_BASE = "https://demo.invalid/"; // reserved name; clicks are caught below
  const CORE = "demo";

  // ---- Workflow -------------------------------------------------------------------------
  const PHASES = [
    ["OPEN", "Open", "Waiting for someone to pick it up."],
    ["PLAN", "Plan", "An agent reads the code and writes a plan."],
    ["DEVELOP", "Develop", "Agents write the change and CI checks it."],
    ["REVIEW", "Review", "A reviewer reads the pull request."],
    ["DONE", "Done", "The change is on main."]
  ].map(function (p, i) { return { id: p[0], label: p[1], order: i, description: p[2], external_statuses: [p[1]] }; });

  // id, phase, row, label, description, how long a task stays (seconds)
  const NODES = [
    ["OPEN", "OPEN", 0, "Open", "Nobody has started this task yet.", 40],
    ["PLANNING", "PLAN", 0, "Planning", "An agent is reading the code and drafting a plan.", 45],
    ["PLAN_READY", "PLAN", 1, "Plan ready", "The plan is written and waits for your approval.", 55],
    ["IMPLEMENTING", "DEVELOP", 0, "Implementing", "Agents are writing the change.", 105],
    ["TESTING", "DEVELOP", 1, "Testing", "The pull request is open and CI is running.", 65],
    ["NEEDS_DECISION", "DEVELOP", 2, "Needs decision", "The agent hit a question only you can answer.", 55],
    ["IN_REVIEW", "REVIEW", 0, "In review", "CI passed. A reviewer is reading the change.", 75],
    ["MERGE_READY", "REVIEW", 1, "Merge ready", "Approved and waiting in the merge queue.", 35],
    ["MERGED", "DONE", 0, "Merged", "The change is on main.", 70]
  ].map(function (n) {
    return { id: n[0], phase: n[1], row: n[2], label: n[3], description: n[4], secs: n[5], compound: n[0] === "TESTING", external_statuses: [n[1].charAt(0) + n[1].slice(1).toLowerCase()] };
  });
  const NODE = {};
  NODES.forEach(function (n) { NODE[n.id] = n; });

  // src, dst, kind, label, guards, description
  const EDGES = [
    ["OPEN", "PLANNING", "forward", "Start", ["worktree_exists"], "An agent gets its own worktree and starts reading."],
    ["PLANNING", "PLAN_READY", "forward", "Plan written", ["plan_exists"], "The plan is saved and ready to read."],
    ["PLAN_READY", "IMPLEMENTING", "forward", "Approve plan", ["plan_exists"], "You accept the plan."],
    ["PLAN_READY", "PLANNING", "rework", "Revise plan", [], "The plan needs another pass."],
    ["IMPLEMENTING", "TESTING", "forward", "Open PR", ["pr_bound"], "The agent pushes a branch and opens a pull request."],
    ["IMPLEMENTING", "NEEDS_DECISION", "escalate", "Ask", [], "The agent stops and asks you."],
    ["NEEDS_DECISION", "IMPLEMENTING", "rework", "Answered", [], "Your answer sends the agent back to work."],
    ["TESTING", "IMPLEMENTING", "rework", "CI failed", ["pr_bound"], "A check failed and the agent fixes it."],
    ["TESTING", "IN_REVIEW", "forward", "CI passed", ["pr_bound", "ci_green"], "Every required check is green."],
    ["IN_REVIEW", "IMPLEMENTING", "rework", "Changes requested", [], "The reviewer asked for changes."],
    ["IN_REVIEW", "MERGE_READY", "forward", "Approved", ["ci_green"], "The reviewer approved the change."],
    ["MERGE_READY", "MERGED", "forward", "Merge", ["ci_green"], "The merge queue lands the change."],
    ["MERGED", "OPEN", "reopen", "Reopen", [], "The problem came back."]
  ].map(function (e) { return { src: e[0], dst: e[1], kind: e[2], label: e[3], guards: e[4], description: e[5] }; });
  const GUARDS = {
    worktree_exists: "The task has its own checkout.",
    plan_exists: "A written plan is attached to the task.",
    pr_bound: "A pull request is linked to the task.",
    ci_green: "Every required check passed on the latest commit."
  };

  // Routes start after OPEN. Tasks take different ones so that every state stays busy.
  const ROUTES = [
    ["PLANNING", "PLAN_READY", "IMPLEMENTING", "TESTING", "IN_REVIEW", "MERGE_READY", "MERGED"],
    ["PLANNING", "IMPLEMENTING", "NEEDS_DECISION", "IMPLEMENTING", "TESTING", "IN_REVIEW", "MERGE_READY", "MERGED"],
    ["PLANNING", "IMPLEMENTING", "TESTING", "IMPLEMENTING", "TESTING", "IN_REVIEW", "MERGED"],
    ["PLANNING", "PLAN_READY", "IMPLEMENTING", "TESTING", "IN_REVIEW", "IMPLEMENTING", "TESTING", "IN_REVIEW", "MERGE_READY", "MERGED"]
  ];

  // ---- Made-up tasks ----------------------------------------------------------------------
  // project, area, type, priority, title, file, plan, question, recommendation
  const TASKS = [
    ["teapot-api", "api", "Bug", "Major", "Kettle sensor reads fail when the lid is open", "sensors/kettle.py", "Retry the read, then report the lid as open", "How many retries before giving up?", "Three, then log a warning."],
    ["moon-garden", "data", "Task", "Minor", "Drop the unused seeds column", "db/schema.sql", "Back up the table, then drop the column", "The column looks unused. Drop it in this release?", "Yes, after taking a backup."],
    ["snack-finder", "web", "Improvement", "Major", "Cookie search takes four seconds", "search/query.ts", "Add an index and measure again", "Add an index or cache the results?", "Add the index first and measure."],
    ["sock-sorter", "api", "Bug", "Minor", "Striped socks get paired with plain ones", "match/pairs.py", "Compare patterns before sizes", "Keep the old size rule as a fallback?", "Yes, for one release."],
    ["cloud-counter", "data", "Bug", "Major", "Cumulus clouds are counted twice", "count/clouds.go", "Skip clouds that already have an ID", "Rewrite the old totals too?", "No, only count new clouds correctly."],
    ["tiny-radio", "web", "Improvement", "Minor", "Remember the last station", "player/state.ts", "Save the station when it changes", "Store the station per device or per account?", "Per device."],
    ["paper-planes", "api", "New feature", "Major", "Add wind to the flight simulator", "sim/flight.rs", "Add a wind vector to each step", "Two tests expect no wind. Update them?", "Yes, both tests are out of date."],
    ["soup-timer", "web", "Bug", "Critical", "Timer drifts by a minute overnight", "timer/clock.ts", "Use the monotonic clock", "This changes the exported time format. Is that fine?", "No, keep the format and convert at the edge."],
    ["pebble-notes", "data", "New feature", "Major", "Sync notes when back online", "sync/queue.kt", "Queue edits and replay them in order", "Which copy wins when both changed?", "Keep both copies and ask the writer."],
    ["duck-parade", "api", "Bug", "Minor", "Ducklings swap places at corners", "parade/order.py", "Sort by position along the path", "Allow ties in the duckling sort?", "Yes, break ties by name."],
    ["jam-shelf", "web", "Improvement", "Minor", "Warn before the jam expires", "alerts/expiry.ts", "Check dates once a day", "Warn three days or a week ahead?", "A week ahead."],
    ["lamp-choir", "api", "Improvement", "Major", "Dim every lamp in sync", "lamps/group.go", "Send one group message instead of forty", "Skip lamps that do not respond?", "Yes, and retry them later."],
    ["map-doodle", "web", "New feature", "Minor", "Let people draw a route by hand", "draw/route.ts", "Snap the line to nearby roads", "Snap to footpaths too?", "Yes, with a toggle."],
    ["bread-log", "data", "Bug", "Major", "Sourdough history loses the first rise", "log/rises.py", "Keep every rise, not only the last", "Rebuild the missing entries from photos?", "No, start clean from today."],
    ["owl-post", "api", "Improvement", "Critical", "Letters arrive out of order", "mail/route.rs", "Number each letter when it is sent", "Hold a late letter or deliver it anyway?", "Hold it for one minute, then deliver."],
    ["puzzle-box", "web", "Bug", "Minor", "The last piece never clicks in", "board/snap.ts", "Round positions before comparing", "Is a two pixel tolerance fine?", "Yes, two pixels."]
  ].map(function (t) {
    return { project: t[0], area: t[1], type: t[2], priority: t[3], title: t[4], file: t[5], plan: t[6], question: t[7], recommendation: t[8] };
  });
  const REVIEWERS = ["Robin", "Sasha", "Noor", "Kai"];
  const LAUNCHERS = ["claude", "codex", "pi", "agy"];

  // ---- State ----------------------------------------------------------------------------------
  const ago = function (sec) { return new Date(Date.now() - sec * 1000).toISOString(); };
  const items = [], decisions = [], commands = [], audit = [];
  let taskIndex = 0, nextKey = 101, nextPr = 212, nextAddr = 1, nextDecision = 31, nextCommand = 64, nextAudit = 400;
  let lastDecide = ago(70);

  function log(item, actor, action, outcome, at) {
    audit.unshift({ id: nextAudit++, ts: at || ago(0), actor: actor, terminal_key: item && item.agents[0] ? item.agents[0].key : "", group_key: item ? item.key : "", action: action, outcome: outcome, rule_id: "", detail_json: "{}", detail: {} });
    audit.length = Math.min(audit.length, 40);
  }

  function command(item, actor, action, payload, at) {
    commands.unshift({ id: nextCommand++, actor: actor, terminal_key: item.agents[0] ? item.agents[0].key : "", expected_group: item.key, action: action, payload_json: JSON.stringify(payload), status: "ok", error: "", created_at: at || ago(0), updated_at: at || ago(0), processed_at: at || ago(0) });
    commands.length = Math.min(commands.length, 30);
  }

  function addAgent(item, role) {
    const n = nextAddr++, address = "t" + n;
    item.agents.push({ key: CORE + ":" + address, address: address, role: role, launcher: LAUNCHERS[n % LAUNCHERS.length], started: ago(0) });
  }

  function newItem() {
    const i = taskIndex++;
    const item = { task: TASKS[i % TASKS.length], key: "DEMO-" + nextKey++, route: ["OPEN"].concat(ROUTES[i % ROUTES.length]), step: 0, since: ago(0), pr: 0, agents: [], history: [], reviewer: REVIEWERS[i % REVIEWERS.length], workers: i % 3 === 1 ? 1 : 2, readers: i % 2 ? 1 : 2 };
    items.push(item);
    return item;
  }

  const stateOf = function (item) { return item.route[item.step]; };
  const asks = function (state) { return state === "PLAN_READY" || state === "NEEDS_DECISION"; };

  function openDecision(item, at) {
    const plan = stateOf(item) === "PLAN_READY";
    decisions.unshift({
      id: nextDecision++, dedupe_key: item.key + ":" + item.step, terminal_key: item.agents[0].key, group_key: item.key,
      category: plan ? "plan" : "question",
      summary: plan ? "Plan for " + item.key + " is ready: " + item.task.plan + "." : item.task.question,
      recommendation: plan ? "Review the plan and approve to start implementation." : "Review the question and reply: " + item.task.recommendation,
      reply_prompt: plan ? "Approved. Start implementing the plan." : item.task.recommendation,
      detail_json: "{}", status: "open", resolution_note: "", created_at: at, updated_at: at, resolved_at: null, terminal_turn: 4, terminal_status: "blocked", reminders_sent: [], last_reminded_at: null
    });
    decisions.length = Math.min(decisions.length, 20);
  }

  // Move one task to its next state and keep its agents, decisions and history in step.
  function advance(item, at) {
    const from = stateOf(item);
    at = at || ago(0);
    item.step += 1;
    const to = stateOf(item);
    item.since = at;
    item.due = Date.parse(at) + NODE[to].secs * 1000;
    if (!item.agents.length && to !== "OPEN") { addAgent(item, "lead"); log(item, "daemon", "spawn", "ok", at); }
    const want = to === "MERGED" ? 0 : to === "IMPLEMENTING" ? item.workers : to === "IN_REVIEW" ? item.readers : 1;
    while (item.agents.length < want) addAgent(item, "worker");
    if (item.agents[1]) item.agents[1].role = to === "IN_REVIEW" ? "review" : "worker";
    if (to === "TESTING" && !item.pr) item.pr = nextPr++;

    decisions.forEach(function (d) {
      if (d.group_key !== item.key || d.status !== "open") return;
      Object.assign(d, { status: "resolved", resolved_at: at, updated_at: at, resolution_note: "Sent reply: " + (d.reply_prompt || d.recommendation) });
      command(item, "web", "send", { decision_id: d.id }, at);
      log(item, "web", "decision_accept", "ok", at);
    });
    if (asks(to)) { openDecision(item, at); log(item, "auto-decider", "escalate", "ok", at); }
    else if (to === "IMPLEMENTING" && from === "TESTING") log(item, "auto-decider", "auto_send", "ok", at);
    else if (to === "MERGED") log(item, "daemon", "close", "ok", at);
    const edge = EDGES.find(function (e) { return e.src === from && e.dst === to; });
    item.history.unshift({ id: nextAudit++, ticket: item.key, from_state: from, to_state: to, actor: asks(from) ? "you" : "daemon", reason: edge ? edge.description : "The plan was small enough to approve automatically.", guards_skipped: 0, meta_json: "{}", created_at: at });
    item.agents.length = Math.min(item.agents.length, want);
  }

  // Start mid-day, with every kind of bot on screen: each entry is where that task already is.
  ["IN_REVIEW", "NEEDS_DECISION", "IMPLEMENTING", "IN_REVIEW", "IMPLEMENTING", "TESTING", "PLANNING", "IMPLEMENTING", "MERGE_READY", "IN_REVIEW", "TESTING", "PLANNING", "MERGED", "OPEN"].forEach(function (state, i) {
    const item = newItem();
    const stop = item.route.indexOf(state);
    for (let s = 0; s < stop; s++) advance(item, ago((stop - s - 1) * 900 + 40 + (i * 53) % 400));
    item.due = Date.now() + (0.2 + (i * 5 % 11) / 11) * NODE[stateOf(item)].secs * 1000;
  });
  audit.sort(function (a, b) { return a.ts < b.ts ? 1 : -1; });
  commands.sort(function (a, b) { return a.created_at < b.created_at ? 1 : -1; });
  commands.forEach(function (c, i) { c.id = nextCommand - 1 - i; });

  function tick() {
    const agentCount = items.reduce(function (n, it) { return n + it.agents.length; }, 0);
    const asking = items.filter(function (it) { return asks(stateOf(it)); }).length;
    const ready = items.filter(function (it) {
      if (asks(it.route[it.step + 1])) return asking < MAX_QUESTIONS;
      return stateOf(it) !== "OPEN" || agentCount <= AGENT_LIMIT;
    }).sort(function (a, b) { return a.due - b.due; });
    const item = ready[0];
    if (stateOf(item) === "MERGED") {
      items.splice(items.indexOf(item), 1);
      const fresh = newItem();
      fresh.due = Date.now() + NODE.OPEN.secs * 1000;
    } else advance(item);
  }

  // ---- What each agent is doing ------------------------------------------------------------------
  function activity(item, agent) {
    const t = item.task, state = stateOf(item);
    if (agent.role === "review") {
      return { status: "working", summary: "Reading PR #" + item.pr + " and noting questions for " + item.reviewer + "." };
    }
    if (agent.role === "worker") return { status: "working", summary: "Writing tests for " + t.file + "." };
    const wait = function (kind, label, detail) { return { status: "idle", wait: { kind: kind, label: label, detail: detail, signature: "", since: item.since, url: "" }, summary: detail }; };
    switch (state) {
      case "PLANNING": return { status: "working", summary: "Reading " + t.file + " and drafting a plan." };
      case "PLAN_READY": return { status: "blocked", summary: "Plan is ready: " + t.plan + "." };
      case "IMPLEMENTING": return { status: "working", summary: "Editing " + t.file + ": " + t.plan.charAt(0).toLowerCase() + t.plan.slice(1) + "." };
      case "NEEDS_DECISION": return { status: "blocked", summary: t.question };
      case "TESTING": return wait("ci", "CI on PR #" + item.pr, "Pushed the change. Waiting for the checks to finish.");
      case "IN_REVIEW": return wait("review", item.reviewer + "'s review", "CI is green. Waiting for " + item.reviewer + " to review PR #" + item.pr + ".");
      default: return wait("merge_queue", "merge queue", "Approved. Waiting for its turn to merge.");
    }
  }

  const url = function (item, kind) { return LINK_BASE + (kind === "pr" ? "pull/" + item.pr : "tasks/" + item.key); };

  function terminalRow(item, agent) {
    const act = activity(item, agent), blocked = act.status === "blocked";
    const group = item.key + (agent.role === "lead" ? "" : "-" + agent.role);
    const attention = blocked ? "needs_decision" : act.wait ? "waiting_external" : "working";
    return {
      terminal_key: agent.key, address: agent.address, name: group, group: group, role: agent.role, owner: "demo", launcher: agent.launcher, managed: true,
      state: "live", effective_status: act.status, attention_rank: blocked ? 0 : 3, reported: true, turn: item.step + 1,
      cwd: "/home/demo/src/" + item.task.project, where: item.task.project, space_hint: null,
      paused: false, pause_reason: "", breaker_tripped: false, consecutive_auto: 0, open_decisions: blocked ? 1 : 0,
      attention_state: attention, attention_priority: blocked ? 0 : act.wait ? 2 : 1, wait_state: act.wait || null,
      triage: { terminal_key: agent.key, action: blocked ? "escalate" : "wait", summary: act.summary, recommendation: "", reply_prompt: "", next_step: "", category: "" },
      badges: [{ label: agent.role }, { label: agent.launcher }].concat(item.pr ? [{ label: "PR #" + item.pr }] : []),
      links: [{ label: "Task", url: url(item) }].concat(item.pr ? [{ label: "PR", url: url(item, "pr") }] : [])
    };
  }

  function terminals() {
    const rows = [];
    items.forEach(function (item) { item.agents.forEach(function (a) { rows.push(terminalRow(item, a)); }); });
    return rows.sort(function (a, b) { return a.attention_priority - b.attention_priority || (a.group < b.group ? -1 : 1); });
  }

  const spaces = function (item) {
    return item.agents.map(function (a) { return Object.assign(terminalRow(item, a), { label: item.key + (a.role === "lead" ? "" : "-" + a.role), kind: a.role, pr: item.pr || null }); });
  };

  // ---- Views -------------------------------------------------------------------------------------------
  const VIEWS = [
    { view_id: "issues", plugin_id: "demo", title: "Issues", kind: "kanban", order: 10, description: "Tasks by phase" },
    { view_id: "workflow", plugin_id: "demo", title: "Workflow", kind: "state_graph", order: 20, description: "Tasks on the state graph" }
  ];

  function kanban(params) {
    const areas = ["api", "web", "data"], raw = params.get("filters");
    const active = raw === null ? areas : raw.split(",");
    return {
      board_name: "Demo board", refresh_label: "Refresh",
      filters: areas.map(function (a) { return { id: a, label: a, active: active.indexOf(a) >= 0 }; }),
      columns: PHASES.map(function (p) {
        const cards = items.filter(function (it) { return NODE[stateOf(it)].phase === p.id && active.indexOf(it.task.area) >= 0; }).map(function (it) {
          return {
            key: it.key, url: url(it), summary: it.task.title, status: p.label, issue_type: it.task.type, priority: it.task.priority, assignee: it.task.project, labels: [it.task.area],
            spaces: spaces(it), workflow: { state: stateOf(it), phase: p.id, drift: false, external_drift: false }, pr_number: it.pr || null, pr_url: it.pr ? url(it, "pr") : "", graph_view_id: "workflow", actions: []
          };
        });
        return { id: p.id, title: p.label.toUpperCase(), count: cards.length, cards: cards };
      })
    };
  }

  function guard(item, id) {
    const state = stateOf(item);
    const ok = id === "worktree_exists" ? true : id === "plan_exists" ? state !== "OPEN" && state !== "PLANNING" : id === "pr_bound" ? item.pr > 0 : state !== "TESTING" && state !== "IMPLEMENTING";
    return { guard_id: id, passed: ok, detail: GUARDS[id] };
  }

  function graph() {
    return {
      phases: PHASES, nodes: NODES, edges: EDGES, external_status_label: "Board", guard_descriptions: GUARDS, substate_descriptions: {}, substate_schema: { allowed_outer_states: [] },
      items: items.map(function (it) {
        const state = stateOf(it), phase = NODE[state].phase;
        return {
          key: it.key, url: url(it), summary: it.task.title, state: state, phase: phase, external_status: phase, external_status_label: "Board", external_drift: false, drift: false,
          pr_number: it.pr || null, pr_url: it.pr ? url(it, "pr") : "", head_sha: "", worktree_path: it.agents.length ? "/home/demo/src/" + it.task.project + "/" + it.key : "", spaces: spaces(it),
          substates: it.pr ? { review: state === "IN_REVIEW" ? "reading" : state === "TESTING" ? "none" : "approved", ci: state === "TESTING" ? "running" : "ok" } : {},
          allowed_transitions: EDGES.filter(function (e) { return e.src === state; }).map(function (e) {
            const guards = e.guards.map(function (g) { return guard(it, g); });
            return { src: e.src, dst: e.dst, kind: e.kind, label: e.label, description: e.description, guards: guards, can_transition: guards.every(function (g) { return g.passed; }) };
          }),
          history: it.history
        };
      }),
      unregistered_items: []
    };
  }

  function viewData(id, params) {
    const v = VIEWS.find(function (x) { return x.view_id === id; });
    return v ? { view_id: id, kind: v.kind, title: v.title, data: id === "issues" ? kanban(params) : graph(), warnings: [], generated_at: ago(0) } : null;
  }

  // ---- Terminal screens ------------------------------------------------------------------------------------
  function transcript(item, agent) {
    const t = item.task, state = stateOf(item), act = activity(item, agent), id = agent.key + ":";
    const base = Date.parse(item.since) / 1000, at = function (back) { return new Date((base - back) * 1000).toISOString(); };
    const tool = function (n, name, summary, output, extra) { return Object.assign({ kind: "tool", id: id + n, name: name, summary: summary, input_text: summary, output_text: output, state: "ok", error: false }, extra); };
    const say = function (n, back, parts) { return { id: id + n, role: "assistant", ts: at(back), model: null, parts: parts }; };
    const md = function (text) { return { kind: "markdown", text: text }; };
    const ask = agent.role === "review" ? "Read PR #" + item.pr + " and list anything a reviewer should ask about."
      : agent.role === "worker" ? "Write tests for `" + t.file + "` while the lead agent makes the change."
      : "Work on " + item.key + ": " + t.title + ". Write a short plan first.";
    const turns = [
      { id: id + "u1", role: "user", ts: at(600), model: null, parts: [md(ask)] },
      say("a1", 560, [tool("r1", "Read", t.file, "1  # " + t.project + "\n2  # " + t.title), md("I read `" + t.file + "`. My plan:\n\n1. " + t.plan + ".\n2. Add a test that fails today.\n3. Run the whole suite.")])
    ];
    if (agent.role === "lead" && state !== "PLANNING" && state !== "PLAN_READY") {
      turns.push({ id: id + "u2", role: "user", ts: at(420), model: null, parts: [md("Looks good. Go ahead.")] });
      turns.push(say("a2", 300, [tool("e1", "Edit", t.file, "Updated " + t.file), tool("b1", "Bash", "just test", "24 passed in 3.1s"), md("The change is in and the tests pass.")]));
    }
    if (state === "PLAN_READY") turns.push(say("a3", 0, [md("The plan is ready. **May I start?**")]));
    else if (state === "NEEDS_DECISION") turns.push(say("a3", 0, [md("I need an answer before I go on.\n\n**" + t.question + "**\n\nI suggest: " + t.recommendation)]));
    else turns.push(say("a3", 0, [md(act.summary)]));
    return { source: "transcript", agent: agent.launcher, turns: turns, prompt: null, chrome: [], fallback_reason: null, truncated: false, total_turns: turns.length, model: null, revision: id + item.step };
  }

  function rawText(view) {
    return view.turns.map(function (turn) {
      return turn.parts.map(function (p) {
        if (p.kind === "tool") return "● " + p.name + "(" + p.summary + ")\n  ⎿ " + p.output_text.split("\n").join("\n    ");
        return (turn.role === "user" ? "❯ " : "● ") + p.text.replace(/\*\*|`/g, "");
      }).join("\n");
    }).join("\n\n") + "\n";
  }

  function findAgent(key) {
    for (const item of items) for (const agent of item.agents) if (agent.key === key) return { item: item, agent: agent };
    return null;
  }

  function screen(key, params) {
    const hit = findAgent(key);
    if (!hit) return null;
    const row = terminalRow(hit.item, hit.agent), view = transcript(hit.item, hit.agent);
    const out = { ok: true, terminal_key: key, address: row.address, name: row.name, group: row.group, state: "live", effective_status: row.effective_status, cwd: row.cwd, app: row.launcher, cols: 100, rows: 30, text: rawText(view), complete: true, how: "screen", why: null, lines: 120 };
    if (params.get("render") !== "raw") out.view = view;
    return out;
  }

  // ---- Fake server ----------------------------------------------------------------------------------------------
  function status() {
    const rows = terminals(), count = function (s) { return rows.filter(function (r) { return r.attention_state === s; }).length; };
    if (Date.now() - Date.parse(lastDecide) > 120000) lastDecide = ago(0);
    return {
      auto: { effective_mode: "auto", auto_decide_enabled: true, watch_only: false, daemon_running: true, daemon_pid: 4242, daemon_started_at: ago(86400), daemon_heartbeat_at: ago(2), last_decide_at: lastDecide, hc_connected: true, last_error: "", open_decisions: count("needs_decision"), pending_commands: 0, paused_terminals: 0, decide_interval_seconds: 600, state_dir: "~/.local/state/hc-commander" },
      hc_reachable: true, live_terminals: rows.length, attention_terminals: count("needs_decision"), waiting_external_terminals: count("waiting_external"),
      banners: [{ label: "Read-only demo. Every task, terminal and number here is made up." }], warnings: []
    };
  }

  function route(path, params) {
    let m;
    if (path === "/api/auth/status") return { authenticated: false, auth_method: null, user: null, tailscale_auth_enabled: false, auth_methods: [] };
    if (path === "/api/status") return status();
    if (path === "/api/terminals") return { terminals: terminals(), banners: [], warnings: [] };
    if (path === "/api/decisions") return { decisions: decisions.filter(function (d) { return params.get("status") === "all" || d.status === "open"; }) };
    if (path === "/api/commands") return { commands: commands };
    if (path === "/api/audit") return { audit: audit };
    if (path === "/api/views") return { views: VIEWS };
    if ((m = /^\/api\/views\/([^/]+)$/.exec(path))) return viewData(decodeURIComponent(m[1]), params);
    if ((m = /^\/api\/terminals\/([^/]+)\/screen$/.exec(path))) return screen(decodeURIComponent(m[1]), params);
    return null;
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    const target = new URL(typeof input === "string" ? input : input.url, window.location.origin);
    if (target.origin !== window.location.origin || target.pathname.indexOf("/api/") !== 0) return realFetch(input, init);
    const reply = function (code, body) { return Promise.resolve(new Response(JSON.stringify(body), { status: code, headers: { "Content-Type": "application/json" } })); };
    const fail = function (code, message) { return reply(code, { ok: false, error: { code: "DEMO", message: message } }); };
    if (init && init.method && init.method !== "GET") return fail(403, "This demo is read-only.");
    const body = route(target.pathname, target.searchParams);
    return body ? reply(200, body) : fail(404, "This terminal has finished and closed.");
  };

  const streams = [];
  window.EventSource = function () {
    const self = this, handlers = {};
    self.addEventListener = function (name, fn) { (handlers[name] = handlers[name] || []).push(fn); };
    self.emit = function (name, data) { (handlers[name] || []).forEach(function (fn) { fn({ data: JSON.stringify(data) }); }); };
    self.close = function () { streams.splice(streams.indexOf(self), 1); };
    streams.push(self);
    setTimeout(function () { self.emit("connected", { seq: 0 }); }, 0);
  };
  let seq = 0;
  setInterval(function () {
    if (document.visibilityState !== "visible") return;
    tick();
    seq += 1;
    streams.forEach(function (s) { s.emit("change", { seq: seq, reason: "state" }); });
  }, TICK_MS);

  // Live PTY tab: print the screen once, as an observer would see it.
  window.WebSocket = function (address) {
    const self = this, handlers = {}, m = /\/api\/terminals\/([^/]+)\/ws/.exec(address);
    const emit = function (name, ev) { (handlers[name] || []).forEach(function (fn) { fn(ev || {}); }); };
    self.readyState = 0;
    self.addEventListener = function (name, fn) { (handlers[name] = handlers[name] || []).push(fn); };
    self.send = function () {};
    self.close = function () { self.readyState = 3; };
    setTimeout(function () {
      if (self.readyState === 3) return;
      const hit = m && findAgent(decodeURIComponent(m[1]));
      if (!hit) { self.readyState = 3; emit("close"); return; }
      self.readyState = 1;
      emit("open");
      emit("message", { data: JSON.stringify({ type: "size", cols: 100, rows: 30 }) });
      emit("message", { data: new TextEncoder().encode(rawText(transcript(hit.item, hit.agent)).replace(/\n/g, "\r\n")).buffer });
    }, 150);
  };

  // The real page installs a service worker for the whole site. The demo must not.
  try { delete Navigator.prototype.serviceWorker; } catch (e) {}

  let toastTimer = 0;
  document.addEventListener("click", function (ev) {
    const link = ev.target.closest && ev.target.closest('a[href^="' + LINK_BASE + '"]');
    if (!link) return;
    ev.preventDefault();
    document.getElementById("toast-msg").textContent = "This link is made up, like the rest of the demo.";
    const toast = document.getElementById("toast");
    toast.style.display = "flex";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.style.display = "none"; }, 3000);
  }, true);

  // Open on the board, where the bots are biggest.
  if (!window.location.hash) window.history.replaceState(null, "", "#view/issues");
})();
