const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const ts = require('typescript');
const resolve = Module._resolveFilename;
Module._resolveFilename = function (name, ...args) {
  return resolve.call(this, name.startsWith('@/') ? path.join(__dirname, '../src', name.slice(2)) : name, ...args);
};
require.extensions['.tsx'] = require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX }
}).outputText, filename);
const memory = new Map();
global.localStorage = { getItem: k => memory.get(k) ?? null, setItem: (k,v) => memory.set(k,v), removeItem: k => memory.delete(k) };
global.window = { location: { pathname: '/pipeline/labeling' } };
const { saveSession } = require('../src/lib/api.ts');

test('unsuccessful body rejects and prevents continuation even if caller never checks status', async () => {
  global.fetch = async () => ({ json: async () => ({ status: 'error', code: 'storage_conflict' }) });
  let navigated = false;
  await assert.rejects(async () => { await saveSession('conflict', { labels: ['keep'] }); navigated = true; });
  assert.equal(navigated, false);
});

test('failure is shared, full draft survives reload and restoration prefers it over remote', async () => {
  global.fetch = async () => ({ json: async () => ({ status: 'error' }) });
  const data = { step: 'train-start', allKw: [{ kw: 'unsaved' }], labels: ['keep'] };
  await assert.rejects(saveSession('draft', data));
  const { useSessionSaveStore, getSessionDraft } = require('../src/lib/sessionSaveState.ts');
  assert.ok(useSessionSaveStore.getState().errors.draft);
  assert.deepEqual(getSessionDraft('draft').data, data);
  let restored;
  global.fetch = async () => { throw Error('must use draft'); };
  const { restoreSessionToStore } = require('../src/lib/sessionPersist.ts');
  await restoreSessionToStore('draft', { setSession: value => { restored = value; } });
  assert.deepEqual(restored.sd, data);
});

test('network and malformed response errors retain draft and distinguish conflict copy', async () => {
  const { useSessionSaveStore } = require('../src/lib/sessionSaveState.ts');
  global.fetch = async () => { throw Error('offline'); };
  await assert.rejects(saveSession('network', { step: 'r1' }));
  assert.notEqual(useSessionSaveStore.getState().errors.network.message, useSessionSaveStore.getState().errors.conflict.message);
  global.fetch = async () => ({ json: async () => { throw Error('invalid JSON'); } });
  await assert.rejects(saveSession('invalid', { step: 'r1' }));
  assert.ok(useSessionSaveStore.getState().errors.invalid);
});

test('queued saves stop after conflict and retain latest full draft; explicit retry clears only that SID', async () => {
  const { useSessionSaveStore, getSessionDraft } = require('../src/lib/sessionSaveState.ts');
  let reply, requests = 0;
  global.fetch = () => { requests++; return new Promise(resolve => { reply = resolve; }); };
  const first = saveSession('queue', { value: 'first' });
  const second = saveSession('queue', { value: 'latest' });
  reply({ json: async () => ({ status: 'error', code: 'storage_conflict' }) });
  await assert.rejects(first);
  await assert.rejects(second);
  assert.equal(requests, 1);
  assert.deepEqual(getSessionDraft('queue').data, { value: 'latest' });
  global.fetch = async () => ({ json: async () => ({ status: 'saved' }) });
  await saveSession('queue', getSessionDraft('queue').data);
  assert.equal(getSessionDraft('queue'), undefined);
  assert.equal(useSessionSaveStore.getState().errors.queue, undefined);
  assert.ok(useSessionSaveStore.getState().errors.conflict);
});

test('an ignored save still publishes failure; quota errors keep memory backup', async () => {
  const { useSessionSaveStore, getSessionDraft } = require('../src/lib/sessionSaveState.ts');
  const setItem = localStorage.setItem;
  localStorage.setItem = () => { throw Error('quota'); };
  global.fetch = async () => { throw Error('offline'); };
  saveSession('ignored', { unsaved: ['important'] });
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(useSessionSaveStore.getState().errors.ignored);
  assert.equal(useSessionSaveStore.getState().durable, false);
  assert.deepEqual(getSessionDraft('ignored').data, { unsaved: ['important'] });
  localStorage.setItem = setItem;
});

test('reload hydrates full failed payload from disk, not only SID and step', () => {
  const { useSessionSaveStore, hydrateSessionDrafts, getSessionDraft } = require('../src/lib/sessionSaveState.ts');
  const saved = getSessionDraft('draft');
  useSessionSaveStore.setState({ drafts: {}, errors: {}, pending: 0 });
  hydrateSessionDrafts();
  assert.deepEqual(getSessionDraft('draft'), JSON.parse(JSON.stringify(saved)));
  assert.ok(useSessionSaveStore.getState().errors.draft);
});


test('shared surface shows conflict and blocks all nested screen/menu controls', () => {
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const Boundary = require('../src/components/SessionSaveBoundary.tsx').default;
  const { useSessionSaveStore } = require('../src/lib/sessionSaveState.ts');
  // Adapt the client hook to SSR using the actual store's failure snapshot.
  // This checks markup/accessibility attributes, not browser interaction.
  const stateModule = require('../src/lib/sessionSaveState.ts');
  stateModule.useSessionSaveStore = () => useSessionSaveStore.getState();
  const html = renderToStaticMarkup(React.createElement(Boundary, null, React.createElement('button', null, 'next')));
  stateModule.useSessionSaveStore = useSessionSaveStore;
  assert.match(html, /role="alert"/);
  assert.match(html, /다른 요청이 먼저 저장/);
  assert.match(html, /현재 입력으로 다시 저장/);
  assert.match(html, /입력 내용 내려받기/);
  assert.match(html, /inert=""[^>]*><button>next/);
});
