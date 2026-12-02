import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// The dashboard adapter, with the rison codec it shares with kibana-adapter.js on the page, on a page
// whose query bar, pills and URL a test sets.
function loadDashboard({href, query = '', pills = [], home = null, panels = () => true}) {
  const adapter = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const source = fs.readFileSync(new URL('../src/adapters/dashboard.js', import.meta.url), 'utf8');
  const scope = {KibanaApplicationAdapters: []};
  const location = new URL(href);
  const document = {
    addEventListener() {},
    querySelector: selector => {
      if (selector.includes('queryInput')) return {value: query};
      if (selector.includes('dashboardPanel')) return panels(location) ? {} : null;
      return null;
    },
    querySelectorAll: selector => (selector.includes('filter-key-') ? pills.map(subject => ({getAttribute: () => subject})) : []),
  };
  const {KibanaRison} = new Function('location', `${adapter}\nreturn {KibanaRison};`)({});
  const window = {open() {}};
  const events = [];
  const history = {state: {key: 1}, pushState(_state, _title, url) { location.href = String(url); }};
  const sessionStorage = {getItem: key => (key === 'incident-coach:auto-connect' && home ? JSON.stringify({session: 's', home}) : null)};
  new Function('globalThis', 'document', 'KibanaRison', 'location', 'window', 'history', 'dispatchEvent', 'PopStateEvent', 'sessionStorage', source)(
    scope, document, KibanaRison, location, window, history, event => events.push(event.type), class { constructor(type) { this.type = type; } }, sessionStorage);
  return {dashboard: scope.KibanaApplicationAdapters.find(item => item.name === 'dashboard'), KibanaRison, location, events};
}

const view = 'http://localhost:5601/s/lab-x/app/dashboards#/view/83bdfd7c?_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-1m,to:now))';
const earned = [{field: 'http.response.status_code', value: 429}];
const window = {from: '2026-12-02T04:30:00.000Z', to: 'now'};
const pill = value => `filter filter-enabled filter-key-http.response.status_code filter-value-${value} filter-unpinned filter-id-0`;

// A gremlin run typed `http.response.status_code: 999` and chose the last minute: every panel was empty,
// and the step that clicks the status code had nothing to click.
test('the earned search comes back in the URL: its window, its pill and no query', () => {
  const {dashboard, KibanaRison} = loadDashboard({href: view});
  const url = new URL(dashboard.restoredUrl(view, earned, window));
  const [route, query] = url.hash.slice(1).split('?');
  assert.equal(route, '/view/83bdfd7c');
  const params = new URLSearchParams(query);
  const global = KibanaRison.parse(params.get('_g'));
  assert.deepEqual(global.time, {from: '2026-12-02T04:30:00.000Z', to: 'now'});
  assert.deepEqual(global.filters, []);
  assert.deepEqual(global.refreshInterval, {pause: true, value: 60000});
  const app = KibanaRison.parse(params.get('_a'));
  assert.deepEqual(app.query, {language: 'kuery', query: ''});
  assert.deepEqual(app.filters.map(item => [item.meta.key, item.meta.params.query, item.meta.negate, item.query.match_phrase]),
    [['http.response.status_code', '429', false, {'http.response.status_code': '429'}]]);
});

test('a step before any window was earned keeps the window the page has', () => {
  const {dashboard, KibanaRison} = loadDashboard({href: view});
  const global = KibanaRison.parse(new URLSearchParams(new URL(dashboard.restoredUrl(view, [], null)).hash.split('?')[1]).get('_g'));
  assert.deepEqual(global.time, {from: 'now-1m', to: 'now'});
});

test('the search is put back only when it differs from the earned one', () => {
  const earnedHref = view.replace('from:now-1m', "from:'2026-12-02T04:30:00.000Z'");
  const differs = page => loadDashboard({href: earnedHref, ...page}).dashboard.searchDiffers(earned, window);
  assert.equal(differs({pills: [pill(429)]}), false);
  assert.equal(differs({pills: [pill(429)], query: 'http.response.status_code: 999'}), true, 'a query');
  assert.equal(differs({pills: []}), true, 'the earned pill is gone');
  assert.equal(differs({pills: [pill(4290)]}), true, 'another value that starts the same');
  assert.equal(differs({pills: [pill(429).replace('filter-enabled', 'filter-disabled')]}), true, 'a disabled pill');
  assert.equal(differs({pills: [pill(429), pill(503)]}), true, 'an extra pill');
  assert.equal(loadDashboard({href: view, pills: [pill(429)]}).dashboard.searchDiffers(earned, window), true, 'another window');
});

test('the pill a step names is its earned filter, along with the plain pills restore_state carries', () => {
  const {dashboard} = loadDashboard({href: view});
  const command = {value: {panel: 'Failed requests', earned_filter: {field: 'service.name', value: 'orders'}},
    restore_state: {time: window, filters: [{field: 'event.outcome', value: 'failure', negate: false}, {field: 'x', value: ['a', 'b'], type: 'phrases'}]}};
  assert.deepEqual(dashboard.earnedFilters(command), [{field: 'event.outcome', value: 'failure', negate: false}, {field: 'service.name', value: 'orders'}]);
});

// A gremlin clicked the Dashboards breadcrumb during a demonstration: on the list of dashboards the
// time-window step had no date box to use, and failed at every Try again.
test('a step takes a learner who left the run\'s dashboard back to it, keeping their window', async () => {
  const home = '/s/lab-x/app/dashboards#/view/83bdfd7c?_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-10m,to:now))';
  const list = 'http://localhost:5601/s/lab-x/app/dashboards#/list?_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-30m,to:now))';
  const {dashboard, KibanaRison, location, events} = loadDashboard({href: list, home, panels: page => page.hash.startsWith('#/view/')});
  const captions = [];
  const coach = {showTarget: (_target, text) => captions.push(text)};
  const host = {wait: async () => {}};
  assert.equal(await dashboard.anchor({type: 'interact_with_panel_value', value: {panel: 'Failures by service'}}, host, null), null);
  assert.equal(await dashboard.returnHome({type: 'set_time_range'}, host, coach, null), true);
  assert.equal(location.pathname, '/s/lab-x/app/dashboards');
  const [route, query] = location.hash.slice(1).split('?');
  assert.equal(route, '/view/83bdfd7c');
  assert.deepEqual(KibanaRison.parse(new URLSearchParams(query).get('_g')).time, {from: 'now-30m', to: 'now'});
  assert.deepEqual(events, ['popstate']);
  assert.deepEqual(captions, ['Going back to the dashboard…']);
  // On the dashboard, and for a step a dashboard doesn't act on, nothing moves.
  assert.equal(await dashboard.returnHome({type: 'inspect_panel'}, host, coach, null), true);
  location.href = 'http://localhost:5601/s/lab-x/app/discover#/?_g=()';
  assert.equal(await dashboard.returnHome({type: 'enter_query'}, host, coach, null), true);
  assert.equal(location.pathname, '/s/lab-x/app/discover');
  assert.deepEqual(events, ['popstate']);
});

test('a run that opened on another page is never taken to a dashboard', async () => {
  const {dashboard, location, events} = loadDashboard({href: 'http://localhost:5601/s/lab-x/app/home#/', home: '/s/lab-x/app/discover#/?_g=()'});
  assert.equal(await dashboard.returnHome({type: 'set_time_range'}, {wait: async () => {}}, {showTarget() {}}, null), true);
  assert.equal(location.pathname, '/s/lab-x/app/home');
  assert.deepEqual(events, []);
});
