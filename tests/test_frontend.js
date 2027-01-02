// Frontend smoke test: loads script.js in a Node VM with mocked Eagle/DOM APIs
// and exercises the v1.2 refactored paths — save dispatcher, rename, preview
// stashing, tag learning, resume filtering.
// Run: node tests/test_frontend.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let passed = 0, failed = 0;
function check(name, cond, extra) {
    if (cond) { passed++; console.log(`  ok: ${name}`); }
    else { failed++; console.log(`  FAIL: ${name}${extra ? ' — ' + extra : ''}`); }
}

// ---- mocks ----------------------------------------------------------------
const storageData = {};
const eagleMock = {
    storage: {
        getItem: async (k) => storageData[k] ?? null,
        setItem: async (k, v) => { storageData[k] = v; },
        getItemSync: (k) => storageData[k] ?? null,
        setItemSync: (k, v) => { storageData[k] = v; },
        removeItemSync: (k) => { delete storageData[k]; },
    },
    item: {
        getSelected: async () => eagleMock._selected || [],
        getAll: async () => [],
        get: async (opts) => {
            if (opts && opts.isUnfiled) return eagleMock._unfiled || [];
            if (opts && opts.id) return { id: opts.id, name: 'mock', tags: [], folders: [] };
            return [];
        },
        getById: async (id) => ({ id, name: 'mock', tags: [], folders: [] }),
    },
    folder: {
        getAll: async () => eagleMock._folders || [],
        create: async (opts) => {
            const f = { id: 'F' + (++eagleMock._fid), name: opts.name, parent: opts.parent || null };
            (eagleMock._folders = eagleMock._folders || []).push(f);
            return f;
        },
        createSubfolder: async (pid, opts) => {
            const f = { id: 'F' + (++eagleMock._fid), name: opts.name, parent: pid };
            (eagleMock._folders = eagleMock._folders || []).push(f);
            return f;
        },
        getById: async (id) => (eagleMock._folders || []).find(f => f.id === id) || null,
    },
    _folders: [],
    _fid: 0,
    _unfiled: [],
    _selected: [],
    window: { setProgress() {}, hide() {} },
    library: { info: async () => ({ path: '/lib' }) },
    onPluginCreate: (fn) => { eagleMock._onCreate = fn; },
    onPluginRun: (fn) => { eagleMock._onRun = fn; },
    onPluginBeforeExit: (fn) => {},
};

function makeEl() {
    const el = {
        style: {},
        children: [],
        dataset: {},
        innerHTML: '',
        textContent: '',
        value: '',
        disabled: false,
        classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
        addEventListener() {},
        appendChild(c) { this.children.push(c); },
        remove() {},
        querySelector: () => makeEl(),
        querySelectorAll: () => [],
    };
    return el;
}

const elements = {};
function el(id) {
    if (!elements[id]) elements[id] = makeEl();
    return elements[id];
}

const documentMock = {
    getElementById: (id) => el(id),
    createElement: () => makeEl(),
    querySelector: () => makeEl(),
    querySelectorAll: () => [],
    body: makeEl(),
    addEventListener() {},
};

// Mutable child_process mock — tests steer execSync/spawn behavior per case.
const cpMock = {
    spawn: () => ({ on() {}, stdout: { on() {} }, stderr: { on() {} }, kill() {}, unref() {} }),
    execSync: () => '',
    exec: () => {},
};

const sandbox = {
    console,
    process: { platform: 'win32', env: {} },
    document: documentMock,
    window: {},
    eagle: eagleMock,
    fetch: async () => ({ ok: false, status: 503, json: async () => ({}) }),
    FormData: class { constructor() { this._d = {}; } append(k, v) { this._d[k] = v; } },
    Blob: class {},
    URL: { createObjectURL: () => 'blob:x', revokeObjectURL() {} },
    setTimeout, clearTimeout, setInterval, clearInterval,
    require: (m) => {
        if (m === 'fs') return { readFileSync: () => Buffer.from(''), existsSync: () => false, writeFileSync() {}, mkdirSync() {} };
        if (m === 'path') return require('path');
        if (m === 'child_process') return cpMock;
        if (m === 'crypto') return { createHash: () => ({ update() { return this; }, digest: () => 'hash' }) };
        throw new Error('unexpected require: ' + m);
    },
    requestAnimationFrame: (fn) => fn(),
    addEventListener() {},
    removeEventListener() {},
    location: { href: '' },
    navigator: { userAgent: 'test' },
};
sandbox.window = sandbox;
vm.createContext(sandbox);

