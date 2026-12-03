#!/usr/bin/env node
// Seeded, learner-surface exploration of a fresh run in each mode, on the Kibana pages the
// scenario's own route visits (Discover, Alerts, dashboards or APM).
// The actions below use Playwright's real mouse and keyboard. They do not call
// the coach adapter, write to its socket, or use the scenario's reference answer.
import {mkdir, readFile, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {INSTRUMENT, Record, api, appOf, config, deleteRun, evaluate, playwright, runState, sleep} from './audit/harness.mjs';
import {LearnerTab} from './audit/session.mjs';

const MODES = ['demonstration', 'guided', 'challenge'];
// The launcher offers demonstration and guided practice (solo practice gave way to Kibana Quest). A
// challenge still runs when asked for (--mode challenge), started through the launcher's API call.
const DEFAULT_MODES = ['demonstration', 'guided'];
const QUERIES = [
  'http.response.status_code is 503',
  'http.response.status_code: 999',
  'service.name: "no-such-service"',
  'event.outcome: "failure"',
  'message: "☃"',
  '(',
  '',
];
const WINDOWS = ['Last 1 minute', 'Last 5 minutes', 'Last 30 minutes', 'Last 1 hour'];
const ANSWERS = ['unknown', 'no match', '☃', 'x'.repeat(120)];

export function random(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let value = Math.imul(state ^ (state >>> 15), 1 | state);
    value ^= value + Math.imul(value ^ (value >>> 7), 61 | value);
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };
}

function choose(rng, items) { return items[Math.floor(rng() * items.length)]; }

// Coach commands that carry an investigation from its starting app into Discover: an alert's View in
// Discover, and a dashboard panel's Explore in Discover.
const TO_DISCOVER = new Set(['navigate_from_alert_to_source', 'view_panel_underlying_data']);

// The Kibana apps (the /app/<name> part of the URL) a scenario's own route visits: the app it opens in,
// and Discover when one of its steps pivots there, through Kibana's locator redirect (/app/r?l=...).
// Leaving them is a navigation the runner recovers from.
export function routeApps(scenario, playbook, template) {
  const start = appOf(scenario.starting_view?.path || '') || 'discover';
  const commands = (template?.goals || []).map(goal =>
    (playbook?.goal_overrides?.[goal.id]?.reference_action || goal.reference_action || {}).command);
  for (const insert of playbook?.goal_inserts || []) commands.push(insert.goal?.reference_action?.command);
  return [...new Set([start, ...(commands.some(command => TO_DISCOVER.has(command)) ? ['r', 'discover'] : [])])];
}

export function parseArgs(argv) {
  const options = {scenario: 'http-error-regression', modes: [], seed: 1, episode: 0, episodes: 1, actions: 8,
    viewport: '1280x800', timeout: 10, scope: 'baseline', stopAt: null, navigateAt: null, headed: false, out: null, replay: null};
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    const next = () => { if (index + 1 >= argv.length) throw new Error(`${arg} needs a value`); return argv[++index]; };
    if (arg === '--scenario') options.scenario = next();
    else if (arg === '--mode') options.modes.push(next());
    else if (arg === '--seed') options.seed = Number(next());
    else if (arg === '--episode') options.episode = Number(next());
    else if (arg === '--episodes') options.episodes = Number(next());
    else if (arg === '--actions') options.actions = Number(next());
    else if (arg === '--viewport') options.viewport = next();
    else if (arg === '--timeout') options.timeout = Number(next());
    else if (arg === '--scope') options.scope = next();
    else if (arg === '--stop-at') options.stopAt = Number(next());
    else if (arg === '--navigate-at') options.navigateAt = Number(next());
    else if (arg === '--out') options.out = next();
    else if (arg === '--replay') options.replay = next();
    else if (arg === '--headed') options.headed = true;
    else if (arg === '--help') {
      console.log('usage: node gremlin.mjs [--scenario ID] [--mode demonstration|guided|challenge ...] [--seed N] [--episode N] [--episodes N] [--actions N] [--scope baseline|expanded] [--stop-at ACTION_INDEX] [--navigate-at ACTION_INDEX] [--viewport 1280x800] [--timeout MINUTES] [--out DIR] [--headed] [--replay EPISODE_DIR]');
      process.exit(0);
    } else throw new Error(`unknown argument ${arg}`);
  }
  if (!options.modes.length) options.modes = DEFAULT_MODES;
  if (options.modes.some(mode => !MODES.includes(mode))) throw new Error(`mode must be one of ${MODES.join(', ')}`);
  for (const name of ['seed', 'episode', 'episodes', 'actions', 'timeout']) {
    if (!Number.isSafeInteger(options[name]) || options[name] < (['episodes', 'actions', 'timeout'].includes(name) ? 1 : 0)) throw new Error(`${name} must be a nonnegative integer${['episodes', 'actions', 'timeout'].includes(name) ? ' greater than zero' : ''}`);
  }
  if (!/^\d{3,4}x\d{3,4}$/.test(options.viewport)) throw new Error('viewport must be WIDTHxHEIGHT');
  if (!['baseline', 'expanded'].includes(options.scope)) throw new Error('scope must be baseline or expanded');
  if (options.stopAt !== null && (!Number.isSafeInteger(options.stopAt) || options.stopAt < 0 || options.stopAt >= options.actions)) throw new Error('stop-at must be an action index in the episode');
  if (options.navigateAt !== null && (!Number.isSafeInteger(options.navigateAt) || options.navigateAt < 0 || options.navigateAt >= options.actions)) throw new Error('navigate-at must be an action index in the episode');
  if (options.stopAt !== null && options.navigateAt === options.stopAt) throw new Error('stop-at and navigate-at cannot target the same action');
  if (options.scope !== 'expanded' && (options.stopAt !== null || options.navigateAt !== null)) throw new Error('stop-at and navigate-at require expanded scope');
  return options;
}

