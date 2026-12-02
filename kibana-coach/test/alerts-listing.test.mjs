import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// The alerts adapter, with the rison codec it shares with kibana-adapter.js on the page.
function loadAlerts(page = {}) {
  const adapter = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const alerts = fs.readFileSync(new URL('../src/adapters/alerts.js', import.meta.url), 'utf8');
  const scope = {KibanaApplicationAdapters: []};
  const document = {addEventListener() {}, querySelector: page.querySelector || (() => null)};
  const {KibanaRison} = new Function('location', `${adapter}\nreturn {KibanaRison};`)({});
  new Function('globalThis', 'document', 'KibanaRison', 'location', 'history', 'dispatchEvent', 'PopStateEvent', alerts)(
    scope, document, KibanaRison, page.location, page.history, page.dispatchEvent, class { constructor(type) { this.type = type; } });
  return {alerts: scope.KibanaApplicationAdapters.find(item => item.name === 'alerts'), KibanaRison};
}

// What Kibana 9.5.2 put in the Alerts page's URL after a learner searched `http.response.status_code: 999`
// and chose the last minute: the run's alert was no longer listed, and Show me had nothing to open.
const deadEnd = "?_a=(controlConfigs:!((display_settings:(hide_action_bar:!t),exclude:!f,exists_selected:!f,"
  + "field_name:kibana.alert.status,selected_options:!(active),title:Status),(display_settings:(hide_action_bar:!f),"
  + "exclude:!f,exists_selected:!f,field_name:kibana.alert.rule.name,selected_options:!(),title:Rule)),"
  + "filters:!(),groupings:!(none),kuery:%27http.response.status_code:%20999%27,rangeFrom:now-1m,rangeTo:now)";

test("the Alerts page's own search comes back, and its controls' settings are kept", () => {
  const {alerts, KibanaRison} = loadAlerts();
  const app = KibanaRison.parse(new URLSearchParams(alerts.searchListingAll(deadEnd)).get('_a'));
  assert.equal(app.kuery, '');
  assert.deepEqual([app.rangeFrom, app.rangeTo], ['now-24h', 'now']);
  assert.deepEqual(app.filters, []);
  assert.deepEqual(app.groupings, ['none']);
  // The Status control still lists active alerts, as the page does when it opens.
  assert.deepEqual(app.controlConfigs.map(item => [item.title, item.selected_options]), [['Status', ['active']], ['Rule', []]]);
});

test('a page whose URL holds no search is left alone', () => {
  const {alerts} = loadAlerts();
  assert.equal(alerts.searchListingAll(''), null);
  assert.equal(alerts.searchListingAll('?_a=(unclosed'), null);
});

// A gremlin left a demonstration on Observability's Overview (from the breadcrumbs), and the step that opens
// the alert failed there at every Try again. The coach now takes the page back to the run's Alerts table.
test('a step that needs the Alerts page takes the learner back to it, in the same Space', async () => {
  const location = new URL('http://localhost:5601/s/lab-c08b4a7ad779/app/observability/overview?rangeFrom=now-15m&rangeTo=now#top');
  const events = [];
  const history = {state: {key: 1}, pushState(_state, _title, url) { location.href = String(url); }};
  const {alerts} = loadAlerts({
    location, history, dispatchEvent: event => events.push(event.type),
    querySelector: selector => (selector.includes('expand-event') && location.pathname.endsWith('/alerts') ? {} : null),
  });
  const captions = [];
  const host = {wait: async () => {}};
  const coach = {showTarget: (_target, text) => captions.push(text)};
  assert.equal(await alerts.returnToAlerts(host, coach, null), true);
  assert.equal(location.href, 'http://localhost:5601/s/lab-c08b4a7ad779/app/observability/alerts');
  assert.deepEqual(events, ['popstate']);
  assert.deepEqual(captions, ['Going back to the Alerts page…']);
  // Already there, it changes nothing.
  assert.equal(await alerts.returnToAlerts(host, coach, null), true);
  assert.deepEqual(events, ['popstate']);
});
