// DOM-fixture tests for the runtime observer's filter / column / auto-refresh capture.
// The learner performs an action in real Kibana and the coach observes it, so this parsing
// is the critical path for Guided and Challenge. Run with: node --test kibana-coach/test
//
// These fixtures encode Kibana's documented filter-pill shape; they guard the parsing logic,
// not the live selectors, which still need confirmation against a running Kibana 9.5.2
// (see NEXT_STEPS_INTERMEDIATE_PLAN.md Part 1).
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

function element({subject = '', text = '', value, gridColumn} = {}) {
  const node = {
    getAttribute: name => (name === 'data-test-subj' ? subject : name === 'aria-label' ? text : null),
    getClientRects: () => [{}],
    textContent: text,
    value,
  };
  node.closest = selector => {
    if (selector.includes('data-gridcell-column-id')) return gridColumn ? {getAttribute: () => gridColumn} : null;
    if (selector.includes('data-test-subj')) return subject ? node : null;
    return null;
  };
  return node;
}

// A minimal document/location the observer can read. Tests set `pills` and `bySubject`.
function makeDom() {
  const dom = {pills: [], bySubject: {}};
  const document = {
    querySelectorAll: () => dom.pills,
    querySelector: selector => {
      const match = selector.match(/data-test-subj='([^']+)'/);
      return match ? dom.bySubject[match[1]] || null : null;
    },
  };
  return {dom, document};
}

// Load the observer in this realm (not a vm sandbox) so the objects it builds share this
// realm's prototypes and compare with deepStrictEqual. `document`/`location` are injected as
// locals; the file's trailing globalThis assignment is harmless.
function loadObserver(document, location = {pathname: '/app/discover', hash: '', href: ''}) {
  const code = fs.readFileSync(new URL('../src/action-observer.js', import.meta.url), 'utf8');
  const factory = new Function('document', 'location', 'setTimeout', `${code}\nreturn KibanaActionObserver;`);
  return factory(document, location, setTimeout);
}

function makeObserver(document, location) {
  const Observer = loadObserver(document, location);
  const reports = [];
  const adapter = {performing: false, resolve: () => null};
  const observer = new Observer(adapter, event => reports.push(event));
  return {observer, reports};
}

test('readFilterPills captures field, value, and negate from the real 9.5.2 pill data-test-subj', () => {
  const {dom, document} = makeDom();
  const {observer} = makeObserver(document);
  // Exact data-test-subj strings captured from Kibana 9.5.2 via Playwright (harvest pass).
  dom.pills = [
    element({subject: 'filter-badge-42 filter filter-enabled filter-key-authentication.rejection_reason filter-value-expired_nonce filter-unpinned filter-id-0', text: 'authentication.rejection_reason: expired_nonce'}),
    // Top-value filter-out applies the .keyword multi-field; the scenario names the base field.
    element({subject: 'filter-badge-1300192327 filter filter-enabled filter-key-service.name.keyword filter-value-catalog filter-unpinned filter-negated filter-id-0', text: 'NOT service.name.keyword: catalog'}),
    // Add-filter popover uses the raw field name.
    element({subject: 'filter-badge-1044241758 filter filter-enabled filter-key-url.path filter-value-/checkout filter-unpinned filter-negated filter-id-0', text: 'NOT url.path: /checkout'}),
  ];
  assert.deepEqual(observer.readFilterPills(), [
    {field: 'authentication.rejection_reason', value: 'expired_nonce', negate: false},
    {field: 'service.name', value: 'catalog', negate: true},
    {field: 'url.path', value: '/checkout', negate: true},
  ]);
});

test('readFilterPills keeps the spaces a test subject drops from a value', () => {
  const {dom, document} = makeDom();
  const {observer} = makeObserver(document);
  dom.pills = [element({subject: 'filter-badge-1 filter filter-enabled filter-key-panel.metric.keyword filter-value-failedtransactions', text: 'panel.metric.keyword: failed transactions'})];
  assert.deepEqual(observer.readFilterPills(), [{field: 'panel.metric', value: 'failed transactions', negate: false}]);
});

