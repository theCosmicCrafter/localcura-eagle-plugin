// Check if Eagle API is available
if (typeof eagle === 'undefined') {
    console.error('Eagle API not available. This plugin must run inside Eagle.');
    document.body.innerHTML = '<div style="padding:20px;color:red">Error: Eagle API not available</div>';
}

const API_URL = "http://127.0.0.1:8005";
// Must match SERVER_VERSION in backend/localcura.py. When an externally
// started server reports a different version, the user is warned instead of
// silently running a stale backend after an update.
const EXPECTED_BACKEND_VERSION = '1.2.0';
const child_process = require('child_process');
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');

// --- Storage shim -------------------------------------------------------
// eagle.storage existed in Eagle 3.x but is absent from the documented
// Eagle 4.x API. Delegate to it when present; otherwise persist to a JSON
// file under eagle.app.userDataPath (the documented location for plugin
// data); otherwise fall back to memory so init can never hard-fail.
const store = (() => {
    const mem = {};
    const es = (typeof eagle !== 'undefined' && eagle.storage) ? eagle.storage : null;

    let resolvedFile = undefined; // undefined=not tried, null=unavailable, string=path
    function resolveFile() {
        if (resolvedFile !== undefined) return resolvedFile;
        resolvedFile = null;
        try {
            const base = eagle.app && eagle.app.userDataPath;
            if (!base) return null;
            const dir = path.join(base, 'cosmictagger');
            fs.mkdirSync(dir, { recursive: true });
            resolvedFile = path.join(dir, 'storage.json');
        } catch (e) { resolvedFile = null; }
        return resolvedFile;
    }
    function readAll() {
        const f = resolveFile();
        if (!f) return { ...mem };
        try {
            if (fs.existsSync(f)) return JSON.parse(fs.readFileSync(f, 'utf8') || '{}');
        } catch (e) {}
        return {};
    }
    function writeAll(obj) {
        const f = resolveFile();
        if (!f) { Object.assign(mem, obj); return; }
        try { fs.writeFileSync(f, JSON.stringify(obj)); } catch (e) {}
    }
    const fileSync = {
        getItemSync: (k) => { const v = readAll()[k]; return v === undefined ? null : v; },
        setItemSync: (k, v) => { const all = readAll(); all[k] = v; writeAll(all); },
        removeItemSync: (k) => { const all = readAll(); delete all[k]; writeAll(all); },
    };
    const impl = es || fileSync;
    return {
        getItemSync: (k) => impl.getItemSync(k),
        setItemSync: (k, v) => impl.setItemSync(k, v),
        removeItemSync: (k) => impl.removeItemSync ? impl.removeItemSync(k) : undefined,
        getItem: async (k) => es && es.getItem ? es.getItem(k) : fileSync.getItemSync(k),
        setItem: async (k, v) => es && es.setItem ? es.setItem(k, v) : fileSync.setItemSync(k, v),
        removeItem: async (k) => es && es.removeItem ? es.removeItem(k) : fileSync.removeItemSync(k),
    };
})();

// Generate or retrieve API auth token
let API_TOKEN = '';
const TOKEN_KEY = 'cosmictagger_api_token';

function getApiToken() {
    try {
        const stored = store.getItemSync ? store.getItemSync(TOKEN_KEY) : null;
        if (stored) return stored;
    } catch (e) {}
    // Generate new token
    const token = crypto.randomBytes(16).toString('hex');
    try {
        store.setItemSync(TOKEN_KEY, token);
    } catch (e) {
        console.warn('Failed to store API token:', e);
    }
    return token;
}

function apiFetch(url, options = {}) {
    options.headers = options.headers || {};
    if (API_TOKEN) {
        options.headers['X-API-Key'] = API_TOKEN;
    }
    return fetch(url, options);
}

// Dynamic path detection
let PROJECT_ROOT = "";
let PLUGIN_PATH = "";
let VENV_PYTHON = "";

function detectProjectRoot() {
    // Eagle plugin path points to eagle_plugin/ folder; project root is its parent.
    // The documented source is the onPluginCreate callback param (PLUGIN_PATH);
    // eagle.plugin is undocumented but kept as a secondary fallback.
    const candidates = [];
    if (PLUGIN_PATH) candidates.push(PLUGIN_PATH);
    try {
        if (eagle.plugin && eagle.plugin.path) candidates.push(eagle.plugin.path);
    } catch (e) {}
    for (const pluginPath of candidates) {
        try {
            const root = path.dirname(pluginPath);
            if (fs.existsSync(path.join(root, "backend", "localcura.py"))) {
                return root;
            }
        } catch (e) {}
    }
    // Fallback: use current working directory if it looks right
    const cwd = process.cwd();
    if (fs.existsSync(path.join(cwd, "backend", "localcura.py"))) {
        return cwd;
    }
    return "";
}

function detectPythonPath(projectRoot) {
    const platform = process.platform;
    // Try venv first
    if (platform === 'win32') {
        const venvPy = path.join(projectRoot, 'venv', 'Scripts', 'python.exe');
        if (fs.existsSync(venvPy)) return venvPy;
    } else {
        const venvPy = path.join(projectRoot, 'venv', 'bin', 'python');
        if (fs.existsSync(venvPy)) return venvPy;
    }
    // Try system Python from PATH
    const candidates = platform === 'win32'
        ? ['python.exe', 'python3.exe', 'py']
        : ['python3', 'python'];
    for (const py of candidates) {
        try {
            child_process.execSync(`${py} --version`, { stdio: 'ignore' });
            return py;
        } catch {
            continue;
        }
    }
    return 'python';
}

let availableModels = [];

async function fetchModels() {
    try {
        const res = await apiFetch(`${API_URL}/models`);
        if (!res.ok) return;
        const data = await res.json();
        availableModels = data.models || [];
        if (data.recommended && !settings.selectedModel) {
            settings.selectedModel = data.recommended;
        }
    } catch (e) {
        console.warn('Failed to fetch models:', e);
    }
}

function ensurePaths() {
    if (!PROJECT_ROOT) {
        PROJECT_ROOT = detectProjectRoot();
    }
    if (!VENV_PYTHON) {
        VENV_PYTHON = detectPythonPath(PROJECT_ROOT);
    }
    // Persist for next session
    if (PROJECT_ROOT) {
        settings.projectRoot = PROJECT_ROOT;
    }
    if (VENV_PYTHON) {
        settings.pythonPath = VENV_PYTHON;
    }
}

// State
let isProcessing = false;
let backendOnline = false;
let serverState = 'stopped'; // stopped, starting, running
let abortController = null;
let processedCount = 0;
let totalItems = 0;
let serverProcess = null;
let healthFailureCount = 0; // consecutive failed /health checks
const PID_KEY = 'cosmictagger_server_pid';

function storePid(pid) {
    try {
        if (store.setItemSync) {
            store.setItemSync(PID_KEY, String(pid));
        }
    } catch (e) {}
}

function getStoredPid() {
    try {
        if (store.getItemSync) {
            return parseInt(store.getItemSync(PID_KEY), 10);
        }
    } catch (e) {}
    return null;
}

function clearStoredPid() {
    try {
        if (store.removeItemSync) {
            store.removeItemSync(PID_KEY);
        }
    } catch (e) {}
}

// Verify the process at a PID is actually our backend before killing it.
// Windows recycles PIDs aggressively — killing by stored PID alone can hit an
// unrelated process that reused the number after our server exited.
function isOurServerProcess(pid) {
    try {
        let cmdline = '';
        if (process.platform === 'win32') {
            cmdline = child_process.execSync(
                `powershell -NoProfile -Command "(Get-CimInstance Win32_Process -Filter 'ProcessId = ${pid}').CommandLine"`,
                { encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] }
            );
        } else if (process.platform === 'linux') {
            try {
                cmdline = fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').replace(/\0/g, ' ');
            } catch (e) {
                cmdline = child_process.execSync(`ps -p ${pid} -o command=`, { encoding: 'utf8', timeout: 5000 });
            }
        } else {
            cmdline = child_process.execSync(`ps -p ${pid} -o command=`, { encoding: 'utf8', timeout: 5000 });
        }
        return /localcura/i.test(cmdline || '');
    } catch (e) {
        return false;
    }
}

function killOrphanPid() {
    const pid = getStoredPid();
    if (!pid || pid === serverProcess?.pid) return;
    if (!isOurServerProcess(pid)) {
        // Either already dead, or the PID was recycled by an unrelated
        // process — never kill in that case.
        if (getStoredPid()) console.log(`Stored server PID ${pid} is not a localcura backend (dead or recycled) — not killing`);
        clearStoredPid();
        return;
    }
    try {
        if (process.platform === 'win32') {
            child_process.execSync(`taskkill /F /PID ${pid} /T`, { stdio: 'ignore' });
        } else {
            process.kill(pid, 'SIGKILL');
        }
        console.log(`Killed orphan server process ${pid}`);
    } catch (e) {
        // Process already dead
    }
    clearStoredPid();
}

// Memory management: track object URLs for cleanup
const objectURLs = new Set();

// Persistence key for Eagle storage
const PERSISTENCE_KEY = 'cosmictagger_state';
const SETTINGS_KEY = 'cosmictagger_settings';

// Default settings
const DEFAULT_SETTINGS = {
    chunkSize: 5,
    chunkDelayMs: 5000,
    itemDelayMs: 500,
    maxRetries: 2,
    retryDelayMs: 2000,
    enableAdaptiveChunking: true,
    enableCompression: true,
    enableSimilarityGrouping: true,
    similarityThreshold: 8,  // Hamming distance for grouping
    enableResume: true,
    autoStartServer: true,
    projectRoot: '',
    pythonPath: '',
    extractMetadata: true,
    extractColors: true,
    maxTags: 30,
    verifyTags: true,
    selectedModel: '',
    enableRename: false,
    enablePreview: false,
    aestheticScoring: true,
    overwriteRatings: false,
    tagLearning: true,
};

// Load settings from Eagle storage
let settings = { ...DEFAULT_SETTINGS };

async function loadSettings() {
    try {
        const stored = await store.getItem(SETTINGS_KEY);
        if (stored) {
            settings = { ...DEFAULT_SETTINGS, ...JSON.parse(stored) };
            console.log('Settings loaded:', settings);
        }
    } catch (e) {
        console.warn('Failed to load settings:', e);
    }
}

async function saveSettings() {
    try {
        await store.setItem(SETTINGS_KEY, JSON.stringify(settings));
    } catch (e) {
        console.warn('Failed to save settings:', e);
    }
}

// Adaptive chunking state
let responseTimeHistory = [];
let adaptiveChunkSize = settings.chunkSize;

function updateAdaptiveChunking(responseTimeMs) {
    if (!settings.enableAdaptiveChunking) return;
    
    responseTimeHistory.push(responseTimeMs);
    // Keep last 5 response times
    if (responseTimeHistory.length > 5) {
        responseTimeHistory.shift();
    }
    
    const avgResponseTime = responseTimeHistory.reduce((a, b) => a + b, 0) / responseTimeHistory.length;
    
    // Adjust chunk size based on average response time
    if (avgResponseTime < 3000) {
        adaptiveChunkSize = Math.min(10, settings.chunkSize + 2);
    } else if (avgResponseTime > 8000) {
        adaptiveChunkSize = Math.max(2, settings.chunkSize - 1);
    } else {
        adaptiveChunkSize = settings.chunkSize;
    }
    
    log(`Adaptive chunking: avg ${avgResponseTime.toFixed(0)}ms → chunk size ${adaptiveChunkSize}`, 'info', { toast: false });
}

// Get current chunk configuration (adaptive or fixed)
function getChunkConfig() {
    return {
        size: settings.enableAdaptiveChunking ? adaptiveChunkSize : settings.chunkSize,
        delay: settings.chunkDelayMs,
        itemDelay: settings.itemDelayMs,
        maxRetries: settings.maxRetries,
        retryDelay: settings.retryDelayMs,
    };
}

// Chunked Processing Configuration (now dynamic)
const CHUNK_SIZE = () => getChunkConfig().size;
const CHUNK_DELAY_MS = () => getChunkConfig().delay;
const ITEM_DELAY_MS = () => getChunkConfig().itemDelay;
const MAX_RETRIES = () => getChunkConfig().maxRetries;
const RETRY_DELAY_MS = () => getChunkConfig().retryDelay;

