// A learner can press "Query in ES|QL" during a step that works in the data view. A gremlin did, in the
// first step of two Discover packs, and every later step failed at each Try again. The coach takes
// Discover back to the run's data view, with the columns and sort the run opened with.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// Exactly what Kibana 9.5.2 put in the URL after "Query in ES|QL" on a run's saved search.
const esqlHash = "#/view/ss-1?_tab=(tabId:incident)&_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-15m,to:now))"
  + "&_a=(columns:!(),dataSource:(type:esql),filters:!(),interval:auto,query:(esql:'FROM%20lab-run-x'))";
const dataViewHash = "#/view/ss-1?_tab=(tabId:incident)&_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-15m,to:now))"
  + "&_a=(columns:!('@timestamp',service.name),dataSource:(dataViewId:dv-1,type:dataView),filters:!(),interval:auto,query:(language:kuery,query:''),sort:!(!('@timestamp',desc)))";

// The coach's adapter and its Discover surface on a page whose URL a test sets, in a run that opened on
// `home`, with Kibana's API answering `responses` by path.
function loadDiscover({hash = esqlHash, home = '/s/lab-x/app/discover#/view/ss-1', responses = {}} = {}) {
  const location = {pathname: '/s/lab-x/app/discover', hash, origin: 'http://localhost:5601'};
  const adapterSource = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const {KibanaRison, KibanaAdapter} = new Function('location', `${adapterSource}\nreturn {KibanaRison, KibanaAdapter};`)(location);
  const requested = [];
  const fetch = async path => {
    requested.push(path);
    const body = responses[path];
    return {ok: body !== undefined, json: async () => body};
  };
  const sessionStorage = {getItem: key => (key === 'incident-coach:auto-connect' ? JSON.stringify({session: 's', runId: 'run-x', home}) : null)};
  // ES|QL mode shows its editor; the data view shows the KQL bar.
  const document = {querySelector: selector => {
    const esql = /dataSource:\(type:esql\)/.test(decodeURIComponent(location.hash));
    if (selector.includes('ESQLEditor')) return esql ? {} : null;
    if (selector.includes('queryInput')) return esql ? null : {};
    return null;
  }};
  const scope = {KibanaApplicationAdapters: []};
  const source = fs.readFileSync(new URL('../src/adapters/discover.js', import.meta.url), 'utf8');
  new Function('globalThis', 'document', 'location', 'sessionStorage', 'fetch', 'KibanaRison', source)(
    scope, document, location, sessionStorage, fetch, KibanaRison);
  const discover = scope.KibanaApplicationAdapters.find(item => item.name === 'discover');
  const host = new KibanaAdapter();
  host.wait = async () => {};
  const params = () => Object.fromEntries(location.hash.split('?')[1].split('&').map(part => {
    const at = part.indexOf('=');
    return [part.slice(0, at), KibanaRison.parse(decodeURIComponent(part.slice(at + 1)))];
  }));
  return {discover, host, location, requested, params};
}

const savedSearch = {
  attributes: {title: 'Incident', tabs: [{id: 'incident', attributes: {columns: ['@timestamp', 'service.name', 'http.response.status_code'], sort: [['@timestamp', 'desc']]}}]},
  references: [{name: 'kibanaSavedObjectMeta.searchSourceJSON.index', type: 'index-pattern', id: 'dv-1'}],
};

test('a data-view step finds Discover in ES|QL mode, and an ES|QL step or a switch to ES|QL does not', () => {
  const {host} = loadDiscover();
  const kql = {language: 'kql', filters: []};
  assert.equal(host.esqlInsteadOfDataView(kql, {type: 'filter_top_value'}), true);
  assert.equal(host.esqlInsteadOfDataView(kql, {type: 'set_time_range'}), true);
  assert.equal(host.esqlInsteadOfDataView(kql, {type: 'switch_query_language'}), false);
  assert.equal(host.esqlInsteadOfDataView({language: 'esql'}, {type: 'inspect_field'}), false);
  // A state from before the service named the language changes nothing.
  assert.equal(host.esqlInsteadOfDataView({filters: []}, {type: 'filter_top_value'}), false);
  assert.equal(loadDiscover({hash: dataViewHash}).host.esqlInsteadOfDataView(kql, {type: 'filter_top_value'}), false);
});

test('Discover goes back to the run\'s data view with the columns and sort its saved search opened with', async () => {
  const {discover, host, requested, params} = loadDiscover({responses: {'/s/lab-x/api/saved_objects/search/ss-1': savedSearch}});
  await discover.leaveEsql(host);
  assert.deepEqual(requested, ['/s/lab-x/api/saved_objects/search/ss-1']);
  const {_a: app, _g: global, _tab: tab} = params();
  assert.deepEqual(app.dataSource, {dataViewId: 'dv-1', type: 'dataView'});
  assert.deepEqual(app.columns, ['@timestamp', 'service.name', 'http.response.status_code']);
  assert.deepEqual(app.sort, [['@timestamp', 'desc']]);
  assert.deepEqual(app.query, {language: 'kuery', query: ''});
  assert.deepEqual(app.filters, []);
  // The window and Discover's tab stay as they were: the earned window is put back afterwards.
  assert.deepEqual(global.time, {from: 'now-15m', to: 'now'});
  assert.deepEqual(tab, {tabId: 'incident'});
  assert.equal(host.currentView().language, 'kql');
});

