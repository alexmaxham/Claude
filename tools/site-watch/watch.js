'use strict';

// Site Watch dashboard, shared by the Samsung Watch and Google Store Watch pages.
// Each page says where its findings are on its <body>:
//   data-branch   the branch the watcher workflow commits the findings to every 6 hours
//   data-base     the site's address, left off the links shown
//   data-main     the site's main section, which gets no tag
// ?data=<url of the findings folder> points it somewhere else (e.g. a local copy).

const SITE = document.body.dataset;
const DATA = new URLSearchParams(location.search).get('data') ||
  `https://raw.githubusercontent.com/alexmaxham/Claude/${SITE.branch}/findings`;
const PAGE_SIZE = 300;
let CACHE_BUST = '';

const TABS = {
  new_pages: { label: 'New pages', noun: 'new page' },
  new_images: { label: 'New images', noun: 'new image' },
  removed_pages: { label: 'Removed pages', noun: 'removed page' },
  changed_pages: { label: 'Updated pages', noun: 'updated page' },
};

const $ = (id) => document.getElementById(id);
const state = { index: null, runs: new Map(), tab: 'new_pages', shown: PAGE_SIZE, items: [] };
const names = () => (state.index && state.index.country_names) || {};
const countryName = (c) => names()[c] || c.toUpperCase();

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else node.setAttribute(k, v);
  }
  for (const kid of kids) if (kid != null) node.append(kid);
  return node;
}

