// Part b of the page: running, how far a run is, what it found, what it did not open, and what changed.
// Everything shown comes from the server (/api/active, /api/runs, /api/runs/{id}/found): leaving the page and coming
// back shows the same state, and closing it stops nothing.

const STUCK_AFTER_S = 60;           // no new step for this long is said out loud
const MOVING_FOR_S = 15;            // the indicator moves only while steps arrive
const WALK_STAGES = ['starting', 'walking', 'second look', 'checking other languages'];

let ACTIVE = [], RUNS = [], selected = null, foundData = null, reportOpen = false, mode = 'compare', runNote = null;
let ended = null;                   // {run_id, project, word}: a run seen going on here that has ended
let stuckSaid = false, ticking = false, timer = null;

const currentProject = () => loaded ? projectOf(loaded) : null;
const liveOf = project => ACTIVE.find(o => o.project === project);
const runsOf = project => RUNS.filter(r => r.project === project);
const api = (url, options) => fetch(url, options).then(async r => ({ ok: r.ok, status: r.status,
  body: await r.json().catch(() => ({})) }));

function duration(s) {
  if (s < 60) return t('dur_s', { s });
  if (s < 3600) return s % 60 ? t('dur_ms', { m: Math.floor(s / 60), s: s % 60 }) : t('dur_m', { m: s / 60 });
  return t('dur_hm', { h: Math.floor(s / 3600), m: Math.round(s % 3600 / 60) });
}
const when = run => new Date(typeof run.started_at === 'number' ? run.started_at * 1000 : run.started_at).toLocaleString();
const announce = text => { $('announce').textContent = text; };
// a part that is not there is left out: the DOM's own append would write the word "null"
const add = (node, ...parts) => node.append(...parts.filter(Boolean));

// how a run ended, in one or two words
function outcome(run) {
  if (run.status === 'running') return t('out_running');
  if (run.field) return t('out_setting');
  if (run.why) return t('out_' + (['stopped', 'interrupted', 'browser'].includes(run.why) ? run.why : 'failed'));
  return t('out_done');
}

// why a run did not finish, in the page's words, and the way to the setting that has to be corrected
const whyText = run => t('why_' + (run.why || 'other'), { host: run.host, label: field(run.field)?.label });
const fieldLink = run => run.field ? button(t('go_field', { label: field(run.field).label }), () => goField(run.field),
  { class: 'to-field' }) : null;
function goField(id) {
  go('project');
  group = groupOf(id);
  draw();
  const at = $('f-' + id) || document.querySelector(`[data-field="${id}"]`);
  at?.scrollIntoView({ block: 'center' });
  at?.focus();
}

// ---- the running block ------------------------------------------------------------------------------------------
function liveBlock(op) {
  const box = el('div', { class: 'live', id: 'live-block', 'data-run': op.run_id },
    el('div', { class: 'live-head' }, el('span', { class: 'spin', 'aria-hidden': 'true' }),
      el('b', { id: 'live-stage' }), el('span', { class: 'soft', id: 'live-time' })),
    el('p', { id: 'live-counts' }),
    el('p', { class: 'soft', id: 'live-now' }),
    el('div', { id: 'live-bars' }),
    el('p', { class: 'soft', id: 'live-last' }),
    el('div', { class: 'warn', id: 'live-stuck', hidden: true }),
    el('div', { class: 'actions' }, button(t('stop'), () => stopRun(op.run_id), { id: 'stop', class: 'stop' }),
      el('span', { class: 'status', id: 'live-stop-note' })),
    el('p', { class: 'hint' }, t('close_page_note')),
    loaded?.config.allow_mutating ? el('p', { class: 'warn' }, t('data_stays')) : null);
  fillLive(box, op);
  return box;
}

function bar(id, done, max, key) {
  return el('div', { class: 'bar' }, el('label', { for: id }, t(key, { n: done, max })),
    el('progress', { id, max, value: Math.min(done, max) }));
}

