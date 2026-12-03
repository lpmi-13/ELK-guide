// The Discover filter commands beyond Add filter: a Top value's + / −, a pill's Include / Exclude
// results, and "Filter for field present". Fixtures use the 9.5.2 test subjects verified live.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const visible = () => [{}];

function loadDiscover(page) {
  // A page with nothing a test doesn't set: no Inspector open, no collapsed table.
  const document = {querySelector: () => null, querySelectorAll: () => [], ...page};
  const source = fs.readFileSync(new URL('../src/adapters/discover.js', import.meta.url), 'utf8');
  globalThis.KibanaApplicationAdapters = [];
  return new Function('document', 'location', `${source}\nreturn globalThis.KibanaApplicationAdapters.find(item => item.name === 'discover');`)(document, {href: '', pathname: '/app/discover'});
}

// A host that records what the coach pointed at, and how.
function makeHost(extra = {}) {
  const pointed = [];
  return {
    pointed,
    pointAt: async (target, _coach, _scale, _signal, activity, options = {}) => { pointed.push({target, activity, options}); },
    settle: async () => {},
    wait: async () => {},
    ...extra,
  };
}

// The authentication.rejection_reason Top values popover, already open.
function topValuesPopover(field, values) {
  const buckets = values.map(value => {
    const plus = {subject: `plus-${field}-${value}`, getClientRects: visible};
    const minus = {subject: `minus-${field}-${value}`, getClientRects: visible};
    return {
      plus, minus,
      querySelector: selector => selector.includes('formattedFieldValue') ? {textContent: value}
        : selector.includes("^='plus-'") ? plus : selector.includes("^='minus-'") ? minus : null,
    };
  });
  return {
    buckets,
    getClientRects: visible,
    querySelector: selector => selector.includes('fieldPopoverHeader_fieldDisplayName') ? {textContent: field} : null,
    querySelectorAll: () => buckets,
  };
}

test('filter_top_value clicks the − next to the value in its open Top values and reports the excluding filter', async () => {
  const field = 'authentication.rejection_reason';
  const popover = topValuesPopover(field, ['token_reuse', 'bad_password']);
  const discover = loadDiscover({querySelectorAll: () => [popover], querySelector: () => null});
  const host = makeHost();
  const result = await discover.perform({type: 'filter_top_value', value: {field, value: 'token_reuse', negate: true}}, host, {}, {});
  assert.equal(host.pointed.length, 1, 'the popover was already open, so the only move is the −');
  assert.equal(host.pointed[0].target, popover.buckets[0].minus);
  assert.equal(host.pointed[0].activity, 'Click the − next to token_reuse to filter it out.');
  assert.equal(host.pointed[0].options.activate, true);
  assert.deepEqual(result, {type: 'filter_added', details: {field, value: 'token_reuse', negate: true}, state_after: {}});
});

test('set_filter_inclusion opens the pill and chooses Include results', async () => {
  const pill = {getAttribute: () => 'filter-badge-1 filter filter-enabled filter-key-authentication.rejection_reason.keyword filter-value-token_reuse filter-negated filter-id-0'};
  const option = {textContent: 'Include results', getClientRects: visible};
  const discover = loadDiscover({querySelectorAll: () => [], querySelector: selector => (selector.includes('negateFilter') ? option : null)});
  const host = makeHost({findFilterPill: () => pill});
  const result = await discover.perform({type: 'set_filter_inclusion', value: {field: 'authentication.rejection_reason', value: 'token_reuse', include: true}}, host, {}, {});
  assert.deepEqual(host.pointed.map(move => [move.target, move.activity]), [
    [pill, 'Click the authentication.rejection_reason pill to open its menu.'],
    [option, 'Choose “Include results”.'],
  ]);
  assert.deepEqual(result.details, {field: 'authentication.rejection_reason', value: 'token_reuse', negate: false});
  assert.equal(result.type, 'filter_changed');
});

test('set_filter_inclusion only points at a pill that already includes its value', async () => {
  const pill = {getAttribute: () => 'filter-badge-1 filter filter-enabled filter-key-service.name filter-value-payments filter-id-0'};
  const discover = loadDiscover({querySelectorAll: () => [], querySelector: () => null});
  const host = makeHost({findFilterPill: () => pill});
  await discover.perform({type: 'set_filter_inclusion', value: {field: 'service.name', value: 'payments', include: true}}, host, {}, {});
  assert.equal(host.pointed.length, 1);
  assert.equal(host.pointed[0].options.showClick, false);
  assert.match(host.pointed[0].activity, /already keeps payments/);
});

