// A learner can keep the document's field table to the selected columns ("Selected only", which Kibana
// remembers across reloads). A gremlin turned it on and reloaded, and the field Show me pins had no row:
// Show me failed at every attempt. The coach turns the switch off when a field the step needs is hidden.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

// The open document with `selected` as the table's columns, and "Selected only" set to `only`.
function openDocument({only, selected, fields}) {
  const page = {only};
  const toggle = {
    getAttribute: name => (name === 'aria-checked' ? String(page.only) : null),
    click: () => { page.only = !page.only; },
  };
  const shown = field => !page.only || selected.includes(field);
  const rowFor = selector => {
    const field = /tableDocViewRow-(.+)-name/.exec(selector)?.[1];
    return field && fields.includes(field) && shown(field) ? {field, closest: () => null} : null;
  };
  const viewer = {querySelector: selector => {
    if (selector.includes('unifiedDocViewerShowOnlySelectedFieldsSwitch')) return toggle;
    if (selector.includes("^='tableDocViewRow-'")) return {};
    return null;
  }};
  const document = {querySelector: selector => {
    if (selector.includes('unifiedDocViewerShowOnlySelectedFieldsSwitch')) return toggle;
    return rowFor(selector);
  }};
  const source = fs.readFileSync(new URL('../src/kibana-adapter.js', import.meta.url), 'utf8');
  const {KibanaAdapter} = new Function('location', 'document', `${source}\nreturn {KibanaAdapter};`)({pathname: '/app/discover', hash: ''}, document);
  const host = new KibanaAdapter();
  host.waitFor = async () => viewer;
  host.wait = async () => {};
  host.scrollableAncestor = () => null;
  return {host, page, toggle};
}

const fields = ['@timestamp', 'http.response.status_code', 'url.path'];

test('Show me turns "Selected only" off, with the cursor, when a field it pins is hidden', async () => {
  const {host, page, toggle} = openDocument({only: true, selected: ['@timestamp', 'http.response.status_code'], fields});
  const pressed = [];
  const {row} = await host.documentTable(null, ['http.response.status_code', 'url.path'], async button => { pressed.push(button); button.click(); });
  assert.deepEqual(pressed, [toggle]);
  assert.equal(page.only, false);
  assert.equal(row('url.path')?.field, 'url.path');
});

test('a result card turns it off with a plain click, and it stays on when every field the step needs shows', async () => {
  const quiet = openDocument({only: true, selected: ['@timestamp'], fields});
  await quiet.host.documentTable(null, ['url.path']);
  assert.equal(quiet.page.only, false);
  assert.equal(quiet.host.performing, false);

  const kept = openDocument({only: true, selected: ['http.response.status_code', 'url.path'], fields});
  await kept.host.documentTable(null, ['http.response.status_code', 'url.path'], async () => assert.fail('nothing to switch'));
  assert.equal(kept.page.only, true);

  const none = openDocument({only: true, selected: [], fields});
  await none.host.documentTable(null);
  assert.equal(none.page.only, true);
});