// written over the block already on the page, so that nothing is redrawn under the pointer
function fillLive(box, op) {
  const at = id => box.querySelector('#' + id);
  const moving = op.idle_s < MOVING_FOR_S && WALK_STAGES.includes(op.stage);
  box.classList.toggle('moving', moving);
  at('live-stage').textContent = (op.kind === 'run' ? '' : t('kind_' + op.kind.replace(' ', '_')) + ': ')
    + t('stage_' + op.stage.replaceAll(' ', '_'));
  at('live-time').textContent = t('time_passed', { time: duration(op.elapsed_s) });
  at('live-counts').textContent = t('counts', { pages: op.pages, paths: op.paths, pressed: op.pressed })
    + (op.errors ? ' · ' + t('count_errors', { n: op.errors }) : '');
  at('live-now').textContent = op.now_button && WALK_STAGES.includes(op.stage)
    ? t('now', { page: op.now_page || t('start_page'), button: op.now_button }) : '';
  at('live-bars').replaceChildren(...(op.max_paths ? [bar('bar-paths', op.paths, op.max_paths, 'bar_paths'),
    bar('bar-pages', op.pages, op.max_pages, 'bar_pages'), el('p', { class: 'hint' }, t('may_end_early'))] : []));
  at('live-last').textContent = op.last_run_s === null || op.last_run_s === undefined ? ''
    : t('last_took', { time: duration(op.last_run_s) });
  const stuck = WALK_STAGES.includes(op.stage) && op.idle_s >= STUCK_AFTER_S;
  at('live-stuck').hidden = !stuck;
  if (stuck) {
    const expected = op.long_wait_s >= STUCK_AFTER_S && op.idle_s <= op.long_wait_s + 30;
    at('live-stuck').textContent = t(expected ? 'long_wait' : 'stuck',
      { time: duration(op.idle_s), max: duration(op.long_wait_s) });
    if (!stuckSaid) announce(at('live-stuck').textContent);
  }
  stuckSaid = stuck;
  at('stop').disabled = op.stopping;
  if (op.stopping) at('live-stop-note').textContent = t('stopping');
}

async function stopRun(runId) {
  const answer = await api(`/api/runs/${encodeURIComponent(runId)}/stop`, { method: 'POST' });
  const note = $('live-stop-note');
  if (note) note.textContent = t(answer.ok ? 'stopping' : 'stop_too_late');
  if (answer.ok) { announce(t('stopping')); if ($('stop')) $('stop').disabled = true; }
}

// ---- the header and the tab's title, on every tab ---------------------------------------------------------------
function paintHeader() {
  const op = liveOf(currentProject()) || ACTIVE[0], chip = $('live-chip');
  chip.hidden = !op && !ended;
  if (op) {
    chip.textContent = t('chip_running', { project: op.project, paths: op.paths, pages: op.pages });
    chip.onclick = () => showProject(op.project, 'run');
    document.title = t('title_running', { paths: op.paths });
  } else if (ended) {
    chip.textContent = t('chip_ended', { project: ended.project, word: ended.word });
    chip.onclick = () => { selected = ended.run_id; showProject(ended.project, ended.setting ? 'run' : 'found'); };
    document.title = t('title_ended', { word: ended.word });
  } else {
    document.title = t('title');
  }
}

async function showProject(project, to) {
  if (currentProject() !== project) {
    const entry = CONFIGS.find(c => projectOf(c) === project);
    if (!entry) { go('projects'); return; }
    await open(entry.name);
    if (currentProject() !== project) return;          // unsaved changes were kept
  }
  go(to);
}

// ---- asking the server ------------------------------------------------------------------------------------------
async function readRuns() {
  const answer = await api('/api/runs');
  if (answer.ok) RUNS = answer.body;
}

// the open report's own buttons continue a run and then reload it: the page is not drawn again under them
const mayRedraw = () => step === 'run' || step === 'projects' || ['table', 'map'].includes(step) || (['found', 'changes'].includes(step) && !reportOpen);

