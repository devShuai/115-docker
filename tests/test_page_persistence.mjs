import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../runtime/downloader/static/app.js', import.meta.url), 'utf8');
function extract(name) {
  const match = source.match(new RegExp('^(?:async )?function ' + name + '\\([^\\n]*\\) \\{[\\s\\S]*?^\\}', 'm'));
  assert.ok(match, 'Missing page function: ' + name);
  return match[0];
}

function makeStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    map,
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

function page({local = {}, session = {}, hash = '', api} = {}) {
  const elements = new Map();
  const localStorage = makeStorage(local);
  const sessionStorage = makeStorage(session);
  const location = {hash};
  const history = {
    replaceState: (_s, _t, url) => {
      if (typeof url === 'string' && url.startsWith('#')) location.hash = url;
    },
  };
  const context = vm.createContext({
    localStorage,
    sessionStorage,
    location,
    history,
    calls: [],
    openedOffline: [],
    browsedDrive: [],
    said: [],
    waitingViews: [],
    cloudViews: [],
    cloudDoneViews: [],
    RUNNING: new Set(['downloading', 'verifying', 'waiting']),
    TABS: ['nas', 'recent', 'cloud', 'cloud-done'],
    AUTO: {'等待云下载完成': '完成后自动下载到 NAS', '已开始下载到 NAS': '已自动下载到 NAS', '云下载失败': '未能自动下载'},
    FAILED_SECONDS: 7 * 86400,
    WAITING_TTL: 24 * 3600 * 1000,
    size: (n) => n + ' B',
    percent: (n) => (n * 100) + '%',
    duration: String,
    $: (id) => {
      if (!elements.has(id)) {
        elements.set(id, {
          id,
          hidden: false,
          disabled: false,
          checked: false,
          textContent: '',
          placeholder: '',
          value: '',
          attrs: new Map(),
          setAttribute(k, v) { this.attrs.set(k, String(v)); },
          getAttribute(k) { return this.attrs.get(k) || null; },
          scrollIntoView() {},
          replaceChildren() {},
        });
      }
      return elements.get(id);
    },
    paint: (node, view) => { node.view = view; },
    sync: (list, items, _key, build, empty) => {
      const built = items.map((item) => {
        const node = {};
        if (build) build(node, item);
        return node.view;
      });
      list.emptyText = items.length ? '' : empty;
      if (list.id === 'waiting-list') context.waitingViews = built;
      if (list.id === 'cloud') context.cloudViews = built;
      if (list.id === 'cloud-done') context.cloudDoneViews = built;
    },
    selectView: (_node, key) => ({on: false, key}),
    say: (text, ok) => context.said.push({text, ok}),
    boost: () => {},
    redraw: () => {},
    renderBulk: () => {},
    setBusy: () => {},
    check: () => {},
    order: () => ({sort: 'name', asc: true}),
    load: async (req) => { await req; return true; },
    kickCloud: () => context.calls.push(['kick-cloud']),
  });
  context.api = api || (async (path, body) => {
    context.calls.push([path, body]);
    return {tasks: [], count: 0};
  });
  vm.runInContext(`
    let tab = 'nas', transfersLoaded = true;
    let transfers = {items: [], live: true, active: 0};
    let cloud = [], cloudCounts = {}, cloudLoaded = false, oldFailures = false;
    const waiting = new Map(), picked = new Set(), pickable = {};
    const older = {failed: {page: 1, tasks: [], end: false}, done: {page: 1, tasks: [], end: false}};
    const cloudSearch = {q: '', state: '', page: 1, count: 0, tasks: [], busy: false, seq: 0, timer: 0};
    const picker = {listing: null, items: [], rows: [], selected: new Set(), busy: false, context: 'browse', offlineHash: ''};
  ` + [
    'saveWaiting', 'loadWaiting', 'updateNasDoneHint', 'cloudRow', 'cloudLists',
    'renderCloud', 'runCloudSearch', 'updateWaiting', 'savePicker', 'openOffline',
    'browseDrive', 'closePicker', 'fetchItems', 'saveTab', 'selectTab', 'restoreSession',
  ].map(extract).join('\n'), context);
  const run = (code) => vm.runInContext(code, context);
  const get = (code) => JSON.parse(run('JSON.stringify(' + code + ')'));
  return {context, elements, localStorage, sessionStorage, location, run, get};
}

