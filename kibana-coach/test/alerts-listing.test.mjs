import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// The alerts adapter, with the rison codec it shares with kibana-adapter.js on the page.
function loadAlerts(page = {}) {
  const adapter = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const alerts = fs.readFileSync(new URL('../src/adapters/alerts.js', import.meta.url), 'utf8');
  const scope = {KibanaApplicationAdapters: []};
  const document = {addEventListener() {}, querySelector: page.querySelector || (() => null), querySelectorAll: page.querySelectorAll || (() => [])};
  const {KibanaRison} = new Function('location', `${adapter}\nreturn {KibanaRison};`)({});
  const storage = page.sessionStorage || {getItem: () => null};
  new Function('globalThis', 'document', 'KibanaRison', 'location', 'history', 'dispatchEvent', 'PopStateEvent', 'sessionStorage', alerts)(
    scope, document, KibanaRison, page.location, page.history, page.dispatchEvent, class { constructor(type) { this.type = type; } }, storage);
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

// The alert pack opens the Alerts page with its Status control cleared, so the table lists the routine
// alert that has recovered as well as the active ones. A learner brought back sees it that way again.
test("a learner brought back to the Alerts page sees the run's own view of it", async () => {
  const opening = "?_a=(controlConfigs:!((field_name:kibana.alert.status,selected_options:!(),title:Status)),kuery:%27%27)";
  const location = new URL('http://localhost:5601/s/lab-c08b4a7ad779/app/observability/alerts/9cd0d413');
  const history = {state: {}, pushState(_state, _title, url) { location.href = String(url); }};
  const {alerts} = loadAlerts({
    location, history, dispatchEvent() {},
    sessionStorage: {getItem: key => (key === 'incident-coach:auto-connect' ? JSON.stringify({home: `/s/lab-c08b4a7ad779/app/observability/alerts${opening}`}) : null)},
    querySelector: selector => (selector.includes('expand-event') && location.pathname.endsWith('/alerts') ? {} : null),
  });
  assert.equal(await alerts.returnToAlerts({wait: async () => {}}, {showTarget() {}}, null), true);
  assert.equal(location.href, `http://localhost:5601/s/lab-c08b4a7ad779/app/observability/alerts${opening}`);
  // A run that opened elsewhere has no Alerts view of its own to bring back.
  const elsewhere = loadAlerts({sessionStorage: {getItem: () => JSON.stringify({home: '/s/lab-1/app/discover#/?_g=()'})}, location: new URL('http://localhost:5601/')}).alerts;
  assert.equal(elsewhere.homeSearch(), '');
});

// A learner who opened a routine alert (one the page didn't name) and then pressed Show me for the next
// step: the open flyout's Alert details button was enough for the coach to carry on, and it would have
// read the wrong alert's details. The coach closes that flyout and opens the alert the page named.
test("Show me opens the page's alert when a routine alert's flyout is open", async () => {
  const page = {flyout: 'Feed sync delayed', closed: 0};
  const rows = ['Feed sync delayed↦', 'Deprecated API in use↦', 'Loyalty customer failures↦'];
  const expand = rows.map((_text, row) => ({row}));
  const location = new URL('http://localhost:5601/s/lab-1/app/observability/alerts');
  const {alerts} = loadAlerts({
    location,
    querySelector: selector => {
      if (selector.includes('alertsFlyoutTitle')) return page.flyout ? {textContent: page.flyout} : null;
      if (selector === "[data-test-subj='alertsFlyout']") return page.flyout ? {querySelector: () => ({click() { page.flyout = null; page.closed += 1; }})} : null;
      const button = selector.match(/expandColumn'\]\[data-gridcell-row-index='(\d+)'\] button/);
      return button ? expand[Number(button[1])] : null;
    },
    querySelectorAll: selector => (selector.includes('kibana.alert.rule.name')
      ? rows.map((textContent, row) => ({textContent, getAttribute: () => String(row)})) : []),
  });
  const pointed = [];
  const host = {
    wait: async () => {},
    waitFor: async target => {
      if (target === 'kibana.alert_reason' && page.flyout) return {};
      throw Object.assign(new Error(`not found: ${target}`), {name: 'Error'});
    },
    pointAt: async (target, _coach, _scale, _signal, narration) => {
      pointed.push(narration);
      if (target.row != null) page.flyout = rows[target.row].replace('↦', '');
    },
  };
  await alerts.reopenAlert('Loyalty customer failures', {details: false}, host, {showTarget() {}}, 1, null);
  assert.equal(page.closed, 1);
  assert.equal(page.flyout, 'Loyalty customer failures');
  assert.deepEqual(pointed, ['Open the alert the page named.']);
  // With the page's alert already open, it changes nothing.
  await alerts.reopenAlert('Loyalty customer failures', {details: false}, host, {showTarget() {}}, 1, null);
  assert.deepEqual(pointed, ['Open the alert the page named.']);
});