async function tick() {
  if (ticking) return;
  ticking = true;
  try {
    const answer = await api('/api/active');
    if (!answer.ok) return;
    const before = ACTIVE;
    ACTIVE = answer.body;
    const gone = before.filter(o => !ACTIVE.some(n => n.run_id === o.run_id));
    const came = ACTIVE.filter(n => !before.some(o => o.run_id === n.run_id));
    for (const op of came) { announce(t('said_started', { project: op.project })); ended = null; }
    if (gone.length || came.length) await readRuns();
    for (const op of gone) {
      const run = RUNS.find(r => r.run_id === op.run_id);
      if (!run) continue;
      ended = { run_id: op.run_id, project: op.project, word: outcome(run), setting: !!run.field };
      announce(t('said_ended', { project: op.project, word: ended.word }));
      foundData = null;
      if (op.project === currentProject()) selected = op.run_id;
    }
    const block = $('live-block'), live = block && ACTIVE.find(o => o.run_id === block.dataset.run);
    if (live) fillLive(block, live);
    if ((gone.length || came.length) && mayRedraw()) draw();
    paintHeader();
  } finally {
    ticking = false;
    clearTimeout(timer);
    timer = setTimeout(tick, ACTIVE.length ? 1000 : 3000);
  }
}

// ---- Run --------------------------------------------------------------------------------------------------------
async function startRun() {
  runNote = null;
  if (!loaded || dirty()) {
    if (!await save()) return;                         // the form says what is missing
    step = 'run';
  }
  const answer = await api(`/api/runs?saved=${encodeURIComponent(loaded.name)}&baseline=${mode}`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(loaded.config) });
  if (answer.status === 409) {
    runNote = { text: t('already_running'), run_id: answer.body.run_id };
  } else if (!answer.ok) {
    runNote = answer.body.field ? { text: whyText(answer.body), field: answer.body.field }
      : { text: t('start_failed', { why: typeof answer.body.detail === 'string' ? answer.body.detail : answer.status }) };
  } else {
    ended = null; foundData = null; selected = null;
  }
  await tick();
  draw();
}

// a first run that was only compared has nothing to be compared with: it can still become the baseline
function baselineOffer(run, changes) {
  if (!changes?.baseline || changes.recorded) return null;
  return el('div', { class: 'offer' }, el('p', {}, t('first_not_saved')),
    button(t('save_baseline'), () => saveBaseline(run.run_id), { id: 'save-baseline' }));
}

async function saveBaseline(runId) {
  const answer = await api(`/api/runs/${encodeURIComponent(runId)}/save-baseline`, { method: 'POST' });
  runNote = answer.ok ? null : { text: t('baseline_failed', { why: answer.body.detail || answer.status }) };
  if (!answer.ok) alert(runNote.text);
  foundData = null;
  draw();
}

function resultBlock(run) {
  if (run.field) {                                 // a wrong setting: there is no result to look at
    return el('div', { class: 'warn result' }, el('p', {}, el('b', {}, outcome(run) + '. '), whyText(run)), fieldLink(run));
  }
  const compared = run.why ? null : readFound(run).data?.changes;
  return el('div', { class: run.why ? 'warn result' : 'note result' }, el('b', {}, outcome(run) + '. '),
    el('span', {}, run.why ? whyText(run) : t('said_result', { pages: run.summary?.states_discovered ?? 0,
      paths: run.summary?.flows_total ?? 0 })), ' ',
    button(t('see_found'), () => { selected = run.run_id; go('found'); }, { class: 'main', id: 'see-found' }),
    baselineOffer(run, compared));
}

function runsTable(runs, withProject) {
  return el('table', { class: 'runs' }, el('tbody', {}, el('tr', {}, withProject ? el('th', {}, t('pick')) : null,
    el('th', {}, t('col_started')), el('th', {}, t('col_outcome')), el('th', {}, t('col_size')), el('th', {}, '')),
    ...runs.map(r => el('tr', { 'data-run': r.run_id }, withProject ? el('td', {}, r.project) : null,
      el('td', {}, when(r)), el('td', {}, outcome(r)),
      el('td', {}, r.summary ? t('size', { pages: r.summary.states_discovered, paths: r.summary.flows_total }) : ''),
      el('td', {}, r.status === 'running' ? null
        : r.field && !withProject ? fieldLink(r)
        : withProject ? (r.has_report ? el('a', { href: `/api/runs/${r.run_id}/report`, target: '_blank' }, t('open_report')) : null)
          : button(t('see_found'), () => { selected = r.run_id; reportOpen = false; go('found'); }, { class: 'see' }),
        ' ', r.status === 'running' ? null : button(t('delete_run'), () => deleteRun(r.run_id), { class: 'del' }))))));
}