const src = fs.readFileSync(path.join(__dirname, '..', 'eagle_plugin', 'script.js'), 'utf8');
vm.runInContext(src, sandbox, { filename: 'script.js' });

// ---- tests ----------------------------------------------------------------
(async () => {
    console.log('frontend smoke tests');

    // settings defaults present
    check('settings object exists', typeof sandbox.settings === 'object' || typeof vm.runInContext('settings', sandbox) === 'object');
    const settings = vm.runInContext('settings', sandbox);
    check('aestheticScoring default exists', 'aestheticScoring' in settings);
    check('enableRename default exists', 'enableRename' in settings);
    check('enablePreview default exists', 'enablePreview' in settings);
    check('tagLearning default exists', 'tagLearning' in settings);
    check('enableProgressiveEnhancement removed', !('enableProgressiveEnhancement' in settings));

    // sanitizeFileName
    const sanitize = vm.runInContext('sanitizeFileName', sandbox);
    check('sanitize strips illegal chars', sanitize('a/b\\c:d*e?f"g<h>i|j') === 'a b c d e f g h i j');
    check('sanitize strips trailing dots', sanitize('name...') === 'name');
    check('sanitize caps length', sanitize('x'.repeat(200)).length <= 120);
    check('sanitize empty input', sanitize('') === '' && sanitize(null) === '');

    // getBackendOptions shape
    const opts = vm.runInContext('getBackendOptions()', sandbox);
    check('options has aesthetic_scoring', 'aesthetic_scoring' in opts);
    check('options has preferred_tags array', Array.isArray(opts.preferred_tags));
    check('options has max_tags number', typeof opts.max_tags === 'number');

    // tag learning round-trip
    await vm.runInContext('(async () => { await loadTagVocab(); learnTags(["Portrait","Urban","portrait"]); })()', sandbox);
    const preferred = vm.runInContext('getPreferredTags()', sandbox);
    check('learned tags are preferred', preferred.includes('portrait') && preferred.includes('urban'),
        JSON.stringify(preferred));
    check('learning is case-normalized', preferred.filter(t => t === 'portrait').length === 1);

    // applyResultToItem: merge, rating, annotation, opt-in rename
    const applyResultToItem = vm.runInContext('applyResultToItem', sandbox);
    const savedItems = [];
    function fakeItem(name) {
        return {
            name, tags: ['existing'], star: 0, annotation: '',
            save: async function () { savedItems.push({ name: this.name, tags: [...this.tags], star: this.star, annotation: this.annotation }); },
        };
    }

    // rename OFF by default -> name unchanged
    const it1 = fakeItem('IMG_4021');
    await applyResultToItem(it1, {
        tags: ['newtag'], aesthetic: 8, description: 'a moody street scene',
        suggested_name: 'neon-alley-portrait', media_kind: 'image',
    });
    check('tags merged without dupes', it1.tags.includes('existing') && it1.tags.includes('newtag'));
    check('rating set from aesthetic', it1.star >= 1, 'star=' + it1.star);
    check('annotation from description', it1.annotation.includes('moody'));
    check('rename OFF: name unchanged', it1.name === 'IMG_4021');

    // rename ON -> sanitized applied
    vm.runInContext('settings.enableRename = true', sandbox);
    const it2 = fakeItem('DSC_9917');
    await applyResultToItem(it2, {
        tags: [], aesthetic: 0, suggested_name: 'evil/name: with*chars?', media_kind: 'image',
    });
    check('rename ON: applied + sanitized', it2.name !== 'DSC_9917' && !/[\\/:*?]/.test(it2.name), it2.name);
    check('aesthetic 0 -> no star rating forced', it2.star === 0, 'star=' + it2.star);
    vm.runInContext('settings.enableRename = false', sandbox);

    // preview mode: stash instead of save
    vm.runInContext('settings.enablePreview = true; previewItems = []; ', sandbox);
    const it3 = fakeItem('preview_test');
    const savesBefore = savedItems.length;
    const handleResult = vm.runInContext('handleResult', sandbox);
    check('handleResult dispatcher exists', typeof handleResult === 'function');
    await handleResult(it3, { tags: ['p'], aesthetic: 5, media_kind: 'image' });
    check('preview stashes instead of saving', savedItems.length === savesBefore,
        'saves=' + (savedItems.length - savesBefore));
    check('preview stash has entry', vm.runInContext('previewItems.length', sandbox) === 1);
    check('stashed item reference intact',
        vm.runInContext('previewItems[0].item.name', sandbox) === 'preview_test');

    // preview OFF -> writes immediately through the same dispatcher
    vm.runInContext('settings.enablePreview = false; previewItems = []; ', sandbox);
    const it4 = fakeItem('direct_write');
    await handleResult(it4, { tags: ['d'], aesthetic: 6, media_kind: 'image' });
    check('preview OFF: writes immediately', savedItems.length === savesBefore + 1);
    check('preview OFF: nothing stashed', vm.runInContext('previewItems.length', sandbox) === 0);

    // star rating spec: manual ratings preserved, banded mapping
    const it5 = fakeItem('manual_rated');
    it5.star = 4;  // user manually rated
    await applyResultToItem(it5, { tags: [], aesthetic: 9.5, media_kind: 'image' });
    check('manual rating never overwritten by default', it5.star === 4, 'star=' + it5.star);

    vm.runInContext('settings.overwriteRatings = true', sandbox);
    const it6 = fakeItem('overwrite_test');
    it6.star = 4;
    await applyResultToItem(it6, { tags: [], aesthetic: 9.5, media_kind: 'image' });
    check('overwrite opt-in replaces rating', it6.star === 5, 'star=' + it6.star);
    vm.runInContext('settings.overwriteRatings = false', sandbox);

    const a2s = vm.runInContext('aestheticToStars', sandbox);
    check('band mapping: 3.5->1', a2s(3.5) === 1);
    check('band mapping: 5.2->3', a2s(5.2) === 3);
    check('band mapping: 5.79->4', a2s(5.79) === 4);
    check('band mapping: 7.0->5', a2s(7.0) === 5);
    check('band mapping: 0/NaN->0 unrated', a2s(0) === 0);

    // cleanTags prefix stripping still works (regression)
    const cleanTags = vm.runInContext('cleanTags', sandbox);
    const cleaned = cleanTags(['Subject: portrait', 'Color/Tone: vibrant', 'Genre/Lighting: neon glow', 'plain']);
    check('cleanTags strips prefixes', cleaned.every(t => !t.includes(':')), JSON.stringify(cleaned));
    check('simple prefix stripped', cleaned.includes('portrait'), JSON.stringify(cleaned));
    check('slash prefix stripped', cleaned.includes('vibrant'), JSON.stringify(cleaned));
    check('chained prefix stripped', cleaned.includes('neon glow'), JSON.stringify(cleaned));
    const noBare = cleanTags(['Genre/landscape']);
    check('bare category word dropped, value kept',
        noBare.length === 1 && noBare[0] === 'landscape', JSON.stringify(noBare));


    // ---- server lifecycle: PID-recycle-safe orphan kill ----
    const isOurs = vm.runInContext('isOurServerProcess', sandbox);

    cpMock.execSync = () => 'python -m uvicorn backend.localcura:app --host 127.0.0.1 --port 8005';
    check('isOurServerProcess: uvicorn localcura matches', isOurs(1234) === true);

    cpMock.execSync = () => 'python backend/localcura.py --start-server --port 8005';
    check('isOurServerProcess: direct script launch matches', isOurs(1234) === true);

    cpMock.execSync = () => 'python -m uvicorn trading_platform.dashboard.app:app';
    check('isOurServerProcess: foreign uvicorn rejected', isOurs(1234) === false);

    cpMock.execSync = () => { throw new Error('process gone'); };
    check('isOurServerProcess: dead process rejected safely', isOurs(1234) === false);

    // killOrphanPid must NOT kill when verification fails (PID recycled)
    storageData['cosmictagger_server_pid'] = '4567';
    let killed = [];
    cpMock.execSync = (cmd) => {
        if (cmd.includes('Get-CimInstance')) return 'C:\\Windows\\notepad.exe notepad.exe';
        if (cmd.includes('taskkill')) { killed.push(cmd); return ''; }
        return '';
    };
    vm.runInContext('killOrphanPid()', sandbox);
    check('orphan kill skips recycled PID (foreign process)', killed.length === 0, JSON.stringify(killed));
    check('stored PID cleared after recycle detection', storageData['cosmictagger_server_pid'] == null);

    // killOrphanPid DOES kill when the process is verified as ours
    storageData['cosmictagger_server_pid'] = '4568';
    killed = [];
    cpMock.execSync = (cmd) => {
        if (cmd.includes('Get-CimInstance')) return 'python.exe -m uvicorn backend.localcura:app';
        if (cmd.includes('taskkill')) { killed.push(cmd); return ''; }
        return '';
    };
    vm.runInContext('killOrphanPid()', sandbox);
    check('orphan kill proceeds for verified localcura process', killed.length === 1 && killed[0].includes('/T'), JSON.stringify(killed));

    // identity-aware adoption: stale external backend warns once per instance
    const checkServerIdentity = vm.runInContext('checkServerIdentity', sandbox);
    vm.runInContext('serverProcess = null', sandbox);
    const realToast = vm.runInContext('toast', sandbox);
    vm.runInContext('window.__warns = []; toast = (msg, type) => { if (type === "warn") window.__warns.push(msg); }', sandbox);
    checkServerIdentity({ server_version: '1.1.0', instance_id: 'abc', pid: 1 });
    checkServerIdentity({ server_version: '1.1.0', instance_id: 'abc', pid: 1 });
    check('stale backend warns exactly once per instance', vm.runInContext('window.__warns.length', sandbox) === 1);
    checkServerIdentity({ server_version: '1.2.0', instance_id: 'def', pid: 2 });
    check('matching version does not warn', vm.runInContext('window.__warns.length', sandbox) === 1);
    vm.runInContext('toast = undefined', sandbox);

    // ---- auto-file: topic mapper -------------------------------------------
    const deriveTopic = vm.runInContext('deriveTopic', sandbox);
    check('topic: portrait tags', deriveTopic({ tags: ['portrait', 'soft lighting'] }) === 'portrait');
    check('topic: scifi tags', deriveTopic({ tags: ['cyberpunk', 'neon'] }) === 'scifi');
    check('topic: creature from annotation alone',
        deriveTopic({ tags: [], annotation: 'a fierce dragon perched on a rock' }) === 'creature');
    check('topic: texture-asset', deriveTopic({ tags: ['seamless', 'pbr'] }) === 'texture-asset');
    check('topic: landscape', deriveTopic({ tags: ['mountain', 'sunset'] }) === 'landscape');
    check('topic: architecture', deriveTopic({ tags: ['interior', 'building'] }) === 'architecture');
    check('topic: screenshot keyword', deriveTopic({ tags: ['screenshot'] }) === 'screenshot');
    check('topic: no hits → misc', deriveTopic({ tags: ['xyzzy', 'plugh'] }) === 'misc');
    check('topic: empty item → misc', deriveTopic({}) === 'misc');
    check('topic: mp3 ext → audio', deriveTopic({ ext: 'mp3', tags: ['portrait'] }) === 'audio');
    check('topic: mp4 ext → video', deriveTopic({ ext: 'mp4', tags: ['landscape'] }) === 'video');
    check('topic: pdf ext → document', deriveTopic({ ext: 'pdf', tags: [] }) === 'document');
    check('topic: tag hit outweighs annotation mention',
        deriveTopic({ tags: ['portrait'], annotation: 'captured on a mountain' }) === 'portrait');
    check('topic: word-boundary (catalog ≠ cat)',
        deriveTopic({ tags: ['catalog', 'metadata'] }) === 'misc');

    // ---- auto-file: tag noise hygiene --------------------------------------
    const filterTopicTags = vm.runInContext('filterTopicTags', sandbox);
    check('filter: drops src:/lora:/model: prefixes',
        JSON.stringify(filterTopicTags(['src:3D_Assets', 'SRC: x', 'LoRA: y', 'model:z', 'dragon']))
            === '["dragon"]');
    check('filter: drops underscore tags',
        JSON.stringify(filterTopicTags(['double_exposure', 'snake_case_name', 'low-key style']))
            === '["low-key style"]');
    check('filter: drops version/precision/model tokens',
        JSON.stringify(filterTopicTags(['name fp16', 'q int8', 'sdxl base', 'sd15', 'dragon']))
            === '["dragon"]');
    check('filter: drops uppercase tags (foreign/provenance text)',
        JSON.stringify(filterTopicTags(['Fenrisxl', 'Low-Key Lighting Style', 'dragon', 'soft lighting']))
            === '["dragon","soft lighting"]');
    check('filter: all-noise input falls back to unfiltered',
        JSON.stringify(filterTopicTags(['Fenrisxl_v164fp16', 'src:x']))
            === '["Fenrisxl_v164fp16","src:x"]');
    check('filter: keeps clean vocabulary untouched',
        JSON.stringify(filterTopicTags(['portrait', 'soft lighting', 'low-key']))
            === '["portrait","soft lighting","low-key"]');
    check('filter: empty input → empty output',
        JSON.stringify(filterTopicTags([])) === '[]');
    // Bake-off regression: this exact tag set mis-filed as 'landscape' because
    // a LoRA name contained the word 'Landscape'.
    const noisyTags = ['Fenrisxl_v164fp16', 'Darksurrealismai', 'Low-Key Lighting Style',
        'Double_exposure', 'Neonoir', 'With A Cosmic Landscape Double', 'dragon'];
    check('topic: noise-polluted tags do not yield landscape',
        deriveTopic({ tags: noisyTags }) !== 'landscape', deriveTopic({ tags: noisyTags }));
    check('topic: surviving content tag drives the topic',
        deriveTopic({ tags: noisyTags }) === 'creature', deriveTopic({ tags: noisyTags }));

    // ---- auto-file: date skeleton ------------------------------------------
    const itemDateString = vm.runInContext('itemDateString', sandbox);
    const fixedNow = new Date(2025, 5, 15, 12, 0, 0).getTime(); // local noon 2025-06-15
    const fmt = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };
    check('date: importedAt ms → local date',
        itemDateString({ importedAt: new Date(2024, 11, 25, 9, 0, 0).getTime() }, fixedNow) === '2024-12-25');
    check('date: seconds-epoch scaled to ms',
        itemDateString({ importedAt: 1704067200 }, fixedNow) === fmt(1704067200 * 1000));
    check('date: missing timestamps → today',
        itemDateString({}, fixedNow) === '2025-06-15');
    check('date: zero importedAt → today',
        itemDateString({ importedAt: 0 }, fixedNow) === '2025-06-15');
    check('date: modifiedAt as secondary',
        itemDateString({ importedAt: 0, modifiedAt: new Date(2024, 0, 2, 15).getTime() }, fixedNow) === '2024-01-02');

    // ---- auto-file: plan builder -------------------------------------------
    const buildFilingPlan = vm.runInContext('buildFilingPlan', sandbox);
    const plan = buildFilingPlan([
        { id: 'i1', name: 'a', ext: 'png', tags: ['portrait'], importedAt: new Date(2025, 2, 4, 12).getTime() },
        { id: 'i2', name: 'b', ext: 'mp3', tags: [], importedAt: 0 },
        { id: 'i3', name: 'c', ext: 'png', tags: ['xyzzy'], importedAt: 0 },
    ], fixedNow);
    check('plan: path shape images/YYYY-MM-DD/topic',
        plan[0].path === 'images/2025-03-04/portrait', plan[0].path);
    check('plan: parts array',
        JSON.stringify(plan[0].parts) === '["images","2025-03-04","portrait"]');
    check('plan: ext-derived topic + fallback date',
        plan[1].path === 'images/2025-06-15/audio', plan[1].path);
    check('plan: unknown topic → misc',
        plan[2].path === 'images/2025-06-15/misc', plan[2].path);
    check('plan: empty input → empty plan',
        JSON.stringify(buildFilingPlan([])) === '[]');

    // ---- auto-file: folder membership is union-only -------------------------
    const mergeFolderIds = vm.runInContext('mergeFolderIds', sandbox);
    check('mergeFolderIds unions without losing existing',
        JSON.stringify(mergeFolderIds(['a', 'b'], ['b', 'c'])) === '["a","b","c"]');
    check('mergeFolderIds tolerates empty/undefined',
        JSON.stringify(mergeFolderIds(null, ['x'])) === '["x"]'
        && JSON.stringify(mergeFolderIds(['x'], null)) === '["x"]'
        && JSON.stringify(mergeFolderIds(undefined, undefined)) === '[]');

    const indexFolders = vm.runInContext('indexFolders', sandbox);
    const fidx = indexFolders([
        { id: 'r', name: 'Images', parent: null },
        { id: 'd', name: '2025-01-01', parent: 'r' },
        { id: 'p', name: 'Portrait', parent: 'd' },
        { id: 'z', name: 'Elsewhere', parent: null },
    ]);
    check('folder index resolves nested path case-insensitively',
        fidx.byPath['images/2025-01-01/portrait'] === 'p');
    check('folder index maps id → path', fidx.pathOf['p'] === 'images/2025-01-01/portrait');
    check('folder index tolerates dangling parent',
        indexFolders([{ id: 'o', name: 'orphan', parent: 'nope' }]).pathOf['o'] === 'orphan');

    // ---- auto-file: isolated write step ------------------------------------
    const fileItemIntoFolder = vm.runInContext('fileItemIntoFolder', sandbox);
    let savedFolders = null;
    const fItem1 = {
        name: 'x', folders: ['keep1'],
        save: async function () { savedFolders = [...this.folders]; return true; },
    };
    await fileItemIntoFolder(fItem1, 'new1');
    check('filing writes union (existing membership preserved)',
        savedFolders.includes('keep1') && savedFolders.includes('new1'), JSON.stringify(savedFolders));
    const fItem2 = {
        name: 'y',
        save: async function () { savedFolders = this.folders ? [...this.folders] : null; return true; },
    };
    await fileItemIntoFolder(fItem2, 'n');
    check('filing initializes missing folders array',
        JSON.stringify(savedFolders) === '["n"]', JSON.stringify(savedFolders));
    const fItem3 = {
        name: 'z', folders: [],
        save: async function () { return false; },
    };
    let threw = false;
    try { await fileItemIntoFolder(fItem3, 'n'); } catch (e) { threw = true; }
    check('filing surfaces save()=false as an error', threw === true);

    // ---- auto-file: folder path resolution + creation -----------------------
    eagleMock._folders = [{ id: 'F0', name: 'images', parent: null }];
    eagleMock._fid = 1;
    vm.runInContext('autoFileFolderIndex = null', sandbox);
    const ensureFolderPath = vm.runInContext('ensureFolderPath', sandbox);
    const leaf = await ensureFolderPath(['images', '2025-03-04', 'portrait']);
    check('ensureFolderPath returns leaf id under existing root',
        typeof leaf === 'string' && leaf !== 'F0', leaf);
    const dateFolder = eagleMock._folders.find(f => f.name === '2025-03-04');
    const topicFolder = eagleMock._folders.find(f => f.name === 'portrait');
    check('ensureFolderPath nests date under root, topic under date',
        dateFolder && dateFolder.parent === 'F0' && topicFolder && topicFolder.parent === dateFolder.id);
    check('ensureFolderPath is idempotent (reuses, no dupes)',
        await ensureFolderPath(['images', '2025-03-04', 'portrait']) === leaf
        && eagleMock._folders.filter(f => f.name === 'portrait').length === 1);
    const otherLeaf = await ensureFolderPath(['other']);
    check('ensureFolderPath creates missing root level',
        otherLeaf !== 'F0' && eagleMock._folders.some(f => f.name === 'other' && !f.parent));

    // ---- auto-file: collection source ---------------------------------------
    const collectAutoFileItems = vm.runInContext('collectAutoFileItems', sandbox);
    eagleMock._unfiled = [{ id: 'u1', name: 'u', ext: 'png', tags: [], folders: [], save: async () => true }];
    const c1 = await collectAutoFileItems();
    check('collect prefers the documented isUnfiled query',
        c1.source === 'unfiled' && c1.items.length === 1 && c1.items[0].id === 'u1');
    const origGet = eagleMock.item.get;
    eagleMock.item.get = async () => { throw new Error('unsupported option'); };
    eagleMock._selected = [{ id: 's1', folders: [] }];
    const c2 = await collectAutoFileItems();
    check('collect falls back to selection when isUnfiled unsupported',
        c2.source === 'selected' && c2.items.length === 1 && c2.items[0].id === 's1');
    eagleMock.item.get = origGet;

    console.log(`\n${passed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
})().catch(e => { console.error('harness error:', e); process.exit(1); });