test('readFilterPills falls back to the pill text when structured tokens are absent', () => {
  const {dom, document} = makeDom();
  const {observer} = makeObserver(document);
  dom.pills = [element({subject: 'filterItem', text: 'NOT service.name: "payments"'})];
  assert.deepEqual(observer.readFilterPills(), [{field: 'service.name', value: 'payments', negate: true}]);
});

test('a top-value filter-out (minus-<field>-<value>) reports filter_added with the negated pill', async () => {
  const {dom, document} = makeDom();
  const {observer, reports} = makeObserver(document);
  observer.onClick({target: element({subject: 'minus-event.outcome-success'})});
  // Kibana adds the pill a moment after the click.
  dom.pills = [element({subject: 'filter-badge-99 filter filter-enabled filter-key-event.outcome.keyword filter-value-success filter-negated filter-id-0', text: 'NOT event.outcome: success'})];
  await new Promise(resolve => setTimeout(resolve, 300));
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'filter_added');
  assert.deepEqual(reports[0].state_after.filters, [{field: 'event.outcome', value: 'success', negate: true}]);
  assert.equal(reports[0].details.negate, true);
});

test('"Filter for field present" is read as an exists pill and reported when clicked', async () => {
  const {dom, document} = makeDom();
  const {observer, reports} = makeObserver(document);
  observer.onClick({target: element({subject: 'discoverFieldListPanelAddExistFilter-error.type'})});
  // Verified 9.5.2: the pill Kibana adds for it.
  dom.pills = [element({subject: 'filter-badge-1732518498 filter filter-enabled filter-key-error.type filter-value-exists filter-unpinned filter-id-0', text: 'error.type: exists'})];
  await new Promise(resolve => setTimeout(resolve, 300));
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'filter_added');
  assert.deepEqual(reports[0].details, {field: 'error.type', value: 'exists', negate: false, type: 'exists'});
});

test('an "is one of" pill is read as the list of values it keeps', () => {
  const {dom, document} = makeDom();
  const {observer} = makeObserver(document);
  // Verified 9.5.2 (Add filter → service.version → is one of → two values).
  dom.pills = [element({subject: 'filter-badge-805631625 filter filter-enabled filter-key-service.version filter-value-2.4.0,2.4.1 filter-unpinned filter-id-0', text: 'service.version: is one of 2.4.0, 2.4.1'})];
  assert.deepEqual(observer.readFilterPills(), [{field: 'service.version', value: ['2.4.0', '2.4.1'], negate: false, type: 'phrases'}]);
});

test('Field statistics is reported as that view, and surrounding documents once the context view shows', async () => {
  const {dom, document} = makeDom();
  const location = {pathname: '/app/discover', hash: '#/view/x', href: ''};
  const {observer, reports} = makeObserver(document, location);
  observer.onClick({target: element({subject: 'dscViewModeFieldStatsButton'})});
  assert.deepEqual(reports[0], {type: 'field_statistics_opened', details: {subject: 'dscViewModeFieldStatsButton', view: 'field_statistics'}});
  const action = element({subject: 'docTableRowAction', text: 'View surrounding documents'});
  observer.onClick({target: action});
  await new Promise(resolve => setTimeout(resolve, 150));
  assert.equal(reports.length, 1, 'not before Discover shows the context view');
  location.hash = '#/context/dv/doc?_a=()';
  dom.bySubject.docTableExpandToggleColumnAnchor = element({subject: 'docTableExpandToggleColumnAnchor'});
  await new Promise(resolve => setTimeout(resolve, 300));
  assert.equal(reports[1].type, 'surrounding_documents_opened');
});