async function deleteRun(runId) {
  if (!confirm(t('delete_run_ask'))) return;
  await api('/api/runs/' + encodeURIComponent(runId), { method: 'DELETE' });
  if (selected === runId) { selected = null; foundData = null; }
  if (ended?.run_id === runId) ended = null;
  await readRuns();
  draw();
  paintHeader();
}

function runStep() {
  const project = loaded ? projectOf(loaded) : null;
  const card = el('div', { class: 'card' }, el('h2', {}, t('run_title')));
  if (!loaded && !form.values.start_url.trim()) {
    add(card, el('p', {}, t('fill_project_first')), button(t('go_project'), () => go('project'), { class: 'main' }));
    return card;
  }
  const op = liveOf(project), runs = runsOf(project);
  if (runNote) {
    add(card, el('div', { class: 'error', role: 'alert' }, el('p', {}, runNote.text),
      fieldLink(runNote),
      runNote.run_id ? button(t('show_running'), () => { runNote = null; draw(); $('live-block')?.scrollIntoView(); },
        { id: 'show-running' }) : null));
  }
  if (op) add(card, liveBlock(op));
  else {
    const last = ended && ended.project === project ? runs.find(r => r.run_id === ended.run_id) : null;
    if (last) add(card, resultBlock(last));
    const choice = (value, label) => {
      const radio = el('input', { type: 'radio', name: 'mode', id: 'mode-' + value, value });
      radio.checked = mode === value;
      radio.onchange = () => { mode = value; };
      return el('p', {}, el('label', {}, radio, ' ', t(label)));
    };
    add(card, el('fieldset', { class: 'modes' }, el('legend', {}, t('mode_legend')), choice('compare', 'mode_check'),
      choice('record', 'mode_record'), el('p', { class: 'hint' }, t('mode_hint'))),
      el('div', { class: 'actions' }, button(t(loaded && !dirty() ? 'run' : 'save_and_run'), startRun,
        { class: 'main', id: 'run' })));
  }
  if (runs.length) add(card, el('h3', {}, t('runs_of')), runsTable(runs, false));
  return card;
}

// runs whose project no saved settings file names (started by a script, or their settings were deleted)
function otherRuns() {
  const known = new Set(CONFIGS.map(projectOf));
  const other = RUNS.filter(r => !known.has(r.project));
  return other.length ? el('div', {}, el('h3', {}, t('other_runs')), runsTable(other, true)) : null;
}

// ---- What was found, Changes ------------------------------------------------------------------------------------
// runs with something to show: one that a wrong setting stopped is not a result
const resultsOf = project => runsOf(project).filter(r => r.status !== 'running' && !r.field);
function settingNote() {
  const newest = runsOf(currentProject()).find(r => r.status !== 'running');
  return newest?.field ? el('div', { class: 'warn', id: 'setting-note' }, el('p', {}, whyText(newest)), fieldLink(newest)) : null;
}

function chosenRun() {
  const runs = resultsOf(currentProject());
  return runs.find(r => r.run_id === selected) || runs[0] || null;
}

function readFound(run) {
  if (foundData?.run_id === run.run_id) return foundData;
  foundData = { run_id: run.run_id, loading: true };
  api(`/api/runs/${encodeURIComponent(run.run_id)}/found`).then(answer => {
    if (foundData?.run_id !== run.run_id) return;
    foundData = { run_id: run.run_id, data: answer.ok ? answer.body : null };
    if (mayRedraw()) draw();
  });
  return foundData;
}

function runPicker(run) {
  const runs = resultsOf(currentProject());
  const pick = el('select', { id: 'run-pick' }, ...runs.map(r => el('option', { value: r.run_id }, when(r) + ' — ' + outcome(r))));
  pick.value = run.run_id;
  pick.onchange = () => { selected = pick.value; reportOpen = false; draw(); };
  return el('p', {}, el('label', { for: 'run-pick' }, t('which_run') + ' '), pick);
}