test('filter_field_present clicks "Filter for field present" in the open popover and reports an exists filter', async () => {
  const popover = topValuesPopover('error.type', ['LedgerRoundingError']);
  const present = {getClientRects: visible};
  const discover = loadDiscover({
    querySelectorAll: () => [popover],
    querySelector: selector => (selector.includes("discoverFieldListPanelAddExistFilter-error.type") ? present : null),
  });
  const host = makeHost();
  const result = await discover.perform({type: 'filter_field_present', value: {field: 'error.type'}}, host, {}, {});
  assert.equal(host.pointed.length, 1);
  assert.equal(host.pointed[0].target, present);
  assert.match(host.pointed[0].activity, /Filter for field present/);
  assert.deepEqual(result.details, {field: 'error.type', value: 'exists', type: 'exists', negate: false});
});

test('show_field_statistics switches to Field statistics and waits for its table', async () => {
  const tab = {getClientRects: visible};
  const loaded = {getClientRects: visible};
  let switched = false;
  const discover = loadDiscover({
    querySelectorAll: () => [],
    querySelector: selector => selector.includes('dscViewModeFieldStatsButton') ? tab
      : selector.includes('dataVisualizerTable-loaded') ? (switched ? loaded : null)
        : selector.includes('dataVisualizerTableContainer') ? (switched ? loaded : null) : null,
  });
  const host = makeHost({pointAt: async (target, _coach, _scale, _signal, activity) => { host.pointed.push({target, activity}); switched = true; }});
  const result = await discover.perform({type: 'show_field_statistics', value: {fields: ['service.name', 'trace.id']}}, host, {}, {});
  assert.equal(host.pointed[0].target, tab);
  assert.match(host.pointed[0].activity, /Field statistics/);
  assert.deepEqual(result, {type: 'field_statistics_opened', details: {view: 'field_statistics'}, state_after: {}});
  // Already showing: nothing to click.
  const again = makeHost();
  await discover.perform({type: 'show_field_statistics', value: {}}, again, {}, {});
  assert.equal(again.pointed.length, 0);
});

test('a hidden Discover table is shown before a document step looks for its first row', async () => {
  const show = {getClientRects: visible};
  const row = {getClientRects: visible};
  let hidden = true;
  const discover = loadDiscover({
    querySelectorAll: () => [],
    querySelector: selector => (selector.includes('dscShowTableButton') ? (hidden ? show : null)
      : selector.includes('docTableExpandToggleColumn') && !hidden ? row : null),
  });
  const host = makeHost({
    pointAt: async (target, _coach, _scale, _signal, activity, options) => {
      host.pointed.push({target, activity, options});
      if (target === show) hidden = false;
    },
    waitFor: async name => {
      assert.equal(name, 'kibana.first_result');
      assert.equal(hidden, false, 'the table must be visible before resolving a row');
    },
  });
  await discover.showDocuments(host, {}, 1);
  assert.equal(host.pointed[0].target, show);
  assert.equal(host.pointed[0].options.activate, true);
});

test('Show me reopens Available fields before previewing a field hidden by its accordion', async () => {
  const header = {getClientRects: visible};
  const preview = {getClientRects: visible, closest: () => null};
  let expanded = false;
  const discover = loadDiscover({
    querySelectorAll: selector => selector.includes('url.path') && expanded ? [preview] : [],
    querySelector: selector => selector.includes('fieldListGroupedAvailableFields') && !expanded ? header
      : selector.includes('field-url.path-showDetails') && expanded ? preview : null,
  });
  const host = makeHost({
    pointAt: async (target, _coach, _scale, _signal, activity, options) => {
      host.pointed.push({target, activity, options});
      if (target === header) expanded = true;
    },
  });
  const result = await discover.perform({type: 'open_field_statistics', value: {field: 'url.path'}}, host, {}, {});
  assert.deepEqual(host.pointed.map(move => move.target), [header, preview]);
  assert.equal(host.pointed[0].options.activate, true);
  assert.equal(result.type, 'field_statistics_opened');
});

