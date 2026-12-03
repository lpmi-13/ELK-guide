// The columns a result card names must be in the documents table. A gremlin removed url.path from the
// table, and the next two cards of a pack whose drawn field was url.path spoke of the url.path column with
// nothing on screen to ring. The coach puts a missing column back where the run opened it.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const global = '_g=(filters:!(),refreshInterval:(pause:!t,value:60000),time:(from:now-15m,to:now))';
const dataView = "dataSource:(dataViewId:dv-1,type:dataView),filters:!(),interval:auto,query:(language:kuery,query:''),sort:!(!('@timestamp',desc))";
const hashWith = columns => `#/view/ss-1?_tab=(tabId:incident)&${global}&_a=(columns:!(${columns}),${dataView})`;
// Exactly what Kibana 9.5.2 put in the URL after "Remove field from table" on url.path.
const removed = hashWith("'@timestamp',service.name,host.name,service.version,http.response.status_code");
const home = "/s/lab-x/app/discover#/view/ss-1?_a=(columns:!('@timestamp',service.name,host.name,url.path,service.version,http.response.status_code))";

function loadDiscover(hash) {
  const location = {pathname: '/s/lab-x/app/discover', hash, origin: 'http://localhost:5601'};
  const adapterSource = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const {KibanaRison, KibanaAdapter} = new Function('location', `${adapterSource}\nreturn {KibanaRison, KibanaAdapter};`)(location);
  const columns = () => {
    const part = location.hash.split('?')[1].split('&').find(item => item.startsWith('_a='));
    return KibanaRison.parse(decodeURIComponent(part.slice(3))).columns || [];
  };
  // The grid draws a header cell for each column in `_a`.
  const document = {querySelector: selector => {
    const field = /dataGridHeaderCell-(.+)'\]$/.exec(selector)?.[1];
    return field && columns().includes(field) ? {} : null;
  }, querySelectorAll: () => []};
  const sessionStorage = {getItem: key => (key === 'incident-coach:auto-connect' ? JSON.stringify({session: 's', runId: 'run-x', home}) : null)};
  const savedSearch = {attributes: {tabs: [{attributes: {columns: ['@timestamp', 'service.name'], sort: [['@timestamp', 'desc']]}}]},
    references: [{type: 'index-pattern', id: 'dv-1'}]};
  const fetch = async path => ({ok: path.endsWith('/search/ss-1'), json: async () => savedSearch});
  const scope = {KibanaApplicationAdapters: []};
  const source = fs.readFileSync(new URL('../src/adapters/discover.js', import.meta.url), 'utf8');
  new Function('globalThis', 'document', 'location', 'sessionStorage', 'fetch', 'KibanaRison', source)(
    scope, document, location, sessionStorage, fetch, KibanaRison);
  const host = new KibanaAdapter();
  host.wait = async () => {};
  return {discover: scope.KibanaApplicationAdapters.find(item => item.name === 'discover'), host, columns};
}

const firstStep = {type: 'sort_column', evidence_focus: {kind: 'table_row', field: 'url.path', value: '/api/auth/token'}};
const contrastStep = {type: 'set_filter_inclusion', evidence_focus: {kind: 'columns', fields: ['url.path']}};

test('a card that names a column the learner removed differs from its result, and one whose column is there does not', () => {
  const {discover} = loadDiscover(removed);
  assert.deepEqual(discover.missingColumns(firstStep), ['url.path']);
  assert.equal(discover.resultDiffers(contrastStep), true);
  assert.equal(discover.resultDiffers({type: 'sort_column', evidence_focus: {kind: 'table_row', field: 'host.name', value: 'x'}}), false);
  assert.equal(discover.resultDiffers({type: 'expand_document', evidence_focus: {kind: 'document', fields: ['url.path']}}), false);
  // In Show me, the step's focus is the walkthrough's.
  assert.equal(discover.resultDiffers({type: 'sort_column', walkthrough: {evidence_focus: firstStep.evidence_focus}}), true);
  // A page that never named its columns, and ES|QL, have nothing missing.
  assert.equal(loadDiscover(`#/view/ss-1?${global}&_a=(${dataView})`).discover.resultDiffers(firstStep), false);
  assert.equal(loadDiscover(`#/?${global}&_a=(columns:!(),dataSource:(type:esql),query:(esql:'FROM lab-run-x'))`).discover.resultDiffers(firstStep), false);
});

test('the column goes back where the run opened it, and the rest of the page stays as it was', async () => {
  const {discover, host, columns} = loadDiscover(removed);
  const captions = [];
  await discover.restoreResult(firstStep, host, {showTarget: (_target, text) => captions.push(text)});
  assert.deepEqual(columns(), ['@timestamp', 'service.name', 'host.name', 'url.path', 'service.version', 'http.response.status_code']);
  assert.match(captions[0], /url\.path column back/);
  assert.equal(host.currentView().language, 'kql');
  assert.equal(discover.resultDiffers(firstStep), false);
});

test('a column the run did not open with goes at the end', async () => {
  const {discover, host, columns} = loadDiscover(removed);
  await discover.restoreResult({type: 'sort_column', evidence_focus: {kind: 'columns', fields: ['trace.id']}}, host, null);
  assert.deepEqual(columns().slice(-1), ['trace.id']);
});