// what a tab holds, from the real run: no_run | running | stopped (or incomplete) | done | not_built
function tabState(name) {
  if (name === 'table' || name === 'map') return 'not_built';
  if (liveOf(currentProject())) return 'running';
  const run = chosenRun();
  if (!run) return 'no_run';
  return run.why || (foundData?.run_id === run.run_id && foundData.data?.limit_stops?.length) ? 'stopped' : 'done';
}
const tabCard = (...parts) => el('div', { class: 'card', 'data-state': tabState(step) }, ...parts.filter(Boolean));
const runningNote = () => liveOf(currentProject())
  ? el('p', { class: 'note', id: 'running-note' }, t('running_shows_earlier')) : null;

// one line for a run that a limit on the whole run cut, with the way to that limit
function incompleteNotes(data) {
  return (data?.limit_stops || []).map(s => el('div', { class: 'warn incomplete' },
    el('span', {}, t(s.field === 'max_flows' ? 'not_all_paths' : 'not_all_pages', { used: s.used, max: s.max })), ' ',
    button(t('go_field', { label: field(s.field).label }), () => goField(s.field), { class: 'to-field' })));
}

// a tab whose part is not built: it says so, and leads to what there is today
function notBuiltStep() {
  const run = resultsOf(currentProject()).find(r => r.has_report);
  const link = (href, text, id) => el('p', {}, el('a', { href, id, target: '_blank' }, text));
  const card = tabCard(el('h2', {}, t('step_' + step).replace(/^.*·\s*/, '')), el('p', { class: 'headline' }, t('not_built')),
    el('p', {}, t('will_show', { what: t('will_' + step) })),
    liveOf(currentProject()) ? el('p', { class: 'note', id: 'running-note' }, t('after_this_run')) : null);
  if (run) {
    const base = `/api/runs/${encodeURIComponent(run.run_id)}/`;
    add(card, el('p', { class: 'soft' }, t('exists_today', { when: when(run) })),
      step === 'map' ? link(base + 'map', t('map_of_run'), 'exists-map') : null,
      link(base + 'report', t('open_tab'), 'exists-report'));
  }
  add(card, el('p', {}, el('a', { href: '/old', id: 'exists-old' }, t('old_page'))),
    run ? null : button(t(loaded ? 'go_run' : 'go_project'), () => go(loaded ? 'run' : 'project'), { class: 'main' }));
  return card;
}

function noRunCard() {
  const running = liveOf(currentProject());
  return tabCard(settingNote(), el('h2', {}, t(running ? 'out_running' : 'not_run')),
    el('p', {}, running ? t('after_this_run') : t('after_run', { what: t('will_' + step) })),
    button(t(loaded ? 'go_run' : 'go_project'), () => go(loaded ? 'run' : 'project'), { class: 'main' }));
}

