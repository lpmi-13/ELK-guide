import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// Load the adapter file with an injected `location`, returning the rison codec and adapter class.
function loadAdapter(location) {
  const source = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  return new Function('location', `${source}\nreturn {KibanaRison, KibanaAdapter};`)(location);
}

// Exactly what Kibana 9.5.2 put in the URL after the learner submitted `status_code is 503`.
const deadEndHash = "#/view/abc?_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-15m,to:now))"
  + "&_a=(columns:!('@timestamp',service.name),dataSource:(dataViewId:'930ca85b-2b16',type:dataView),filters:!(),interval:auto,"
  + "query:(language:kuery,query:'http.response.status_code%20is%20503'),sort:!(!('@timestamp',desc)))";

test('rison round-trips Kibana URL state, quoting what must be quoted', () => {
  const {KibanaRison} = loadAdapter({});
  const text = "(a:!(1,-2.5,!t,!f,!n),b:'it!'s a !!test',c:now-10m,d:'@timestamp',e:'',f:())";
  const value = KibanaRison.parse(text);
  assert.deepEqual(value, {a: [1, -2.5, true, false, null], b: "it's a !test", c: 'now-10m', d: '@timestamp', e: '', f: {}});
  assert.equal(KibanaRison.encode(value), text);
});

test('restoreDiscoverState replaces the dead-end query and filters, keeping the window by default', () => {
  const location = {pathname: '/s/lab/app/discover', hash: deadEndHash};
  const {KibanaRison, KibanaAdapter} = loadAdapter(location);
  const state = {baseline_time: {from: 'now-1h', to: 'now'}, time: {from: 'now-10m', to: 'now'}, query: null,
    filters: [{field: 'http.response.status_code', value: '503', negate: false}]};
  assert.equal(new KibanaAdapter().restoreDiscoverState(state), true);
  const params = Object.fromEntries(location.hash.split('?')[1].split('&').map(part => {
    const at = part.indexOf('=');
    return [part.slice(0, at), KibanaRison.parse(decodeURIComponent(part.slice(at + 1)))];
  }));
  assert.ok(location.hash.startsWith('#/view/abc?'));
  assert.deepEqual(params._a.query, {language: 'kuery', query: ''});
  assert.deepEqual(params._a.columns, ['@timestamp', 'service.name']);
  assert.equal(params._a.filters.length, 1);
  assert.deepEqual(params._a.filters[0].meta, {alias: null, disabled: false, index: '930ca85b-2b16', key: 'http.response.status_code', negate: false, params: {query: '503'}, type: 'phrase'});
  assert.deepEqual(params._a.filters[0].query, {match_phrase: {'http.response.status_code': '503'}});
  assert.deepEqual(params._g.time, {from: 'now-15m', to: 'now'});

  new KibanaAdapter().restoreDiscoverState(state, {includeTime: true});
  const global = KibanaRison.parse(decodeURIComponent(location.hash.match(/_g=([^&]*)/)[1]));
  assert.deepEqual(global.time, {from: 'now-10m', to: 'now'});
});

test('restoreDiscoverState leaves pages without Discover URL state alone', () => {
  const location = {pathname: '/s/lab/app/dashboards', hash: '#/view/x'};
  const {KibanaAdapter} = loadAdapter(location);
  assert.equal(new KibanaAdapter().restoreDiscoverState({}), false);
  assert.equal(location.hash, '#/view/x');
});

test('an earned "field present" filter is put back as an exists pill', () => {
  const location = {pathname: '/s/lab/app/discover', hash: deadEndHash};
  const {KibanaRison, KibanaAdapter} = loadAdapter(location);
  new KibanaAdapter().restoreDiscoverState({filters: [{field: 'error.type', value: 'exists', negate: false, type: 'exists'}]});
  const app = KibanaRison.parse(decodeURIComponent(location.hash.match(/_a=([^&]*)/)[1]));
  assert.deepEqual(app.filters[0].meta, {alias: null, disabled: false, index: '930ca85b-2b16', key: 'error.type', negate: false, type: 'exists', value: 'exists'});
  assert.deepEqual(app.filters[0].query, {exists: {field: 'error.type'}});
});