test('the columns a pack opens with, in its starting page, win over the saved search\'s', async () => {
  const home = "/s/lab-x/app/discover#/view/ss-1?_a=(columns:!('@timestamp',service.version,host.name))";
  const {discover, host, params} = loadDiscover({home, responses: {'/s/lab-x/api/saved_objects/search/ss-1': savedSearch}});
  await discover.leaveEsql(host);
  assert.deepEqual(params()._a.columns, ['@timestamp', 'service.version', 'host.name']);
  assert.deepEqual(params()._a.dataSource, {dataViewId: 'dv-1', type: 'dataView'});
});

test('without a saved search, the run\'s own data view in the Space is used', async () => {
  const views = {data_view: [{id: 'other', title: 'lab-run-y'}, {id: 'dv-2', title: 'lab-run-x', name: 'Incident data'}]};
  const {discover, host, requested, params} = loadDiscover({home: '/s/lab-x/app/discover#/?_g=(time:(from:now-1h,to:now))', responses: {'/s/lab-x/api/data_views': views}});
  await discover.leaveEsql(host);
  assert.deepEqual(requested, ['/s/lab-x/api/data_views']);
  assert.deepEqual(params()._a.dataSource, {dataViewId: 'dv-2', type: 'dataView'});
  assert.equal(params()._a.columns, undefined);
});

test('with no data view to go back to, the step fails and names Discover\'s own control', async () => {
  const {discover, host, location} = loadDiscover({responses: {'/s/lab-x/api/data_views': {data_view: []}}});
  await assert.rejects(discover.leaveEsql(host), /Switch to Classic/);
  assert.equal(location.hash, esqlHash);
});

test('the adapter hands the switch to the Discover surface', async () => {
  const {discover, host} = loadDiscover();
  const calls = [];
  const previous = globalThis.KibanaApplicationAdapters;
  globalThis.KibanaApplicationAdapters = [{...discover, leaveEsql: async (given, signal) => calls.push([given === host, signal])}];
  try {
    await host.leaveEsql('signal');
    assert.deepEqual(calls, [[true, 'signal']]);
    globalThis.KibanaApplicationAdapters = [];
    await assert.rejects(host.leaveEsql(), /could not go back/);
  } finally {
    globalThis.KibanaApplicationAdapters = previous;
  }
});

// And the other way: a gremlin pressed "Switch to Classic" (then "Discard and switch") while an ES|QL
// pack's switch step had its result card up, and the next step waited for the ES|QL editor at every Try
// again. Exactly what Kibana 9.5.2 put in the URL after that: an ad hoc data view, the run's columns gone.
const classicHash = "#/view/ss-1?_tab=(tabId:incident)&_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-1h,to:now))"
  + "&_a=(columns:!(service.environment),dataSource:(dataViewId:'34cdc4f6',type:dataView),filters:!((meta:(key:url.path),query:(match_phrase:(url.path:'/x')))),interval:auto,query:(language:kuery,query:''),sort:!(!(url.path,asc)))";

test('an ES|QL step finds Discover back on a data view, and a data-view step or an ES|QL page does not', () => {
  const {host} = loadDiscover({hash: classicHash});
  assert.equal(host.dataViewInsteadOfEsql({language: 'esql', esql: 'FROM lab-run-x'}), true);
  assert.equal(host.dataViewInsteadOfEsql({language: 'kql', filters: []}), false);
  // A state from before the service named the language changes nothing.
  assert.equal(host.dataViewInsteadOfEsql({filters: []}), false);
  assert.equal(loadDiscover().host.dataViewInsteadOfEsql({language: 'esql'}), false);
});

test('Discover goes back to ES|QL with the earned query, leaving the data view\'s filters, columns and sort', async () => {
  const {discover, host, params} = loadDiscover({hash: classicHash});
  const query = 'FROM lab-run-x | STATS n = COUNT(*) BY url.path | SORT n DESC';
  await discover.returnToEsql(host, query);
  const {_a: app, _g: global, _tab: tab} = params();
  assert.deepEqual(app.dataSource, {type: 'esql'});
  assert.deepEqual(app.query, {esql: query});
  assert.deepEqual(app.filters, []);
  assert.deepEqual(app.columns, []);
  // A sort chosen in the data view would reorder the rows the next step reads.
  assert.equal(app.sort, undefined);
  assert.deepEqual(global.time, {from: 'now-1h', to: 'now'});
  assert.deepEqual(tab, {tabId: 'incident'});
  assert.equal(host.currentView().language, 'esql');
});

test('with no earned query, the step fails, names Discover\'s own control and leaves the page', async () => {
  const {discover, host, location} = loadDiscover({hash: classicHash});
  await assert.rejects(discover.returnToEsql(host, null), /Query in ES\|QL/);
  assert.equal(location.hash, classicHash);
});

test('the adapter hands the earned query to the Discover surface', async () => {
  const {discover, host} = loadDiscover({hash: classicHash});
  const calls = [];
  const previous = globalThis.KibanaApplicationAdapters;
  globalThis.KibanaApplicationAdapters = [{...discover, returnToEsql: async (given, query, signal) => calls.push([given === host, query, signal])}];
  try {
    await host.returnToEsql({language: 'esql', esql: 'FROM lab-run-x'}, 'signal');
    assert.deepEqual(calls, [[true, 'FROM lab-run-x', 'signal']]);
    globalThis.KibanaApplicationAdapters = [];
    await assert.rejects(host.returnToEsql({language: 'esql', esql: 'FROM lab-run-x'}), /could not go back to ES\|QL/);
  } finally {
    globalThis.KibanaApplicationAdapters = previous;
  }
});