// Elements
const statusBadge = document.getElementById('statusBadge');
const statusText = document.getElementById('statusText');
const selCountEl = document.getElementById('selCount');
const processedCountEl = document.getElementById('processedCount');
const startBtn = document.getElementById('startBtn');
const stopBtn = document.getElementById('stopBtn');
const autoFileBtn = document.getElementById('autoFileBtn');
const serverToggle = document.getElementById('serverToggle');
const queueSection = document.getElementById('queueSection');
const queueGrid = document.getElementById('queueGrid');
const queueProgress = document.getElementById('queueProgress');
const closeBtn = document.getElementById('closeBtn');
const toastContainer = document.getElementById('toast-container');
const activityDot = document.getElementById('activityDot');
const lastActivity = document.getElementById('lastActivity');

// Tag cleaning stopwords (mirror of backend SUBJECT_STOPWORDS)
const TAG_STOPWORDS = new Set([
    'a', 'an', 'the', 'and', 'or', 'of', 'to', 'in', 'on', 'for', 'from', 'with', 'by', 'at', 'as',
    'um', 'uh', 'etc', 'etc.',
    'subject', 'subjects', 'context',
    'image', 'photo', 'picture', 'screenshot', 'render', 'rendering', 'file', 'media', 'asset',
    'audio', 'sound', 'waveform', 'clip',
    'scene', 'view', 'shot', 'angle',
    'background', 'foreground', 'atmosphere',
]);

function cleanTags(tags) {
    if (!Array.isArray(tags)) return [];

    const out = [];
    for (const raw of tags) {
        if (!raw) continue;
        let text = String(raw).trim();
        if (!text) continue;

        // Strip category prefixes (including slash-containing ones like "Color/Tone:"
        // and chained combos like "Genre/Lighting:") before splitting
        const CAT = '(?:Subject|Genre|Lighting|Color\\/Tone|Time\\/Season|Similar Artist|Cinematography|Production|Mood|Instrumentation|Structure|Topic|Tone|Intent|Entity|subjects|genre|lighting|color_and_tone|time_or_season)';
        const prefixRegex = new RegExp(`^${CAT}(?:\\s*\\/\\s*${CAT})*\\s*[:\\-]\\s*`, 'i');
        const bareCategoryRegex = new RegExp(`^${CAT}$`, 'i');
        text = text.replace(prefixRegex, '').trim();
        if (!text) continue;

        // Split simple comma/semicolon/slash lists
        let parts = text.split(/[;,/]/).map(p => p.trim()).filter(Boolean);
        if (parts.length === 0) parts = [text];

        for (const part of parts) {
            // Strip any nested prefix patterns on split parts
            let cleaned = part.replace(prefixRegex, '').trim();
            if (!cleaned) continue;
            const lower = cleaned.toLowerCase();
            if (TAG_STOPWORDS.has(lower)) continue;
            // A bare category word ("Genre", "Subject") is never a useful tag
            if (bareCategoryRegex.test(cleaned)) continue;
            if (lower.length <= 2 && lower !== '3d' && lower !== 'ai') continue;
            if (!out.includes(cleaned)) out.push(cleaned);
        }
    }

    return out;
}

// Toast System
function toast(msg, type = 'info', duration = 4000) {
    const el = document.createElement('div');
    el.className = `toast ${type}`;

    // Icons based on type
    let icon = '';
    if (type === 'success') icon = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';
    else if (type === 'error') icon = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>';
    else if (type === 'loading') icon = '<div class="spinner-sm" style="border-color: var(--text-muted); border-top-color: transparent;"></div>';
    else icon = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>';

    el.innerHTML = `<div class="toast-icon">${icon}</div><div>${msg}</div>`;

    toastContainer.appendChild(el);

    // Update status bar
    lastActivity.textContent = msg;
    activityDot.classList.add('active');
    setTimeout(() => activityDot.classList.remove('active'), 2000);

    setTimeout(() => {
        el.classList.add('fade-out');
        el.addEventListener('transitionend', () => el.remove());
    }, duration);
}

// Logger Adapter
function log(msg, type = 'info', options = {}) {
    const { toast: forceToast } = options;

    // Update Status Bar Text
    lastActivity.textContent = msg;

    // Update Status Bar Color State
    const bar = document.getElementById('statusBar');
    if (!bar) return;
    bar.className = 'status-bar'; // reset

    if (type === 'success') {
        bar.classList.add('online');
    } else if (type === 'error') {
        bar.classList.add('error');
    } else if (type === 'loading' || type === 'processing') {
        bar.classList.add('processing');
    } else {
        bar.classList.add('init');
    }

    // Only toast for major events, not every little log
    const defaultShouldToast = (type === 'success' || type === 'error' || type === 'warn');
    const shouldToast = typeof forceToast === 'boolean' ? forceToast : defaultShouldToast;

    if (shouldToast) {
        toast(msg, type);
    }
}

// Server Management
function toggleServer() {
    if (serverProcess || backendOnline) {
        stopServer();
    } else {
        startServer();
    }
}

async function startServer() {
    if (serverProcess) return;

    // Ensure we know where the backend lives
    if (!PROJECT_ROOT || !VENV_PYTHON) {
        ensurePaths();
    }
    if (!PROJECT_ROOT) {
        toast("Cannot locate backend. Please set project root in settings.", "error");
        return;
    }

    serverState = 'starting';
    updateUIState();
    toast("Starting CosmicTagger Server...", "loading", 6000);

    serverToggle.textContent = "Starting...";
    serverToggle.disabled = true;

    try {
        // Get current library path
        let libPath = "";
        try {
            // Eagle API to get library info
            // Not all versions support eagle.library.path directly, try info()
            if (eagle.library.path) {
                libPath = eagle.library.path;
            } else {
                const info = await eagle.library.info();
                libPath = info.path;
            }
        } catch (e) {
            console.warn("Could not detect library path:", e);
        }

        const args = ["-m", "uvicorn", "backend.localcura:app", "--host", "127.0.0.1", "--port", "8005"];

        const env = { ...process.env };
        if (libPath) {
            env.EAGLE_LIBRARY_PATH = libPath;
        }
        if (API_TOKEN) {
            env.COSMICTAGGER_API_KEY = API_TOKEN;
        }
        serverProcess = child_process.spawn(VENV_PYTHON, args, {
            cwd: PROJECT_ROOT,
            env: env,
            detached: false
        });

        serverProcess.stdout.on('data', (data) => { });

        if (serverProcess.pid) {
            storePid(serverProcess.pid);
        }

        serverProcess.stderr.on('data', (data) => {
            const msg = data.toString();
            if (msg.includes("Application startup complete")) {
                toast("Server Ready & Models Loaded", "success");
                checkBackend();
            }
        });

        serverProcess.on('close', async (code) => {
            if (serverState !== 'stopped') {
                if (serverState === 'starting') {
                    // Died during startup — the usual cause is the port already
                    // being bound. Check whether something healthy answers:
                    // another localcura instance (stale or externally started)
                    // or nothing at all (foreign process squatting the port).
                    let diagnosis = '';
                    try {
                        const probe = await apiFetch(`${API_URL}/health`, { signal: AbortSignal.timeout(2000) });
                        if (probe.ok) {
                            diagnosis = ' Another server instance is already running on port 8005 — using that one.';
                        }
                    } catch (e) {
                        diagnosis = ' Port 8005 may be in use by another application, or the backend crashed during startup — check the console.';
                    }
                    toast(`Server failed to start (code ${code}).${diagnosis}`, 'error', 8000);
                } else {
                    toast(`Server process exited (code ${code})`, 'warn');
                }
            }
            serverProcess = null;
            serverState = 'stopped';
            serverToggle.textContent = "Start Server";
            serverToggle.disabled = false;
            serverToggle.classList.remove("running");
            checkBackend();
        });

    } catch (e) {
        toast(`Failed to spawn: ${e.message}`, "error");
        serverState = 'stopped';
        serverToggle.textContent = "Start Server";
        serverToggle.disabled = false;
    }
}

function stopServer() {
    if (serverProcess) {
        toast("Stopping server...", "info");
        try {
            if (process.platform === 'win32') {
                child_process.execSync(`taskkill /F /PID ${serverProcess.pid} /T`, { stdio: 'ignore' });
            } else {
                serverProcess.kill('SIGKILL');
            }
        } catch (e) {
            serverProcess.kill();
        }
        serverProcess = null;
    }
    clearStoredPid();
    serverState = 'stopped';
    serverToggle.textContent = "Start Server";
    serverToggle.classList.remove("running");
    backendOnline = false;
    setStatus(false);
}

// Status Updates
function setStatus(online) {
    backendOnline = online;

    if (online) {
        const wasOffline = serverState !== 'running';
        serverState = 'running';
        statusBadge.classList.add('online');
        statusText.textContent = "Online";
        if (wasOffline && availableModels.length === 0) {
            fetchModels();
        }

        if (!serverProcess) {
            serverToggle.textContent = "Server Running (External)";
            serverToggle.classList.add("running");
        } else {
            serverToggle.textContent = "Stop Server";
            serverToggle.classList.add("running");
            serverToggle.disabled = false;
        }
    } else {
        statusBadge.classList.remove('online');

        if (serverState === 'starting') {
            statusText.textContent = "Initializing...";
            // Keep spinning or waiting
        } else {
            statusText.textContent = "Offline";
            if (!serverProcess) {
                serverToggle.textContent = "Start Server";
                serverToggle.classList.remove("running");
            }
        }
    }
    updateUIState();
}

function updateUIState() {
    if (!backendOnline) {
        startBtn.disabled = true;
        // Don't return, update counts anyway
    } else {
        startBtn.disabled = isProcessing || selCountEl.textContent === '0';
    }

    // Auto-file needs no backend — only eagle.folder + eagle.item.get — but
    // never runs alongside an active batch (it reuses the same queue UI and
    // the isProcessing flag to drive the Stop button).
    const folderApiReady = !!(
        typeof eagle !== 'undefined'
        && eagle.folder && eagle.folder.getAll
        && eagle.item && eagle.item.get
    );
    if (autoFileBtn) {
        autoFileBtn.disabled = isProcessing || isFiling || !folderApiReady;
    }

    eagle.item.getSelected().then(items => {
        selCountEl.textContent = items.length;
        if (backendOnline) {
            startBtn.disabled = isProcessing || items.length === 0;
        }

        if (isProcessing) {
            stopBtn.style.display = 'flex';
            startBtn.style.display = 'none';
        } else {
            stopBtn.style.display = 'none';
            startBtn.style.display = 'flex';
        }
    });
}

// Backend Health Check
async function checkBackend() {
    try {
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), 5000);
        const res = await apiFetch(`${API_URL}/health`, { signal: controller.signal });
        clearTimeout(timeoutId);

        if (res.ok) {
            healthFailureCount = 0;
            let identity = null;
            try { identity = await res.clone().json(); } catch (e) {}
            if (!backendOnline) {
                setStatus(true);
                log("Backend connected", "success", { toast: false });
            }
            checkServerIdentity(identity);
        } else if (backendOnline) {
            healthFailureCount += 1;
            if (healthFailureCount >= 3) {
                setStatus(false);
                log("Backend error", "error", { toast: false });
            }
        }
    } catch (e) {
        if (backendOnline) {
            healthFailureCount += 1;
            if (healthFailureCount >= 3) {
                setStatus(false);
                log("Backend disconnected", "error", { toast: false });
            }
        }
    }
}

// Track which stale servers we already warned about so the 2s health poll
// doesn't spam toasts.
const warnedServerInstances = new Set();

function checkServerIdentity(identity) {
    if (!identity || typeof identity !== 'object') return;
    // A server we spawned ourselves in this session is by definition running
    // the current code — only externally-adopted servers can be stale.
    if (serverProcess) return;
    const version = identity.server_version;
    const instance = identity.instance_id || 'unknown';
    if (version && version !== EXPECTED_BACKEND_VERSION && !warnedServerInstances.has(instance)) {
        warnedServerInstances.add(instance);
        toast(`Running backend is v${version} but this plugin expects v${EXPECTED_BACKEND_VERSION}. Restart the server to pick up updates.`, 'warn', 8000);
        console.warn(`Stale backend adopted: version=${version} expected=${EXPECTED_BACKEND_VERSION} pid=${identity.pid} instance=${instance}`);
    }
}