test('an earned "is one of" filter is put back as one phrases pill', () => {
  const location = {pathname: '/s/lab/app/discover', hash: deadEndHash};
  const {KibanaRison, KibanaAdapter} = loadAdapter(location);
  new KibanaAdapter().restoreDiscoverState({filters: [{field: 'service.version', value: ['2.4.0', '2.4.1'], negate: false, type: 'phrases'}]});
  const app = KibanaRison.parse(decodeURIComponent(location.hash.match(/_a=([^&]*)/)[1]));
  assert.deepEqual(app.filters[0].meta, {alias: null, disabled: false, index: '930ca85b-2b16', key: 'service.version', negate: false, params: ['2.4.0', '2.4.1'], type: 'phrases', value: ['2.4.0', '2.4.1']});
  assert.deepEqual(app.filters[0].query.bool.should, [{match_phrase: {'service.version': '2.4.0'}}, {match_phrase: {'service.version': '2.4.1'}}]);
});

// A gremlin run chose the last minute on an ES|QL view before Show me: the coach now puts the window back,
// and only the window, since ES|QL's own editor holds the query.
test('a time-only restore of an ES|QL view sets the window and keeps the ES|QL query', () => {
  const esqlHash = "#/?_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-1m,to:now))"
    + "&_a=(columns:!(),dataSource:(type:esql),filters:!(),interval:auto,query:(esql:'FROM%20lab-x%20%7C%20LIMIT%2010'),sort:!())";
  const location = {pathname: '/s/lab/app/discover', hash: esqlHash};
  const {KibanaRison, KibanaAdapter} = loadAdapter(location);
  const state = {baseline_time: {from: 'now-1h', to: 'now'}, time: null, query: null, filters: []};
  assert.equal(new KibanaAdapter().restoreDiscoverState(state, {timeOnly: true}), true);
  const params = Object.fromEntries(location.hash.split('?')[1].split('&').map(part => {
    const at = part.indexOf('=');
    return [part.slice(0, at), KibanaRison.parse(decodeURIComponent(part.slice(at + 1)))];
  }));
  assert.deepEqual(params._g.time, {from: 'now-1h', to: 'now'});
  assert.deepEqual(params._a.query, {esql: 'FROM lab-x | LIMIT 10'});
  assert.deepEqual(params._a.dataSource, {type: 'esql'});
});

// A gremlin learner opened APM's Settings a moment after Show me: the service row the coach was about
// to click went with the old page, and Show me failed.
test('a step whose control went with the page goes back to its page and acts once more', async () => {
  const location = {href: 'http://localhost:5601/s/lab/app/apm/services'};
  const calls = [];
  const surface = {
    commands: new Set(['select_apm_service']),
    async returnHome() { calls.push(`home ${location.href}`); location.href = 'http://localhost:5601/s/lab/app/apm/services'; return true; },
    async perform() {
      calls.push('perform');
      if (calls.filter(call => call === 'perform').length === 1) {
        location.href = 'http://localhost:5601/s/lab/app/apm/settings/general-settings';
        throw new Error('Kibana target disappeared before click: Open the service');
      }
      return {type: 'apm_service_selected'};
    },
  };
  const previous = globalThis.KibanaApplicationAdapters;
  globalThis.KibanaApplicationAdapters = [surface];
  try {
    const {KibanaAdapter} = loadAdapter(location);
    const step = {type: 'select_apm_service', command_id: 'c-1', target: 'kibana.apm_service'};
    assert.deepEqual(await new KibanaAdapter().perform(step, {}), {type: 'apm_service_selected'});
    assert.deepEqual(calls, ['home http://localhost:5601/s/lab/app/apm/services', 'perform', 'home http://localhost:5601/s/lab/app/apm/settings/general-settings', 'perform']);

    // On the same page the failure is real, and a coach repair (no command id) never retries.
    calls.length = 0;
    surface.perform = async () => { calls.push('perform'); throw new Error('Kibana target not found: kibana.apm_service'); };
    await assert.rejects(new KibanaAdapter().perform(step, {}), /not found/);
    await assert.rejects(new KibanaAdapter().perform({...step, command_id: null}, {}), /not found/);
    assert.equal(calls.filter(call => call === 'perform').length, 2);
  } finally {
    globalThis.KibanaApplicationAdapters = previous;
  }
});