test('turning a pill between Exclude and Include results is a changed filter, not a removed one', () => {
  const {dom, document} = makeDom();
  const {observer, reports} = makeObserver(document);
  observer.reportWithCount = action => reports.push(action);
  const pill = negate => element({
    subject: `filter-badge-643839242 filter filter-enabled filter-key-authentication.rejection_reason.keyword filter-value-token_reuse filter-unpinned${negate ? ' filter-negated' : ''} filter-id-0`,
    text: `${negate ? 'NOT ' : ''}authentication.rejection_reason.keyword: token_reuse`,
  });
  dom.pills = [pill(true)];
  observer.rebaselineFilters();
  // The learner opens the pill and chooses Include results (its `negateFilter`).
  dom.pills = [pill(false)];
  observer.captureFilterRemoval();
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'filter_changed');
  assert.deepEqual(reports[0].details, {field: 'authentication.rejection_reason', value: 'token_reuse', negate: false});
  // A pill that is really gone is still reported as removed.
  dom.pills = [];
  observer.captureFilterRemoval();
  assert.equal(reports[1].type, 'filter_removed');
});

test('fieldToggle add/remove is disambiguated by the button aria-label', () => {
  const {document} = makeDom();
  const {observer, reports} = makeObserver(document);
  // Same data-test-subj for both directions in 9.5.2; the aria-label distinguishes them.
  observer.onClick({target: element({subject: 'fieldToggle-service.version', text: 'Add field as column'})});
  observer.onClick({target: element({subject: 'fieldToggle-service.version', text: 'Remove field from table'})});
  assert.deepEqual(reports.map(report => report.type), ['column_added', 'column_removed']);
  assert.equal(reports[0].details.field, 'service.version');
  assert.equal(reports[1].details.field, 'service.version');
});

test('readTimeRange parses the applied window from the _g global state in the URL', () => {
  const {document} = makeDom();
  const href = "http://localhost:5601/s/lab-1/app/discover#/view/incident-investigation?_g=(time:(from:now-15m,to:now))&_a=(query:(language:kuery))";
  const {observer} = makeObserver(document, {pathname: '/app/discover', href});
  assert.deepEqual(observer.readTimeRange(), {from: 'now-15m', to: 'now', source: 'global_state'});
  assert.equal(observer.timeRangeMinutes('now-15m', 'now'), 15);
  assert.equal(observer.timeRangeMinutes('now-1h', 'now'), 60);
});

test('captureTimeRange reports the real window with its look-back minutes', () => {
  const {document} = makeDom();
  const href = "http://localhost:5601/app/discover#/?_g=(time:(from:now-15m,to:now))";
  const {observer, reports} = makeObserver(document, {pathname: '/app/discover', href});
  observer.captureTimeRange(true);
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'time_range_changed');
  assert.equal(reports[0].details.from, 'now-15m');
  assert.equal(reports[0].details.from_minutes, 15);
  assert.equal(reports[0].state_after.time_from, 'now-15m');
});

test('a superDatePickerApplyTimeButton click captures the window after the URL settles', async () => {
  const {document} = makeDom();
  const href = "http://localhost:5601/app/discover#/?_g=(time:(from:now-30m,to:now))";
  const {observer, reports} = makeObserver(document, {pathname: '/app/discover', href});
  observer.onClick({target: element({subject: 'superDatePickerApplyTimeButton'})});
  await new Promise(resolve => setTimeout(resolve, 320));
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'time_range_changed');
  assert.equal(reports[0].details.from_minutes, 30);
});

test('clicking a date-picker preset (Last 15 minutes) captures the window even when it equals the default', async () => {
  const {document} = makeDom();
  // Discover opens at now-15m; the learner clicks the "Last 15 minutes" preset, so the URL never
  // changes. The poll can't see that, so the click must force a capture (verified 9.5.2 subject).
  const href = "http://localhost:5601/s/lab-1/app/discover#/?_g=(time:(from:now-15m,to:now))";
  const {observer, reports} = makeObserver(document, {pathname: '/app/discover', href});
  observer.lastTimeSignature = 'now-15m|now'; // baseline already adopted (no change on click)
  observer.onClick({target: element({subject: 'dateRangePickerPresetItem-Last_15_minutes'})});
  await new Promise(resolve => setTimeout(resolve, 320));
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'time_range_changed');
  assert.equal(reports[0].details.from, 'now-15m');
  assert.equal(reports[0].details.from_minutes, 15);
});