// Show the empty-state guidance only when the queue has no items.
function syncQueueEmpty() {
    const empty = document.getElementById('queueEmpty');
    if (empty) empty.style.display = queueGrid.children.length === 0 ? 'flex' : 'none';
}

function createQueueItem(item) {
    const div = document.createElement('div');
    div.className = 'queue-item pending';
    div.id = `q-${item.id}`;
    div.dataset.itemId = item.id;

    let content = '<div class="file-icon">📄</div>';

    // Check if it's an image we can display
    const ext = item.ext.toLowerCase();
    if (['jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp', 'svg'].includes(ext)) {
        // Use object URL for memory management instead of direct file path
        try {
            const fs = require('fs');
            const fileBuffer = fs.readFileSync(item.filePath);
            const blob = new Blob([fileBuffer], { type: `image/${ext === 'jpg' ? 'jpeg' : ext}` });
            const objectURL = URL.createObjectURL(blob);
            objectURLs.add(objectURL);
            div.dataset.objectUrl = objectURL;
            content = `<img src="${objectURL}" class="queue-thumb" onerror="this.style.display='none'">`;
        } catch (e) {
            console.warn(`Failed to create object URL for ${item.name}:`, e);
            content = '<div class="file-icon">🖼️</div>';
        }
    } else if (['mp4', 'mov', 'webm', 'avi', 'mkv', 'flv', 'wmv', 'm4v'].includes(ext)) {
        content = '<div class="file-icon">🎬</div>';
    } else if (['mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a'].includes(ext)) {
        content = '<div class="file-icon">🎵</div>';
    }

    div.innerHTML = `
        ${content}
        <div class="status-dot-overlay"></div>
        <div class="error-overlay" id="err-${item.id}"></div>
    `;

    queueGrid.appendChild(div);
    return div;
}

// Cleanup object URLs to prevent memory leaks
function cleanupQueueMemory() {
    objectURLs.forEach(url => {
        URL.revokeObjectURL(url);
    });
    objectURLs.clear();
}

function updateQueueItem(id, status, errorMsg = null) {
    const el = document.getElementById(`q-${id}`);
    if (!el) return;

    el.className = `queue-item ${status}`; // pending, processing, success, error

    if (errorMsg) {
        const errEl = document.getElementById(`err-${id}`);
        if (errEl) errEl.textContent = errorMsg;
    }
}

// Utility: Delay promise
function delay(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

function getBackendOptions() {
    return {
        model: settings.selectedModel || '',
        extract_metadata: Boolean(settings.extractMetadata),
        extract_colors: Boolean(settings.extractColors),
        verify_tags: Boolean(settings.verifyTags),
        max_tags: Number(settings.maxTags) || 30,
        enable_compression: Boolean(settings.enableCompression),
        aesthetic_scoring: Boolean(settings.aestheticScoring),
        preferred_tags: settings.tagLearning ? getPreferredTags() : [],
    };
}

function extractAnnotation(result) {
    if (!result) return '';
    return (
        result.description ||
        result.analysis?.description ||
        result.analysis?.synopsis ||
        result.analysis?.summary ||
        ''
    );
}

// ---- Tag vocabulary learning ----------------------------------------------
// Frequency map of tags actually written to the library; the top ones are
// sent to the backend as preferred vocabulary so the model reuses the
// library's own terms instead of inventing near-duplicates.
const VOCAB_KEY = 'cosmictagger_tag_vocab';
let tagVocab = {};

async function loadTagVocab() {
    try {
        const stored = await store.getItem(VOCAB_KEY);
        if (stored) tagVocab = JSON.parse(stored) || {};
    } catch (e) {
        console.warn('Failed to load tag vocabulary:', e);
    }
}

function learnTags(tags) {
    if (!settings.tagLearning || !Array.isArray(tags) || tags.length === 0) return;
    let changed = false;
    for (const t of tags) {
        const key = String(t).toLowerCase().trim();
        if (!key || key.length < 2) continue;
        tagVocab[key] = (tagVocab[key] || 0) + 1;
        changed = true;
    }
    if (changed) {
        // Cap the map so storage doesn't grow unbounded
        const entries = Object.entries(tagVocab);
        if (entries.length > 500) {
            entries.sort((a, b) => b[1] - a[1]);
            tagVocab = Object.fromEntries(entries.slice(0, 500));
        }
        store.setItem(VOCAB_KEY, JSON.stringify(tagVocab)).catch(() => {});
    }
}

function getPreferredTags(limit = 50) {
    return Object.entries(tagVocab)
        .sort((a, b) => b[1] - a[1])
        .slice(0, limit)
        .map(([tag]) => tag);
}

function sanitizeFileName(name) {
    if (!name) return '';
    let clean = String(name)
        .replace(/[<>:"/\\|?*\x00-\x1f]/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    // Strip trailing dots/spaces (invalid on Windows) and cap length
    clean = clean.replace(/[. ]+$/, '');
    return clean.slice(0, 120).trim();
}

// Consolidated writer: merges tags, sets rating/annotation, optional rename.
// Returns the final tag list written to the item.
// Banded mapping from the LAION-scale aesthetic score to Eagle's 1-5 stars.
// Real photos cluster around 5.0-5.8 on this predictor; equal-width bands
// across the meaningful range keep the full star scale in use. 0 means
// unrated in Eagle, so a scored item always lands on 1-5.
function aestheticToStars(score) {
    if (!(score > 0)) return 0;
    if (score < 4.0) return 1;
    if (score < 4.8) return 2;
    if (score < 5.6) return 3;
    if (score < 6.4) return 4;
    return 5;
}

async function applyResultToItem(item, result) {
    const rawNewTags = result.tags || [];
    const cleanExisting = cleanTags(item.tags || []);
    const cleanNew = cleanTags(rawNewTags);
    const finalTags = [...new Set([...cleanExisting, ...cleanNew])];

    // Rating: map the measured aesthetic score to Eagle stars (int 0-5).
    // Two spec constraints drive this:
    //  - a manually assigned rating is user data: never overwrite it unless
    //    the overwrite setting is explicitly enabled
    //  - the LAION predictor output is compressed (real photos cluster
    //    ~4.5-6.5), so a naive score/2 mapping squeezes every photo into
    //    2-3 stars and wastes Eagle's 1-5 range. Banded mapping instead.
    const kind = result.media_kind || result.type;
    const existingStars = typeof item.star === 'number' ? item.star : 0;
    const alreadyRated = existingStars > 0;
    let rating = existingStars;
    if (
        kind !== 'audio'
        && typeof result.aesthetic === 'number'
        && result.aesthetic > 0
        && (!alreadyRated || settings.overwriteRatings)
    ) {
        rating = aestheticToStars(result.aesthetic);
    }

    item.tags = finalTags;
    if (rating > 0 && rating !== existingStars) {
        item.star = rating;
    }
    const annotation = extractAnnotation(result);
    if (annotation) {
        item.annotation = annotation;
    }

    // Opt-in rename: the LLM's suggested_name finally gets applied
    if (settings.enableRename && result.suggested_name) {
        const renamed = sanitizeFileName(result.suggested_name);
        if (renamed && renamed.toLowerCase() !== String(item.name).toLowerCase()) {
            item.name = renamed;
        }
    }

    await item.save();
    learnTags(finalTags);
    return finalTags;
}

// Preview-aware dispatcher: stash for review or write immediately.
let previewItems = [];  // { item, result, editedTags }

async function handleResult(item, result) {
    if (settings.enablePreview) {
        previewItems.push({ item, result, editedTags: null });
    } else {
        await applyResultToItem(item, result);
    }
}

// Process a single item with retry logic and response time tracking
async function processSingleItem(item, abortController, attempt = 1) {
    console.log(`[Single] Processing item: ${item.name} (attempt ${attempt})`);
    const startTime = Date.now();
    let result = null;
    
    try {
        // Update UI to Processing
        updateQueueItem(item.id, 'processing');
        lastActivity.textContent = `Analyzing: ${item.name}`;
        activityDot.classList.add('active');

        // 1. Get File Path
        let filePath = item.filePath;
        if (!filePath) {
            throw new Error("No file path found");
        }

        // 2. Read File (Node API)
        const fs = require('fs');
        const fileBuffer = fs.readFileSync(filePath);
        const blob = new Blob([fileBuffer]);

        // 3. Upload
        const formData = new FormData();
        formData.append('file', blob, item.name + "." + item.ext);
        formData.append('options', JSON.stringify(getBackendOptions()));

        const res = await apiFetch(`${API_URL}/process`, {
            method: 'POST',
            body: formData,
            signal: abortController.signal
        });

        if (!res.ok) throw new Error(`HTTP ${res.status}`);

        result = await res.json();

        if (!result || result.status === 'skipped') {
            updateQueueItem(item.id, 'pending');
            return { success: false, skipped: true };
        }

        // 4. Update Eagle (or stash for preview review)
        await handleResult(item, result);

        // Show results panel
        showResultPanel(item, result);
        
        // Success State
        updateQueueItem(item.id, 'success');
        
        // Track response time for adaptive chunking
        const responseTime = Date.now() - startTime;
        updateAdaptiveChunking(responseTime);
        
        console.log(`[Single] Success for ${item.name}, tags:`, result.tags?.slice(0, 10));
        return { success: true, responseTime, result };

    } catch (e) {
        if (e.name === 'AbortError') throw e;

        // Check if this is a retryable error (from backend or network)
        const isRetryable = (
            result?.retryable === true ||
            (e.message && (
                e.message.includes('503') ||
                e.message.includes('504') ||
                e.message.includes('timeout') ||
                e.message.includes('fetch') ||
                e.message.includes('network')
            ))
        );

        const maxRetries = MAX_RETRIES();
        const retryDelay = RETRY_DELAY_MS();
        
        if (isRetryable && attempt <= maxRetries) {
            log(`Retrying ${item.name} (attempt ${attempt}/${maxRetries})...`, 'warn', { toast: false });
            await delay(retryDelay * attempt); // Exponential backoff
            return processSingleItem(item, abortController, attempt + 1);
        }

        console.error(`[Single] Error for ${item.name}:`, e.message);
        updateQueueItem(item.id, 'error', e.message);
        return { success: false, error: e.message };
    } finally {
        processedCount++;
        processedCountEl.textContent = processedCount;
        queueProgress.textContent = `${processedCount}/${totalItems}`;
        
        // Update Eagle native progress bar
        try {
            const progress = totalItems > 0 ? processedCount / totalItems : 0;
            eagle.window.setProgress(progress);
        } catch (e) {}
        
        activityDot.classList.remove('active');
    }
}

// Send a batch of items to the backend via file paths (server-side batch)
async function processBatchChunk(items, abortController) {
    const paths = items.map(item => item.filePath).filter(Boolean);
    if (paths.length === 0) {
        return { success: false, error: "No file paths available" };
    }

    try {
        const res = await apiFetch(`${API_URL}/process/batch/paths`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ paths, options: getBackendOptions() }),
            signal: abortController.signal
        });

        if (!res.ok) throw new Error(`HTTP ${res.status}`);

        const data = await res.json();
        const backendResults = data.results || [];
        console.log(`[Batch] Backend returned ${backendResults.length} results for ${items.length} items`);

        // Apply results back to Eagle items
        for (let i = 0; i < items.length; i++) {
            const item = items[i];
            const result = backendResults[i] || {};
            const startTime = Date.now();

            if (result.error) {
                console.warn(`[Batch] Item ${i} (${item.name}) error:`, result.error);
                updateQueueItem(item.id, 'error', result.error);
                processedCount++;
                processedCountEl.textContent = processedCount;
                queueProgress.textContent = `${processedCount}/${totalItems}`;
                continue;
            }

            try {
                console.log(`[Batch] Item ${i} (${item.name}) tags:`, (result.tags || []).slice(0, 10));
                await handleResult(item, result);
                updateQueueItem(item.id, 'success');
            } catch (saveErr) {
                console.error(`[Batch] Item ${i} save error:`, saveErr);
                updateQueueItem(item.id, 'error', saveErr.message);
            }

            processedCount++;
            processedCountEl.textContent = processedCount;
            queueProgress.textContent = `${processedCount}/${totalItems}`;
            
            // Update Eagle native progress bar
            try {
                const progress = totalItems > 0 ? processedCount / totalItems : 0;
                eagle.window.setProgress(progress);
            } catch (e) {}

            // Track response time for adaptive chunking (use per-item approximation)
            const responseTime = Date.now() - startTime + 500;
            updateAdaptiveChunking(responseTime);

            // Small delay between items to keep UI responsive
            if (i < items.length - 1) {
                await delay(ITEM_DELAY_MS());
            }
        }

        // Build return results preserving backend metadata, palette, and aesthetic score.
        // Tags are the merged set (existing + new) computed here rather than read back
        // from the item, so propagation is correct in preview mode too (nothing saved yet).
        const propagationResults = [];
        for (let i = 0; i < items.length; i++) {
            const item = items[i];
            const backendRes = backendResults[i] || {};
            const mergedTags = [...new Set([
                ...cleanTags(item.tags || []),
                ...cleanTags(backendRes.tags || []),
            ])];
            propagationResults.push({
                ...backendRes,
                id: item.id,
                tags: mergedTags,
            });
        }
        return { success: true, results: propagationResults };

    } catch (e) {
        if (e.name === 'AbortError') throw e;
        // Fallback to individual processing
        log(`Batch path processing failed: ${e.message}. Falling back to individual uploads.`, 'warn', { toast: false });
        for (const item of items) {
            if (abortController.signal.aborted) break;
            await processSingleItem(item, abortController);
        }
        return { success: false, error: e.message };
    }
}

