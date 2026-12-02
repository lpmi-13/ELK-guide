import assert from 'node:assert/strict';
import {test} from 'node:test';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';
import {parseArgs, routeApps, surfaceCandidates} from '../gremlin.mjs';

const require = createRequire(import.meta.url);
const learning = file => JSON.parse(readFileSync(new URL(`../../learning/${file}`, import.meta.url), 'utf8'));

function routeOf(id) {
  const entry = learning('catalog.json').scenarios.find(item => item.id === id);
  const scenario = learning(`${entry.pack}/scenario.json`);
  const playbook = learning(`${entry.pack}/${scenario.playbook}`);
  return routeApps(scenario, playbook, playbook.extends ? learning(`templates/playbooks/${playbook.extends}`) : playbook);
}

test('each scenario is explored on the Kibana apps its own route visits', () => {
  assert.deepEqual(routeOf('http-error-regression'), ['discover']);
  assert.deepEqual(routeOf('esql-top-failing-routes'), ['discover']);
  // An alert's View in Discover and a panel's Explore in Discover carry the route into Discover, through
  // Kibana's locator redirect.
  assert.deepEqual(routeOf('active-alert-triage'), ['observability', 'r', 'discover']);
  assert.deepEqual(routeOf('dashboard-drilldown-to-evidence'), ['dashboards', 'r', 'discover']);
  // Inspect stays on the dashboard, and the trace packs stay in APM.
  assert.deepEqual(routeOf('dashboard-panel-inspection'), ['dashboards']);
  assert.deepEqual(routeOf('slow-dependency-trace'), ['apm']);
  assert.deepEqual(routeOf('trace-log-correlation'), ['apm']);
});

test('expanded scope and deliberate exit actions validate their arguments', () => {
  const options = parseArgs(['--scope', 'expanded', '--actions', '3', '--stop-at', '2', '--navigate-at', '1', '--viewport', '960x720']);
  assert.equal(options.scope, 'expanded');
  assert.equal(options.stopAt, 2);
  assert.equal(options.navigateAt, 1);
  assert.throws(() => parseArgs(['--scope', 'wide']), /scope must be/);
  assert.throws(() => parseArgs(['--actions', '3', '--stop-at', '3']), /stop-at must be/);
  assert.throws(() => parseArgs(['--actions', '3', '--navigate-at', '3']), /navigate-at must be/);
  assert.throws(() => parseArgs(['--actions', '3', '--stop-at', '1', '--navigate-at', '1']), /cannot target the same/);
  assert.throws(() => parseArgs(['--stop-at', '0']), /require expanded scope/);
});

test('visible page and coach targets retain the exact click and element details', async t => {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({channel: process.env.PW_CHANNEL || undefined, headless: true});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 960, height: 720}});
  await page.setContent(`
    <header><a href="/app/dashboard" data-test-subj="homeLink">Dashboard</a></header>
    <div data-test-subj="discoverHistogram" style="width:300px;height:100px">Chart</div>
    <aside><button data-test-subj="fieldListItem" style="width:100px;height:40px">service.name</button></aside>
    <button aria-haspopup="menu" data-test-subj="viewMenu">View options</button>
    <div class="euiFlyout"><button data-test-subj="closeFlyout">Close flyout</button></div>
    <button hidden data-test-subj="hiddenMenu">Hidden menu</button>
    <div id="adaptive-incident-coach"></div>`);
  await page.evaluate(() => {
    const root = document.querySelector('#adaptive-incident-coach').attachShadow({mode: 'open'});
    root.innerHTML = '<header><button id="stop">Stop</button></header><div class="actions"><button id="hint">Hint</button></div>';
  });
  const candidates = await page.evaluate(surfaceCandidates);
  for (const category of ['chart', 'field_sidebar', 'menu', 'flyout', 'page_chrome', 'coach_card', 'stop']) {
    assert.ok(candidates.some(item => item.category === category), `${category} is represented`);
  }
  assert.ok(!candidates.some(item => item.target?.subject === 'hiddenMenu'));
  const menu = candidates.find(item => item.target?.subject === 'viewMenu');
  assert.deepEqual(Object.keys(menu.point), ['x', 'y']);
  assert.equal(menu.target.text, 'View options');
  assert.equal(candidates.find(item => item.kind === 'stop').target.text, 'Stop');
});

test('a link counts as leaving only when it goes to an app outside the route', async t => {
  const {chromium} = require('playwright');
  const browser = await chromium.launch({channel: process.env.PW_CHANNEL || undefined, headless: true});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 960, height: 720}});
  await page.setContent(`
    <a href="/app/discover#/" style="display:block;width:200px;height:30px">Discover</a>
    <a href="/app/observability/alerts" style="display:block;width:200px;height:30px">Alerts</a>
    <a href="/app/dashboards#/list" style="display:block;width:200px;height:30px">Dashboards</a>`);
  const leaving = async apps => (await page.evaluate(surfaceCandidates, apps))
    .filter(item => item.category === 'navigation').map(item => item.target.text).sort();
  assert.deepEqual(await leaving(['discover']), ['Alerts', 'Dashboards']);
  assert.deepEqual(await leaving(['observability', 'discover']), ['Dashboards']);
});