// A gremlin hid the field list (Panels visibility), and a learner can keep only some field types: Show me
// failed at every attempt on a step that previews a field. It brings the list back, then clears the type
// filter (its badge counts the types chosen), before it looks for the field.
test('Show me brings back a hidden field list and clears a field type filter before previewing a field', async () => {
  const showList = {getClientRects: visible};
  const clearAll = {getClientRects: visible};
  const badge = {textContent: '2'};
  let listShown = false;
  let filtered = true;
  let expanded = 'false';
  const types = {
    getClientRects: visible,
    getAttribute: name => (name === 'aria-expanded' ? expanded : null),
    querySelector: selector => (selector === '.euiNotificationBadge' ? badge : null),
    click: () => { expanded = 'false'; },
  };
  const search = {getClientRects: visible, value: ''};
  const preview = {getClientRects: visible, closest: () => null};
  const discover = loadDiscover({
    querySelectorAll: selector => selector.includes('url.path') && listShown && !filtered ? [preview] : [],
    querySelector: selector => {
      if (selector.includes('dscShowSidebarButton')) return listShown ? null : showList;
      if (selector.includes('fieldListFiltersFieldSearch')) return listShown ? search : null;
      if (selector.includes('fieldListFiltersFieldTypeFilterToggle')) return listShown ? types : null;
      if (selector.includes('fieldListFiltersFieldTypeFilterClearAll')) return expanded === 'true' ? clearAll : null;
      if (selector.includes('field-url.path-showDetails')) return listShown && !filtered ? preview : null;
      return null;
    },
  });
  const host = makeHost({
    pointAt: async (target, _coach, _scale, _signal, activity, options) => {
      host.pointed.push({target, activity, options});
      if (target === showList) listShown = true;
      if (target === types) expanded = 'true';
      if (target === clearAll) { filtered = false; badge.textContent = '0'; }
    },
  });
  const result = await discover.perform({type: 'open_field_statistics', value: {field: 'url.path'}}, host, {}, {});
  assert.deepEqual(host.pointed.map(move => move.target), [showList, types, clearAll, preview]);
  assert.ok(host.pointed.slice(0, 3).every(move => move.options.activate));
  assert.equal(expanded, 'false');
  assert.equal(result.type, 'field_statistics_opened');
});

// A gremlin reloaded the page after the coach switched to ES|QL but before the step was confirmed: the
// step came again, waited for a language button ES|QL mode doesn't show, and failed at every Try again.
test('a switch to ES|QL on a page already in ES|QL mode shows the editor and completes', async () => {
  const editor = {subject: 'ESQLEditor'};
  const discover = loadDiscover({querySelector: selector => (selector === "[data-test-subj='ESQLEditor']" ? editor : null)});
  const host = makeHost({waitFor: async () => { throw new Error('the language button is not on the page'); }});
  const action = await discover.perform({type: 'switch_query_language', target: 'kibana.query_language', value: {language: 'esql'}}, host, {}, {});
  assert.deepEqual(action, {type: 'query_language_changed', details: {language: 'esql'}, state_after: {language: 'esql'}});
  assert.equal(host.pointed.length, 1);
  assert.equal(host.pointed[0].target, editor);
  assert.equal(host.pointed[0].options.showClick, false);
  assert.match(host.pointed[0].activity, /already in ES\|QL mode/);
});

// A gremlin's Show me put up "The query editor is now in ES|QL mode" while Discover was still running
// its first ES|QL search.
test('a switch to ES|QL waits for Discover\'s first ES|QL search before the step reports', async () => {
  const button = {subject: 'select-text-based-language-btn'};
  const discover = loadDiscover({querySelector: () => null});
  const order = [];
  const host = makeHost({
    waitFor: async () => button,
    pointAt: async target => { order.push(`point ${target.subject}`); },
    resultsSettled: async () => { order.push('settled'); },
  });
  const action = await discover.perform({type: 'switch_query_language', target: 'kibana.query_language', value: {language: 'esql'}}, host, {}, {});
  assert.equal(action.type, 'query_language_changed');
  assert.deepEqual(order, ['point select-text-based-language-btn', 'settled']);
});