// Similarity grouping: detect duplicates before processing
async function groupSimilarItems(items) {
    if (!settings.enableSimilarityGrouping) return { representatives: items, skipMap: {} };
    
    // Filter to image items only
    const imageItems = items.filter(item => {
        const ext = (item.ext || '').toLowerCase();
        return ['jpg','jpeg','png','webp','bmp','tiff','gif','avif','heic'].includes(ext);
    });
    
    if (imageItems.length < 2) return { representatives: items, skipMap: {} };
    
    try {
        // Server-side grouping by paths: backend reads files directly — no
        // upload of image bytes, no 50-image cap. Indices in the response
        // align with withPaths (items lacking a path are excluded upfront).
        const withPaths = imageItems.filter(item => !!item.filePath);
        if (withPaths.length < 2) return { representatives: items, skipMap: {} };
        const paths = withPaths.map(item => item.filePath);

        const res = await apiFetch(`${API_URL}/similarity/group/paths`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ paths, threshold: settings.similarityThreshold })
        });

        if (!res.ok) return { representatives: items, skipMap: {} };

        const data = await res.json();
        const groups = data.groups || [];
        if (groups.length === 0) return { representatives: items, skipMap: {} };

        // Build skip map: representative id -> list of duplicate ids
        const skipMap = {};
        const representatives = [];
        const used = new Set();

        for (const group of groups) {
            const indices = group.indices || [];
            if (indices.length < 2) continue;
            const repIdx = indices[0];
            const repItem = withPaths[repIdx];
            if (!repItem) continue;
            representatives.push(repItem);
            used.add(repItem.id);
            skipMap[repItem.id] = indices.slice(1).map(idx => {
                const dup = withPaths[idx];
                if (dup) {
                    used.add(dup.id);
                    return dup.id;
                }
                return null;
            }).filter(Boolean);
        }

        // Add non-grouped items as their own representatives
        for (const item of imageItems) {
            if (!used.has(item.id)) {
                representatives.push(item);
            }
        }

        // Add non-image items back
        const nonImageItems = items.filter(item => !imageItems.includes(item));
        representatives.push(...nonImageItems);

        toast(`Grouped ${groups.length} similarity sets, skipping ${Object.values(skipMap).flat().length} duplicates`, 'info');
        return { representatives, skipMap };

    } catch (e) {
        console.warn('Similarity grouping failed:', e);
        return { representatives: items, skipMap: {} };
    }
}

// Apply tags from representative to its duplicates
async function propagateTags(repItem, dupIds, resultsMap) {
    const result = resultsMap[repItem.id];
    if (!result) return;
    
    for (const dupId of dupIds) {
        try {
            const dupItem = await eagle.item.get({ id: dupId });
            if (!dupItem) continue;

            // Copy the representative's tags as the duplicate's new tags;
            // applyResultToItem merges them with the duplicate's existing ones.
            const dupResult = { ...result, suggested_name: null };  // never rename duplicates
            await handleResult(dupItem, dupResult);
            updateQueueItem(dupId, 'success');
            processedCount++;
            processedCountEl.textContent = processedCount;
            queueProgress.textContent = `${processedCount}/${totalItems}`;
        } catch (e) {
            console.warn(`Failed to propagate tags to ${dupId}:`, e);
        }
    }
}

// Process Logic with Chunking
async function processImages() {
    if (isProcessing) return;

    let items = await eagle.item.getSelected();
    console.log('[Process] Selected items:', items.length, items.map(i => i.name));
    if (items.length === 0) return;

    // Resume: skip items already processed in a previous interrupted batch.
    // Skip-by-ID is stable across sessions, unlike count-based tracking.
    const processedIds = [];
    if (settings.enableResume) {
        const state = await loadBatchState();
        if (state && Array.isArray(state.processedIds) && state.processedIds.length) {
            const done = new Set(state.processedIds);
            const remaining = items.filter(i => !done.has(i.id));
            const skipped = items.length - remaining.length;
            if (skipped > 0 && remaining.length > 0) {
                items = remaining;
                processedIds.push(...state.processedIds);
                toast(`Resuming batch: skipping ${skipped} already-processed item${skipped === 1 ? '' : 's'}`, 'info');
            } else if (skipped > 0 && remaining.length === 0) {
                // Everything selected was already processed — treat as a fresh run
                await clearBatchState();
                toast('These items were all processed in the previous batch — starting fresh', 'info');
            }
        }
    }

    isProcessing = true;
    abortController = new AbortController();
    processedCount = 0;
    totalItems = items.length;

    // Reset adaptive chunking for new batch
    responseTimeHistory = [];
    adaptiveChunkSize = settings.chunkSize;

    updateUIState();

    // Setup Queue UI
    queueSection.style.display = 'flex';
    queueGrid.innerHTML = '';
    queueProgress.textContent = `0/${totalItems}`;
    processedCountEl.textContent = "0";

    // Populate Queue with Pending items
    const allItems = items;
    allItems.forEach(item => createQueueItem(item));
    syncQueueEmpty();

    // Group visually similar images so duplicates receive propagated tags
    let workItems = allItems;
    let skipMap = {};
    if (backendOnline && settings.enableSimilarityGrouping) {
        const grouped = await groupSimilarItems(allItems);
        workItems = grouped.representatives || allItems;
        skipMap = grouped.skipMap || {};
    }

    // Save batch state for resume capability
    if (settings.enableResume) {
        saveBatchState(allItems, processedIds);
    }

    const resultsMap = {}; // repId -> result, for propagation
    toast(`Starting batch analysis for ${workItems.length} items (adaptive chunking)...`, "info");

    let aborted = false;
    try {
    // Process in chunks — dynamic sizing so adaptive chunking actually adapts:
    // the slice window is re-read after every chunk.
    let cursor = 0;
    let chunkIndex = 0;
    while (cursor < workItems.length) {
        if (abortController.signal.aborted) {
            aborted = true;
            toast("Batch processing stopped by user.", "warn");
            break;
        }

        // Get fresh config (adaptive chunking may have changed it)
        const currentChunkSize = CHUNK_SIZE();
        const itemDelay = ITEM_DELAY_MS();
        const chunkDelay = CHUNK_DELAY_MS();

        const chunk = workItems.slice(cursor, cursor + currentChunkSize);
        chunkIndex++;

        console.log(`[Chunk] Processing chunk ${chunkIndex}, items:`, chunk.map(i => i.name));
        log(`Processing chunk ${chunkIndex} (${chunk.length} items, chunk size: ${currentChunkSize})...`, 'info', { toast: false });

        // Use server-side batch processing for file paths (much faster)
        const allHavePaths = chunk.every(item => !!item.filePath);
        console.log(`[Chunk] allHavePaths:`, allHavePaths, 'backendOnline:', backendOnline);
        if (allHavePaths && backendOnline) {
            try {
                const batchResult = await processBatchChunk(chunk, abortController);
                // Save progress for resume
                if (settings.enableResume && batchResult.success) {
                    chunk.forEach(item => processedIds.push(item.id));
                    saveBatchState(allItems, processedIds);
                }
                // Store results for duplicate propagation (map by item id)
                if (batchResult.success && batchResult.results) {
                    for (let j = 0; j < chunk.length; j++) {
                        const item = chunk[j];
                        const result = batchResult.results[j];
                        if (result && !result.error) {
                            resultsMap[item.id] = result;
                            showResultPanel(item, result);
                        }
                    }
                }
            } catch (e) {
                if (e.name === 'AbortError') break;
                log(`Batch chunk failed: ${e.message}`, 'error', { toast: true });
            }
        } else {
            // Fallback: individual file upload (original behavior)
            for (let i = 0; i < chunk.length; i++) {
                if (abortController.signal.aborted) {
                    break;
                }

                const result = await processSingleItem(chunk[i], abortController);
                if (result.success && result.result) {
                    resultsMap[chunk[i].id] = result.result;
                }

                // Save progress for resume
                if (settings.enableResume && result.success) {
                    processedIds.push(chunk[i].id);
                    saveBatchState(allItems, processedIds);
                }

                // Small delay between items within a chunk (except the last one)
                if (i < chunk.length - 1) {
                    await delay(itemDelay);
                }
            }
        }

        cursor += chunk.length;

        // Delay between chunks (except after the last chunk)
        if (cursor < workItems.length && !abortController.signal.aborted) {
            log(`Chunk ${chunkIndex} complete. Pausing before next chunk...`, 'info', { toast: false });
            await delay(chunkDelay);
        }
    }
    } finally {
        await finishProcessing(allItems, skipMap, resultsMap, aborted);
    }
}

async function finishProcessing(allItems, skipMap, resultsMap, aborted = false) {
    console.log('[Finish] Batch complete. skipMap:', skipMap ? Object.keys(skipMap).length : 0, 'resultsMap:', resultsMap ? Object.keys(resultsMap).length : 0);
    
    // Propagate tags from representatives to duplicates
    if (!aborted && skipMap && Object.keys(skipMap).length > 0 && resultsMap) {
        for (const [repId, dupIds] of Object.entries(skipMap)) {
            try {
                const repItem = allItems.find(i => i.id === repId);
                if (repItem) await propagateTags(repItem, dupIds, resultsMap);
            } catch (e) {
                console.warn('Propagation failed:', e);
            }
        }
    }

    if (!aborted && settings.enableResume) {
        await clearBatchState();
    }

    isProcessing = false;
    abortController = null;
    lastActivity.textContent = aborted ? "Batch Stopped" : "Batch Complete";
    updateUIState();

    // Preview mode: hand the stashed results to the review panel instead of
    // having written anything to Eagle yet.
    if (previewItems.length > 0) {
        const skippedNote = aborted ? ' (batch was stopped — review covers completed items only)' : '';
        toast(`${previewItems.length} item${previewItems.length === 1 ? '' : 's'} ready for review${skippedNote}`, 'info');
        showPreviewPanel();
    }

    // Clean up memory (object URLs)
    cleanupQueueMemory();

    // Tags saved via item.save() — no full reload needed
}

// ---- Preview-before-save review panel --------------------------------------

