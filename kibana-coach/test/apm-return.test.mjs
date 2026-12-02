import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// The APM adapter on a page whose URL a test sets, in a run that opened on `home`.
function loadApm({href, home = '/s/lab-x/app/apm/services?environment=run-x&rangeFrom=now-1h&rangeTo=now'}) {
  const source = fs.readFileSync(new URL('../src/adapters/apm.js', import.meta.url), 'utf8');
  const scope = {KibanaApplicationAdapters: []};
  const location = new URL(href);
  const events = [];
  const pushed = [];
  const history = {state: {key: 1}, pushState(_state, _title, url) { pushed.push(String(url)); location.href = String(url); }};
  const sessionStorage = {getItem: key => (key === 'incident-coach:auto-connect' && home ? JSON.stringify({session: 's', runId: 'run-x', home}) : null)};
  const document = {querySelector: () => ({})};
  new Function('globalThis', 'document', 'location', 'history', 'dispatchEvent', 'PopStateEvent', 'sessionStorage', source)(
    scope, document, location, history, event => events.push(event.type), class { constructor(type) { this.type = type; } }, sessionStorage);
  const apm = scope.KibanaApplicationAdapters.find(item => item.name === 'apm');
  const host = {wait: async () => {}, namedCandidate: () => ({})};
  const captions = [];
  const coach = {showTarget: (_target, text) => captions.push(text)};
  return {apm, location, events, pushed, host, coach, captions};
}

const step = (type, value) => ({type, command_id: `c-${type}`, target: 'kibana.target', value});
const params = url => Object.fromEntries(new URL(url).searchParams);

// A gremlin learner opened APM's Settings: Show me for the service step then had no service list to use.
test('a service step goes back to the Service inventory with the run\'s environment and window', async () => {
  const {apm, location, events, host, coach} = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings/general-settings'});
  assert.equal(await apm.returnHome(step('select_apm_service', {service: 'payments'}), host, coach), true);
  assert.equal(location.pathname, '/s/lab-x/app/apm/services');
  assert.deepEqual({...params(location.href), comparisonEnabled: undefined, offset: undefined, serviceGroup: undefined, anomalyThreshold: undefined},
    {environment: 'run-x', rangeFrom: 'now-1h', rangeTo: 'now', kuery: '', comparisonEnabled: undefined, offset: undefined, serviceGroup: undefined, anomalyThreshold: undefined});
  assert.deepEqual(events, ['popstate']);
});

test('a transaction group step goes back to its service\'s overview', async () => {
  const {apm, location, host, coach} = loadApm({href: 'http://localhost:5601/s/lab-x/app/observabilityOnboarding/?category=application'});
  await apm.returnHome(step('open_transaction_group', {service: 'payments', transaction: 'POST /payments/charge'}), host, coach);
  assert.equal(location.pathname, '/s/lab-x/app/apm/services/payments/overview');
  assert.equal(params(location.href).transactionType, 'request');
  assert.equal(params(location.href).environment, 'run-x');
});

test('a trace step goes back to its transaction group\'s page', async () => {
  const {apm, location, host, coach} = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings/general-settings'});
  await apm.returnHome(step('select_span', {service: 'payments', transaction: 'POST /payments/charge', span: 'POST fraud/score'}), host, coach);
  assert.equal(location.pathname, '/s/lab-x/app/apm/services/payments/transactions/view');
  assert.equal(params(location.href).transactionName, 'POST /payments/charge');
});

// A window narrowed to the last minute left no trace sample for the span step's result to show.
test('on the right page, a changed window or a query is put back and the trace stays', async () => {
  const href = 'http://localhost:5601/s/lab-x/app/apm/services/payments/transactions/view?environment=run-x&rangeFrom=now-1m&rangeTo=now&kuery=status%3A500&transactionName=POST%20%2Fpayments%2Fcharge&transactionType=request&traceId=abc';
  const {apm, location, pushed, host, coach, captions} = loadApm({href});
  await apm.returnHome(step('navigate_to_correlated_logs', {service: 'payments', transaction: 'POST /payments/charge', span: 'authorize card'}), host, coach);
  assert.equal(pushed.length, 1);
  assert.equal(location.pathname, '/s/lab-x/app/apm/services/payments/transactions/view');
  assert.deepEqual([params(location.href).rangeFrom, params(location.href).kuery, params(location.href).traceId], ['now-1h', '', 'abc']);
  assert.match(captions[0], /search back/);
});