// A gremlin left Discover's Inspector open and the results table collapsed: the ES|QL demonstration typed
// its ranking under the Inspector and then found no row to read, at every Try again.
test('an ES|QL step closes a stray Inspector and shows the results table before it acts', async () => {
  const close = {subject: 'euiFlyoutCloseButton'};
  const show = {subject: 'dscShowTableButton', getClientRects: visible};
  const row = {subject: 'row-header'};
  let inspectorOpen = true;
  const inspector = {getClientRects: () => (inspectorOpen ? [{}] : []), querySelector: selector => (selector.includes('euiFlyoutCloseButton') ? close : null)};
  const discover = loadDiscover({
    querySelectorAll: selector => (selector.includes('inspectorPanel') ? [inspector] : []),
    querySelector: selector => (selector.includes('dscShowTableButton') ? show : null),
  });
  const host = makeHost({waitForNaming: async () => row, waitFor: async () => row});
  host.pointAt = async (target, _coach, _scale, _signal, activity, options = {}) => {
    host.pointed.push({target, activity, options});
    if (target === close) inspectorOpen = false;
  };
  const action = await discover.perform({type: 'inspect_field', target: 'kibana.esql_first_result', value: {field: 'url.path', value: '/api/orders/confirm'}}, host, {}, {});
  assert.equal(action.type, 'field_inspected');
  assert.deepEqual(host.pointed.map(item => [item.target.subject, item.options.activate === true]),
    [['euiFlyoutCloseButton', true], ['dscShowTableButton', true], ['row-header', false]]);
});

test('a step with nothing over the results acts straight away, and a KQL step leaves the table as it is', async () => {
  const show = {subject: 'dscShowTableButton', getClientRects: visible};
  const discover = loadDiscover({querySelector: selector => (selector.includes('dscShowTableButton') ? show : null)});
  const input = {subject: 'queryInput'};
  const entered = [];
  const host = makeHost({waitFor: async () => input, enterQuery: async value => { entered.push(value); }});
  await discover.perform({type: 'enter_kql', target: 'kibana.query_bar', value: 'service.name: orders'}, host, {}, {});
  assert.deepEqual(host.pointed, []);
  assert.deepEqual(entered, ['service.name: orders']);
});

// A gremlin hid the field list during a demonstration's first step. The next step's card waited 8 s for
// its field, then 3 s for the list, and the coach showed nothing for 11 s. The card now keeps clear of the
// control the step starts with instead: the hidden list's Show button, a field search, a type filter.
test('a field step\'s card anchors on what hides its field, and on the field when it shows', async () => {
  const showList = {getClientRects: visible};
  const search = {getClientRects: visible, value: ''};
  const badge = {textContent: '0'};
  const types = {getClientRects: visible, querySelector: () => badge};
  const field = {getClientRects: visible, closest: () => null};
  const page = {listHidden: true, fieldShown: false};
  const discover = loadDiscover({
    querySelectorAll: selector => (selector.includes('service.name') && page.fieldShown ? [field] : []),
    querySelector: selector => {
      if (selector.includes('dscShowSidebarButton')) return page.listHidden ? showList : null;
      if (selector.includes('fieldListFiltersFieldSearch')) return page.listHidden ? null : search;
      if (selector.includes('fieldListFiltersFieldTypeFilterToggle')) return page.listHidden ? null : types;
      if (selector.includes('field-service.name-showDetails')) return page.fieldShown ? field : null;
      return null;
    },
  });
  const command = {type: 'filter_top_value', value: {field: 'service.name', value: 'orders'}};
  assert.equal(await discover.anchor(command, makeHost()), showList);
  page.listHidden = false;
  search.value = 'serv';
  assert.equal(await discover.anchor(command, makeHost()), search);
  search.value = '';
  badge.textContent = '1';
  assert.equal(await discover.anchor(command, makeHost()), types);
  badge.textContent = '0';
  page.fieldShown = true;
  assert.equal(await discover.anchor(command, makeHost()), field);
});