function when(iso) {
  return new Date(iso).toLocaleString(undefined, { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

function ago(iso) {
  const mins = Math.round((Date.now() - new Date(iso)) / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins} min ago`;
  const h = Math.round(mins / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}

function status(text) {
  $('status').hidden = !text;
  $('status').textContent = text || '';
}

async function getJSON(path) {
  const res = await fetch(`${DATA}/${path}${CACHE_BUST}`, { cache: 'no-cache' });
  if (!res.ok) throw new Error(`${res.status} for ${path}`);
  return res.json();
}

async function loadIndex() {
  try {
    state.index = await getJSON('index.json');
  } catch (e) {
    $('updated').textContent = 'No data yet';
    status('No findings yet. The first run builds the baseline; new pages and images show up from the second run, 6 hours later.');
    return false;
  }
  const last = state.index.runs[0];
  $('updated').textContent = last ? `Last checked ${ago(last.finished_at)}` : 'No runs yet';
  const select = $('country');
  (state.index.country_codes || Object.keys(names()))
    .slice().sort((a, b) => countryName(a).localeCompare(countryName(b))).forEach((c) => {
    select.append(el('option', { value: c, text: `${countryName(c)} (${c})` }));
  });
  renderRuns();
  return true;
}

async function loadRuns(count) {
  const wanted = state.index.runs.slice(0, count).filter((r) => !r.baseline);
  const missing = wanted.filter((r) => !state.runs.has(r.file));
  if (missing.length) status(`Loading ${missing.length} run${missing.length > 1 ? 's' : ''}…`);
  await Promise.all(missing.map(async (r) => {
    try { state.runs.set(r.file, await getJSON(r.file)); } catch (e) { state.runs.set(r.file, null); }
  }));
  status('');
  return wanted.map((r) => state.runs.get(r.file)).filter(Boolean);
}

function sectionMatches(item, section) {
  if (!section) return true;
  if (section === 'other') {
    const named = [...$('section').options].map((o) => o.value).filter((v) => v && v !== 'other');
    return !named.includes(item.section);
  }
  return item.section === section;
}

async function refresh() {
  if (!state.index) return;
  const runs = await loadRuns(Number($('period').value));
  const country = $('country').value;
  const section = $('section').value;
  const terms = $('search').value.toLowerCase().split(/\s+/).filter(Boolean);
  const seen = new Set();
  const totals = Object.fromEntries(Object.keys(TABS).map((k) => [k, 0]));
  const items = [];
  for (const run of runs) {
    for (const key of Object.keys(TABS)) {
      for (const item of run[key] || []) {
        if (country && item.country !== country) continue;
        if (key !== 'new_images' && !sectionMatches(item, section)) continue;
        const hay = `${item.url} ${item.page || ''} ${item.caption || ''}`.toLowerCase();
        if (terms.length && !terms.every((t) => hay.includes(t))) continue;
        const id = `${key} ${item.url}`;
        if (seen.has(id)) continue;
        seen.add(id);
        totals[key] += 1;
        if (key === state.tab) items.push({ ...item, when: run.summary.started_at });
      }
    }
  }
  for (const [k, n] of Object.entries(totals)) $(`n-${k}`).textContent = n.toLocaleString();
  state.items = items;
  state.shown = PAGE_SIZE;
  render();
}

function render() {
  const tab = TABS[state.tab];
  const items = state.items;
  $('results-eyebrow').textContent = tab.label;
  $('results-h').textContent = items.length
    ? `${items.length.toLocaleString()} ${tab.noun}${items.length === 1 ? '' : 's'}`
    : `No ${tab.noun}s`;
  const box = $('results');
  box.replaceChildren();
  if (!items.length) {
    box.append(el('p', { class: 'empty', text: 'Nothing for these filters. Try a longer period or all countries.' }));
    $('more').hidden = true;
    return;
  }
  // Group by run, newest first.
  const groups = new Map();
  for (const item of items.slice(0, state.shown)) {
    if (!groups.has(item.when)) groups.set(item.when, []);
    groups.get(item.when).push(item);
  }
  for (const [time, list] of groups) {
    const group = el('div', { class: 'group' }, el('div', { class: 'group-head', text: `${when(time)} · ${list.length}` }));
    group.append(state.tab === 'new_images' ? imageGrid(list) : pageRows(list));
    box.append(group);
  }
  $('more').hidden = state.shown >= items.length;
}

function pageRows(list) {
  const ul = el('ul', { class: 'rows' });
  for (const item of list) {
    const meta = item.returned ? 'back after being removed'
      : item.previous ? `${item.previous.slice(0, 10)} → ${(item.lastmod || '').slice(0, 10)}`
      : item.lastmod ? `dated ${item.lastmod.slice(0, 10)}` : null;
    ul.append(el('li', {},
      el('span', { class: 'tag', title: countryName(item.country), text: item.country }),
      item.section && item.section !== SITE.main ? el('span', { class: 'tag tag-red', text: item.section }) : null,
      el('a', { href: item.url, target: '_blank', rel: 'noopener', text: item.url.replace(SITE.base, '') }),
      meta ? el('span', { class: 'meta', text: meta }) : null));
  }
  return ul;
}

function thumb(url) {
  if (/\.m3u8$/i.test(url)) {
    return el('span', { class: 'tile-note', text: 'Video stream (opens in Safari)' });
  }
  if (/\.(mp4|webm|mov|m4v)$/i.test(url)) {
    return el('video', { src: `${url}#t=0.1`, muted: '', preload: 'metadata', playsinline: '' });
  }
  // Ask the image hosts for a small copy: Samsung's Scene7 takes ?imwidth=, Google's lh3 takes =w,
  // Apple's store image server takes ?wid=.
  const src = url.includes('/is/image/') ? `${url}?imwidth=320`
    : url.includes('googleusercontent.com/') ? `${url}=w320`
    : url.includes('storeimages.cdn-apple.com/') ? `${url}?wid=320&hei=320&fmt=jpeg`
    : url;
  return el('img', { src, alt: '', loading: 'lazy', decoding: 'async' });
}

function imageGrid(list) {
  const grid = el('div', { class: 'grid' });
  for (const item of list) {
    const file = item.url.split('/').pop();
    grid.append(el('div', { class: 'tile' },
      el('a', { class: 'tile-img', href: item.url, target: '_blank', rel: 'noopener' }, thumb(item.url)),
      el('a', { class: 'name', href: item.url, target: '_blank', rel: 'noopener', title: file,
        text: file.length > 48 ? `${file.slice(0, 28)}…` : file }),
      item.caption ? el('span', { class: 'caption', text: item.caption }) : null,
      el('span', { class: 'from' },
        el('span', { class: 'tag', text: item.country }), ' on ',
        el('a', { href: item.page, target: '_blank', rel: 'noopener', text: item.page.replace(SITE.base, '') }))));
  }
  return grid;
}

function renderRuns() {
  const table = $('runs');
  table.replaceChildren(el('tr', {},
    ...['Run', 'Countries', 'Pages in sitemaps', 'Pages opened', 'New pages', 'New images', 'Removed', 'Updated']
      .map((h) => el('th', { text: h }))));
  for (const r of state.index.runs.slice(0, 40)) {
    const c = r.counts;
    const cells = r.baseline
      ? ['baseline', '', '', '']
      : [c.new_pages, c.new_images, c.removed_pages, c.changed_pages].map((n) => n.toLocaleString());
    table.append(el('tr', {},
      el('td', { text: when(r.started_at) }),
      el('td', { text: String(r.countries) }),
      el('td', { text: r.pages_in_sitemaps.toLocaleString() }),
      el('td', { text: r.pages_opened.toLocaleString() }),
      ...cells.map((t) => el('td', { text: t }))));
  }
}

document.querySelectorAll('.stat').forEach((btn) => btn.addEventListener('click', () => {
  state.tab = btn.dataset.tab;
  document.querySelectorAll('.stat').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
  $('section').disabled = state.tab === 'new_images';
  refresh();
}));
['period', 'country', 'section'].forEach((id) => $(id).addEventListener('change', refresh));
let typing;
$('search').addEventListener('input', () => { clearTimeout(typing); typing = setTimeout(refresh, 200); });
$('more').addEventListener('click', () => { state.shown += PAGE_SIZE; render(); });
$('copy').addEventListener('click', async () => {
  const text = state.items.map((i) => i.url).join('\n');
  try {
    await navigator.clipboard.writeText(text);
    $('copy').textContent = `Copied ${state.items.length}`;
  } catch (e) {
    $('copy').textContent = 'Copy failed';
  }
  setTimeout(() => { $('copy').textContent = 'Copy links'; }, 2000);
});

loadIndex().then((ok) => ok && refresh());

// ---------------------------------------------------------------- check now --
// "Check whole site now" starts this watcher's GitHub Actions workflow. Starting one needs a
// GitHub token with Actions write access, saved in this browser (shared by all three watchers);
// without one the button opens the workflow on GitHub, where "Run workflow" does the same.
// Anyone can see whether a check is running: the repository is public.
const REPO = 'alexmaxham/Claude';
const REF = 'claude/gamified-todo-app-wc0pod'; // the repository's default branch
const TOKEN_KEY = 'ah-watch-github-token';
const API = `https://api.github.com/repos/${REPO}/actions/workflows/${SITE.workflow}`;
const WORKFLOW_PAGE = `https://github.com/${REPO}/actions/workflows/${SITE.workflow}`;
const check = { run: null, timer: null, startedAt: 0, lastDone: null };

const token = () => localStorage.getItem(TOKEN_KEY) || '';

async function github(path, options = {}) {
  const headers = { Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28' };
  if (token()) headers.Authorization = `Bearer ${token()}`;
  return fetch(`${API}${path}`, { ...options, headers: { ...headers, ...(options.headers || {}) } });
}

function checkText(...parts) {
  const box = $('check-status');
  box.replaceChildren(...parts.map((p) => (typeof p === 'string' ? document.createTextNode(p) : p)));
  if (token()) {
    const forget = el('button', { type: 'button', class: 'forget', text: 'Forget saved token' });
    forget.addEventListener('click', () => {
      localStorage.removeItem(TOKEN_KEY);
      checkText('Saved token removed from this browser.');
    });
    box.append(' ', forget);
  }
}

const runLink = (run, text) => el('a', { href: run.html_url, target: '_blank', rel: 'noopener', text });

async function latestRun() {
  const res = await github('/runs?per_page=1');
  if (!res.ok) return null;
  const data = await res.json();
  return data.workflow_runs[0] || null;
}

function showRun(run) {
  const busy = run && run.status !== 'completed';
  $('check-btn').disabled = !!busy;
  $('check-btn').textContent = busy ? 'Checking…' : 'Check whole site now';
  if (busy) {
    const how = run.event === 'schedule' ? 'The scheduled check' : 'A check';
    checkText(`${how} started ${ago(run.created_at)} and is still running (it takes ${SITE.duration}). `,
      runLink(run, 'Follow it on GitHub'), '. New findings appear here when it finishes.');
  } else if (run && run.conclusion && run.conclusion !== 'success' && run.conclusion !== 'cancelled') {
    checkText(`The last check, ${ago(run.updated_at)}, failed. `, runLink(run, 'See what went wrong'), '.');
  } else {
    checkText(`Checks run every 6 hours. A full check takes ${SITE.duration}.`);
  }
}

async function pollRun() {
  clearTimeout(check.timer);
  let run = null;
  try { run = await latestRun(); } catch (e) { /* offline or rate limited: try again later */ }
  // Right after starting a check, GitHub may still list the previous run for a few seconds.
  if (run && check.startedAt && new Date(run.created_at) < check.startedAt - 60000
      && Date.now() - check.startedAt < 120000) run = null;
  if (run) {
    const wasBusy = check.run && check.run.status !== 'completed';
    check.run = run;
    showRun(run);
    if (wasBusy && run.status === 'completed' && run.conclusion === 'success') {
      // Fresh results: GitHub's file server caches for a few minutes, so ask for a new copy.
      checkText(`Check finished ${ago(run.updated_at)}. Loading the new findings…`);
      setTimeout(reloadFindings, 20000);
    }
  }
  const busy = !check.run || check.run.status !== 'completed';
  const waiting = Date.now() - check.startedAt < 120000; // the new run can take a moment to appear
  if (busy || waiting) {
    // Without a token GitHub allows 60 requests an hour, so poll gently.
    check.timer = setTimeout(pollRun, token() ? 20000 : 90000);
  }
}

async function reloadFindings() {
  state.runs.clear();
  const select = $('country');
  const chosen = select.value;
  select.replaceChildren(select.options[0]);
  CACHE_BUST = `?t=${Date.now()}`;
  if (await loadIndex()) {
    select.value = chosen;
    refresh();
  }
  showRun(check.run);
}

async function startCheck() {
  const res = await github('/dispatches', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ref: REF }),
  });
  if (res.status === 204) {
    check.startedAt = Date.now();
    check.run = { status: 'queued', created_at: new Date().toISOString(), html_url: WORKFLOW_PAGE, event: 'workflow_dispatch' };
    showRun(check.run);
    setTimeout(pollRun, 5000);
    return null;
  }
  if (res.status === 401) return 'GitHub did not accept that token. It may have expired or been mistyped.';
  if (res.status === 403 || res.status === 404) {
    return 'That token can\'t start checks. Give it access to the alexmaxham/Claude repository with "Actions: Read and write".';
  }
  return `GitHub answered ${res.status}. Try again in a minute, or start the check on GitHub.`;
}

$('check-github').href = WORKFLOW_PAGE;
showRun(null);
$('check-btn').addEventListener('click', async () => {
  if (!token()) {
    $('check-error').hidden = true;
    $('check-dialog').showModal();
    return;
  }
  $('check-btn').disabled = true;
  const problem = await startCheck();
  if (problem) {
    $('check-btn').disabled = false;
    $('check-error').textContent = problem;
    $('check-error').hidden = false;
    $('check-dialog').showModal();
  }
});
$('check-save').addEventListener('click', async () => {
  const value = $('check-token').value.trim();
  if (!value) {
    $('check-error').textContent = 'Paste a token first, or use "Open on GitHub".';
    $('check-error').hidden = false;
    return;
  }
  localStorage.setItem(TOKEN_KEY, value);
  $('check-save').disabled = true;
  const problem = await startCheck();
  $('check-save').disabled = false;
  if (problem) {
    localStorage.removeItem(TOKEN_KEY);
    $('check-error').textContent = problem;
    $('check-error').hidden = false;
    return;
  }
  $('check-token').value = '';
  $('check-dialog').close();
});

pollRun();
