// Local-first IndexedDB snapshot store for instant (<20ms) cold paint before network sync.
const DB_NAME = 'decisionsai-dev-cache';
const DB_VERSION = 1;
const STORE_NAME = 'snapshots';
const SNAPSHOT_KEY = 'shell-catalog';
const MAX_AGE_MS = 10 * 60 * 1000;

let dbPromise = null;
let writeTimer = null;

function openDb() {
    if (typeof indexedDB === 'undefined') return Promise.resolve(null);
    if (!dbPromise) {
        dbPromise = new Promise((resolve) => {
            try {
                const req = indexedDB.open(DB_NAME, DB_VERSION);
                req.onupgradeneeded = () => {
                    const db = req.result;
                    if (!db.objectStoreNames.contains(STORE_NAME)) {
                        db.createObjectStore(STORE_NAME);
                    }
                };
                req.onsuccess = () => resolve(req.result);
                req.onerror = () => resolve(null);
            } catch (_) {
                resolve(null);
            }
        });
    }
    return dbPromise;
}

export async function readCatalogSnapshot() {
    const db = await openDb();
    if (!db) return null;
    return new Promise((resolve) => {
        try {
            const tx = db.transaction(STORE_NAME, 'readonly');
            const req = tx.objectStore(STORE_NAME).get(SNAPSHOT_KEY);
            req.onsuccess = () => {
                const record = req.result;
                if (!record || !record.data || (Date.now() - Number(record.savedAt || 0)) > MAX_AGE_MS) {
                    resolve(null);
                    return;
                }
                resolve(record.data);
            };
            req.onerror = () => resolve(null);
        } catch (_) {
            resolve(null);
        }
    });
}

export function scheduleCatalogSnapshotWrite(data) {
    if (typeof indexedDB === 'undefined' || !data) return;
    const schedule = typeof requestIdleCallback === 'function'
        ? (fn) => requestIdleCallback(fn, { timeout: 1500 })
        : (fn) => setTimeout(fn, 250);
    if (writeTimer) clearTimeout(writeTimer);
    writeTimer = setTimeout(() => {
        writeTimer = null;
        schedule(async () => {
            const db = await openDb();
            if (!db) return;
            try {
                const tx = db.transaction(STORE_NAME, 'readwrite');
                tx.objectStore(STORE_NAME).put({ savedAt: Date.now(), data }, SNAPSHOT_KEY);
            } catch (_) {
                /* Storage quota or private mode: fail silently and rely on network. */
            }
        });
    }, 120);
}

const THREAD_MAX_AGE_MS = 5 * 60 * 1000;
const threadWriteTimers = new Map();

export async function readThreadSnapshot(chatId) {
    const id = Number(chatId);
    if (!id) return null;
    const db = await openDb();
    if (!db) return null;
    return new Promise((resolve) => {
        try {
            const tx = db.transaction(STORE_NAME, 'readonly');
            const req = tx.objectStore(STORE_NAME).get(`thread:${id}`);
            req.onsuccess = () => {
                const record = req.result;
                if (!record || !record.data || (Date.now() - Number(record.savedAt || 0)) > THREAD_MAX_AGE_MS) {
                    resolve(null);
                    return;
                }
                resolve(record.data);
            };
            req.onerror = () => resolve(null);
        } catch (_) {
            resolve(null);
        }
    });
}

export function scheduleThreadSnapshotWrite(chatId, chat) {
    const id = Number(chatId);
    if (!id || !chat || typeof indexedDB === 'undefined') return;
    const prev = threadWriteTimers.get(id);
    if (prev) clearTimeout(prev);
    const timer = setTimeout(async () => {
        threadWriteTimers.delete(id);
        const db = await openDb();
        if (!db) return;
        try {
            const tx = db.transaction(STORE_NAME, 'readwrite');
            tx.objectStore(STORE_NAME).put({ savedAt: Date.now(), data: chat }, `thread:${id}`);
        } catch (_) {
            /* Fail silently in private mode or quota exhaustion. */
        }
    }, 180);
    threadWriteTimers.set(id, timer);
}
