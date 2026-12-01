#!/usr/bin/env node
// Records the files Kibana's Discover loads after its start-up scripts, for the launcher to fetch into the
// browser's cache while the learner chooses a scenario (telemetry/index.html, warmKibanaCache). Kibana's
// own /bootstrap.js lists the start-up scripts and the launcher reads that live; the chunks, styles and
// fonts Discover loads once it opens (its data grid, Top values, Add filter, the document viewer, Field
// statistics) appear in no list, so they are recorded here from a real investigation. Re-run it after
// changing the Kibana version:
//
//   node kibana-prefetch.mjs            # writes ../kibana-gateway/kibana-prefetch.json
import {writeFile} from 'node:fs/promises';
import path from 'node:path';
import {api, config, deleteRun, playwright, sleep} from './audit/harness.mjs';

const {chromium} = playwright();
const created = await api('/api/runs', {method: 'POST', body: {scenario: 'http-error-regression', mode: 'guided', scenario_key: `prefetch-${Date.now().toString(36)}`}});
if (created.status !== 202) throw new Error(`could not start a run (${created.status}): ${JSON.stringify(created.body)}`);
const runId = created.body.run.run_id;
let run = null;
for (let attempt = 0; attempt < 160 && run?.state !== 'READY'; attempt += 1) {
  run = (await api(`/api/runs/${runId}`)).body;
  if (run?.state !== 'READY') await sleep(1500);
}
if (run?.state !== 'READY') throw new Error('the run never became ready');

const browser = await chromium.launch();
try {
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  // Every request, not the page's resource timing list (it keeps only 250 entries by default).
  const loaded = new Set();
  page.on('requestfinished', request => loaded.add(new URL(request.url()).pathname));
  // Plain Discover in the run's space: no coach session, so no coach scripts.
  await page.goto(new URL(run.investigation_url, config.kibana).href, {waitUntil: 'domcontentloaded'});
  await page.locator("[data-test-subj='docTableExpandToggleColumn']").first().waitFor({timeout: 90000});
  const tryStep = async step => { try { await step(); await sleep(1200); } catch (_error) { /* a control this build lacks */ } };
  await tryStep(() => page.locator("[data-test-subj='field-url.path-showDetails']").click({timeout: 5000}));
  await tryStep(() => page.keyboard.press('Escape'));
  await tryStep(() => page.locator("[data-test-subj='addFilter']").click({timeout: 5000}));
  await tryStep(() => page.keyboard.press('Escape'));
  await tryStep(() => page.locator("[data-test-subj='dateRangePickerControlButton'], [data-test-subj='superDatePickerToggleQuickMenuButton']").first().click({timeout: 5000}));
  await tryStep(() => page.keyboard.press('Escape'));
  await tryStep(() => page.locator("[data-test-subj='docTableExpandToggleColumn'] button, [data-test-subj='docTableExpandToggleColumn']").first().click({timeout: 5000}));
  await tryStep(() => page.locator("[data-test-subj='euiFlyoutCloseButton']").first().click({timeout: 5000}));
  await tryStep(() => page.locator("[data-test-subj='dscViewModeFieldStatsButton']").click({timeout: 5000}));
  await sleep(3000);
  const bootstrap = await (await fetch(`${config.kibana}/bootstrap.js`)).text();
  const build = bootstrap.match(/\/([0-9a-f]{8,})\/bundles\//)?.[1];
  if (!build) throw new Error('no build prefix in /bootstrap.js');
  // The script lists each plugin's folder as well as its files; only the files are loaded.
  const listed = new Set((bootstrap.match(new RegExp(`/${build}/[^'"\\s]+`, 'g')) || []).filter(item => /\.\w+$/.test(item)));
  const assets = [...loaded].filter(item => item.startsWith(`/${build}/`) && !listed.has(item))
    .map(item => item.slice(build.length + 2))
    .filter(item => !/favicons\//.test(item))
    .sort();
  const kibana = (await (await fetch(`${config.kibana}/app/discover`)).text()).match(/&quot;version&quot;:&quot;([\d.]+)&quot;|"version":"([\d.]+)"/)?.slice(1).find(Boolean) || null;
  const out = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', 'kibana-gateway', 'kibana-prefetch.json');
  await writeFile(out, `${JSON.stringify({kibana, recorded: new Date().toISOString().slice(0, 10), assets}, null, 1)}\n`);
  console.log(`${assets.length} files beyond /bootstrap.js's ${listed.size}, for Kibana ${kibana}: ${out}`);
} finally {
  await browser.close();
  await deleteRun(runId);
}