function showPreviewPanel() {
    // Remove any existing panel
    const existing = document.getElementById('previewPanel');
    if (existing) existing.remove();

    const panel = document.createElement('div');
    panel.id = 'previewPanel';
    panel.style.cssText = `
        position: fixed; top: 60px; left: 10px; right: 10px; bottom: 60px;
        background: var(--bg-card); border: 1px solid var(--border-subtle);
        border-radius: var(--radius-lg); z-index: 950;
        display: flex; flex-direction: column;
        box-shadow: 0 8px 40px rgba(0,0,0,0.6); overflow: hidden;
    `;

    const rows = previewItems.map((entry, idx) => {
        const { item, result } = entry;
        const tags = (result.tags || []).join(', ');
        const aesthetic = typeof result.aesthetic === 'number' && result.aesthetic > 0
            ? ` · ${'★'.repeat(aestheticToStars(result.aesthetic))}` : '';
        const name = (item.name || 'item').replace(/</g, '&lt;');
        return `
            <div class="preview-row" data-idx="${idx}" style="border-bottom:1px solid var(--border-subtle);padding:8px 12px;">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <strong style="font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${name}</strong>
                    <span style="color:var(--primary);font-size:11px;white-space:nowrap;">${(result.tags || []).length} tags${aesthetic}</span>
                </div>
                <input type="text" class="preview-tags" data-idx="${idx}" value="${tags.replace(/"/g, '&quot;')}"
                       style="width:100%;margin-top:4px;background:var(--bg-app);color:var(--text-main);border:1px solid var(--border-subtle);border-radius:4px;padding:4px 6px;font-size:11px;">
                <div style="display:flex;gap:6px;margin-top:4px;">
                    <button class="preview-apply" data-idx="${idx}" style="flex:1;background:var(--primary);color:white;border:none;border-radius:4px;padding:3px;font-size:11px;cursor:pointer;">Apply</button>
                    <button class="preview-skip" data-idx="${idx}" style="flex:1;background:var(--bg-hover);color:var(--text-muted);border:none;border-radius:4px;padding:3px;font-size:11px;cursor:pointer;">Skip</button>
                </div>
            </div>
        `;
    }).join('');

    panel.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:12px;border-bottom:1px solid var(--border-subtle);">
            <h3 style="margin:0;font-size:15px;">Review Tags (${previewItems.length})</h3>
            <button id="previewClose" class="icon-btn" title="Close">×</button>
        </div>
        <div style="flex:1;overflow-y:auto;" id="previewRows">${rows}</div>
        <div style="display:flex;gap:8px;padding:12px;border-top:1px solid var(--border-subtle);">
            <button id="previewApplyAll" style="flex:1;background:var(--primary);color:white;border:none;border-radius:6px;padding:8px;font-weight:600;cursor:pointer;">Apply All</button>
            <button id="previewDiscard" style="flex:1;background:var(--bg-hover);color:var(--danger);border:none;border-radius:6px;padding:8px;cursor:pointer;">Discard All</button>
        </div>
    `;
    document.body.appendChild(panel);

    // Capture edited tags as the user types
    panel.querySelectorAll('.preview-tags').forEach(input => {
        input.addEventListener('input', () => {
            const idx = parseInt(input.dataset.idx, 10);
            if (previewItems[idx]) previewItems[idx].editedTags = input.value;
        });
    });

    const applyOne = async (idx) => {
        const entry = previewItems[idx];
        if (!entry) return;
        // Parse edited tags back into a list if the user changed them
        if (typeof entry.editedTags === 'string') {
            const edited = entry.editedTags.split(/[,;]/).map(t => t.trim()).filter(Boolean);
            entry.result = { ...entry.result, tags: edited };
        }
        try {
            await applyResultToItem(entry.item, entry.result);
            previewItems[idx] = null;
            const row = panel.querySelector(`.preview-row[data-idx="${idx}"]`);
            if (row) {
                row.style.opacity = '0.4';
                row.querySelectorAll('button,input').forEach(el => el.disabled = true);
            }
        } catch (e) {
            toast(`Failed to apply: ${e.message}`, 'error');
        }
    };

    panel.querySelectorAll('.preview-apply').forEach(btn => {
        btn.addEventListener('click', () => applyOne(parseInt(btn.dataset.idx, 10)));
    });
    panel.querySelectorAll('.preview-skip').forEach(btn => {
        btn.addEventListener('click', () => {
            const idx = parseInt(btn.dataset.idx, 10);
            previewItems[idx] = null;
            const row = panel.querySelector(`.preview-row[data-idx="${idx}"]`);
            if (row) {
                row.style.opacity = '0.4';
                row.querySelectorAll('button,input').forEach(el => el.disabled = true);
            }
        });
    });

    document.getElementById('previewApplyAll').addEventListener('click', async () => {
        for (let idx = 0; idx < previewItems.length; idx++) {
            if (previewItems[idx]) await applyOne(idx);
        }
        toast('All reviewed tags applied', 'success');
        previewItems = [];
        panel.remove();
    });
    document.getElementById('previewDiscard').addEventListener('click', () => {
        previewItems = [];
        panel.remove();
        toast('Reviewed results discarded — nothing written', 'info');
    });
    document.getElementById('previewClose').addEventListener('click', () => {
        // Closing with entries left keeps them pending; they re-open on next batch end.
        // For simplicity, closing discards nothing but hides the panel.
        panel.remove();
    });
}

// Persistence functions for resume capability
async function saveBatchState(items, processedIds) {
    try {
        const state = {
            items: items.map(item => ({ id: item.id, name: item.name, filePath: item.filePath, ext: item.ext })),
            processedIds: processedIds || [],
            timestamp: Date.now(),
            totalItems: items.length
        };
        await store.setItem(PERSISTENCE_KEY, JSON.stringify(state));
    } catch (e) {
        console.warn('Failed to save batch state:', e);
    }
}

async function loadBatchState() {
    try {
        const stored = await store.getItem(PERSISTENCE_KEY);
        if (stored) {
            const state = JSON.parse(stored);
            // Migrate old count-based state to ID-based
            if (state.processedCount !== undefined && !state.processedIds) {
                state.processedIds = state.items.slice(0, state.processedCount).map(i => i.id);
                delete state.processedCount;
            }
            return state;
        }
    } catch (e) {
        console.warn('Failed to load batch state:', e);
    }
    return null;
}

async function clearBatchState() {
    try {
        await store.removeItem(PERSISTENCE_KEY);
    } catch (e) {
        console.warn('Failed to clear batch state:', e);
    }
}

async function checkForResume() {
    if (!settings.enableResume) return;
    
    try {
        const state = await loadBatchState();
        const doneCount = Array.isArray(state?.processedIds)
            ? state.processedIds.length
            : (state?.processedCount || 0);
        if (state && state.totalItems > 0 && doneCount < state.totalItems) {
            const timeSince = Date.now() - state.timestamp;
            const timeSinceStr = timeSince < 60000 ? 'just now' : 
                                timeSince < 3600000 ? `${Math.floor(timeSince / 60000)}m ago` :
                                `${Math.floor(timeSince / 3600000)}h ago`;
            
            // Use toast instead of confirm for Eagle plugin environment
            toast(`Found incomplete batch from ${timeSinceStr} (${doneCount}/${state.totalItems} items). Select items and click Start to resume.`, 'info');
        }
    } catch (e) {
        console.warn('Failed to check for resume state:', e);
    }
}

// Configuration UI functions
function createSettingsUI() {
    try {
        // Check if settings button already exists
        if (document.getElementById('settingsBtn')) {
            return;
        }
        
        // Create settings button in header
        const settingsBtn = document.createElement('button');
        settingsBtn.className = 'icon-btn';
        settingsBtn.id = 'settingsBtn';
        settingsBtn.innerHTML = `
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <circle cx="12" cy="12" r="3"></circle>
                <path d="M12 1v6m0 6v6m4.22-10.22l4.24-4.24M6.34 6.34L2.1 2.1m17.8 17.8l-4.24-4.24M6.34 17.66l-4.24 4.24M23 12h-6m-6 0H1m20.24 4.24l-4.24-4.24M6.34 6.34l-4.24-4.24"></path>
            </svg>
        `;
        settingsBtn.title = 'Settings';
        settingsBtn.onclick = toggleSettingsPanel;
        
        // Insert before close button
        const header = document.querySelector('.header .no-drag');
        if (header && closeBtn) {
            header.insertBefore(settingsBtn, closeBtn);
        } else {
            console.warn('Could not find header or close button to insert settings UI');
        }
    } catch (e) {
        console.error('Failed to create settings UI:', e);
    }
}

function toggleSettingsPanel() {
    // Check if panel exists
    let panel = document.getElementById('settingsPanel');
    if (panel) {
        panel.remove();
        return;
    }
    
    // Create settings panel
    panel = document.createElement('div');
    panel.id = 'settingsPanel';
    panel.className = 'settings-panel';
    panel.innerHTML = `
        <div class="settings-header">
            <h3>Settings</h3>
            <button class="icon-btn" onclick="toggleSettingsPanel()">×</button>
        </div>
        <div class="settings-content">
            <div class="setting-group">
                <h4>Chunking</h4>
                <label>
                    Chunk Size: <span id="chunkSizeVal">${settings.chunkSize}</span>
                    <input type="range" min="1" max="20" value="${settings.chunkSize}" 
                           onchange="updateSetting('chunkSize', this.value); document.getElementById('chunkSizeVal').textContent = this.value;">
                </label>
                <label>
                    Chunk Delay (ms): <span id="chunkDelayVal">${settings.chunkDelayMs}</span>
                    <input type="range" min="1000" max="10000" step="500" value="${settings.chunkDelayMs}" 
                           onchange="updateSetting('chunkDelayMs', this.value); document.getElementById('chunkDelayVal').textContent = this.value;">
                </label>
                <label>
                    <input type="checkbox" ${settings.enableAdaptiveChunking ? 'checked' : ''} 
                           onchange="updateSetting('enableAdaptiveChunking', this.checked)">
                    Enable Adaptive Chunking
                </label>
            </div>
            <div class="setting-group">
                <h4>Features</h4>
                <label>
                    <input type="checkbox" ${settings.enableResume ? 'checked' : ''} 
                           onchange="updateSetting('enableResume', this.checked)">
                    Enable Resume
                </label>
                <label>
                    <input type="checkbox" ${settings.enableCompression ? 'checked' : ''} 
                           onchange="updateSetting('enableCompression', this.checked)">
                    Image Compression
                </label>
                <label>
                    <input type="checkbox" ${settings.extractMetadata ? 'checked' : ''} 
                           onchange="updateSetting('extractMetadata', this.checked)">
                    Extract ComfyUI/SD Metadata
                </label>
                <label>
                    <input type="checkbox" ${settings.extractColors ? 'checked' : ''} 
                           onchange="updateSetting('extractColors', this.checked)">
                    Extract Color Palette
                </label>
                <label>
                    <input type="checkbox" ${settings.verifyTags ? 'checked' : ''}
                           onchange="updateSetting('verifyTags', this.checked)">
                    3-Layer Tag Verification
                </label>
                <label>
                    <input type="checkbox" ${settings.aestheticScoring ? 'checked' : ''}
                           onchange="updateSetting('aestheticScoring', this.checked)">
                    CLIP Aesthetic Scoring (measured, not LLM guess)
                </label>
                <label>
                    <input type="checkbox" ${settings.overwriteRatings ? 'checked' : ''}
                           onchange="updateSetting('overwriteRatings', this.checked)">
                    Overwrite Existing Ratings (off: only rate unrated items)
                </label>
                <label>
                    <input type="checkbox" ${settings.tagLearning ? 'checked' : ''}
                           onchange="updateSetting('tagLearning', this.checked)">
                    Tag Learning (reuse library vocabulary)
                </label>
                <label>
                    <input type="checkbox" ${settings.enableRename ? 'checked' : ''}
                           onchange="updateSetting('enableRename', this.checked)">
                    Rename Files (use AI suggested names)
                </label>
                <label>
                    <input type="checkbox" ${settings.enablePreview ? 'checked' : ''}
                           onchange="updateSetting('enablePreview', this.checked)">
                    Preview Mode (review tags before saving)
                </label>
            </div>
            <div class="setting-group">
                <h4>Tag Limits</h4>
                <label>
                    Max Tags: <span id="maxTagsVal">${settings.maxTags}</span>
                    <input type="range" min="5" max="50" value="${settings.maxTags}" 
                           onchange="updateSetting('maxTags', this.value); document.getElementById('maxTagsVal').textContent = this.value;">
                </label>
            </div>
            <div class="setting-group">
                <h4>AI Model</h4>
                <label>
                    <select id="modelSelect" onchange="updateSetting('selectedModel', this.value)" 
                            style="width:100%;background:var(--bg-app);color:var(--text-main);border:1px solid var(--border-subtle);border-radius:4px;padding:4px;">
                        <option value="">${settings.selectedModel || 'Auto (qwen3-vl:8b-instruct)'}</option>
                        ${availableModels.map(m => `<option value="${m.name}" ${settings.selectedModel === m.name ? 'selected' : ''}>${m.name} (${m.size_gb}GB) ${m.vision ? '👁' : ''}</option>`).join('')}
                    </select>
                </label>
                <button onclick="fetchModels().then(() => { document.getElementById('modelSelect').innerHTML = '<option value=\'\'>Auto</option>' + availableModels.map(m => '<option value=\'' + m.name + '\'>' + m.name + ' (' + m.size_gb + 'GB) ' + (m.vision ? '👁' : '') + '</option>').join(''); toast('Models refreshed', 'success'); })">Refresh Models</button>
            </div>
            <div class="setting-group">
                <h4>Backend</h4>
                <label>
                    Project Root:
                    <input type="text" id="projectRootInput" value="${settings.projectRoot || ''}" 
                           style="width:100%;background:var(--bg-app);color:var(--text-main);border:1px solid var(--border-subtle);border-radius:4px;padding:4px;"
                           onchange="updateSetting('projectRoot', this.value)">
                </label>
                <label>
                    Python Path:
                    <input type="text" id="pythonPathInput" value="${settings.pythonPath || ''}" 
                           style="width:100%;background:var(--bg-app);color:var(--text-main);border:1px solid var(--border-subtle);border-radius:4px;padding:4px;"
                           onchange="updateSetting('pythonPath', this.value)">
                </label>
                <small style="color:var(--text-dim);display:block;margin-top:4px;">Leave blank to auto-detect on next start.</small>
            </div>
            <div class="setting-actions">
                <button onclick="saveSettings(); toggleSettingsPanel(); toast('Settings saved', 'success');">Save</button>
                <button onclick="resetSettings();">Reset to Defaults</button>
            </div>
        </div>
    `;
    
    // Add styles
    const style = document.createElement('style');
    style.textContent = `
        .settings-panel {
            position: fixed;
            top: 54px;
            right: 10px;
            width: min(310px, calc(100vw - 20px));
            max-height: calc(100vh - 72px);
            overflow-y: auto;
            background: var(--bg-elevated, #141417);
            border: 1px solid var(--border-strong, #3a3a44);
            border-radius: var(--radius-lg);
            padding: 16px;
            z-index: 1000;
            box-shadow: 0 12px 40px rgba(0,0,0,0.65);
            animation: settingsIn 0.2s cubic-bezier(0.16, 1, 0.3, 1);
        }
        @keyframes settingsIn {
            from { opacity: 0; transform: translateY(-6px); }
            to { opacity: 1; transform: translateY(0); }
        }
        .settings-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
            padding-bottom: 8px;
            border-bottom: 1px solid var(--border-subtle);
        }
        .settings-header h3 {
            margin: 0;
            font-size: 16px;
        }
        .setting-group {
            margin-bottom: 18px;
        }
        .setting-group h4 {
            margin: 0 0 10px 0;
            font-size: 11px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.07em;
            color: var(--text-dim, #63636d);
        }
        .setting-group label {
            display: flex;
            align-items: flex-start;
            gap: 8px;
            margin: 9px 0;
            font-size: 12.5px;
            line-height: 1.4;
            color: var(--text-main, #f4f4f5);
            cursor: pointer;
        }
        .setting-group label:has(input[type="range"]),
        .setting-group label:has(input[type="text"]),
        .setting-group label:has(select) {
            display: block;
        }
        .setting-group input[type="range"],
        .setting-group select,
        .setting-group input[type="text"] {
            display: block;
        }
        .setting-group input[type="checkbox"] {
            -webkit-appearance: none;
            appearance: none;
            width: 30px;
            height: 17px;
            min-width: 30px;
            border-radius: 999px;
            background: var(--border-strong, #3a3a44);
            position: relative;
            cursor: pointer;
            transition: background 0.2s;
            margin: 1px 0 0;
        }
        .setting-group input[type="checkbox"]:checked {
            background: var(--primary, #8b5cf6);
        }
        .setting-group input[type="checkbox"]::after {
            content: '';
            position: absolute;
            top: 2px;
            left: 2px;
            width: 13px;
            height: 13px;
            border-radius: 50%;
            background: #fff;
            transition: transform 0.2s;
        }
        .setting-group input[type="checkbox"]:checked::after {
            transform: translateX(13px);
        }
        .setting-group input[type="range"] {
            -webkit-appearance: none;
            appearance: none;
            width: 100%;
            height: 4px;
            border-radius: 2px;
            background: var(--border-strong, #3a3a44);
            outline: none;
            margin-top: 6px;
        }
        .setting-group input[type="range"]::-webkit-slider-thumb {
            -webkit-appearance: none;
            width: 14px;
            height: 14px;
            border-radius: 50%;
            background: var(--primary, #8b5cf6);
            cursor: pointer;
            box-shadow: 0 1px 4px rgba(0,0,0,0.4);
        }
        .setting-group select,
        .setting-group input[type="text"] {
            width: 100%;
            background: var(--bg-app, #0c0c0e);
            color: var(--text-main, #f4f4f5);
            border: 1px solid var(--border-subtle, #26262c);
            border-radius: 6px;
            padding: 6px 8px;
            font-family: inherit;
            font-size: 12.5px;
            margin-top: 4px;
        }
        .setting-group select:focus,
        .setting-group input[type="text"]:focus {
            outline: none;
            border-color: var(--primary, #8b5cf6);
        }
        .setting-group button {
            width: 100%;
            padding: 7px;
            margin-top: 6px;
            background: var(--bg-hover, #24242b);
            color: var(--text-main, #f4f4f5);
            border: 1px solid var(--border-subtle, #26262c);
            border-radius: 6px;
            font-family: inherit;
            font-size: 12px;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.15s;
        }
        .setting-group button:hover {
            border-color: var(--primary, #8b5cf6);
        }
        .setting-actions {
            display: flex;
            gap: 8px;
            margin-top: 18px;
        }
        .setting-actions button {
            flex: 1;
            padding: 9px;
            background: var(--primary);
            color: white;
            border: none;
            border-radius: var(--radius-md);
            font-family: inherit;
            font-size: 12.5px;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.15s;
        }
        .setting-actions button:hover {
            background: var(--primary-hover, #7c3aed);
        }
        .setting-actions button:last-child {
            background: transparent;
            color: var(--text-muted, #a1a1aa);
            border: 1px solid var(--border-subtle, #26262c);
        }
        .setting-actions button:last-child:hover {
            color: var(--text-main, #f4f4f5);
            border-color: var(--border-strong, #3a3a44);
        }
    `;
    document.head.appendChild(style);
    document.body.appendChild(panel);
}


// Results Panel
function showResultPanel(item, result) {
    let panel = document.getElementById('resultPanel');
    if (!panel) {
        panel = document.createElement('div');
        panel.id = 'resultPanel';
        panel.style.cssText = `
            position: fixed; bottom: 10px; left: 10px; right: 10px;
            max-height: 200px; overflow-y: auto;
            background: var(--bg-card); border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg); padding: 12px;
            z-index: 900; font-size: 12px;
            box-shadow: 0 -4px 20px rgba(0,0,0,0.3);
        `;
        document.body.appendChild(panel);
    }
    
    const tags = result.tags || [];
    const palette = result.color_palette || {};
    const metadata = result.metadata || {};
    const aesthetic = result.aesthetic || 0;
    const stars = '★'.repeat(Math.round(aesthetic / 2)) + '☆'.repeat(5 - Math.round(aesthetic / 2));
    
    let colorsHtml = '';
    if (palette.dominant) {
        colorsHtml = '<div style="display:flex;gap:4px;margin-top:4px;">' + 
            palette.dominant.map(c => 
                `<div style="width:20px;height:20px;border-radius:4px;background:${c.hex};border:1px solid var(--border-subtle);" title="${c.hex}"></div>`
            ).join('') + 
            `</div><div style="color:var(--text-muted);margin-top:2px;">${palette.palette_type || ''}</div>`;
    }
    
    let metaHtml = '';
    if (metadata.ai_generated) {
        metaHtml = `<div style="color:var(--primary);margin-top:4px;">AI Generated (${metadata.generator || 'unknown'})</div>`;
        if (metadata.seed) metaHtml += `<div style="color:var(--text-muted);">Seed: ${metadata.seed}</div>`;
    }
    
    panel.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>${item.name}</strong>
            <span style="color:var(--primary);">${stars} ${aesthetic > 0 ? aesthetic.toFixed(1) : ''}</span>
        </div>
        <div style="margin-top:4px;color:var(--text-main);">${tags.slice(0, 15).join(', ')}${tags.length > 15 ? '...' : ''}</div>
        ${colorsHtml}
        ${metaHtml}
    `;
    panel.style.display = 'block';
}

function updateSetting(key, value) {
    if (typeof value === 'string' && !isNaN(value)) {
        value = parseInt(value);
    }
    settings[key] = value;
}

function resetSettings() {
    settings = { ...DEFAULT_SETTINGS };
    saveSettings();
    toggleSettingsPanel();
    toast('Settings reset to defaults', 'success');
}

// ============================================================================
// Auto-File — hybrid filing: date skeleton + topical subfolders
// ----------------------------------------------------------------------------
// Files uncategorized items into 'images/YYYY-MM-DD/<topic>', matching the
// library's established pattern. The date comes from the item's documented
// `importedAt` timestamp (falling back to `modifiedAt`, then today); the topic
// is derived deterministically from the item's existing tags + annotation —
// no inference, no backend required.
//
// Docs (eagle-docs corpus):
//  - eagle.item.get({ isUnfiled: true }) is the documented "not yet
//    categorized" query; `fields` slims the payload for large libraries.
//  - item.folders is a documented writable string[] of folder ids, persisted
//    via item.save() like tags/star — but real-world folder-write semantics
//    are unverified, so EVERY folder mutation goes through the single small
//    fileItemIntoFolder() below for easy patching.
//  - eagle.folder.getAll()/create()/createSubfolder() are documented; Folder
//    instances expose `parent` (id) which we walk to build full paths.
// ============================================================================

const AUTOFILE_ROOT = 'images';
const AUTOFILE_ITEM_FIELDS = ['id', 'name', 'ext', 'tags', 'annotation', 'folders', 'importedAt', 'modifiedAt', 'filePath'];

// File-extension topics: the medium is a stronger filing axis than keywords
// for non-image assets, so these short-circuit before keyword scoring.
const MEDIA_EXT_TOPICS = {
    video: ['mp4', 'mov', 'webm', 'avi', 'mkv', 'flv', 'wmv', 'm4v', 'mpg', 'mpeg', '3gp', 'ts'],
    audio: ['mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a', 'opus', 'aiff', 'mid', 'midi', 'wma'],
    document: ['pdf', 'txt', 'md', 'doc', 'docx', 'rtf', 'odt', 'epub', 'mobi', 'html', 'htm'],
};

// Controlled topical vocabulary. Order matters: on a score tie the earlier
// topic wins, so specific asset-type topics precede broad subject topics and
// 'misc' is the implicit fallback when nothing scores.
const TOPIC_KEYWORDS = [
    { topic: 'screenshot', keywords: [
        'screenshot', 'screen capture', 'screencap', 'screengrab', 'screen shot',
    ]},
    { topic: 'texture-asset', keywords: [
        'texture', 'seamless', 'tileable', 'pbr', 'normal map', 'material',
        'sprite', 'spritesheet', 'sprite sheet', 'tileset', 'tile set',
        'game asset', 'asset pack', 'brush set', 'icon set', 'heightmap',
        'alpha map',
    ]},
    { topic: 'portrait', keywords: [
        'portrait', 'portraiture', 'headshot', 'head shot', 'selfie',
        'face', 'bust', 'profile picture', 'close-up', 'closeup',
    ]},
    { topic: 'character', keywords: [
        'character', 'character design', 'original character', 'oc',
        'concept art', 'reference sheet', 'model sheet', 'turnaround',
        'avatar', 'persona', 'vtuber',
    ]},
    { topic: 'creature', keywords: [
        'creature', 'dragon', 'monster', 'beast', 'wildlife', 'animal',
        'bird', 'wolf', 'fox', 'cat', 'dog', 'insect', 'fish', 'fauna',
        'pet', 'dinosaur', 'critter',
    ]},
    { topic: 'landscape', keywords: [
        'landscape', 'scenery', 'mountain', 'mountains', 'ocean', 'seascape',
        'beach', 'forest', 'desert', 'valley', 'sunset', 'sunrise',
        'nature', 'vista', 'countryside', 'river', 'lake', 'meadow',
        'skyscape', 'cloudscape',
    ]},
    { topic: 'architecture', keywords: [
        'architecture', 'building', 'buildings', 'interior', 'interior design',
        'house', 'cityscape', 'urban', 'street', 'streetscape', 'room',
        'temple', 'castle', 'bridge', 'skyline', 'village', 'facade',
        'brutalist', 'brutalism', 'city',
    ]},
    { topic: 'scifi', keywords: [
        'sci-fi', 'scifi', 'sci fi', 'cyberpunk', 'robot', 'robotic',
        'mecha', 'mech', 'spaceship', 'spacecraft', 'space station',
        'futuristic', 'futurism', 'cyber', 'cyborg', 'neon', 'dystopia',
        'dystopian', 'android', 'hologram', 'starship', 'outer space',
    ]},
    { topic: 'fantasy', keywords: [
        'fantasy', 'magic', 'magical', 'medieval', 'sword', 'wizard',
        'witch', 'elf', 'elven', 'fairy', 'dungeon', 'knight',
        'mythology', 'mythical', 'rune', 'runes', 'potion', 'spell',
        'sorcerer', 'tavern', 'enchanted',
    ]},
    { topic: 'abstract', keywords: [
        'abstract', 'geometric', 'fractal', 'generative', 'procedural',
        'glitch', 'minimal', 'minimalist', 'gradient', 'kaleidoscope',
        'symmetry', 'symmetrical', 'psychedelic', 'op art', 'optical',
    ]},
    { topic: 'document', keywords: [
        'document', 'paperwork', 'handwriting', 'handwritten', 'scan',
        'scanned', 'receipt', 'invoice', 'typography', 'calligraphy',
        'letterhead', 'manuscript', 'spreadsheet',
    ]},
    { topic: 'audio', keywords: [
        'music', 'song', 'album', 'podcast', 'waveform', 'instrumental',
        'mixtape', 'album art', 'album cover', 'audio',
    ]},
    { topic: 'video', keywords: [
        'video', 'animation', 'animated', 'footage', 'timelapse',
        'time-lapse', 'film still', 'cinematic clip',
    ]},
];

const _topicRegexCache = new Map();
function _topicKeywordRegex(kw) {
    // Word-boundary match so 'cat' doesn't hit 'catalog'; multi-word phrases
    // like 'character design' work the same way.
    let re = _topicRegexCache.get(kw);
    if (!re) {
        const esc = kw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        re = new RegExp(`(?:^|[^a-z0-9])${esc}(?:[^a-z0-9]|$)`);
        _topicRegexCache.set(kw, re);
    }
    return re;
}

// Generation-metadata fingerprints: embedded version stamps ('_v2'),
// model-name tokens ('sdxl', 'sd15', 'xl_v'), and precision/quantization
// suffixes ('fp16', 'fp32', 'int8').
const _TAG_NOISE_RE = /_v\d+|xl_v|sdxl|sd1[._]?5|(?:fp16|fp32|int8)$/i;

// Strip generation/provenance noise from tags before keyword scoring.
// The tagger's own pipeline lowercases everything it writes, so any tag
// containing an uppercase letter is foreign text (LoRA names, prompt
// fragments). Underscores mark snake_case filenames/metadata — the curated
// vocabulary uses spaces/hyphens. If every tag would be dropped the
// original list is returned: a noisy signal beats none.
function filterTopicTags(tags) {
    const clean = tags.filter(t => {
        const s = String(t);
        if (/^(src|lora|model):/i.test(s)) return false; // provenance prefix
        if (/[A-Z]/.test(s)) return false;               // cased = foreign text
        if (s.includes('_')) return false;               // snake_case metadata
        if (_TAG_NOISE_RE.test(s)) return false;         // model/version token
        return true;
    });
    return clean.length ? clean : tags;
}

// Derive ONE canonical topic for an item. Pure — unit-tested.
function deriveTopic(item) {
    const ext = String(item && item.ext || '').toLowerCase().replace(/^\./, '');
    for (const [topic, exts] of Object.entries(MEDIA_EXT_TOPICS)) {
        if (exts.includes(ext)) return topic;
    }

    // Tag hits weigh 2 (curated vocabulary written by the tagger);
    // annotation hits weigh 1 (free text, noisier).
    const tagText = filterTopicTags(Array.isArray(item && item.tags) ? item.tags : [])
        .map(t => String(t).toLowerCase()).join('\n');
    const annotationText = String(item && item.annotation || '').toLowerCase();

    let bestTopic = 'misc';
    let bestScore = 0;
    for (const { topic, keywords } of TOPIC_KEYWORDS) {
        let score = 0;
        for (const kw of keywords) {
            const re = _topicKeywordRegex(kw);
            if (re.test(tagText)) score += 2;
            else if (re.test(annotationText)) score += 1;
        }
        if (score > bestScore) {
            bestScore = score;
            bestTopic = topic;
        }
    }
    return bestTopic;
}

// 'YYYY-MM-DD' for an item: importedAt (documented ms timestamp) first,
// modifiedAt as secondary, today's date as the final fallback.
// Seconds-epoch values are tolerated; anything implausibly old falls back.
function itemDateString(item, now = Date.now()) {
    let ts = Number(item && item.importedAt);
    if (!(ts > 0)) ts = Number(item && item.modifiedAt);
    if (!(ts > 0)) ts = Number(now) || Date.now();
    if (ts >= 1e9 && ts < 1e12) {
        ts *= 1000; // seconds epoch → ms
    } else if (ts < 1e9) {
        // <1e9 covers garbage and pre-2001 ms timestamps — not a real import
        // date for this library, so today's date is the honest fallback.
        ts = Number(now) || Date.now();
    }
    const d = new Date(ts);
    if (isNaN(d.getTime())) return itemDateString(null, now);
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// Pure plan builder: one entry per item with its full target path.
// [{ item, topic, dateStr, parts: ['images', date, topic], path }]
function buildFilingPlan(items, now = Date.now()) {
    const plan = [];
    for (const item of (items || [])) {
        const topic = deriveTopic(item);
        const dateStr = itemDateString(item, now);
        const parts = [AUTOFILE_ROOT, dateStr, topic];
        plan.push({ item, topic, dateStr, parts, path: parts.join('/') });
    }
    return plan;
}

// Set-union of folder ids. Filing NEVER removes an existing membership.
function mergeFolderIds(existing, added) {
    const out = [];
    for (const id of [...(existing || []), ...(added || [])]) {
        if (id && !out.includes(id)) out.push(id);
    }
    return out;
}

// Build path indexes from eagle.folder.getAll() results by walking each
// folder's `parent` chain (documented Folder props: id, name, parent).
// Keys are lowercased so 'Images' and 'images' resolve to the same folder.
function indexFolders(folders) {
    const byId = {};
    for (const f of (folders || [])) {
        if (f && f.id) byId[f.id] = f;
    }
    const byPath = {};   // 'root/child/grandchild' -> folder id
    const pathOf = {};   // folder id -> path
    for (const f of (folders || [])) {
        if (!f || !f.id) continue;
        const segs = [];
        let cur = f;
        let guard = 0;
        while (cur && guard++ < 30) {
            segs.unshift(String(cur.name || '').toLowerCase());
            cur = (cur.parent && byId[cur.parent]) || null;
        }
        const p = segs.join('/');
        pathOf[f.id] = p;
        if (!(p in byPath)) byPath[p] = f.id; // first wins on duplicate paths
    }
    return { byId, byPath, pathOf };
}

// ---- live Eagle layer ------------------------------------------------------

let autoFileFolderIndex = null;
let isFiling = false;

async function refreshFolderIndex() {
    let folders = [];
    try {
        folders = await eagle.folder.getAll() || [];
    } catch (e) {
        console.warn('[AutoFile] eagle.folder.getAll() failed:', e);
    }
    autoFileFolderIndex = indexFolders(folders);
    return autoFileFolderIndex;
}

async function createFolderSegment(name, parentId) {
    try {
        const f = parentId
            ? await eagle.folder.createSubfolder(parentId, { name })
            : await eagle.folder.create({ name });
        return (f && f.id) ? f.id : null;
    } catch (e) {
        console.warn(`[AutoFile] folder create failed for '${name}' (parent=${parentId || 'root'}):`, e);
        return null;
    }
}

// Resolve ['images','YYYY-MM-DD','topic'] to the leaf folder id, creating any
// missing level. The index is cached per run; a create failure refreshes it
// once in case the folder exists under a stale map.
async function ensureFolderPath(parts) {
    if (!autoFileFolderIndex) await refreshFolderIndex();
    let parentId = null;
    let pathKey = '';
    for (const part of parts) {
        const seg = String(part).toLowerCase();
        pathKey = pathKey ? `${pathKey}/${seg}` : seg;
        let id = autoFileFolderIndex.byPath[pathKey];
        if (!id) {
            id = await createFolderSegment(part, parentId);
            if (!id) {
                await refreshFolderIndex();
                id = autoFileFolderIndex.byPath[pathKey]
                    || await createFolderSegment(part, parentId);
            }
            if (!id) throw new Error(`Could not create folder '${part}'`);
            autoFileFolderIndex.byPath[pathKey] = id;
            autoFileFolderIndex.byId[id] = { id, name: part, parent: parentId };
            autoFileFolderIndex.pathOf[id] = pathKey;
        }
        parentId = id;
    }
    return parentId;
}

// THE write step — the only place item.folders is mutated. Kept deliberately
// small and loud: if real Eagle's save() semantics differ for folder
// assignment (e.g. folders ignored, or replaced server-side), this is the
// one function to patch.
async function fileItemIntoFolder(item, folderId) {
    const before = Array.isArray(item.folders) ? item.folders.slice() : [];
    const next = mergeFolderIds(before, [folderId]);
    console.log(`[AutoFile] ${item.name}: folders ${JSON.stringify(before)} -> ${JSON.stringify(next)}`);
    item.folders = next;
    const ok = await item.save();
    if (ok === false) throw new Error('item.save() returned false');
    return ok;
}

// Primary source is the documented isUnfiled query; if this Eagle version
// rejects it, fall back to the current selection (caller filters and the UI
// copy explains).
async function collectAutoFileItems() {
    try {
        let items = await eagle.item.get({
            isUnfiled: true,
            fields: AUTOFILE_ITEM_FIELDS,
        });
        if (items && items.length && typeof items[0].save !== 'function') {
            // A field-limited fetch returning plain objects can't be mutated —
            // refetch fully. save() is the documented mutation path.
            console.warn('[AutoFile] field-limited items lack save(); refetching full items');
            items = await eagle.item.get({ isUnfiled: true });
        }
        if (Array.isArray(items)) return { items, source: 'unfiled' };
        throw new Error('isUnfiled query returned non-array');
    } catch (e) {
        console.warn('[AutoFile] isUnfiled query failed, falling back to selection:', e);
        const items = await eagle.item.getSelected();
        return { items: items || [], source: 'selected' };
    }
}

// Entry point: collect → plan → dry-run preview. Filing NEVER happens here —
// only from the preview's explicit confirm button.
async function runAutoFile() {
    if (isProcessing || isFiling) return;
    isFiling = true;
    updateUIState();
    try {
        log('Collecting uncategorized items...', 'info', { toast: false });
        const { items, source } = await collectAutoFileItems();
        let candidates = items;
        if (source === 'selected') {
            // Safety scope preserved: even on the selection fallback, only
            // uncategorized items are filing candidates.
            candidates = items.filter(i => !(Array.isArray(i.folders) && i.folders.length));
        }
        if (candidates.length === 0) {
            toast(source === 'selected'
                ? `Unfiled query unavailable — and none of the ${items.length} selected item${items.length === 1 ? ' is' : 's are'} uncategorized`
                : 'Nothing uncategorized to file', 'info');
            return;
        }
        const plan = buildFilingPlan(candidates);
        showAutoFilePreview(plan, source);
    } catch (e) {
        console.error('[AutoFile] collect/plan failed:', e);
        toast(`Auto-file failed: ${e.message}`, 'error');
    } finally {
        isFiling = false;
        updateUIState();
    }
}

// Dry-run preview panel — mirrors showPreviewPanel's chrome. Groups items by
// target path with counts; the confirm button is the only path to writes.
function showAutoFilePreview(plan, source) {
    const existing = document.getElementById('autoFilePanel');
    if (existing) existing.remove();

    const panel = document.createElement('div');
    panel.id = 'autoFilePanel';
    panel.style.cssText = `
        position: fixed; top: 60px; left: 10px; right: 10px; bottom: 60px;
        background: var(--bg-card); border: 1px solid var(--border-subtle);
        border-radius: var(--radius-lg); z-index: 950;
        display: flex; flex-direction: column;
        box-shadow: 0 8px 40px rgba(0,0,0,0.6); overflow: hidden;
    `;

    const groups = {};
    const order = [];
    for (const e of plan) {
        if (!groups[e.path]) { groups[e.path] = []; order.push(e.path); }
        groups[e.path].push(e);
    }
    order.sort(); // chronological dates, alphabetical topics — deterministic

    const MAX_NAMES = 8;
    const rows = order.map(path => {
        const list = groups[path];
        const names = list.slice(0, MAX_NAMES).map(e => {
            const nm = String(e.item.name || e.item.id || 'item').replace(/</g, '&lt;');
            return `<div style="font-size:11px;color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${nm}</div>`;
        }).join('');
        const more = list.length > MAX_NAMES
            ? `<div style="font-size:11px;color:var(--text-dim);">… and ${list.length - MAX_NAMES} more</div>`
            : '';
        return `
            <div style="border-bottom:1px solid var(--border-subtle);padding:8px 12px;">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                    <span class="font-mono" style="font-size:11px;color:var(--primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${path}</span>
                    <span style="color:var(--text-dim);font-size:11px;white-space:nowrap;">${list.length} item${list.length === 1 ? '' : 's'}</span>
                </div>
                <div style="margin-top:4px;">${names}${more}</div>
            </div>`;
    }).join('');

    const sourceNote = source === 'selected'
        ? 'Source: selected items, uncategorized only (unfiled query unavailable)'
        : 'Source: all uncategorized items';

    panel.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:12px;border-bottom:1px solid var(--border-subtle);">
            <h3 style="margin:0;font-size:15px;">Auto-File Preview (${plan.length})</h3>
            <button id="autoFileClose" class="icon-btn" title="Close">×</button>
        </div>
        <div style="padding:8px 12px;color:var(--text-dim);font-size:11px;border-bottom:1px solid var(--border-subtle);">
            ${sourceNote} · existing folder memberships are kept — folders are only added.
        </div>
        <div style="flex:1;overflow-y:auto;" id="autoFileRows">${rows}</div>
        <div style="display:flex;gap:8px;padding:12px;border-top:1px solid var(--border-subtle);">
            <button id="autoFileConfirm" style="flex:1;background:var(--primary);color:white;border:none;border-radius:6px;padding:8px;font-weight:600;cursor:pointer;">File ${plan.length} item${plan.length === 1 ? '' : 's'}</button>
            <button id="autoFileCancel" style="flex:1;background:var(--bg-hover);color:var(--text-muted);border:none;border-radius:6px;padding:8px;cursor:pointer;">Cancel</button>
        </div>
    `;
    document.body.appendChild(panel);

    document.getElementById('autoFileConfirm').addEventListener('click', async () => {
        panel.remove();
        const report = await executeFiling(plan);
        showAutoFileReport(report);
    });
    const cancel = () => {
        panel.remove();
        toast('Auto-file cancelled — nothing written', 'info');
    };
    document.getElementById('autoFileCancel').addEventListener('click', cancel);
    document.getElementById('autoFileClose').addEventListener('click', cancel);
}

// Confirmed execution: resolve folders, union-add membership, save per item.
// Reuses the queue UI for progress; every write is wrapped so one failure
// doesn't abort the batch; the Stop button aborts between items.
async function executeFiling(plan) {
    isProcessing = true;
    isFiling = true;
    abortController = new AbortController();
    processedCount = 0;
    totalItems = plan.length;
    updateUIState();

    queueSection.style.display = 'flex';
    queueGrid.innerHTML = '';
    queueProgress.textContent = `0/${totalItems}`;
    processedCountEl.textContent = '0';
    plan.forEach(e => {
        try {
            createQueueItem(e.item);
        } catch (err) {
            // A malformed item just lacks a tile; its filing still runs and
            // reports through the counts.
            console.warn(`[AutoFile] queue tile failed for ${e.item && e.item.name}:`, err);
        }
    });
    syncQueueEmpty();

    let filed = 0, skipped = 0, errors = 0;
    const errorList = [];
    let stopped = false;

    try {
        await refreshFolderIndex();

        for (const entry of plan) {
            if (abortController.signal.aborted) {
                stopped = true;
                break;
            }
            const item = entry.item;
            updateQueueItem(item.id, 'processing');
            lastActivity.textContent = `Filing: ${item.name}`;
            activityDot.classList.add('active');

            try {
                const memberships = Array.isArray(item.folders) ? item.folders : [];
                // Skip before any create: if the item is already in the exact
                // target folder, nothing needs to happen (and no folders get
                // created for it).
                let targetId = autoFileFolderIndex.byPath[entry.path];
                if (targetId && memberships.includes(targetId)) {
                    skipped++;
                    updateQueueItem(item.id, 'success');
                } else {
                    targetId = await ensureFolderPath(entry.parts);
                    if (memberships.includes(targetId)) {
                        // Index was refreshed inside ensureFolderPath and now
                        // shows the item already filed — skip the write.
                        skipped++;
                        updateQueueItem(item.id, 'success');
                    } else {
                        await fileItemIntoFolder(item, targetId);
                        filed++;
                        updateQueueItem(item.id, 'success');
                    }
                }
            } catch (e) {
                errors++;
                errorList.push(`${item.name}: ${e.message}`);
                console.error(`[AutoFile] ${item.name} failed:`, e);
                updateQueueItem(item.id, 'error', e.message);
            }

            processedCount++;
            processedCountEl.textContent = processedCount;
            queueProgress.textContent = `${processedCount}/${totalItems}`;
            try {
                eagle.window.setProgress(totalItems > 0 ? processedCount / totalItems : 0);
            } catch (e) {}
            activityDot.classList.remove('active');
        }
    } finally {
        isProcessing = false;
        isFiling = false;
        abortController = null;
        lastActivity.textContent = stopped ? 'Auto-file stopped' : 'Auto-file complete';
        updateUIState();
        cleanupQueueMemory();
    }

    return { filed, skipped, errors, errorList, stopped };
}

function showAutoFileReport(report) {
    const { filed, skipped, errors, errorList, stopped } = report;
    const summary = `Auto-file ${stopped ? 'stopped' : 'complete'}: ${filed} filed · ${skipped} skipped · ${errors} error${errors === 1 ? '' : 's'}`;
    toast(summary, errors ? 'warn' : 'success', 6000);
    log(summary, errors ? 'warn' : 'success', { toast: false });

    const existing = document.getElementById('autoFileReportPanel');
    if (existing) existing.remove();

    const panel = document.createElement('div');
    panel.id = 'autoFileReportPanel';
    panel.style.cssText = `
        position: fixed; top: 60px; left: 10px; right: 10px; bottom: 60px;
        background: var(--bg-card); border: 1px solid var(--border-subtle);
        border-radius: var(--radius-lg); z-index: 950;
        display: flex; flex-direction: column;
        box-shadow: 0 8px 40px rgba(0,0,0,0.6); overflow: hidden;
    `;

    const errRows = (errorList || []).slice(0, 10).map(line => {
        const safe = String(line).replace(/</g, '&lt;');
        return `<div style="font-size:11px;color:var(--danger);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${safe}</div>`;
    }).join('');
    const errMore = (errorList || []).length > 10
        ? `<div style="font-size:11px;color:var(--text-dim);">… and ${errorList.length - 10} more</div>` : '';

    panel.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;padding:12px;border-bottom:1px solid var(--border-subtle);">
            <h3 style="margin:0;font-size:15px;">Auto-File Report</h3>
            <button id="autoFileReportClose" class="icon-btn" title="Close">×</button>
        </div>
        <div style="padding:16px;display:flex;gap:16px;justify-content:center;">
            <div style="text-align:center;"><div style="font-size:22px;font-weight:700;color:var(--success);">${filed}</div><div style="font-size:11px;color:var(--text-muted);">filed</div></div>
            <div style="text-align:center;"><div style="font-size:22px;font-weight:700;color:var(--text-muted);">${skipped}</div><div style="font-size:11px;color:var(--text-muted);">skipped</div></div>
            <div style="text-align:center;"><div style="font-size:22px;font-weight:700;color:${errors ? 'var(--danger)' : 'var(--text-muted)'};">${errors}</div><div style="font-size:11px;color:var(--text-muted);">errors</div></div>
        </div>
        <div style="flex:1;overflow-y:auto;padding:0 16px 16px;">${errRows}${errMore}</div>
        <div style="padding:12px;border-top:1px solid var(--border-subtle);">
            <button id="autoFileReportDone" style="width:100%;background:var(--bg-hover);color:var(--text-main);border:none;border-radius:6px;padding:8px;cursor:pointer;">Done</button>
        </div>
    `;
    document.body.appendChild(panel);

    const close = () => panel.remove();
    document.getElementById('autoFileReportDone').addEventListener('click', close);
    document.getElementById('autoFileReportClose').addEventListener('click', close);
}

// Keyboard shortcut: Ctrl+Shift+T to tag selected
window.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 't') {
        e.preventDefault();
        if (!isProcessing) {
            processImages();
        }
    }
});

// Events
startBtn.addEventListener('click', processImages);
stopBtn.addEventListener('click', stopProcessing);
if (autoFileBtn) autoFileBtn.addEventListener('click', runAutoFile);
serverToggle.addEventListener('click', toggleServer);
// clearLogBtn removed in UI update
closeBtn.addEventListener('click', () => {
    // Eagle API uses hide() to close the plugin window
    eagle.window.hide();
});

function stopProcessing() {
    if (abortController) {
        abortController.abort();
    }
    isProcessing = false;
    updateUIState();
}

// Init
eagle.onPluginCreate(async (plugin) => {
    try {
        if (plugin && plugin.path) PLUGIN_PATH = plugin.path;
        log("CosmicTagger Plugin Ready.");

        // Initialize auth token
        API_TOKEN = getApiToken();

        // Kill any orphaned server process from previous session
        killOrphanPid();

        // Load settings from storage first
        await loadSettings();

        // Load learned tag vocabulary
        await loadTagVocab();

        // Create settings UI
        createSettingsUI();

        // Check if a backend is already running before fetching models
        await checkBackend();
        if (backendOnline) {
            await fetchModels();
        } else if (!serverProcess && settings.autoStartServer) {
            startServer();
        }
        
        // Check for incomplete batch to resume
        await checkForResume();

        // Periodic health + selection checks
        setInterval(checkBackend, 2000);
        setInterval(updateUIState, 1000);
        syncQueueEmpty();
        updateUIState();
    } catch (e) {
        console.error("Plugin initialization failed:", e);
        toast("Plugin initialization failed: " + e.message, "error");
    }
});