async function visible(locator) { return await locator.first().isVisible().catch(() => false); }

// Collect actual visible targets, including controls that are not part of a scripted
// investigation. Coordinates and the element at each point are saved for replay.
export function surfaceCandidates(routeApps = ['discover']) {
  const result = [];
  const seen = new Set();
  const viewport = {width: innerWidth, height: innerHeight};
  const describe = element => {
    if (!element) return null;
    const subject = element.closest?.('[data-test-subj]')?.getAttribute('data-test-subj') || '';
    return {tag: element.tagName?.toLowerCase() || '', role: element.getAttribute?.('role') || '',
      text: (element.getAttribute?.('aria-label') || element.getAttribute?.('title') || element.textContent || '')
        .trim().replace(/\s+/g, ' ').slice(0, 100), subject: subject.slice(0, 120),
      href: element.closest?.('a[href]')?.getAttribute('href')?.slice(0, 200) || ''};
  };
  const add = (category, element, fractions = [[.5, .5]], shadow = false) => {
    if (!element || element.disabled || element.closest?.('[hidden], [aria-hidden="true"]')) return;
    const rect = element.getBoundingClientRect();
    if (!rect.width || !rect.height || rect.bottom <= 0 || rect.right <= 0 || rect.top >= viewport.height || rect.left >= viewport.width) return;
    if (getComputedStyle(element).visibility === 'hidden' || getComputedStyle(element).pointerEvents === 'none') return;
    for (const [rx, ry] of fractions) {
      const x = Math.round(Math.max(2, Math.min(viewport.width - 2, rect.left + rect.width * rx)));
      const y = Math.round(Math.max(2, Math.min(viewport.height - 2, rect.top + rect.height * ry)));
      if (shadow && document.elementFromPoint(x, y) !== element.getRootNode().host) continue;
      const hit = (shadow ? element.getRootNode() : document).elementFromPoint(x, y);
      if (!hit || (!element.contains(hit) && !hit.contains(element))) continue;
      const key = `${category}:${x}:${y}`;
      if (seen.has(key)) continue;
      seen.add(key);
      result.push({kind: category === 'stop' ? 'stop' : 'surface_click', category,
        point: {x, y}, target: describe(hit), intended: describe(element)});
    }
  };
  const controls = 'button, a, [role="button"], [role="menuitem"], [aria-haspopup], summary, [tabindex="0"]';
  const chart = document.querySelectorAll('[data-test-subj*="histogram" i], [data-test-subj*="chart" i], .echChart, .echCanvasRenderer');
  for (const element of [...chart].slice(0, 15)) add('chart', element, [[.2, .5], [.5, .5], [.8, .5]]);
  const fields = document.querySelectorAll('[data-test-subj*="field" i], [data-test-subj*="sidebar" i]');
  for (const element of [...fields].slice(0, 100)) {
    if (element.getBoundingClientRect().left < Math.min(420, viewport.width * .45)) add('field_sidebar', element);
  }
  const menuPattern = /menu|more|option|setting|manage|share|save|open|inspect|add|filter|sort|toggle|view|new|field|chart|histogram/i;
  for (const element of document.querySelectorAll(controls)) {
    if (element.closest('#adaptive-incident-coach')) continue;
    const label = `${element.getAttribute('data-test-subj') || ''} ${element.getAttribute('aria-label') || ''} ${element.getAttribute('title') || ''} ${element.textContent || ''}`;
    if (element.hasAttribute('aria-haspopup') || menuPattern.test(label.slice(0, 180))) add('menu', element);
  }
  const overlays = document.querySelectorAll('.euiFlyout, .euiPopover__panel, .euiContextMenuPanel, .euiModal, [role="dialog"], [role="menu"]');
  for (const overlay of overlays) {
    for (const element of [...overlay.querySelectorAll(controls)].slice(0, 30)) add('flyout', element);
  }
  for (const region of document.querySelectorAll('header, nav, [data-test-subj*="globalHeader" i], [data-test-subj*="sideNav" i]')) {
    for (const element of [...region.querySelectorAll('button, a, [role="button"]')].slice(0, 30)) add('page_chrome', element);
  }
  for (const element of document.querySelectorAll('a[href*="/app/"]')) {
    const app = (element.href.match(/\/app\/([^/?#]+)/) || [])[1];
    if (!app || routeApps.includes(app)) continue;
    add('navigation', element);
  }
  const root = document.querySelector('#adaptive-incident-coach')?.shadowRoot;
  if (root) {
    for (const element of root.querySelectorAll('header, header button:not(#stop), .actions button, #stage-actions button, #phase-why summary, #objective, #phase-headline')) add('coach_card', element, [[.5, .5]], true);
    add('stop', root.querySelector('#stop'), [[.5, .5]], true);
  }
  return result;
}

function surfaceContext(point) {
  const describe = element => element ? {tag: element.tagName?.toLowerCase() || '', role: element.getAttribute?.('role') || '',
    text: (element.getAttribute?.('aria-label') || element.getAttribute?.('title') || element.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 100),
    subject: (element.closest?.('[data-test-subj]')?.getAttribute('data-test-subj') || '').slice(0, 120)} : null;
  const visible = element => {
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(element).visibility !== 'hidden';
  };
  const overlays = [...document.querySelectorAll('.euiFlyout, .euiPopover__panel, .euiContextMenuPanel, .euiModal, [role="dialog"], [role="menu"]')]
    .filter(visible).slice(0, 12).map(element => describe(element));
  const root = document.querySelector('#adaptive-incident-coach')?.shadowRoot;
  const element = point ? root?.elementFromPoint(point.x, point.y) || document.elementFromPoint(point.x, point.y) : null;
  return {overlays, atPoint: describe(element)};
}

function chooseExpanded(tab, candidates, index) {
  const groups = ['chart', 'field_sidebar', 'menu', 'flyout', 'page_chrome', 'coach_card', 'navigation'];
  const available = groups.filter(category => candidates.some(item => item.category === category));
  if (!available.length) return null;
  // An open overlay is a high-value next click; otherwise rotate through page
  // regions so a short seeded episode does not spend all its actions on one menu.
  const category = available.includes('flyout') && tab.rng() < .55 ? 'flyout'
    : available[(index + Math.floor(tab.rng() * available.length)) % available.length];
  return choose(tab.rng, candidates.filter(item => item.category === category));
}

// Baseline controls stay available as a regression gate. Expanded episodes mix
// them with visible chart, field, menu, overlay, chrome, and coach targets.
async function candidates(tab, state) {
  const {page} = tab;
  const items = [];
  const query = page.locator("[data-test-subj='queryInput']");
  const date = page.locator("[data-test-subj='dateRangePickerControlButton']");
  const pill = page.locator("[data-test-subj*='filter-key-']");
  const grid = page.locator("[data-test-subj='discoverDocTable'], [data-test-subj='discoverDataGrid']");
  if (await visible(query)) {
    items.push({kind: 'query', weight: 4, value: choose(tab.rng, QUERIES)});
    items.push({kind: 'query_focus', weight: 1});
  }
  if (await visible(date)) items.push({kind: 'time_window', weight: 3, value: choose(tab.rng, WINDOWS)});
  if (await visible(pill)) items.push({kind: 'remove_filter', weight: 2});
  if (await visible(grid)) items.push({kind: 'grid_click', weight: 2});
  if (state.modeLine?.includes('demonstration')) {
    if (state.buttons.pause && !state.buttons.pause.disabled) items.push({kind: 'pause_toggle', weight: 1});
    if (state.buttons.advance && !state.buttons.advance.disabled) items.push({kind: 'advance', weight: 1});
  }
  if (state.modeLine?.includes('guided') && state.buttons.hint && !state.buttons.hint.disabled) items.push({kind: 'hint', weight: 1});
  if (state.diagnosisForm) items.push({kind: 'answer_field', weight: 2, value: choose(tab.rng, ANSWERS)});
  items.push({kind: 'reload', weight: 1});
  return items;
}

async function perform(tab, action) {
  const {page} = tab;
  if (action.kind === 'navigate') {
    const replaying = Boolean(action.clicks?.length);
    let alreadyClicked = 0;
    action.clicks ||= [];
    if (!action.clicks.length) {
      let links = (await evaluate(page, surfaceCandidates, tab.routeApps)).filter(item => item.category === 'navigation');
      if (!links.length) {
        const toggle = (await evaluate(page, surfaceCandidates, tab.routeApps)).find(item => item.category === 'page_chrome' && item.point.x < 60 && item.point.y < 100);
        if (!toggle) throw new Error('the Kibana navigation menu was not visible');
        action.clicks.push(toggle);
        toggle.actualTarget = (await evaluate(page, surfaceContext, toggle.point)).atPoint;
        await page.mouse.click(toggle.point.x, toggle.point.y);
        await tab.record.event({kind: 'navigation_click', click: toggle});
        alreadyClicked = 1;
        await sleep(350);
        links = (await evaluate(page, surfaceCandidates, tab.routeApps)).filter(item => item.category === 'navigation');
      }
      if (!links.length) throw new Error('the Kibana navigation menu offered no visible app link');
      action.clicks.push(links.find(item => /dashboard/i.test(`${item.target?.text} ${item.target?.href}`)) || choose(tab.rng, links));
    }
    const remaining = action.clicks.slice(alreadyClicked);
    for (const click of remaining) {
      click.actualTarget = (await evaluate(page, surfaceContext, click.point)).atPoint;
      await page.mouse.click(click.point.x, click.point.y);
      await tab.record.event({kind: 'navigation_click', click});
      if (replaying && click !== remaining.at(-1)) await sleep(350);
    }
  } else if (action.kind === 'surface_click' || action.kind === 'stop') {
    const {width, height} = page.viewportSize();
    if (!action.point || action.point.x < 0 || action.point.y < 0 || action.point.x >= width || action.point.y >= height) throw new Error('the recorded click is outside the viewport');
    action.actualTarget = (await evaluate(page, surfaceContext, action.point)).atPoint;
    await page.mouse.click(action.point.x, action.point.y);
  } else if (action.kind === 'query') {
    const input = page.locator("[data-test-subj='queryInput']");
    await input.fill(action.value, {timeout: 5000});
    await input.press('Enter');
  } else if (action.kind === 'query_focus') {
    await page.locator("[data-test-subj='queryInput']").click({timeout: 5000});
    await page.keyboard.press('Escape');
  } else if (action.kind === 'time_window') {
    await page.locator("[data-test-subj='dateRangePickerControlButton']").click({timeout: 5000});
    const input = page.locator("[data-test-subj='dateRangePickerInput']");
    await input.fill(action.value, {timeout: 5000});
    await input.press('Enter');
  } else if (action.kind === 'remove_filter') {
    await page.locator("[data-test-subj*='filter-key-']").first().click({timeout: 5000});
    await page.locator("[data-test-subj='deleteFilter']").click({timeout: 5000});
  } else if (action.kind === 'grid_click') {
    const grid = page.locator("[data-test-subj='discoverDocTable'], [data-test-subj='discoverDataGrid']").first();
    const box = await grid.boundingBox();
    if (!box) throw new Error('the result grid disappeared');
    const x = action.point?.x ?? Math.round(box.x + box.width * (.15 + .7 * tab.rng()));
    const y = action.point?.y ?? Math.round(box.y + Math.min(box.height - 4, Math.max(4, box.height * (.15 + .7 * tab.rng()))));
    if (x < box.x || x > box.x + box.width || y < box.y || y > box.y + box.height) {
      throw new Error('the recorded click is outside the current result grid');
    }
    action.point = {x, y};
    await page.mouse.click(x, y);
  } else if (action.kind === 'pause_toggle') {
    await tab.click('#pause', 'Pause or Resume');
  } else if (action.kind === 'advance') {
    await tab.click('#advance', 'Advance');
  } else if (action.kind === 'hint') {
    await tab.click('#hint', 'Hint');
  } else if (action.kind === 'answer_field') {
    const fields = page.locator('#adaptive-incident-coach #diagnosis input, #adaptive-incident-coach #diagnosis textarea');
    const field = action.field ? page.locator(`#adaptive-incident-coach #diagnosis [name="${action.field}"]`)
      : fields.nth(Math.floor(tab.rng() * await fields.count()));
    action.field = await field.getAttribute('name');
    action.value = await field.getAttribute('type') === 'number' ? '0' : action.value;
    await field.fill(action.value, {timeout: 5000});
  } else if (action.kind === 'reload') {
    await page.reload({waitUntil: 'domcontentloaded', timeout: 30000});
  } else throw new Error(`unknown gremlin action ${action.kind}`);
}

async function snapshot(state, tab, point = null) {
  const surface = await evaluate(tab.page, surfaceContext, point).catch(() => ({overlays: [], atPoint: null}));
  return {url: state.page.url, query: state.page.queryBar, noResults: state.page.noResults, pills: state.page.pills,
    overlays: surface.overlays, atPoint: surface.atPoint, flyouts: state.page.flyouts, toasts: state.page.toasts,
    coach: {present: state.present, visible: state.panelVisible, step: tab.current?.message.step_id || null,
      stage: state.stage || [], eyebrow: state.eyebrow || '', headline: state.headline || '',
      status: state.status, buttons: state.buttons || {}, choices: state.choices || [],
      briefing: Boolean(state.briefing), debrief: Boolean(state.debrief)}};
}

async function launcherAvailable(tab) {
  const page = tab.launcherPage;
  return Boolean(page && !page.isClosed() && await page.locator('#start').isVisible().catch(() => false));
}

// The step on screen, and the step whose result card is up, saw a page the learner went to, not one the
// coach went to: a gremlin clicked the Elastic logo while a result card was up, went back, and the step was
// judged a pivot whose result wasn't explained on its destination (Home).
function learnerLeft(tab) {
  for (const command of new Set([tab.current, tab.resultOwner])) if (command) command.learnerLeft = true;
}

async function recoverNavigation(tab, entry, deadline) {
  const from = entry.before.url;
  const to = tab.page.url();
  learnerLeft(tab);
  // A demonstration step the coach was acting on when the page went is reported again as "needs another
  // attempt" (Try again): the coach's designed answer to the learner leaving, not a fault of its own.
  // A demonstration moves on by itself, so it may have started acting since the action's snapshot.
  if (tab.current?.message.mode === 'demonstration') tab.leftDuringAction = Date.now();
  await tab.record.event({kind: 'navigation', from, to, action: entry.action});
  let backError = null;
  try {
    await tab.page.goBack({waitUntil: 'domcontentloaded', timeout: 15000});
    let state = await tab.waitFor(current => tab.inRoute(current.page.url) && current.panelVisible,
      {timeout: Math.min(20000, Math.max(1000, deadline - Date.now())), label: 'the investigation after Back'});
    entry.recovery = {outcome: 'returned_to_investigation', url: state.page.url, step: tab.current?.message.step_id || null};
    await tab.record.event({kind: 'navigation_recovery', ...entry.recovery});
    return {kind: 'continue'};
  } catch (error) { backError = error.message.split('\n')[0]; }
  // A reload is a learner-visible way to restore a coach that did not reconnect
  // immediately after browser Back. Record both attempts for a failing replay.
  if (tab.inRoute(tab.page.url())) {
    try {
      await tab.page.reload({waitUntil: 'domcontentloaded', timeout: 15000});
      const state = await tab.waitFor(current => current.panelVisible,
        {timeout: Math.min(20000, Math.max(1000, deadline - Date.now())), label: 'the coach after reload'});
      entry.recovery = {outcome: 'reloaded_investigation', url: state.page.url, step: tab.current?.message.step_id || null, backError};
      await tab.record.event({kind: 'navigation_recovery', ...entry.recovery});
      return {kind: 'continue'};
    } catch (error) { backError += `; reload: ${error.message.split('\n')[0]}`; }
  }
  const canRestart = await launcherAvailable(tab);
  entry.recovery = {outcome: canRestart ? 'restart_available' : 'unrecoverable_navigation', url: tab.page.url(), backError};
  await tab.record.event({kind: 'navigation_recovery', ...entry.recovery});
  if (!canRestart) tab.record.fail('unrecoverable_navigation', `leaving the scenario's pages lost the investigation and no restart route was visible: ${backError}`);
  else tab.record.note(`navigation lost the current investigation; the launcher still offers Start (${to})`);
  return {kind: entry.recovery.outcome};
}

async function resolveNavigationPrompt(tab, entry, deadline) {
  if (entry.action.kind !== 'navigate' && entry.action.category !== 'navigation') return null;
  const modal = tab.page.locator('.euiModal').filter({hasText: /Unsaved changes/i}).first();
  if (!await modal.isVisible().catch(() => false)) return null;
  const leave = entry.action.kind === 'navigate';
  const label = leave ? 'Leave without saving' : 'Cancel';
  await modal.getByRole('button', {name: label, exact: true}).click({timeout: 5000});
  entry.prompt = {kind: 'unsaved_changes', choice: label};
  await tab.record.event({kind: 'navigation_prompt', ...entry.prompt});
  const state = await tab.waitFor(async current => !tab.inRoute(current.page.url) ||
    !await modal.isVisible().catch(() => false), {timeout: Math.min(15000, Math.max(1000, deadline - Date.now())), label: 'the navigation prompt to close'});
  if (!tab.inRoute(state.page.url)) return recoverNavigation(tab, entry, deadline);
  entry.recovery = {outcome: 'navigation_cancelled_returned', url: state.page.url, step: tab.current?.message.step_id || null};
  await tab.record.event({kind: 'navigation_recovery', ...entry.recovery});
  return {kind: 'continue'};
}

async function explore(tab, spec, deadline, actions) {
  await tab.beginBriefing();
  await tab.waitFor(state => state.panelVisible && !state.briefing, {timeout: 30000, label: 'the investigation'});
  await tab.record.screenshot(tab.page, 'investigation-start');
  const count = spec.replayActions?.length ?? spec.actions;
  for (let index = 0; index < count && Date.now() < deadline; index += 1) {
    const before = await tab.poll();
    if (before.debrief) break;
    if (!tab.inRoute(before.page.url)) throw new Error(`the investigation was not on its own pages (${tab.routeApps.join(', ')}) before action ${index}: ${before.page.url}`);
    const available = spec.replayActions ? null : await candidates(tab, before);
    const weighted = available?.flatMap(item => Array(item.weight).fill(item));
    const surface = !spec.replayActions && spec.scope === 'expanded' ? await evaluate(tab.page, surfaceCandidates, tab.routeApps) : [];
    const stop = surface.find(item => item.kind === 'stop');
    const extra = spec.scope === 'expanded' && (spec.stopAt === index ? stop : spec.navigateAt === index ? {kind: 'navigate', category: 'navigation'}
      : tab.rng() < .75 ? chooseExpanded(tab, surface, index) : null);
    if (spec.stopAt === index && !stop && !spec.replayActions) throw new Error('Stop was not visible at the requested action');
    const action = spec.replayActions ? {...spec.replayActions[index].action} : {...extra || choose(tab.rng, weighted)};
    action.waitMs ??= spec.replayActions ? 1000 : choose(tab.rng, [0, 150, 700, 1500]);
    const entry = {index, action, before: await snapshot(before, tab, action.point)};
    actions.push(entry);
    await tab.record.event({kind: 'gremlin_action', ...entry});
    tab.learnerActedAt = Date.now();
    tab.gremlinActions.push({at: tab.learnerActedAt, kind: action.kind, subject: action.target?.subject || ''});
    try {
      await perform(tab, action);
      entry.outcome = 'performed';
    } catch (error) {
      entry.outcome = 'unavailable';
      entry.error = error.message.split('\n')[0];
    }
    await sleep(action.waitMs);
    const after = await tab.poll();
    entry.after = await snapshot(after, tab, action.point);
    // The gremlin itself took the page to another app (the Elastic logo, a link): the step didn't pivot.
    if (appOf(entry.before.url) !== appOf(after.page.url)) learnerLeft(tab);
    await tab.record.event({kind: 'gremlin_result', index, outcome: entry.outcome, error: entry.error, after: entry.after});
    if (after.page.unableToLoad) throw new Error('Kibana showed Unable to load page');
    if (after.status?.error && /session ended|could not|failed/i.test(after.status.text)) throw new Error(`coach error: ${after.status.text}`);
    if (action.kind === 'stop' && entry.outcome === 'performed') {
      const canRestart = await launcherAvailable(tab);
      entry.recovery = {outcome: canRestart && !after.panelVisible ? 'stopped_restart_available' : 'stop_without_clear_exit',
        coachVisible: after.panelVisible, launcherAvailable: canRestart};
      await tab.record.event({kind: 'intentional_stop', ...entry.recovery});
      if (entry.recovery.outcome === 'stop_without_clear_exit') tab.record.fail('stop_without_clear_exit', 'Stop did not leave a clear route to start again');
      return {kind: entry.recovery.outcome};
    }
    const prompted = await resolveNavigationPrompt(tab, entry, deadline);
    if (prompted && prompted.kind !== 'continue') return prompted;
    if (!tab.inRoute(after.page.url)) {
      const recovered = await recoverNavigation(tab, entry, deadline);
      if (recovered.kind !== 'continue') return recovered;
    }
    // Guided exploration reaches later steps by periodically following the
    // offered rescue route, rather than spending every action on the opening step.
    if (spec.mode === 'guided' && (index + 1) % 3 === 0) await advanceGuided(tab, Math.min(deadline, Date.now() + 90000), true);
  }
  if (actions.length && actions.every(item => item.outcome !== 'performed')) tab.record.fail('no_actions_performed', 'every selected action was unavailable');
  await tab.record.screenshot(tab.page, 'after-exploration');
  return {kind: 'continue'};
}

async function resolveRecovery(tab, state) {
  const choices = ['Reset search', 'Choose again', 'Keep going'];
  const choice = choices.find(label => state.choices.includes(label));
  if (!choice) return false;
  await tab.page.locator('#adaptive-incident-coach #stage-actions button', {hasText: choice}).click({timeout: 5000});
  tab.recoveryChoices.push({step: tab.current?.message.step_id || null, choice});
  await tab.record.event({kind: 'recovery_choice', choice});
  return true;
}

async function advanceGuided(tab, deadline, oneStep = false) {
  const start = tab.current?.message.step_id;
  let lastClick = 0;
  while (Date.now() < deadline) {
    const state = await tab.poll();
    if (state.debrief || (oneStep && start && tab.current?.message.step_id !== start)) return state;
    if (/Show me couldn't finish/i.test(state.status?.text || '') &&
      tab.recoveryChoices.filter(item => item.step === tab.current?.message.step_id && item.choice === 'Show me').length >= 2) {
      throw new Error(`guided Show me failed twice on ${tab.current?.message.step_id || 'the current step'}: ${state.status.text}`);
    }
    tab.assertProgress(state);
    if (Date.now() - lastClick > 1200) {
      if (await resolveRecovery(tab, state)) lastClick = Date.now();
      else if (state.stage?.includes('result') && state.buttons.advance?.text === 'Continue' && !tab.resultPending()) {
        const step = tab.current?.message.step_id || null;
        await tab.click('#advance', 'Continue'); lastClick = Date.now();
        tab.recoveryChoices.push({step, choice: 'Continue'});
        // The service may take a moment to send the next command. Wait for it before deciding
        // which control to use next; the old Continue card can still be visible meanwhile.
        await tab.waitFor(current => current.debrief ||
          (tab.current?.message.step_id !== step && !current.stage?.includes('result')),
          {timeout: 15000, label: 'the next guided step'});
      } else if (state.buttons.demonstrate && !state.buttons.demonstrate.disabled && /what to do/i.test(state.eyebrow)) {
        if (tab.current) { tab.current.showMe = true; tab.current.coachActs = true; }
        await tab.click('#demonstrate', 'Show me'); lastClick = Date.now();
        tab.recoveryChoices.push({step: tab.current?.message.step_id || null, choice: 'Show me'});
      }
    }
    await sleep(400);
  }
  throw new Error(`guided recovery made no progress from ${start || 'opening step'}`);
}

async function finishDemo(tab, deadline) {
  let lastClick = 0;
  while (Date.now() < deadline) {
    const state = await tab.poll();
    if (state.debrief) return state;
    if (state.status?.error && /Try again/.test(state.status.text) && Date.now() - lastClick > 1000) {
      await tab.click('#status .status-action', 'Try again');
      tab.recoveryChoices.push({step: tab.current?.message.step_id || null, choice: 'Try again'});
      lastClick = Date.now();
      await sleep(400);
      continue;
    }
    tab.assertProgress(state);
    if (state.buttons.pause?.text === 'Resume') await tab.click('#pause', 'Resume');
    else if (state.buttons.advance && !state.buttons.advance.disabled && !tab.resultPending() && Date.now() - lastClick > 1000
      && !/doing it now/i.test(state.eyebrow)) {
      await tab.click('#advance', state.buttons.advance.text);
      lastClick = Date.now();
    }
    await sleep(400);
  }
  throw new Error('demonstration did not reach its debrief');
}

async function finishChallenge(tab, deadline, spec) {
  const state = await tab.waitFor(current => current.diagnosisForm || current.debrief, {timeout: Math.max(1000, deadline - Date.now()), label: 'the answer form'});
  if (state.debrief) return state;
  const fields = tab.page.locator('#adaptive-incident-coach #diagnosis input, #adaptive-incident-coach #diagnosis textarea');
  tab.finalAnswer = {};
  for (let index = 0; index < await fields.count(); index += 1) {
    const field = fields.nth(index);
    const name = await field.getAttribute('name');
    const value = spec.finalAnswer?.[name] ?? (await field.getAttribute('type') === 'number' ? '0' : choose(tab.rng, ANSWERS));
    await field.fill(value);
    tab.finalAnswer[name] = value;
  }
  await tab.record.event({kind: 'recovery_choice', choice: 'Submit answer', values: tab.finalAnswer});
  tab.recoveryChoices.push({step: tab.current?.message.step_id || null, choice: 'Submit answer'});
  await tab.click('#diagnosis button[type="submit"]', 'Submit answer');
  return tab.waitFor(current => current.debrief, {timeout: Math.max(1000, deadline - Date.now()), label: 'the challenge debrief'});
}

async function runEpisode(browser, spec, root) {
  const name = [spec.scenario, spec.mode, `seed-${spec.seed}`, `episode-${spec.episode}`].join('_');
  const record = new Record(path.join(root, name), {...spec, replayActions: undefined, finalAnswer: undefined});
  await record.open();
  const [width, height] = spec.viewport.split('x').map(Number);
  const context = await browser.newContext({viewport: {width, height}, timezoneId: 'UTC', locale: 'en-US'});
  await context.addInitScript(INSTRUMENT);
  context.on('page', page => page.on('dialog', async dialog => {
    await record.event({kind: 'browser_dialog', type: dialog.type(), message: dialog.message().slice(0, 300)});
    await dialog.accept().catch(() => {});
  }));
  await context.tracing.start({screenshots: true, snapshots: true});
  const tab = new LearnerTab(context, record, spec);
  tab.routeApps = spec.routeApps;
  tab.inRoute = url => spec.routeApps.includes(appOf(url));
  tab.rng = random((spec.seed + Math.imul(spec.episode + 1, 0x9e3779b9) + MODES.indexOf(spec.mode)) >>> 0);
  tab.recoveryChoices = [];
  let deadline = 0;
  const started = Date.now();
  let actions = [];
  let error = null;
  let finalState = null;
  let finalStep = null;
  let finalRunState = null;
  let outcome = 'incomplete';
  let phase = 'launch';
  console.log(`\n▶ ${name}`);
  try {
    await tab.launch();
    deadline = Date.now() + spec.timeout * 60000;
    phase = 'explore';
    const explored = await explore(tab, spec, deadline, actions);
    outcome = explored.kind;
    if (outcome === 'continue') {
      phase = 'recover';
      finalState = spec.mode === 'demonstration' ? await finishDemo(tab, deadline)
        : spec.mode === 'guided' ? await advanceGuided(tab, deadline) : await finishChallenge(tab, deadline, spec);
      if (!finalState.debrief) throw new Error('the run ended without a debrief');
      finalStep = tab.current?.message.step_id || null;
      phase = 'check';
      let state = '';
      for (let attempt = 0; attempt < 20; attempt += 1) {
        state = await runState(tab.run.runId);
        if (state === 'COMPLETED') break;
        await sleep(500);
      }
      if (state !== 'COMPLETED') record.fail('run_not_completed', `the debrief appeared while the run is ${state}`);
      tab.finish();
      outcome = 'completed';
    }
  } catch (caught) {
    error = caught.message;
    const code = {launch: 'setup_failed', explore: 'interaction_failed', recover: 'recovery_failed', check: 'completion_check_failed'}[phase];
    record.fail(code, error.split('\n')[0], {at: actions.at(-1)?.action || null});
  } finally {
    if (tab.run?.runId) finalRunState = await runState(tab.run.runId).catch(() => 'unavailable');
    await writeFile(path.join(record.directory, 'actions.json'), JSON.stringify(actions, null, 2));
    if (record.findings.length) await record.snapshot(tab.page || context.pages().at(-1), context);
    else await context.tracing.stop().catch(() => {});
    await deleteRun(tab.run?.runId);
    await context.close().catch(() => {});
  }
  const replay = `node gremlin.mjs --replay ${record.directory}`;
  const summary = await record.save({name, run_id: tab.run?.runId || null, seconds: Math.round((Date.now() - started) / 1000),
    error, outcome, action_count: actions.length, recovery_choices: tab.recoveryChoices,
    final_step: finalStep, final_run_state: finalRunState,
    final_answer: tab.finalAnswer || null, replay});
  console.log(`${summary.passed ? '✓' : '✗'} ${name} (${summary.seconds}s, ${summary.findings.length} findings)`);
  return summary;
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  let replayActions = null;
  if (options.replay) {
    const directory = path.resolve(options.replay);
    const saved = JSON.parse(await readFile(path.join(directory, 'summary.json'), 'utf8'));
    replayActions = JSON.parse(await readFile(path.join(directory, 'actions.json'), 'utf8'));
    for (const name of ['scenario', 'seed', 'episode', 'viewport', 'key', 'actions', 'timeout']) options[name] = saved[name];
    options.scope = saved.scope || 'baseline';
    options.stopAt = saved.stopAt ?? null;
    options.navigateAt = saved.navigateAt ?? null;
    options.finalAnswer = saved.final_answer;
    options.modes = [saved.mode];
    options.episodes = 1;
  }
  const catalog = (await api('/api/catalog')).body;
  if (!catalog?.scenarios) throw new Error(`the learning service at ${config.learning} is not answering`);
  const entry = catalog.scenarios.find(item => item.id === options.scenario);
  if (!entry) throw new Error(`${options.scenario} is not available in the launcher`);
  const {readFileSync} = await import('node:fs');
  const read = file => JSON.parse(readFileSync(path.join(config.repo, 'learning', file), 'utf8'));
  const pack = read('catalog.json').scenarios.find(item => item.id === options.scenario);
  const scenario = read(path.join(pack.pack, 'scenario.json'));
  const playbook = read(path.join(pack.pack, scenario.playbook));
  const template = playbook.extends ? read(path.join('templates', 'playbooks', playbook.extends)) : playbook;
  options.routeApps = routeApps(scenario, playbook, template);
  const root = path.resolve(options.out || path.join(config.repo, 'recordings', 'gremlin', new Date().toISOString().replace(/[:.]/g, '-')));
  await mkdir(root, {recursive: true});
  const {chromium} = playwright();
  const browser = await chromium.launch({headless: !options.headed, channel: process.env.PW_CHANNEL || undefined});
  const results = [];
  try {
    for (let episode = options.episode; episode < options.episode + options.episodes; episode += 1) {
      for (const mode of options.modes) {
        const key = `gremlin-${options.seed}-${episode}-${MODES.indexOf(mode)}`;
        results.push(await runEpisode(browser, {...options, mode, episode, key: options.replay ? options.key : key, replayActions}, root));
      }
    }
  } finally { await browser.close(); }
  await writeFile(path.join(root, 'summary.json'), JSON.stringify({cases: results.map(({name, passed, seconds, findings, replay}) => ({name, passed, seconds, findings, replay}))}, null, 2));
  const failures = results.filter(item => !item.passed);
  console.log(`\n${results.length - failures.length}/${results.length} episodes passed. Artifacts: ${root}`);
  for (const item of failures) for (const finding of item.findings) console.log(`  ${item.name}: ${finding.code}: ${finding.message}`);
  process.exitCode = failures.length ? 1 : 0;
}

if (import.meta.url === `file://${process.argv[1]}`) main().catch(error => { console.error(error); process.exitCode = 2; });