// A gremlin hid the results (Panels visibility). Discover then draws neither the Documents nor the Field
// statistics tab, and the step waited for its tab at every Try again. It shows the results first, and a
// results step's card keeps clear of that button instead of waiting for a tab that isn't drawn.
test('show_field_statistics shows hidden results first, and its card anchors on that button', async () => {
  const showResults = {getClientRects: visible};
  const tab = {getClientRects: visible};
  const loaded = {getClientRects: visible};
  const page = {hidden: true, switched: false};
  const discover = loadDiscover({
    querySelectorAll: () => [],
    querySelector: selector => {
      if (selector.includes('dscShowTableButton')) return page.hidden ? showResults : null;
      if (selector.includes('dscViewModeFieldStatsButton')) return page.hidden ? null : tab;
      if (selector.includes('dataVisualizerTable-loaded') || selector.includes('dataVisualizerTableContainer')) return page.switched ? loaded : null;
      return null;
    },
  });
  assert.equal(await discover.anchor({type: 'show_field_statistics', value: {}}, makeHost()), showResults);
  assert.equal(await discover.anchor({type: 'sort_column', value: {field: '@timestamp'}}, makeHost()), showResults);
  const host = makeHost({pointAt: async (target, _coach, _scale, _signal, activity) => {
    host.pointed.push({target, activity});
    if (target === showResults) page.hidden = false;
    if (target === tab) page.switched = true;
  }});
  const result = await discover.perform({type: 'show_field_statistics', value: {}}, host, {}, {});
  assert.deepEqual(host.pointed.map(move => move.target), [showResults, tab]);
  assert.match(host.pointed[0].activity, /Show the results table/);
  assert.equal(result.type, 'field_statistics_opened');
});

// The same learner hid the results while Field statistics was showing. Until they are shown again neither
// tab is drawn, so the view can't be read: they come back on Field statistics and need switching back.
test('results hidden on Field statistics are shown, then switched back to Documents', async () => {
  const showResults = {getClientRects: visible};
  const documentsTab = {getClientRects: visible};
  const statistics = {getClientRects: visible};
  const page = {hidden: true, view: 'statistics'};
  const discover = loadDiscover({
    querySelectorAll: () => [],
    querySelector: selector => {
      if (selector.includes('dscShowTableButton')) return page.hidden ? showResults : null;
      if (page.hidden) return null;
      if (selector.includes('dataVisualizerTableContainer')) return page.view === 'statistics' ? statistics : null;
      if (selector.includes('dscViewModeDocumentButton')) return documentsTab;
      return null;
    },
  });
  const host = makeHost({
    pointAt: async (target, _coach, _scale, _signal, activity) => {
      host.pointed.push({target, activity});
      if (target === showResults) page.hidden = false;
      if (target === documentsTab) page.view = 'documents';
    },
    waitFor: async name => { assert.equal(name, 'kibana.first_result'); assert.equal(page.view, 'documents'); },
  });
  await discover.showDocuments(host, {}, 1);
  assert.deepEqual(host.pointed.map(move => move.target), [showResults, documentsTab]);
  assert.match(host.pointed[1].activity, /Switch back to Documents/);
});

// A gremlin hid the results during a demonstration's first step. Two later KQL cards spoke of the message
// column with nothing on screen to ring. A card whose evidence is in the results shows them again first.
test('a result card that reads the results shows them when a learner hid them, and one that does not leaves them', async () => {
  const showResults = {clicked: 0, getClientRects: visible, click() { this.clicked += 1; page.hidden = false; }};
  const row = {getClientRects: visible};
  const page = {hidden: true};
  const discover = loadDiscover({
    querySelector: selector => (selector.includes('dscShowTableButton') ? (page.hidden ? showResults : null)
      : selector.includes('docTableExpandToggleColumn') && !page.hidden ? row : null),
  });
  const columns = {type: 'enter_kql', evidence_focus: {kind: 'columns', fields: ['message']}};
  const topValues = {type: 'open_field_statistics', evidence_focus: {kind: 'top_values', field: 'message'}};
  const sortDefault = {type: 'sort_column', value: {field: '@timestamp'}};
  const host = makeHost({defaultEvidenceFocus: command => (command.type === 'sort_column' ? {kind: 'columns', fields: ['@timestamp']} : null),
    readDiscoverUrlState: () => null});
  assert.equal(discover.resultDiffers(columns, host), true);
  assert.equal(discover.resultDiffers(sortDefault, host), true, 'a default focus counts too');
  assert.equal(discover.resultDiffers(topValues, host), false);
  const captions = [];
  await discover.restoreResult(columns, host, {showTarget: (_target, text) => captions.push(text)}, null);
  assert.equal(showResults.clicked, 1);
  assert.match(captions[0], /results table again/);
  assert.equal(discover.resultDiffers(columns, host), false);
});