test('switching to the Custom range / Calendar tab does not report a window on its own', async () => {
  const {document} = makeDom();
  const href = "http://localhost:5601/app/discover#/?_g=(time:(from:now-15m,to:now))";
  const {observer, reports} = makeObserver(document, {pathname: '/app/discover', href});
  observer.onClick({target: element({subject: 'dateRangePickerCustomRangeNavItem'})});
  observer.onClick({target: element({subject: 'dateRangePickerCalendarNavItem'})});
  await new Promise(resolve => setTimeout(resolve, 320));
  assert.equal(reports.length, 0);
});

test('the time-range poll ignores the initial load and only reports a real change', () => {
  const {document} = makeDom();
  const loc = {pathname: '/app/discover', href: ''};
  const {observer, reports} = makeObserver(document, loc);
  observer.captureTimeRange(false); // no window yet on load -> nothing to report
  assert.equal(reports.length, 0);
  loc.href = "http://x/app/discover#/?_g=(time:(from:now-15m,to:now))"; // app populates the default
  observer.captureTimeRange(false); // just adopting the baseline, still no report
  assert.equal(reports.length, 0);
  loc.href = "http://x/app/discover#/?_g=(time:(from:now-30m,to:now))"; // learner changes it
  observer.captureTimeRange(false);
  assert.equal(reports.length, 1);
  assert.equal(reports[0].details.from, 'now-30m');
});

test('a refresh-interval interaction reports auto_refresh_changed', async () => {
  const {dom, document} = makeDom();
  const {observer, reports} = makeObserver(document);
  dom.bySubject['superDatePickerRefreshIntervalInput'] = element({value: '10'});
  dom.bySubject['superDatePickerToggleRefreshButton'] = element({text: 'Pause'});
  observer.onClick({target: element({subject: 'superDatePickerToggleRefreshButton'})});
  await new Promise(resolve => setTimeout(resolve, 200));
  assert.equal(reports.length, 1);
  assert.equal(reports[0].type, 'auto_refresh_changed');
  assert.equal(reports[0].details.interval, '10');
});

test('opening a field preview popover reports field_statistics_opened with the field name', async () => {
  // Surveying a field's distribution is a first-class step (status-code / endpoint surveys), so the
  // observer must name WHICH field a learner previewed. Kibana 9.5.2 uses the field row's "Preview"
  // button `field-<field>-showDetails` inside the `dscFieldListPanelField-<field>` wrapper.
  const {dom, document} = makeDom();
  const {observer, reports} = makeObserver(document);
  // Each preview opens its popover (verified 9.5.2 header); it is reported once the popover is up.
  observer.onClick({target: element({subject: 'field-http.response.status_code-showDetails'})});
  dom.bySubject.fieldPopoverHeader_fieldDisplayName = element({subject: 'fieldPopoverHeader_fieldDisplayName'});
  await new Promise(resolve => setTimeout(resolve, 120));
  delete dom.bySubject.fieldPopoverHeader_fieldDisplayName;
  observer.onClick({target: element({subject: 'dscFieldListPanelField-url.path'})});
  dom.bySubject.fieldPopoverHeader_fieldDisplayName = element({subject: 'fieldPopoverHeader_fieldDisplayName'});
  await new Promise(resolve => setTimeout(resolve, 120));
  assert.equal(reports.length, 2);
  assert.deepEqual(reports.map(report => report.type), ['field_statistics_opened', 'field_statistics_opened']);
  assert.equal(reports[0].details.field, 'http.response.status_code');
  assert.equal(reports[1].details.field, 'url.path');
});

test('a non-field control click is not mistaken for a field preview', () => {
  const {document} = makeDom();
  const {observer, reports} = makeObserver(document);
  observer.onClick({target: element({subject: 'dateRangePickerCustomRangeNavItem'})});
  observer.onClick({target: element({subject: 'someUnrelatedButton'})});
  assert.equal(reports.length, 0);
});