test('nothing moves when the learner is on the step\'s page with the run\'s search', async () => {
  const href = 'http://localhost:5601/s/lab-x/app/apm/services/payments/overview?environment=run-x&rangeFrom=now-1h&rangeTo=now&kuery=&transactionType=request';
  const {apm, pushed, host, coach} = loadApm({href});
  assert.equal(await apm.returnHome(step('open_transaction_group', {service: 'payments', transaction: 'POST /payments/charge'}), host, coach), true);
  // The service's Transactions tab lists the same groups.
  const tab = loadApm({href: href.replace('/overview', '/transactions')});
  await tab.apm.returnHome(step('open_transaction_group', {service: 'payments', transaction: 'POST /payments/charge'}), tab.host, tab.coach);
  assert.deepEqual([pushed.length, tab.pushed.length], [0, 0]);
});

test('a step that names no service uses the one on screen, and otherwise stays put', async () => {
  const onService = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/services/orders/errors?environment=run-x&rangeFrom=now-1h&rangeTo=now'});
  await onService.apm.returnHome(step('open_transaction_group', {transaction: 'POST /orders'}), onService.host, onService.coach);
  assert.equal(onService.location.pathname, '/s/lab-x/app/apm/services/orders/overview');
  const lost = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings/general-settings'});
  assert.equal(await lost.apm.returnHome(step('open_transaction_group', {transaction: 'POST /orders'}), lost.host, lost.coach), true);
  assert.equal(lost.pushed.length, 0);
});

test('a run that opened elsewhere, or another surface\'s step, is left alone', async () => {
  const dashboardRun = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings', home: '/s/lab-x/app/dashboards#/view/x'});
  await dashboardRun.apm.returnHome(step('select_apm_service', {service: 'payments'}), dashboardRun.host, dashboardRun.coach);
  const otherStep = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings'});
  await otherStep.apm.returnHome(step('set_time_range', {}), otherStep.host, otherStep.coach);
  assert.deepEqual([dashboardRun.pushed.length, otherStep.pushed.length], [0, 0]);
});

test('each step names its own row, whatever else its value carries', () => {
  const {apm} = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/services'});
  const value = {service: 'payments', transaction: 'POST /payments/charge', span: 'POST fraud/score'};
  assert.deepEqual(['select_apm_service', 'open_transaction_group', 'select_trace_sample', 'select_span', 'navigate_to_correlated_logs'].map(type => apm.named({type, value})),
    ['payments', 'POST /payments/charge', null, 'POST fraud/score', 'Logs']);
});

// A gremlin learner chose the last minute while the coach opened a service: the result card's
// Transactions table was empty, and nothing was ringed.
test('a result page whose window the learner changed gets the run\'s search back, in place', async () => {
  const href = 'http://localhost:5601/s/lab-x/app/apm/services/orders/overview?environment=run-x&rangeFrom=now-1m&rangeTo=now&kuery=&transactionType=request';
  const {apm, location, pushed, host, coach} = loadApm({href});
  const command = step('select_apm_service', {service: 'orders'});
  assert.equal(apm.resultDiffers(command), true);
  await apm.restoreResult(command, host, coach);
  assert.equal(location.pathname, '/s/lab-x/app/apm/services/orders/overview');
  assert.deepEqual([params(location.href).rangeFrom, params(location.href).transactionType], ['now-1h', 'request']);
  assert.equal(apm.resultDiffers(command), false);
  assert.equal(pushed.length, 1);
});

test('a result is left alone off APM\'s service pages, and on them with the run\'s search', () => {
  const settings = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/settings/general-settings?rangeFrom=now-1m'});
  const same = loadApm({href: 'http://localhost:5601/s/lab-x/app/apm/services/orders/overview?environment=run-x&rangeFrom=now-1h&rangeTo=now&kuery='});
  const command = step('select_apm_service', {service: 'orders'});
  assert.deepEqual([settings.apm.resultDiffers(command), same.apm.resultDiffers(command)], [false, false]);
});