test('finished cloud task survives page refresh in #waiting and #picker until downloaded to NAS', async () => {
  const first = page({
    api: async (path) => ({kind: 'drive', cid: '42', path, items: []}),
  });
  first.run(`
    waiting.set('h_pack', {name: 'archive-pack', auto: false, autoSingle: true, since: Date.now(), opened: false, done: false});
    cloud = [{hash: 'h_pack', name: 'archive-pack', state: 'done', ready: true, folder: true, size: 1024}];
    cloudCounts = {done: 12};
    updateWaiting();
  `);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(first.elements.get('waiting').hidden, false, 'finished multi-file task stays visible in #waiting');
  assert.match(first.elements.get('waiting-head').textContent, /云下载已完成/);
  assert.equal(first.context.waitingViews[0].action.label, '选文件下到 NAS');
  assert.equal(JSON.parse(first.sessionStorage.getItem('115-picker')).hash, 'h_pack');

  // Simulate full browser page refresh (F5): fresh VM reading saved localStorage + sessionStorage + location.hash
  const reloadedCalls = [];
  const reloaded = page({
    local: Object.fromEntries(first.localStorage.map),
    session: {'115-tab': 'cloud-done', ...Object.fromEntries(first.sessionStorage.map)},
    hash: '#cloud-done',
    api: async (path, body) => {
      reloadedCalls.push([path, body]);
      return {kind: 'drive', cid: '42', items: []};
    },
  });
  reloaded.run('restoreSession()');
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(reloaded.run('tab'), 'cloud-done', 'active tab survives page refresh');
  assert.equal(reloaded.elements.get('waiting').hidden, false, '#waiting survives page refresh even before first poll');
  assert.equal(reloaded.context.waitingViews[0].action.label, '选文件下到 NAS');
  assert.ok(reloadedCalls.some(([p]) => p.startsWith('api/offline/content?hash=h_pack')),
            'open #picker for the finished offline task is restored automatically after refresh');

  // Starting NAS download clears the task from #waiting and clears saved picker
  reloaded.run("picker.listing = {kind: 'drive'};");
  await reloaded.run("fetchItems([{n: 'item.bin', pc: 'pc1', is_dir: false}], '「item.bin」')");
  assert.equal(reloaded.run('waiting.size'), 0);
  assert.equal(reloaded.localStorage.getItem('115-waiting'), null);
  assert.equal(reloaded.sessionStorage.getItem('115-picker'), null);
  assert.equal(reloaded.run('tab'), 'nas');
});

test('empty NAS queue hints where finished cloud tasks live and cloud search queries done/all lists', async () => {
  const {context, elements, run} = page({
    api: async (path) => {
      context.calls.push([path]);
      return {
        count: 2,
        tasks: [
          {hash: 'h1', name: 'doc-1.zip', state: 'done', ready: true, folder: false, size: 500},
          {hash: 'h2', name: 'folder-2', state: 'done', ready: true, folder: true, size: 900},
        ],
      };
    },
  });
  run('cloudCounts = {done: 45}; renderCloud();');
  assert.equal(elements.get('nas-done-hint').hidden, false);
  assert.match(elements.get('nas-done-hint-text').textContent, /45 个/);
  assert.equal(elements.get('count-cloud-done').textContent, 45);

  run("selectTab('cloud-done');");
  assert.equal(elements.get('nas-done-hint').hidden, true);
  assert.equal(elements.get('cloud-bar').hidden, false);

  await run("runCloudSearch('archive', false)");
  assert.equal(context.calls.at(-1)[0], 'api/offline?state=done&page=1&q=archive');
  assert.equal(elements.get('cloud-q-meta').textContent, '找到 2 个');
  assert.equal(context.cloudDoneViews[0].action.label, '下到 NAS');
  assert.equal(context.cloudDoneViews[1].action.label, '选文件下到 NAS');

  await run("runCloudSearch('', false)");
  assert.equal(elements.get('cloud-q-meta').textContent, '');
});