test('a sort the learner picks is reported from the URL, not Discover writing its default', () => {
  const {document} = makeDom();
  const location = {pathname: '/app/discover', hash: '', href: "http://kibana/app/discover#/?_a=(columns:!(),sort:!())"};
  const {observer, reports} = makeObserver(document, location);
  observer.lastSort = observer.sortSignature();
  // Discover filling in its own newest-first default is not the learner's choice.
  location.href = "http://kibana/app/discover#/?_a=(columns:!(),sort:!(!('@timestamp',desc)))";
  observer.captureSort();
  assert.deepEqual(reports, []);
  // "Sort Old-New" on the @timestamp header (verified 9.5.2 URL state).
  location.href = "http://kibana/app/discover#/?_a=(columns:!(),sort:!(!('@timestamp',asc)))";
  observer.captureSort();
  assert.deepEqual(reports, [{type: 'sort_changed', details: {field: '@timestamp', direction: 'asc'}, state_after: {sort: [['@timestamp', 'asc']]}}]);
  observer.captureSort();
  assert.equal(reports.length, 1);
});

// The alert pack lists routine alerts beside the page's own, so every alert step must know which alert
// it is on (verified 9.5.2: the row's expand cell also holds its More actions button, whose menu opens
// outside the row, and the details page's title is the alert's rule).
test("an alert's More actions menu opens no alert, and its View alert details names that menu's row", () => {
  const rules = {0: 'Feed sync delayed↦', 1: 'Deprecated API in use↦', 2: 'Loyalty customer failures↦'};
  const titles = {};
  const document = {
    querySelector: selector => {
      const row = selector.match(/kibana\.alert\.rule\.name'\]\[data-gridcell-row-index='([^']+)'/);
      if (row) return rules[row[1]] ? {textContent: rules[row[1]]} : null;
      if (selector.includes("kibana.alert.rule.name']")) return {};
      const subject = selector.match(/data-test-subj='([^']+)'\]$/);
      return subject && titles[subject[1]] ? {textContent: titles[subject[1]]} : null;
    },
  };
  const {observer} = makeObserver(document, {pathname: '/s/lab-1/app/observability/alerts', hash: '', href: ''});
  const inCell = (row, button) => ({closest: selector => {
    if (selector.includes('expandColumn')) return {getAttribute: () => row};
    if (selector === 'button') return {};
    return selector.includes(button) ? {} : null;
  }});
  assert.deepEqual(observer.alertsAction({target: inCell('2', 'alertsTableRowActionMore')}, 'alertsTableRowActionMore'), []);
  const menu = {closest: () => null};
  assert.deepEqual(observer.alertsAction({target: menu}, 'viewAlertDetailsPage').map(action => [action.type, action.details.value]),
    [['alert_opened', 'Loyalty customer failures'], ['alert_reason_inspected', 'Loyalty customer failures']]);
  // The expand button itself still opens its row's alert.
  assert.deepEqual(observer.alertsAction({target: inCell('0', 'expand-event')}, 'expand-event').map(action => action.details.value), ['Feed sync delayed']);
  // On an alert's details page, its history tab and View in Discover name that alert.
  titles.alertDetailsPageTitle = 'Deprecated API in use';
  assert.deepEqual(observer.alertsAction({target: menu}, 'relatedAlertsTab').map(action => action.details.value), ['Deprecated API in use']);
  const held = [];
  observer.holdPivot = action => held.push(action);
  assert.deepEqual(observer.alertsAction({target: menu}, 'alertDetailsPage_viewInDiscover_.es-query'), []);
  assert.deepEqual(held.map(action => [action.type, action.details.value]), [['alert_source_opened', 'Deprecated API in use']]);
  // The summary's link to the alert's source entity (a gremlin found it reported as an alert named after
  // the run's environment) opens no alert.
  assert.deepEqual(observer.alertsAction({target: {closest: selector => (selector === 'tr' ? {} : null)}}, 'o11yAlertSourceLink'), []);
});
