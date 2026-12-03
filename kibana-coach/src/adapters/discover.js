globalThis.KibanaApplicationAdapters ||= [];

// Escape a field name for use inside a [data-test-subj='...'] selector.
function cssEscape(value) {
  return String(value).replace(/['\\]/g, '\\$&');
}

// What hides `field` from the field list, as the control a step on that field starts with (see
// revealField): the hidden list's Show button, a field search with text in it, or a field type filter.
// Null when the field shows, or when nothing known hides it (the list may still be loading).
function fieldListObstacle(field) {
  const escaped = cssEscape(field);
  const fieldShown = [...document.querySelectorAll(`[data-test-subj='field-${escaped}-showDetails'], [data-test-subj='dscFieldListPanelField-${escaped}']`)]
    .some(node => node.getClientRects().length && !node.closest?.('[inert]'));
  if (fieldShown) return null;
  const onScreen = node => (node?.getClientRects().length ? node : null);
  const search = document.querySelector("[data-test-subj='fieldListFiltersFieldSearch']");
  if (!search) return onScreen(document.querySelector("[data-test-subj='dscShowSidebarButton']"));
  if (search.value) return onScreen(search);
  const types = document.querySelector("[data-test-subj='fieldListFiltersFieldTypeFilterToggle']");
  return Number(types?.querySelector('.euiNotificationBadge')?.textContent?.trim() || 0) > 0 ? onScreen(types) : null;
}

// Discover's "Show results" button when a learner hid the results (Panels visibility), else null.
function hiddenResults() {
  const show = document.querySelector("[data-test-subj='dscShowTableButton']");
  return show?.getClientRects().length ? show : null;
}

// Discover's app state (`_a`) as the page's URL holds it, or null off Discover or when it can't be read.
function discoverApp() {
  const hash = location.hash || '';
  const at = hash.indexOf('?');
  if (at < 0 || !/\/app\/discover/.test(location.pathname)) return null;
  const part = hash.slice(at + 1).split('&').find(item => item.startsWith('_a='));
  if (!part) return null;
  try { return KibanaRison.parse(decodeURIComponent(part.slice(3))); } catch (_error) { return null; }
}

// Poll for a field-scoped selector the registry does not hold. Accepts one selector or an ordered
// list, and returns the first that resolves, trying them in PRIORITY order every poll — unlike a
// comma-joined querySelector, which returns whichever match comes first in DOCUMENT order. That
// distinction is decisive for the field list: the `field-<field>-showDetails` "Preview" button that
// opens the Top values popover is nested inside `dscFieldListPanelField-<field>`, a plain draggable
// wrapper whose own click opens nothing. A single combined selector would match the wrapper first
// (it is the ancestor), so the demonstration would click dead space; listing the button first fixes it.
async function waitForSelector(selectors, timeout, signal) {
  const list = Array.isArray(selectors) ? selectors : [selectors];
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (signal?.aborted) throw new DOMException('Demonstration stopped', 'AbortError');
    for (const selector of list) {
      const element = document.querySelector(selector);
      if (element && element.getClientRects().length) return element;
    }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(`Kibana target not found: ${list.join(', ')}`);
}

// A field can disappear when the learner searches for another one or collapses its field group.
// Restore the visible field list before a demonstration looks for the field's Preview or toggle.
async function revealField(host, coach, timingScale, signal, field) {
  if (!field) return;
  const escaped = cssEscape(field);
  const fieldVisible = () => [...document.querySelectorAll(
    `[data-test-subj='field-${escaped}-showDetails'], [data-test-subj='dscFieldListPanelField-${escaped}'], [data-test-subj='fieldToggle-${escaped}']`
  )].some(node => node.getClientRects().length && !node.closest?.('[inert]'));
  if (fieldVisible()) return;
  // A learner can hide the whole field list (Discover's Panels visibility, `dscHideSidebarButton`). A
  // gremlin did, and Show me then failed at every attempt on a step that previews a field. Verified
  // 9.5.2: `dscShowSidebarButton` takes its place and brings the list back.
  const showList = document.querySelector("[data-test-subj='dscShowSidebarButton']");
  if (showList?.getClientRects().length && !document.querySelector("[data-test-subj='fieldListFiltersFieldSearch']")) {
    await host.pointAt(showList, coach, timingScale, signal, 'Show the field list to find this field.', {activate: true, hold: false});
    await waitForSelector("[data-test-subj='fieldListFiltersFieldSearch']", 5000, signal).catch(() => null);
    if (fieldVisible()) return;
  }
  const search = document.querySelector("[data-test-subj='fieldListFiltersFieldSearch']");
  if (search?.value) {
    host.setNativeValue(search, '');
    await host.wait(100, signal);
  }
  if (fieldVisible()) return;
  // Or keep only some field types: the type filter's badge counts the types chosen, and its popover has
  // Clear all (verified 9.5.2: `fieldListFiltersFieldTypeFilterClearAll`). A reload clears both.
  const types = document.querySelector("[data-test-subj='fieldListFiltersFieldTypeFilterToggle']");
  if (Number(types?.querySelector('.euiNotificationBadge')?.textContent?.trim() || 0) > 0) {
    if (types.getAttribute('aria-expanded') !== 'true') {
      await host.pointAt(types, coach, timingScale, signal, 'Open the field type filter.', {activate: true, hold: false});
    }
    const clear = await waitForSelector("[data-test-subj='fieldListFiltersFieldTypeFilterClearAll']", 3000, signal).catch(() => null);
    if (clear) await host.pointAt(clear, coach, timingScale, signal, 'Clear the field type filter, so every field shows.', {activate: true, hold: false});
    await host.wait(100, signal);
    if (types.getAttribute('aria-expanded') === 'true') types.click();
    await host.wait(100, signal);
  }
  if (fieldVisible()) return;
  for (const [group, activity] of [
    ['fieldListGroupedAvailableFields', 'Open Available fields to find this field.'],
    ['fieldListGroupedSelectedFields', 'Open Selected fields to find this field.'],
  ]) {
    const header = document.querySelector(`[data-test-subj='${group}'] button.euiAccordion__button[aria-expanded='false']`);
    if (!header) continue;
    await host.pointAt(header, coach, timingScale, signal, activity, {activate: true, hold: false});
    await host.wait(100, signal);
    if (fieldVisible()) return;
  }
}

globalThis.KibanaApplicationAdapters.push({
  name: 'discover',
  commands: new Set(['select_data_view', 'enter_kql', 'switch_query_language', 'enter_esql', 'edit_filter', 'remove_filter', 'disable_filter', 'add_column', 'remove_column', 'sort_column', 'expand_document', 'inspect_field', 'open_field_statistics', 'open_surrounding_documents',
    'filter_top_value', 'set_filter_inclusion', 'filter_field_present', 'show_field_statistics']),

  // Discover's Field statistics view is showing instead of the documents (verified 9.5.2: the
  // `dscViewModeFieldStatsButton` / `dscViewModeDocumentButton` toggle; the view draws a
  // `dataVisualizerTableContainer`).
  fieldStatisticsShown() {
    const table = document.querySelector("[data-test-subj='dataVisualizerTableContainer']");
    return Boolean(table && table.getClientRects().length);
  },

  // Field statistics: one row per field with its documents and its count of distinct values (its
  // cardinality), for the records the search keeps.
  async showFieldStatistics(command, host, coach, timingScale, signal) {
    const result = {type: 'field_statistics_opened', details: {view: 'field_statistics'}, state_after: {}};
    if (!this.fieldStatisticsShown()) {
      // A learner can hide the results (Panels visibility). Verified 9.5.2: neither the Documents nor the
      // Field statistics tab is drawn then, only `dscShowTableButton`. A gremlin hid them, and the step
      // waited for the tab at every Try again.
      const hidden = hiddenResults();
      if (hidden) await host.pointAt(hidden, coach, timingScale, signal, 'Show the results table.', {activate: true, hold: false});
      const tab = await waitForSelector("[data-test-subj='dscViewModeFieldStatsButton']", 20000, signal);
      await host.pointAt(tab, coach, timingScale, signal, 'Switch from Documents to Field statistics.', {activate: true});
    }
    await waitForSelector("[data-test-subj='dataVisualizerTable-loaded']", 15000, signal);
    return result;
  },

  // Back to the documents from Field statistics, so a result row can be opened.
  async showDocuments(host, coach, timingScale, signal) {
    // Discover can hide the results while leaving the histogram visible, and then draws neither the
    // Documents nor the Field statistics tab. Show them through Kibana's own control first, and wait for
    // the view they come back in, so a learner who hid them on Field statistics is switched back too.
    const hidden = hiddenResults();
    if (hidden) {
      await host.pointAt(hidden, coach, timingScale, signal, 'Show the results table.', {activate: true, hold: false});
      await waitForSelector(["[data-test-subj='dataVisualizerTableContainer']", "[data-test-subj='docTableExpandToggleColumn']"], 8000, signal)
        .catch(error => { if (error.name === 'AbortError') throw error; });
    }
    const switched = this.fieldStatisticsShown();
    if (switched) {
      const tab = await waitForSelector("[data-test-subj='dscViewModeDocumentButton']", 8000, signal);
      await host.pointAt(tab, coach, timingScale, signal, 'Switch back to Documents.', {activate: true, hold: false});
    }
    if (switched || hidden) await host.waitFor('kibana.first_result', 15000, signal);
  },

  // Open the documents just before and after the open event (verified 9.5.2: the document's
  // `docTableRowAction` "View surrounding documents" leads to Discover's context view, which lists the
  // events around it in time with the anchor marked by `docTableExpandToggleColumnAnchor`; the
  // search's filters come along disabled, so every neighbouring event shows). Then open the event
  // logged just before it.
  async openSurroundingDocuments(command, host, coach, timingScale, signal) {
    if (!host.resolve('kibana.doc_viewer')) {
      await this.showDocuments(host, coach, timingScale, signal);
      const first = await host.waitFor('kibana.first_result', 20000, signal);
      await host.pointAt(first, coach, timingScale, signal, 'Expand the first result.', {activate: true, hold: false});
      await host.waitFor('kibana.doc_viewer', 10000, signal);
    }
    const action = () => [...document.querySelectorAll("[data-test-subj='docViewerFlyout'] [data-test-subj='docTableRowAction']")]
      .find(node => /surrounding/i.test(node.getAttribute('aria-label') || node.textContent || ''));
    const deadline = Date.now() + 8000;
    while (!action() && Date.now() < deadline) await host.wait(100, signal);
    if (!action()) throw new Error('This document has no “View surrounding documents” action. Try this step again.');
    await host.pointAt(action(), coach, timingScale, signal, 'Click “View surrounding documents”.', {activate: true, hold: false});
    await waitForSelector("[data-test-subj='docTableExpandToggleColumnAnchor']", 20000, signal);
    await host.resultsSettled(signal);
    // The grid can draw the anchor before its cells are placed and then redraw it, so read the anchor's
    // row afresh until it has one.
    const anchorAt = () => {
      const cell = document.querySelector("[data-test-subj='docTableExpandToggleColumnAnchor']")?.closest('[data-gridcell-row-index]');
      return cell ? Number(cell.getAttribute('data-gridcell-row-index')) : NaN;
    };
    const placed = Date.now() + 8000;
    while (Number.isNaN(anchorAt()) && Date.now() < placed) await host.wait(100, signal);
    const anchorRow = anchorAt();
    if (Number.isNaN(anchorRow)) throw new Error('The surrounding documents did not load. Try this step again.');
    const anchor = document.querySelector("[data-test-subj='docTableExpandToggleColumnAnchor']");
    // A grid row has no box of its own (verified 9.5.2: its cells are placed one by one), so point at the
    // anchor's time cell.
    const anchorTime = document.querySelector(`[data-gridcell-row-index='${anchorRow}'][data-gridcell-column-id='@timestamp']`);
    await host.pointAt(anchorTime || anchor, coach, timingScale, signal,
      'The highlighted row is the error we opened. Newer events are above it, and older ones below. The error.type filter is turned off here, so every event shows, not just errors.', {showClick: false});
    const before = await waitForSelector(`[data-gridcell-row-index='${anchorRow + 1}'] [data-test-subj='docTableExpandToggleColumn']`, 8000, signal);
    await host.pointAt(before, coach, timingScale, signal, 'Open the event logged just before it.', {activate: true});
    await host.waitFor('kibana.doc_viewer', 10000, signal);
    const focus = command.evidence_focus || command.walkthrough?.evidence_focus;
    if (focus?.kind === 'document' && focus.fields?.length) await host.pinFieldsVisibly(focus.fields, coach, timingScale, signal);
    return {type: 'surrounding_documents_opened', details: {anchor_row: anchorRow, pinned: KibanaActionObserver.pinnedFields?.() || focus?.fields || []}, state_after: {}};
  },

  // A field's popover from the sidebar, opened unless it already is (verified 9.5.2: the field row's
  // `field-<field>-showDetails` button; the open popover names the field in
  // `fieldPopoverHeader_fieldDisplayName`, and closes once one of its filters is applied).
  async openFieldPopover(field, host, coach, timingScale, signal, activity) {
    const open = () => [...document.querySelectorAll('[data-popover-panel]')].find(panel => panel.getClientRects().length
      && panel.querySelector("[data-test-subj='fieldPopoverHeader_fieldDisplayName']")?.textContent?.trim() === field);
    if (open()) return open();
    const escaped = cssEscape(field);
    await revealField(host, coach, timingScale, signal, field);
    const button = await waitForSelector([`[data-test-subj='field-${escaped}-showDetails']`, `[data-test-subj='dscFieldListPanelField-${escaped}'] button`], 20000, signal);
    await host.pointAt(button, coach, timingScale, signal, activity, {activate: true, hold: false, targetName: null});
    const deadline = Date.now() + 5000;
    while (!open() && Date.now() < deadline) await host.wait(100, signal);
    if (!open()) throw new Error(`The ${field} field did not open. Try this step again.`);
    return open();
  },

  // Filter for (+) or out (−) one of a field's Top values (verified 9.5.2: each bucket's
  // `plus-<field>-<value>` / `minus-<field>-<value>` button, "Filter for" / "Filter out").
  async filterTopValue(command, host, coach, timingScale, signal) {
    const {field, value} = command.value || {};
    const negate = command.value?.negate === true;
    const popover = await this.openFieldPopover(field, host, coach, timingScale, signal, `Open ${field} in the field list to see its Top values.`);
    const bucket = () => [...popover.querySelectorAll("[data-test-subj='dscFieldStats-topValues-bucket']")]
      .find(node => node.querySelector("[data-test-subj='dscFieldStats-topValues-formattedFieldValue']")?.textContent?.trim() === String(value));
    const deadline = Date.now() + 8000;
    while (!bucket() && Date.now() < deadline) await host.wait(100, signal);
    const button = bucket()?.querySelector(`[data-test-subj^='${negate ? 'minus' : 'plus'}-']`);
    if (!button) throw new Error(`${value} is not among ${field}'s Top values. Try this step again.`);
    await host.pointAt(button, coach, timingScale, signal, negate
      ? `Click the − next to ${value} to filter it out.`
      : `Click the + next to ${value} to filter for it.`, {activate: true});
    await host.settle(400, timingScale, signal);
    return {type: 'filter_added', details: {field, value, negate}, state_after: {}};
  },

  // Turn a filter pill between keeping and leaving out its value (verified 9.5.2: a click on the pill
  // opens its menu, where `negateFilter` reads "Exclude results" on an including pill and "Include
  // results" on an excluding one; the pill keeps its place and reads "NOT …" while it excludes).
  async setFilterInclusion(command, host, coach, timingScale, signal) {
    const {field, value} = command.value || {};
    const include = command.value?.include !== false;
    const result = {type: 'filter_changed', details: {field, value, negate: !include}, state_after: {}};
    let pill = null;
    const deadline = Date.now() + 8000;
    while (!(pill = host.findFilterPill(field, value)) && Date.now() < deadline) await host.wait(100, signal);
    if (!pill) throw new Error(`There is no ${field} filter to change. Try this step again.`);
    const excluding = /(^|\s)filter-negated(\s|$)/.test(pill.getAttribute('data-test-subj') || '');
    if (excluding !== include) {
      await host.pointAt(pill, coach, timingScale, signal, `The filter already ${include ? 'keeps' : 'leaves out'} ${value}, so there's nothing to change here.`, {showClick: false});
      return result;
    }
    await host.pointAt(pill, coach, timingScale, signal, `Click the ${field} pill to open its menu.`, {activate: true, hold: false});
    const option = await waitForSelector("[data-popover-panel] [data-test-subj='negateFilter']", 5000, signal);
    await host.pointAt(option, coach, timingScale, signal, `Choose “${option.textContent.trim() || (include ? 'Include results' : 'Exclude results')}”.`, {activate: true});
    await host.settle(400, timingScale, signal);
    return result;
  },

  // Keep only the records that carry a field (verified 9.5.2: the field popover's header button
  // `discoverFieldListPanelAddExistFilter-<field>`, "Filter for field present", adds "<field>: exists").
  async filterFieldPresent(command, host, coach, timingScale, signal) {
    const field = command.value?.field;
    await this.openFieldPopover(field, host, coach, timingScale, signal, `Open ${field} in the field list.`);
    const button = await waitForSelector(`[data-popover-panel] [data-test-subj='discoverFieldListPanelAddExistFilter-${cssEscape(field)}']`, 8000, signal);
    await host.pointAt(button, coach, timingScale, signal, `Click “Filter for field present”.`, {activate: true});
    await host.settle(400, timingScale, signal);
    return {type: 'filter_added', details: {field, value: 'exists', type: 'exists', negate: false}, state_after: {}};
  },

  // Sort the table by one column from its header's menu (verified 9.5.2: the menu button
  // `dataGridHeaderCellActionButton-<field>` shows on hover, and a date column offers "Sort Old-New"
  // and "Sort New-Old"; numbers read Low-High, text A-Z). The URL's `_a` state then holds the sort.
  async sortColumn(command, host, coach, timingScale, signal) {
    const field = command.value?.field || '@timestamp';
    const direction = command.value?.direction === 'desc' ? 'desc' : 'asc';
    const result = {type: 'sort_changed', details: {field, direction}, state_after: {sort: [[field, direction]]}};
    const escaped = cssEscape(field);
    const header = await waitForSelector(`[data-test-subj='dataGridHeaderCell-${escaped}']`, 20000, signal);
    const current = decodeURIComponent(location.href).match(/sort:!\(!\(([^,]+),(asc|desc)\)/);
    if (current && current[1].replace(/^['"]|['"]$/g, '') === field && current[2] === direction) {
      await host.pointAt(header, coach, timingScale, signal, `The table is already sorted by ${field}, so there's nothing to change here.`, {showClick: false});
      return result;
    }
    const order = direction === 'asc' ? /^Sort (Old-New|Low-High|A-Z)$/i : /^Sort (New-Old|High-Low|Z-A)$/i;
    const option = () => [...document.querySelectorAll('button')].find(node => order.test(node.textContent.trim()) && node.getClientRects().length);
    await host.pointAt(header, coach, timingScale, signal, `Open the ${field} column's menu.`, {hold: false});
    header.querySelector(`[data-test-subj='dataGridHeaderCellActionButton-${escaped}']`)?.click();
    const deadline = Date.now() + 3000;
    while (!option() && Date.now() < deadline) await host.wait(100, signal);
    if (!option()) throw new Error(`The ${field} column menu did not open. Try this step again.`);
    await host.pointAt(option(), coach, timingScale, signal, `Choose “${option().textContent.trim()}”.`, {activate: true});
    return result;
  },

  // The expand toggle on the first result from `service` (verified 9.5.2: grid cells carry their column
  // and row index, and the row's toggle sits beside them). Null when no such row is on the page.
  expandToggleFor(service) {
    const cell = [...document.querySelectorAll("[data-gridcell-column-id='service.name']")].find(node => node.textContent.includes(service));
    const row = cell?.getAttribute('data-gridcell-row-index');
    return row == null ? null : document.querySelector(`[data-gridcell-row-index='${row}'] [data-test-subj='docTableExpandToggleColumn']`);
  },

  // What a step's opening card points at: the field or result row it is about, not the whole field list.
  async anchor(command, host, signal) {
    if (command.type === 'expand_document' && command.value?.service) return this.expandToggleFor(command.value.service);
    if (command.type === 'inspect_field' && command.target === 'kibana.esql_first_result') {
      return host.waitForNaming('kibana.esql_first_result', command.value?.value, signal);
    }
    if (command.type === 'set_filter_inclusion') return host.findFilterPill(command.value?.field, command.value?.value);
    // A step on the results starts by showing them again when they are hidden, so that is the anchor.
    if (['show_field_statistics', 'expand_document', 'sort_column', 'add_column', 'remove_column'].includes(command.type) && hiddenResults()) return hiddenResults();
    if (command.type === 'show_field_statistics') return waitForSelector("[data-test-subj='dscViewModeFieldStatsButton']", 8000, signal);
    // A step on the documents table starts from Field statistics by switching back, so that switch is
    // what the card keeps clear of: the table's own headers and rows aren't on the page yet.
    if (['expand_document', 'sort_column', 'add_column', 'remove_column'].includes(command.type) && this.fieldStatisticsShown()) {
      return waitForSelector("[data-test-subj='dscViewModeDocumentButton']", 8000, signal);
    }
    if (command.type === 'open_surrounding_documents' && host.resolve('kibana.doc_viewer')) {
      return [...document.querySelectorAll("[data-test-subj='docViewerFlyout'] [data-test-subj='docTableRowAction']")]
        .find(node => /surrounding/i.test(node.getAttribute('aria-label') || node.textContent || '')) || null;
    }
    // A step on a field the field list hides (a learner hid the list, typed a search, or kept some field
    // types) starts by bringing it back, so that control is what the card keeps clear of. Waiting for the
    // field instead kept a demonstration's next card off the page for 11 s while the list was hidden.
    if (['filter_top_value', 'filter_field_present', 'open_field_statistics', 'inspect_field', 'add_column', 'remove_column'].includes(command.type) && command.value?.field) {
      const obstacle = fieldListObstacle(command.value.field);
      if (obstacle) return obstacle;
    }
    if (['filter_top_value', 'filter_field_present'].includes(command.type) && command.value?.field) {
      const escaped = cssEscape(command.value.field);
      return waitForSelector([`[data-test-subj='field-${escaped}-showDetails']`, `[data-test-subj='dscFieldListPanelField-${escaped}']`], 8000, signal);
    }
    if (command.type === 'sort_column') return waitForSelector(`[data-test-subj='dataGridHeaderCell-${cssEscape(command.value?.field || '@timestamp')}']`, 8000, signal);
    if (['open_field_statistics', 'inspect_field', 'add_column', 'remove_column'].includes(command.type) && command.value?.field) {
      const escaped = cssEscape(command.value.field);
      return waitForSelector([`[data-test-subj='field-${escaped}-showDetails']`, `[data-test-subj='dscFieldListPanelField-${escaped}']`], 8000, signal);
    }
    return null;
  },

  // A learner can leave Discover's Inspector open (More → Inspect tab) and collapse the results table.
  // A gremlin run did both: the ES|QL demonstration typed its ranking under the Inspector, said "The
  // result table has one row for each route" with no table on screen, and then couldn't find the row
  // to read at any Try again. A step starts with the Inspector closed (verified 9.5.2: the flyout is
  // `inspectorPanel`, closed by its `euiFlyoutCloseButton`), and an ES|QL result step with the table
  // shown (`dscShowTableButton`, as for the documents table in showDocuments).
  async clearView(command, host, coach, timingScale, signal) {
    const inspector = () => [...document.querySelectorAll("[data-test-subj='inspectorPanel']")].find(node => node.getClientRects().length) || null;
    const close = inspector()?.querySelector("[data-test-subj='euiFlyoutCloseButton']");
    if (close) {
      await host.pointAt(close, coach, timingScale, signal, 'Close the Inspector, so the results show.', {activate: true, hold: false});
      const deadline = Date.now() + 3000;
      while (inspector() && Date.now() < deadline) await host.wait(100, signal);
    }
    const resultsStep = command.type === 'enter_esql' || (command.type === 'inspect_field' && command.target === 'kibana.esql_first_result');
    const show = document.querySelector("[data-test-subj='dscShowTableButton']");
    if (resultsStep && show?.getClientRects().length) {
      await host.pointAt(show, coach, timingScale, signal, 'Show the results table.', {activate: true, hold: false});
      await host.wait(500, signal);
    }
  },

  // The run's opening Discover view as `_a` state: the run's data view, with the columns and sort it
  // opened with, no query and no filters. The run's saved search (the `#/view/<id>` of the page the run
  // opened on, kept by kibana-bootstrap as `home`) holds its data view in its references and its columns
  // and sort in its first tab, and the opening page's own `_a` can set the columns. Without a saved
  // search, the Space's data view for the run (titled `lab-<run id>`) is used.
  async openingDataView() {
    let config = null;
    try { config = JSON.parse(sessionStorage.getItem('incident-coach:auto-connect') || 'null'); } catch (_error) { config = null; }
    let home = null;
    try { home = new URL(config?.home || '', location.origin); } catch (_error) { home = null; }
    const [route = '', query = ''] = (home?.hash || '').slice(1).split('?');
    let opening = {};
    try { opening = KibanaRison.parse(new URLSearchParams(query).get('_a') || '()') || {}; } catch (_error) { opening = {}; }
    const space = location.pathname.match(/^\/s\/[^/]+/)?.[0] || '';
    const read = async path => {
      try {
        const response = await fetch(`${space}${path}`, {credentials: 'same-origin'});
        return response.ok ? await response.json() : null;
      } catch (_error) { return null; }
    };
    let dataViewId = null;
    let saved = {};
    const savedSearch = /^\/view\/([^/?]+)/.exec(route)?.[1];
    if (savedSearch) {
      const search = await read(`/api/saved_objects/search/${encodeURIComponent(savedSearch)}`);
      dataViewId = (search?.references || []).find(item => item.type === 'index-pattern')?.id || null;
      const tab = search?.attributes?.tabs?.[0]?.attributes || search?.attributes || {};
      saved = {columns: tab.columns, sort: tab.sort};
    }
    if (!dataViewId) {
      const views = (await read('/api/data_views'))?.data_view || [];
      dataViewId = (views.find(view => view.title === `lab-${config?.runId}`) || (views.length === 1 ? views[0] : null))?.id || null;
    }
    if (!dataViewId) return null;
    const app = {...saved, ...opening, dataSource: {dataViewId, type: 'dataView'}, filters: [], query: {language: 'kuery', query: ''}};
    for (const key of Object.keys(app)) if (app[key] == null) delete app[key];
    return app;
  },

  // The columns a result card names (a `table_row` or `columns` focus) must be in the documents table. A
  // learner can remove one (the field list's "Remove field from table"): a gremlin removed url.path, and the
  // next two cards spoke of the url.path column with nothing on screen to ring. Discover keeps the table's
  // columns in `_a.columns` (verified 9.5.2: removing a field drops it there). Without that list (a page
  // that never named its columns) or in ES|QL, nothing is missing.
  missingColumns(command) {
    const focus = command.evidence_focus || command.walkthrough?.evidence_focus;
    const fields = focus?.kind === 'table_row' ? [focus.field] : focus?.kind === 'columns' ? focus.fields || [] : [];
    if (!fields.length) return [];
    const app = discoverApp();
    if (!app || app.dataSource?.type === 'esql' || !Array.isArray(app.columns) || !app.columns.length) return [];
    return fields.filter(field => field && !app.columns.includes(field));
  },

  // A card whose evidence is in the results (the documents table and its columns, Field statistics, an
  // ES|QL row) needs them on screen. A learner can hide them (Panels visibility): a gremlin did during a
  // demonstration's first step, and two later cards spoke of the message column with nothing to ring.
  // The hit count and the chart stay on screen when the results are hidden (verified 9.5.2).
  resultsNeeded(command, host) {
    const focus = command.evidence_focus || command.walkthrough?.evidence_focus || host?.defaultEvidenceFocus?.(command);
    if (['columns', 'table_row', 'field_cardinality', 'esql_row'].includes(focus?.kind)) return true;
    return focus?.kind === 'registered' && (focus.names || []).some(name => ['kibana.esql_results', 'kibana.esql_first_result', 'kibana.first_result'].includes(name));
  },

  resultDiffers(command, host) {
    return (Boolean(hiddenResults()) && this.resultsNeeded(command, host)) || this.missingColumns(command).length > 0;
  },

  // Put a missing column back where the run opened it, after the nearest column before it that is still
  // in the table (at the end for a column the run didn't open with).
  async restoreResult(command, host, coach, signal) {
    const hidden = this.resultsNeeded(command, host) ? hiddenResults() : null;
    if (hidden) {
      coach?.showTarget?.(null, 'Showing the results table again, so the evidence is visible…');
      // restoreResultView marks the whole repair as the coach's own, so the observer ignores this click.
      hidden.click();
      await waitForSelector(["[data-test-subj='dataVisualizerTableContainer']", "[data-test-subj='docTableExpandToggleColumn']",
        "[data-test-subj='data-cascade']", "[data-test-subj='discoverDocTable']"], 8000, signal)
        .catch(error => { if (error.name === 'AbortError') throw error; });
      await host.wait(300, signal);
    }
    const missing = this.missingColumns(command);
    const current = host.readDiscoverUrlState();
    if (!missing.length || !current) return;
    coach?.showTarget?.(null, `Putting the ${missing.join(' and ')} column back, so the evidence is visible…`);
    const opening = (await this.openingDataView())?.columns || [];
    const columns = [...current.app.columns];
    for (const field of missing) {
      const at = opening.indexOf(field);
      const before = at > 0 ? opening.slice(0, at).reverse().find(name => columns.includes(name)) : null;
      columns.splice(before ? columns.indexOf(before) + 1 : at === 0 ? 0 : columns.length, 0, field);
    }
    host.writeDiscoverUrlState(current, {...current.app, columns}, current.global);
    const shown = () => missing.every(field => document.querySelector(`[data-test-subj='dataGridHeaderCell-${cssEscape(field)}']`));
    const deadline = Date.now() + 5000;
    while (!shown() && Date.now() < deadline) await host.wait(100, signal);
    await host.wait(300, signal);
  },

  // A learner can press "Query in ES|QL" during a step that works in the data view. A gremlin did, in
  // the first step of two Discover packs: Top values and the KQL bar aren't there in ES|QL mode, so every
  // later step failed at each Try again. Take Discover back to the run's opening data view, columns
  // included. Verified 9.5.2: an `_a` that names the data view switches Discover back in place, with no
  // dialog. Pushing the run's own page leaves ES|QL as it is, and "Switch to Classic" asks to discard the
  // query, then opens an ad hoc data view without the run's columns.
  async leaveEsql(host, signal) {
    const app = await this.openingDataView();
    const current = host.readDiscoverUrlState();
    if (!app || !current) throw new Error('Discover could not go back to the data view. Select “Switch to Classic” at the top of Discover, then try this step again.');
    host.writeDiscoverUrlState(current, app, current.global);
    const back = () => !document.querySelector("[data-test-subj='ESQLEditor']") && Boolean(document.querySelector("[data-test-subj='queryInput']"));
    const deadline = Date.now() + 10000;
    while (!back() && Date.now() < deadline) await host.wait(100, signal);
    if (!back()) throw new Error('Discover did not go back to the data view. Select “Switch to Classic” at the top of Discover, then try this step again.');
  },

  // And the other way: a learner can press "Switch to Classic" (then "Discard and switch") during an ES|QL
  // step. A gremlin did while a switch step's result card was up, and the next step waited for the ES|QL
  // editor at every Try again. Run the query the earlier steps left in the editor again. Verified 9.5.2:
  // an `_a` with `dataSource:(type:esql)` and the query switches Discover to ES|QL in place, with no
  // dialog, from the run's saved search and from the ad hoc data view "Switch to Classic" opens. The data
  // view's filters, columns and sort are left behind, as Kibana's own switch leaves them: a sort the
  // learner chose in the data view would reorder the ES|QL rows a later step reads.
  async returnToEsql(host, query, signal) {
    const current = host.readDiscoverUrlState();
    if (!query || !current) throw new Error('Discover could not go back to ES|QL. Select “Query in ES|QL” at the top of Discover, then try this step again.');
    const {sort: _sort, ...app} = current.app || {};
    host.writeDiscoverUrlState(current, {...app, columns: [], dataSource: {type: 'esql'}, filters: [], query: {esql: query}}, current.global);
    const back = () => Boolean(document.querySelector("[data-test-subj='ESQLEditor']")) && !document.querySelector("[data-test-subj='queryInput']");
    const deadline = Date.now() + 10000;
    while (!back() && Date.now() < deadline) await host.wait(100, signal);
    if (!back()) throw new Error('Discover did not go back to ES|QL. Select “Query in ES|QL” at the top of Discover, then try this step again.');
  },

  async perform(command, host, coach, {timingScale = 1, signal} = {}) {
    await this.clearView(command, host, coach, timingScale, signal);
    // A switch to ES|QL can find Discover already in ES|QL mode: the learner switched, or the page reloaded
    // after the coach switched but before the step was confirmed. In a gremlin run the step then waited
    // for a language button ES|QL mode doesn't show, and failed at every Try again. Show the editor.
    if (command.type === 'switch_query_language' && (command.value?.language || 'esql') === 'esql') {
      const editor = document.querySelector("[data-test-subj='ESQLEditor']");
      if (editor) {
        await host.pointAt(editor, coach, timingScale, signal, 'The query editor is already in ES|QL mode, so there’s nothing to switch.', {showClick: false});
        return {type: 'query_language_changed', details: {...(command.value || {}), language: 'esql'}, state_after: command.value || {}};
      }
    }
    if (command.type === 'enter_esql' && document.querySelector("[data-test-subj='ESQLEditor'] .monaco-editor")) {
      const value = typeof command.value === 'string' ? command.value : command.value?.query || '';
      const editor = await waitForSelector("[data-test-subj='ESQLEditor']", 20000, signal);
      // Write the pipeline in the editor and run it, as a learner does. Only if the editor won't take the
      // text is the query applied through Discover's URL state instead.
      await host.pointAt(editor, coach, timingScale, signal, 'Write the ES|QL pipeline here.', {activate: true, hold: false});
      const written = await host.typeIntoMonaco(editor, value, signal);
      const run = written && host.resolve('kibana.query_submit');
      if (run) {
        coach?.clearActionTarget?.();
        await host.pointAt(run, coach, timingScale, signal, 'Run the query.', {activate: true, targetName: 'kibana.query_submit'});
      } else if (!host.runEsql(value)) {
        throw new Error('Discover could not take the ES|QL query. Try this step again.');
      }
      await host.wait(2500, signal);
      // The editor keeps its focus through the URL change, and with it an autocomplete list over the page.
      const typed = document.activeElement;
      if (editor.contains(typed)) typed.blur();
      return {type: 'esql_submitted', details: {query: value, language: 'esql'}, state_after: {query: value, query_language: 'esql'}};
    }
    if (command.type === 'enter_kql' || command.type === 'enter_esql') {
      const value = typeof command.value === 'string' ? command.value : command.value?.query || '';
      const input = await host.waitFor(command.type === 'enter_esql' ? 'kibana.esql_editor' : 'kibana.query_bar', 20000, signal);
      await host.enterQuery(value, coach, timingScale, signal, input);
      return {type: command.type === 'enter_esql' ? 'esql_submitted' : 'query_submitted', details: {query: value, language: command.type === 'enter_esql' ? 'esql' : 'kql'}, state_after: {query: value, query_language: command.type === 'enter_esql' ? 'esql' : 'kql'}};
    }
    // A grouped ES|QL result is read, not opened: each row states its group and its calculated values
    // (verified 9.5.2: a `<id>-row-header` reading "/api/orders/confirm total: 45 failures: 42"), while a
    // field's Top values would only repeat the group names.
    if (command.type === 'inspect_field' && command.target === 'kibana.esql_first_result') {
      const row = await host.waitForNaming('kibana.esql_first_result', command.value?.value, signal, 8000)
        || await host.waitFor('kibana.esql_first_result', 8000, signal);
      await host.pointAt(row, coach, timingScale, signal, 'Read this row’s values together.', {showClick: false});
      return {type: 'field_inspected', details: {...command.value}, state_after: {...command.value}};
    }
    // A column, and the sort, belong to the documents table: from Field statistics, switch back first.
    if (['add_column', 'remove_column', 'sort_column'].includes(command.type)) await this.showDocuments(host, coach, timingScale, signal);
    if (command.type === 'sort_column') return this.sortColumn(command, host, coach, timingScale, signal);
    if (command.type === 'filter_top_value') return this.filterTopValue(command, host, coach, timingScale, signal);
    if (command.type === 'set_filter_inclusion') return this.setFilterInclusion(command, host, coach, timingScale, signal);
    if (command.type === 'filter_field_present') return this.filterFieldPresent(command, host, coach, timingScale, signal);
    if (command.type === 'show_field_statistics') return this.showFieldStatistics(command, host, coach, timingScale, signal);
    if (command.type === 'open_surrounding_documents') return this.openSurroundingDocuments(command, host, coach, timingScale, signal);
    if (command.type === 'expand_document') await this.showDocuments(host, coach, timingScale, signal);
    // Column add/remove drives the verified 9.5.2 field-list toggle `fieldToggle-<field>`
    // (its aria-label flips between "Add field as column" and "Remove field from table").
    // The field name comes from the command; fall back to the registry target otherwise.
    if (command.type === 'add_column' || command.type === 'remove_column') {
      const field = command.value?.field;
      await revealField(host, coach, timingScale, signal, field);
      const toggle = field ? await waitForSelector(`[data-test-subj='fieldToggle-${cssEscape(field)}']`, 20000, signal) : null;
      const target = toggle || await host.waitFor(command.target, 20000, signal);
      const verb = command.type === 'add_column' ? 'Add' : 'Remove';
      // The caption names the move itself; the goal card already gave the reason for it.
      await host.pointAt(target, coach, timingScale, signal, `${verb} the ${field || 'selected'} column from the field list.`, {activate: true});
      const type = command.type === 'add_column' ? 'column_added' : 'column_removed';
      return {type, details: {...(command.value || {})}, state_after: command.value || {}};
    }
    // Opening a specific field's preview popover (its Top values / distribution). The field name
    // comes from the command so the coach can survey http.response.status_code or url.path directly.
    // The verified 9.5.2 trigger is the field row's "Preview" button `field-<field>-showDetails`; its
    // wrapper `dscFieldListPanelField-<field>` is a draggable DIV whose click opens nothing, so we
    // resolve the button first and only fall back to the wrapper's button, then the wrapper itself.
    if ((command.type === 'open_field_statistics' || command.type === 'inspect_field') && command.value?.field) {
      const field = command.value.field;
      const escaped = cssEscape(field);
      await revealField(host, coach, timingScale, signal, field);
      const target = await waitForSelector([
        `[data-test-subj='field-${escaped}-showDetails']`,
        `[data-test-subj='dscFieldListPanelField-${escaped}'] button`,
        `[data-test-subj='dscFieldListPanelField-${escaped}']`,
      ], 20000, signal);
      await host.pointAt(target, coach, timingScale, signal, `Open the ${field} field to read its Top values.`, {activate: true});
      const type = command.type === 'open_field_statistics' ? 'field_statistics_opened' : 'field_inspected';
      return {type, details: {...command.value}, state_after: {...command.value}};
    }
    const focus = command.evidence_focus || command.walkthrough?.evidence_focus;
    const compared = command.type === 'expand_document' && focus?.kind === 'document' ? focus.fields || [] : [];
    // A document that is already open (the learner opened one before asking Show me) is the one to read:
    // its row's toggle would close it again, and the step would wait for a viewer that never opened.
    const alreadyOpen = command.type === 'expand_document' && !command.value?.service && host.resolve('kibana.doc_viewer');
    if (!alreadyOpen) {
      const fallback = await host.waitFor(command.target, 20000, signal);
      const target = (command.type === 'expand_document' && command.value?.service && this.expandToggleFor(command.value.service)) || fallback;
      const activity = command.type !== 'expand_document' ? command.narration || 'Use the highlighted Discover control.'
        : `Expand ${command.value?.service ? `this ${command.value.service} result` : 'the first result'} to read all of its fields${compared.length ? ' in the document panel on the right' : ''}.`;
      await host.pointAt(target, coach, timingScale, signal, activity, {activate: true});
      // Switching to ES|QL runs Discover's first ES|QL search. Its result card waits for that search, or
      // it explains a page that is still loading (seen in a gremlin run over a wider window).
      if (command.type === 'switch_query_language') await host.resultsSettled?.(signal);
    }
    // Report the step only once the document is actually open, so a click that opened nothing is
    // never recorded (and debriefed) as a checked event.
    if (command.type === 'expand_document') {
      await host.waitFor('kibana.doc_viewer', 8000, signal).catch(error => {
        if (error.name === 'AbortError') throw error;
        throw new Error('The document did not open. Try expanding the first result again.');
      });
      // Pin the fields to compare, as a learner would, so they sit side by side at the top.
      if (compared.length) await host.pinFieldsVisibly(compared, coach, timingScale, signal);
    }
    const observations = {
      select_data_view: 'data_view_selected', switch_query_language: 'query_language_changed', edit_filter: 'filter_changed', remove_filter: 'filter_removed', disable_filter: 'filter_disabled',
      add_column: 'column_added', remove_column: 'column_removed', sort_column: 'sort_changed', expand_document: 'document_expanded', inspect_field: 'field_inspected',
      open_field_statistics: 'field_statistics_opened', open_surrounding_documents: 'surrounding_documents_opened'
    };
    const details = {...(command.value || {})};
    if (command.type === 'switch_query_language') details.language ||= 'esql';
    // The fields now pinned in the open document, as the observer reports a learner's pins.
    if (command.type === 'expand_document') details.pinned = KibanaActionObserver.pinnedFields?.() || compared;
    return {type: observations[command.type], details, state_after: command.value || {}};
  }
});