function foundStep() {
  const run = chosenRun();
  if (!run) return noRunCard();
  const state = readFound(run);                        // first: what it holds decides the tab's state
  const card = tabCard(el('h2', {}, t('step_found').replace(/^.*·\s*/, '')), settingNote(), runningNote(), runPicker(run));
  if (state.loading) { add(card, el('p', { class: 'soft' }, t('reading'))); return card; }
  const data = state.data;
  if (!data) {                                          // it raised, or its server went away: there is no result
    add(card, el('div', { class: 'error' }, el('b', {}, outcome(run) + '. '), whyText(run)),
      run.error ? el('details', {}, el('summary', {}, t('message')), el('pre', {}, run.error)) : null);
    return card;
  }
  const s = data.summary;
  add(card, el('p', { class: 'headline', id: 'headline' }, t('headline', { pages: s.states_discovered, paths: s.flows_total,
    unique: s.flows_unique, time: data.duration_s === null ? '—' : duration(data.duration_s) })
    + (s.flows_blocked ? ' ' + t('headline_blocked', { n: s.flows_blocked }) : '')
    + (data.errors.length ? ' ' + t('headline_errors', { n: data.errors.length }) : '')), ...incompleteNotes(data));
  if (data.why) {
    add(card, el('div', { class: 'warn', id: 'why' }, el('p', {}, t('why_' + data.why)),
      data.changed_data ? el('p', {}, t('data_stays')) : null,
      data.why === 'browser' ? el('p', { class: 'hint' }, data.run_status) : null));
  }
  if (data.errors.length) {
    add(card, el('details', {}, el('summary', {}, t('errors_title', { n: data.errors.length })),
      el('ul', {}, ...data.errors.map(e => el('li', {}, e.message, e.detail ? el('div', { class: 'hint' }, e.detail) : null)))));
  }
  add(card, el('h3', {}, t('not_opened')), data.not_opened.length ? el('div', {}, ...data.not_opened.map(g =>
    el('details', { class: 'group', 'data-why': g.why }, el('summary', {}, el('b', {}, t('grp_' + g.why, { n: g.count })),
      ' — ', t('fix_' + g.why)), el('ul', {}, ...g.items.map(i => el('li', {}, i.label,
        i.page ? el('span', { class: 'soft' }, ' — ' + i.page) : null,
        g.why === 'other' || g.why === 'destructive' ? el('div', { class: 'hint' }, i.reason) : null))),
      g.count > g.items.length ? el('p', { class: 'hint' }, t('more_in_report', { n: g.count - g.items.length })) : null)))
    : el('p', { class: 'soft' }, t('nothing_left')));
  const url = `/api/runs/${encodeURIComponent(run.run_id)}/report`;
  add(card, el('div', { class: 'actions' },
    button(t(reportOpen ? 'hide_report' : 'show_report'), () => { reportOpen = !reportOpen; draw(); }, { id: 'report' }),
    el('a', { href: url, target: '_blank' }, t('open_tab')),
    el('a', { href: url + '/download', id: 'download', download: '' }, t('download_report'))),
    el('p', { class: 'hint' }, t('download_note')),
    reportOpen ? el('iframe', { class: 'report', src: url, title: t('report_title') }) : null);
  return card;
}

const KINDS = ['new', 'changed', 'missing', 'failed', 'not_reached'];
function changesStep() {
  const run = chosenRun();
  if (!run) return noRunCard();
  const state = readFound(run);
  const card = tabCard(el('h2', {}, t('step_changes').replace(/^.*·\s*/, '')), settingNote(), runningNote(), runPicker(run));
  if (state.loading) { add(card, el('p', { class: 'soft' }, t('reading'))); return card; }
  const c = state.data?.changes, stops = incompleteNotes(state.data);
  add(card, ...stops);
  const say = key => { add(card, el('p', { class: 'headline', id: 'headline' }, t(key))); return card; };
  if (!c) return say('not_compared_unfinished');
  if (c.not_compared) { add(card, el('p', { class: 'warn' }, c.not_compared)); return card; }
  if (c.baseline) {
    if (c.recorded) return say('first_saved');
    add(card, baselineOffer(run, c));
    return card;
  }
  const count = kind => c.events.filter(e => e.kind === kind).length;
  add(card, el('p', { class: 'headline', id: 'headline' },
    KINDS.some(count) ? KINDS.filter(count).map(k => t('n_' + k, { n: count(k) })).join(', ') + '.' : t('nothing_changed')),
    el('p', { class: 'soft' }, t(c.recorded ? 'added_to_saved' : 'compared_only')),
    c.incomplete && !stops.length ? el('p', { class: 'warn' }, c.incomplete) : null);
  for (const kind of KINDS.filter(count)) {
    add(card, el('h3', {}, t('h_' + kind)), el('ul', {}, ...c.events.filter(e => e.kind === kind).map(e =>
      el('li', {}, e.summary, e.tcms_id ? el('b', {}, ' [' + e.tcms_id + ']') : null,
        e.previous_summary ? el('div', { class: 'hint' }, t('was', { text: e.previous_summary })) : null,
        e.error ? el('div', { class: 'hint' }, e.error) : null, e.limit ? el('div', { class: 'hint' }, t('grp_limit', { limit: e.limit })) : null))));
  }
  return card;
}

async function startWatching() {
  await readRuns();
  await tick();
  draw();
}
