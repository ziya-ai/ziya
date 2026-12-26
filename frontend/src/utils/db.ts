import { Conversation, ConversationFolder, SearchResult, MessageMatch, SearchOptions } from './types';
import { stripToShell } from './conversationShell';
import { withUnreadCleared, clearUnreadInShellSnapshot } from './unreadState';
import { v4 as uuidv4 } from 'uuid';
import { purgeExpiredConversations } from './retentionPurge';
import { message } from 'antd';
import { performEmergencyRecovery } from './emergencyRecovery';
import { scopedName, whenInstanceKnown } from './instanceIdentity';
import { shouldPreserveExistingMessages } from './syncMerge';
import { bumpFlightCounter, registerFlightGauge } from './flightRecorder';
import { writeShellSnapshot, ShellSnapshotOutcome } from './shellCacheSnapshot';
import { openShellChannel, ShellChannel, ShellChange } from './shellCacheChannel';

declare global {
    interface IDBDatabase { }
}

// Every origin-scoped name below is suffixed with the connected server's
// instance id (see instanceIdentity.ts) and therefore cannot be known until
// /projects/startup has answered.  They are assigned once in
// _bindInstance(), which init() awaits before touching IndexedDB,
// localStorage or a Web Lock.  An unowned legacy 'ZiyaDB' on this origin is
// never opened by a server that reports an id: there is no way to tell our
// own pre-upgrade cache from a dead server's leftovers, so neither is
// trusted.  A server reporting no id (pre-feature backend) yields the
// unsuffixed names, i.e. today's behaviour.
let DB_ROOT_NAME = 'ZiyaDB';
let DB_NAME_KEY = 'ZIYA_DB_NAME';
const LOCK = {
    init: 'ziya-db-init',
    read: 'ziya-db-read',
    write: 'ziya-db-write',
};
const DB_RECOVERY_MAX = 9; // ZiyaDB_r1 … ZiyaDB_r9
// A genuine cross-tab upgrade barrier (another tab holding an older
// version open) can no longer be self-inflicted after the probe removal,
// but it can still happen on a real version bump. Bound the wait so we
// fall back to server-only mode instead of spinning forever, and key the
// toast so repeated cycles reuse one notification rather than stacking.
const IDB_BLOCKED_TOAST_KEY = 'idb-blocked';
const IDB_BLOCKED_TIMEOUT_MS = 30_000;
// A small write (one record, or the <=10-record fast path) still holding
// the cross-tab write lock after this long is stuck, not slow.  The longest
// legitimate wait is behind another tab's full shell scan, tens of seconds
// on a large store.  Bulk saves are not bounded: they can run that long
// themselves.
const SMALL_WRITE_HOLD_MS = 120_000;

/** Return the next promoted database name (ZiyaDB → ZiyaDB_r1 → ZiyaDB_r2 …). */
function promoteDbName(name: string): string | null {
    if (name === DB_ROOT_NAME) return `${DB_ROOT_NAME}_r1`;
    const m = name.match(/^(.+)_r(\d+)$/);
    if (!m) return `${DB_ROOT_NAME}_r1`;
    const next = parseInt(m[2], 10) + 1;
    if (next > DB_RECOVERY_MAX) return null; // exhausted
    return `${m[1]}_r${next}`;
}

/** Persist the active database name so future page loads reuse it. */
function persistDbName(name: string): void {
    try {
        if (name === DB_ROOT_NAME) {
            localStorage.removeItem(DB_NAME_KEY);
        } else {
            localStorage.setItem(DB_NAME_KEY, name);
            console.log(`IDB promotion: now using database "${name}"`);
        }
    } catch { /* localStorage may be blocked in some private-browse modes */ }
}

// Assigned by _bindInstance(); empty until then so an accidental early open
// fails on an invalid name rather than silently opening the unscoped DB.
let DB_BASE_NAME = '';
let currentDbName = '';
let currentVersion = 3; // Increment version to force upgrade
const STORE_NAME = 'conversations';
const BACKUP_STORE_NAME = 'conversationsBackup';

interface DatabaseHealth {
    isHealthy: boolean;
    errors: string[];
    canRecover: boolean;
}

interface DB {
    db: IDBDatabase | null;
    init(): Promise<void>;
    saveConversations(conversations: Conversation[]): Promise<void>;
    saveConversation(conversation: Conversation): Promise<void>;
    getConversation(id: string): Promise<Conversation | null>;
    markConversationRead(id: string): Promise<boolean>;
    deleteConversation(id: string): Promise<void>;
    getConversations(): Promise<Conversation[]>;
    getConversationShells(): Promise<Conversation[]>;
    exportConversations(): Promise<string>;
    importConversations(data: string, importRootFolderId?: string): Promise<void>;
    getFolders(): Promise<ConversationFolder[]>;
    saveFolder(folder: ConversationFolder): Promise<void>;
    deleteFolder(id: string): Promise<void>;
    moveConversationToFolder(conversationId: string, folderId: string | null): Promise<boolean>;
    repairDatabase(): Promise<void>;
    forceReset(): Promise<void>;
    checkDatabaseHealth(): Promise<DatabaseHealth>;
    searchConversations(query: string, options?: SearchOptions): Promise<SearchResult[]>;
}

class ConversationDB implements DB {
    // Which path produced the last searchConversations result.  'local' is
    // the IndexedDB fallback, which only holds conversations hydrated here.
    lastSearchSource: 'server' | 'local' = 'server';
    private saveInProgress = false;
    private lastBackupTime = 0;  // BUGFIX: Throttle localStorage backups
    private lastKnownVersion: number = 0;
    private connectionAttempts = 0;
    /** True after the one-time migration from bulk 'current' key to per-record storage. */
    private migrated = false;
    private _pendingMigrationData: Conversation[] | null = null;
    private initializing = false;
    private initPromise: Promise<void> | null = null;
    /** Set permanently true when every promoted name is exhausted. */
    private isUnavailable = false;
    /** True once DB/LS/lock names have been resolved for this instance. */
    private instanceBound = false;

    // Shell-array cache for getConversationShells().  The cursor scan
    // structured-clones every record's full message bodies on each
    // cursor.value access before stripping them, which dominates project
    // switch latency on large IDBs (~45s for 914 conversations × tens of
    // messages each).  Without this cache, the scan ran twice per switch
    // (preload + sync) and again on every 30s periodic poll.  Mutating
    // methods that touch a small number of records (save/delete/move)
    // mark the affected IDs dirty rather than blowing the whole cache
    // away — the next getConversationShells() call re-reads only those
    // IDs from IDB and patches the cache in place.  This keeps the
    // dual-write debouncer's per-30s save from forcing a full 45s
    // rebuild on the next sync.  Full-rebuild paths (migration, import,
    // clear, forceReset, missing-store recovery) still invalidate
    // entirely.  Other tabs' writes arrive on shellChannel as the same
    // marks.  The TTL bounds staleness for anything that still slips
    // through: 30 min with the channel, 60 s without it.  The TTL is what
    // forces a FULL scan, so it must not be short while a channel exists:
    // at 60 s the 30 s sync scanned every message body in the store every
    // ~90 s (776 scans in one 20 h session, then a V8 heap OOM).
    private shellCache: Map<string, Conversation> | null = null;
    private shellCacheTs: number = 0;
    private shellCacheDirtyIds: Set<string> = new Set();
    private shellChannel: ShellChannel | null = null;
    // Shell count at which the localStorage snapshot was last too large;
    // a list that size or larger is not serialised again.
    private shellSnapshotSkipFrom: number = Infinity;
    // If a single mutation touches more than this many IDs, fall back
    // to full invalidation — the cost of an N-record incremental
    // refresh approaches the cost of the full cursor scan.
    private static readonly SHELL_CACHE_DIRTY_LIMIT = 50;
    private static readonly SHELL_CACHE_TTL_MS = 60_000;
    private static readonly SHELL_CACHE_CHANNEL_TTL_MS = 30 * 60_000;
    private invalidateShellCache(): void {
        this.dropShellCache();
        this.shellChannel?.post({ all: true });
    }
    private dropShellCache(): void { this.shellCache = null; this.shellCacheTs = 0; this.shellCacheDirtyIds.clear(); }
    /** Shell-cache size, for the flight recorder's `idb` gauge. */
    shellCacheStats(): { shells: number; dirty: number } {
        return { shells: this.shellCache?.size ?? 0, dirty: this.shellCacheDirtyIds.size };
    }
    private markShellDirty(id: string): void {
        this.shellCacheDirtyIds.add(id);
        this.shellChannel?.post({ ids: [id] });
    }
    private markShellsDirty(ids: string[]): void {
        if (ids.length > ConversationDB.SHELL_CACHE_DIRTY_LIMIT) { this.invalidateShellCache(); return; }
        for (const id of ids) this.shellCacheDirtyIds.add(id);
        if (ids.length) this.shellChannel?.post({ ids });
    }
    // A mark made by another tab.  Applied without posting, so two tabs
    // never echo a mark back and forth.
    private applyRemoteShellChange(change: ShellChange): void {
        if (change.all) { this.dropShellCache(); return; }
        for (const id of change.ids || []) this.shellCacheDirtyIds.add(id);
    }
    // Mark ids dirty around a write.  The mark on entry covers a read that
    // starts while the write is pending.  It is not enough alone: a
    // getConversationShells call landing before the transaction commits
    // clears the mark, re-reads the pre-write record and caches it, and
    // nothing marks the id again until the TTL.  The second mark, made once
    // the write has settled, makes the next read pick up what was written.
    private async withShellsDirty<T>(ids: string[], write: () => Promise<T>): Promise<T> {
        this.markShellsDirty(ids);
        try {
            return await write();
        } finally {
            this.markShellsDirty(ids);
        }
    }

    // localStorage key for the persisted shell cache.  Keyed by DB name so
    // a promoted recovery DB (ZiyaDB_r1, etc.) never reads stale data.
    private get shellCacheLSKey(): string {
        return `ZIYA_SHELL_CACHE_${DB_BASE_NAME}`;
    }

    // Write the current in-memory shell cache to localStorage so the next
    // page load can skip the 600-860ms IDB cursor scan.
    private _persistShellCacheToLS(): void {
        if (!this.shellCache) return;
        if (this.shellCache.size >= this.shellSnapshotSkipFrom) return;
        let outcome: ShellSnapshotOutcome = 'failed';
        try {
            outcome = writeShellSnapshot(localStorage, this.shellCacheLSKey, {
                ts: this.shellCacheTs,
                shells: Array.from(this.shellCache.values()),
            });
        } catch {
            // localStorage blocked — not fatal.
        }
        if (outcome === 'stored') return;
        // Too large or refused: the helper removed the stale snapshot.
        if (outcome === 'too_large') this.shellSnapshotSkipFrom = this.shellCache.size;
        bumpFlightCounter(outcome === 'too_large' ? 'shellLsTooLarge' : 'shellLsWriteFail');
    }

    // Seed the in-memory shell cache from localStorage.  Returns true if the
    // cache was populated (skipping the IDB scan), false if a scan is needed.
    private _seedShellCacheFromLS(): boolean {
        try {
            const raw = localStorage.getItem(this.shellCacheLSKey);
            if (!raw) return false;
            const { ts, shells } = JSON.parse(raw) as { ts: number; shells: Conversation[] };
            const age = Date.now() - ts;
            // Treat LS data as valid if it's less than 5 minutes old.  The
            // server-sync that runs right after init will correct any stale state.
            if (age > 5 * 60_000 || !Array.isArray(shells)) return false;
            this.shellCache = new Map(shells.map((s: Conversation) => [s.id, s]));
            this.shellCacheTs = ts;
            return true;
        } catch {
            return false;
        }
    }

    db: IDBDatabase | null = null;

    /**
     * Resolve every origin-scoped name for the connected server instance.
     * Runs once; waits for ProjectContext / the fetch latch to establish the
     * id.  Must complete before any IndexedDB, localStorage or Web Lock use.
     */
    private async _bindInstance(): Promise<void> {
        if (this.instanceBound) return;
        const id = await whenInstanceKnown();
        DB_ROOT_NAME = scopedName('ZiyaDB', id);
        DB_NAME_KEY = scopedName('ZIYA_DB_NAME', id);
        LOCK.init = scopedName('ziya-db-init', id);
        LOCK.read = scopedName('ziya-db-read', id);
        LOCK.write = scopedName('ziya-db-write', id);
        try {
            const stored = localStorage.getItem(DB_NAME_KEY);
            if (stored) console.log('Using promoted database name:', stored);
            DB_BASE_NAME = stored || DB_ROOT_NAME;
        } catch { DB_BASE_NAME = DB_ROOT_NAME; }
        currentDbName = DB_BASE_NAME;
        this.shellChannel?.close();
        this.shellChannel = openShellChannel(scopedName('ziya-db-shells', id),
            change => this.applyRemoteShellChange(change));
        this.instanceBound = true;
    }

    async init(): Promise<void> {
        if (this.initPromise) return this.initPromise;
        if (this.isUnavailable) throw new Error('IDB backing store permanently unavailable');

        this.initializing = true;
        // initPromise is assigned synchronously so concurrent callers share
        // one init even though the instance bind is asynchronous.
        this.initPromise = (async () => {
            await this._bindInstance();
            if (navigator.locks) {
                await navigator.locks.request<void>(LOCK.init, async _lock => {
                    await this._initWithLock();
                });
                return;
            }
            await this._initWithLock();
        })();
        return this.initPromise;
    }

    private async _initWithLock(): Promise<void> {
        try {
            console.debug('Initializing database...');

            if (this.db) {
                this.db.close();
                this.db = null;
            }

            // Open directly at the target version. The previous code opened an
            // unversioned "probe" connection to read the stored version, called
            // close() on it, then opened the versioned connection in the SAME
            // task. close() is asynchronous — the probe stayed in the open-
            // connection set — so it blocked its own versioned upgrade, surfacing
            // as a spurious "blocked by another tab" with no other tab present.
            // _openDatabase opens once at the target version and folds in every
            // recovery branch the probe used to feed (downgrade via VersionError,
            // backing-store corruption, Safari missing-store, zero-store reset).
            return await new Promise<void>((resolve, reject) => {
                this._openDatabase(currentVersion, false, resolve, reject);
            });
        } catch (error) {
            this.initPromise = null;
            console.error('Database initialization failed:', error);
            this.initializing = false;
            throw error;
        }
    }

    /**
     * Open the IDB connection directly at the requested version and wire up
     * all success / upgrade / error / blocked handling.
     *
     * Option (a) rewrite: there is no separate unversioned "probe" connection.
     * The previous code opened an unversioned connection to read the version,
     * called close() on it, then opened the versioned connection in the SAME
     * task. close() is asynchronous (the connection only leaves the open set
     * on a later task), so the probe blocked its own upgrade — a spurious
     * "blocked by another tab" with no other tab present. Opening straight at
     * the target version removes the self-block; every condition the probe
     * used to detect is handled here after the open instead.
     *
     * @param version    Target version, or null to open unversioned (used for
     *                   the rare downgrade fallback when the stored DB is newer
     *                   than this code's target).
     * @param storeRetry True when this is a forced reopen to recreate missing
     *                   object stores; prevents an infinite bump/reopen loop.
     */
    private _openDatabase(
        version: number | null,
        storeRetry: boolean,
        resolve: () => void,
        reject: (e: any) => void,
    ): void {
        const dbRequest = version === null
            ? indexedDB.open(currentDbName)
            : indexedDB.open(currentDbName, version);
        let upgradeCompleted = false;
        // Guard against terminal handlers firing twice (e.g. the blocked
        // timeout rejects, then the other tab closes and onsuccess fires late).
        let settled = false;
        let blockedTimer: ReturnType<typeof setTimeout> | null = null;

        dbRequest.onerror = () => {
            if (settled) return;
            const err = dbRequest.error;
            // Downgrade: code targets an older version than the stored DB.
            // Reopen unversioned to adopt the existing (higher) version rather
            // than failing with VersionError. Replaces the old probe's
            // existingVersion-vs-currentVersion comparison.
            if (err?.name === 'VersionError' && version !== null) {
                console.warn('IDB: stored version newer than code target, reopening at existing version');
                settled = true;
                this._openDatabase(null, false, resolve, reject);
                return;
            }
            // Backing-store corruption recovery (formerly the probe's onerror):
            // promote to a recovery name or delete the corrupt store. Skip only
            // SecurityError (IDB intentionally blocked: private mode / file://).
            if (err?.name !== 'SecurityError') {
                const alreadyPromoted = currentDbName !== DB_ROOT_NAME;
                if (alreadyPromoted) {
                    const nameToDelete = currentDbName;
                    const delReq = indexedDB.deleteDatabase(nameToDelete);
                    delReq.onsuccess = () => {
                        console.warn(`IDB: deleted corrupt "${nameToDelete}", retrying fresh open`);
                        persistDbName(nameToDelete); // keep using same name
                        settled = true;
                        this._initWithLock().then(resolve).catch(reject);
                    };
                    delReq.onerror = () => {
                        console.error(`IDB engine broken — could not delete "${nameToDelete}" (${err?.name ?? String(err)}). Giving up.`);
                        this.isUnavailable = true;
                        this.initPromise = null;
                        settled = true;
                        reject(err);
                    };
                    return;
                }
                const nextName = promoteDbName(currentDbName);
                if (nextName) {
                    const nameToDelete = currentDbName;
                    const delReq = indexedDB.deleteDatabase(nameToDelete);
                    delReq.onsuccess = () => {
                        console.warn(`IDB: deleted corrupt "${nameToDelete}", retrying fresh open`);
                        currentVersion = 3;
                        settled = true;
                        this._initWithLock().then(resolve).catch(reject);
                    };
                    delReq.onerror = () => {
                        console.warn(`IDB "${nameToDelete}" error (${err?.name ?? String(err)}), delete failed, promoting to "${nextName}"`);
                        currentDbName = nextName;
                        currentVersion = 3;
                        persistDbName(nextName);
                        settled = true;
                        this._initWithLock().then(resolve).catch(reject);
                    };
                    return;
                }
                console.error('IDB: all recovery slots exhausted, running in server-only mode');
                this.isUnavailable = true;
            }
            this.initPromise = null;
            settled = true;
            reject(err);
        };

        dbRequest.onblocked = () => {
            // With the self-block removed this only fires on a genuine
            // cross-tab upgrade barrier. The open request stays pending and
            // fires onsuccess automatically once the other tab closes, so we
            // just surface a toast and bound the wait.
            console.warn('IDB open blocked by another tab; waiting for it to close…');
            message.loading({ content: 'Waiting for another Ziya tab to finish loading…', key: IDB_BLOCKED_TOAST_KEY, duration: 0 });
            if (blockedTimer) clearTimeout(blockedTimer);
            blockedTimer = setTimeout(() => {
                if (settled) return;
                message.error({ content: 'Another Ziya tab is blocking this one from loading. Close other Ziya tabs and reload this page.', key: IDB_BLOCKED_TOAST_KEY, duration: 0 });
                this.initPromise = null;
                this.initializing = false;
                settled = true;
                reject(new Error('IDB open blocked by another tab (timeout)'));
            }, IDB_BLOCKED_TIMEOUT_MS);
        };

        dbRequest.onupgradeneeded = (event: IDBVersionChangeEvent) => {
            console.debug('Upgrading database schema from version', event.oldVersion, 'to', event.newVersion);
            upgradeCompleted = false;
            const db = (event.target as IDBOpenDBRequest).result;
            if (!db.objectStoreNames.contains(STORE_NAME)) {
                console.debug(`Creating ${STORE_NAME} store`);
                db.createObjectStore(STORE_NAME);
            }
            if (!db.objectStoreNames.contains('folders')) {
                console.debug('Creating folders store');
                db.createObjectStore('folders', { keyPath: 'id' });
            }
            if (!db.objectStoreNames.contains(BACKUP_STORE_NAME)) {
                console.debug(`Creating ${BACKUP_STORE_NAME} store`);
                db.createObjectStore(BACKUP_STORE_NAME);
            }
            const transaction = (event.target as IDBOpenDBRequest).transaction;
            if (transaction) {
                transaction.oncomplete = () => {
                    console.debug('Database upgrade transaction completed successfully');
                    upgradeCompleted = true;
                };
            }
        };

        dbRequest.onsuccess = () => {
            if (blockedTimer) { clearTimeout(blockedTimer); blockedTimer = null; }
            if (settled) { dbRequest.result.close(); return; }
            const db = dbRequest.result;
            message.destroy(IDB_BLOCKED_TOAST_KEY);

            const hasFolders = db.objectStoreNames.contains('folders');
            const hasConversations = db.objectStoreNames.contains(STORE_NAME);

            // Safari migration issue: folders store exists but conversations
            // store is missing — emergency recovery + reload.
            if (hasFolders && !hasConversations) {
                console.warn('Safari migration issue detected: folders store exists but conversations store is missing');
                settled = true;
                db.close();
                performEmergencyRecovery().then(() => {
                    console.log('Recovery completed, forcing page reload');
                    setTimeout(() => window.location.reload(), 100);
                }).catch(err => console.error('Auto-recovery failed:', err));
                return;
            }

            // Missing conversations store (corruption / zero stores) and we
            // haven't already retried: force a version bump so onupgradeneeded
            // recreates the schema, then reopen. storeRetry guards the loop.
            if (!hasConversations && !storeRetry) {
                const bumped = db.version + 1;
                console.warn(`Conversations store missing; forcing version bump to ${bumped} to recreate schema.`);
                settled = true;
                db.close();
                currentVersion = bumped;
                this._openDatabase(bumped, true, resolve, reject);
                return;
            }

            this.db = db;

            this.db.onversionchange = () => {
                console.warn('Database version change detected, closing connection to unblock other tabs');
                if (this.db) {
                    this.db.close();
                    this.db = null;
                    this.initPromise = null;
                }
            };

            this.db.onclose = () => {
                console.debug('Database connection closed');
                if (this.initializing && !upgradeCompleted && !this.saveInProgress) {
                    console.warn('Database closed during initialization');
                    this.initPromise = null;
                }
                this.db = null;
                this.initPromise = null;
            };

            this.initializing = false;
            settled = true;
            console.debug('Database initialized successfully:', {
                name: this.db.name,
                version: this.db.version,
                stores: Array.from(this.db.objectStoreNames)
            });

            // Migrate from bulk 'current' key to per-record storage before
            // callers read/write. Retention purge is deliberately deferred to
            // ChatContext (after shells load) to avoid starving the sidebar.
            this._migrateBulkToPerRecord().then(() => {
                resolve();
            }).catch(err => {
                console.warn('Migration from bulk storage failed (non-fatal):', err);
                resolve();
            });
        };
    }

    /**
     * One-time migration: split the single 'current' array record into
     * individual per-conversation records keyed by conversation ID.
     *
     * Old format: store has one record  { key: 'current', value: Conversation[] }
     * New format: store has N records   { key: conv.id,   value: Conversation }
     *
     * After migration the 'current' key is deleted.  All subsequent
     * reads/writes use per-ID keys.
     */
    private async _migrateBulkToPerRecord(): Promise<void> {
        if (this.migrated) return;
        if (!this.db) return;

        const tx = this.db.transaction([STORE_NAME], 'readwrite');
        this.invalidateShellCache();
        const store = tx.objectStore(STORE_NAME);

        return new Promise<void>((resolve, reject) => {
            const getReq = store.get('current');

            getReq.onerror = () => {
                // No 'current' key — already migrated or fresh DB
                this.migrated = true;
                resolve();
            };

            getReq.onsuccess = () => {
                const bulk = getReq.result;
                if (!Array.isArray(bulk) || bulk.length === 0) {
                    // Nothing to migrate (fresh DB, or already migrated)
                    this.migrated = true;
                    resolve();
                    return;
                }

                console.log(`🔄 MIGRATION: Splitting ${bulk.length} conversations from bulk 'current' key to per-record storage`);

                let written = 0;
                for (const conv of bulk) {
                    if (!conv?.id) continue;
                    store.put(conv, conv.id);
                    written++;
                }

                // Delete the old bulk record
                store.delete('current');

                console.log(`✅ MIGRATION: Wrote ${written} per-record entries, deleted 'current' key`);
                this.migrated = true;
            };

            tx.oncomplete = () => resolve();
            tx.onerror = () => {
                console.error('Migration transaction failed:', tx.error);
                // Mark as migrated anyway to prevent retry loops — the old
                // format still works, we'll try again on next restart.
                this.migrated = true;
                reject(tx.error);
            };
            // An abort with no request error (quota at commit, a forced
            // close) fires only this event; without it init never settled.
            tx.onabort = () => {
                this.migrated = true;
                reject(tx.error || new Error('Migration transaction was aborted'));
            };
        });
    }

    private validateConversations(conversations: Conversation[]): boolean {
        // Minimal validation - only check structural integrity
        // We should NEVER silently discard user data based on content
        return conversations.every(conv =>
            typeof conv === 'object' &&
            conv !== null &&
            typeof conv.id === 'string' &&
            conv.id.length > 0 &&
            Array.isArray(conv.messages)
        );
    }

    private mergeConversations(local: Conversation[], remote: Conversation[]): Conversation[] {
        const merged = new Map<string, Conversation>();

        // Don't filter out empty conversations - they're valid while waiting for first message
        const localFiltered = local;
        const remoteFiltered = remote;

        // Protect active conversations first
        const activeConvs = localFiltered.filter(conv =>
            conv.messages &&
            conv.messages.length > 0 &&
            conv.isActive !== false
        );

        console.debug('Merging conversations:', {
            localCount: localFiltered.length,
            remoteCount: remoteFiltered.length,
            activeCount: activeConvs.length,
            localIds: localFiltered.map(c => c.id),
            remoteIds: remoteFiltered.map(c => c.id)
        });

        // Add active conversations first
        activeConvs.forEach(conv => {
            merged.set(conv.id, {
                ...conv,
                _version: Date.now(),
                isActive: true
            });
        });

        // Add remaining local conversations
        localFiltered.forEach(conv => {
            if (!merged.has(conv.id)) {
                merged.set(conv.id, {
                    ...conv,
                    _version: conv._version || Date.now(),
                    isActive: conv.isActive !== false
                });
            }
        });

        // Merge remote conversations
        remoteFiltered.forEach(conv => {
            const existingConv = merged.get(conv.id);
            if (existingConv) {
                if (existingConv.isActive === false ||
                    (existingConv._version && conv._version && existingConv._version > conv._version)) {
                    return;
                }
            }
            merged.set(conv.id, {
                ...conv,
                _version: Math.max(conv._version || 0, existingConv?._version || 0, Date.now()),
                isActive: existingConv?.isActive !== false
            });
        });

        return Array.from(merged.values()).sort((a, b) => {
            if (a.isActive && !b.isActive) return -1;
            if (!a.isActive && b.isActive) return 1;
            return (b.lastAccessedAt || 0) - (a.lastAccessedAt || 0);
        });
    }

    /**
     * Run a small write under the cross-tab write lock, releasing the lock
     * if the write has not settled after SMALL_WRITE_HOLD_MS.  A write whose
     * transaction never settled held the lock for the life of the page, and
     * every later save in the tab queued behind it.  The lock only
     * serialises this app's writes; each write is one IndexedDB transaction,
     * atomic by itself, so releasing the lock while one is pending cannot
     * corrupt a record.  Waiters are not timed out: they run when the lock
     * frees.
     */
    private withBoundedWriteLock<T>(label: string, write: () => Promise<T>): Promise<T> {
        if (!navigator.locks) return write();
        return navigator.locks.request(LOCK.write, () => {
            let timer: ReturnType<typeof setTimeout> | undefined;
            const overdue = new Promise<never>((_, reject) => {
                timer = setTimeout(() => reject(new Error(
                    `IDB write (${label}) did not finish in ${SMALL_WRITE_HOLD_MS}ms; write lock released`)),
                    SMALL_WRITE_HOLD_MS);
            });
            return Promise.race([write(), overdue]).finally(() => clearTimeout(timer));
        }) as Promise<T>;
    }

    async saveConversations(conversations: Conversation[]): Promise<void> {
        const ids = conversations.map(c => c.id).filter(Boolean) as string[];
        return this.withShellsDirty(ids, () => this._saveConversationsUnmarked(conversations));
    }

    private async _saveConversationsUnmarked(conversations: Conversation[]): Promise<void> {
        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try {
                await this.init();
            } catch (error) {
                if (!this.isUnavailable) {
                    console.error('Failed to initialize database:', error);
                    try {
                        const recovered = await this.handleMissingStore();
                        if (!recovered) {
                            console.error('Failed to recover database');
                        }
                    } catch (e) {
                        console.error('Failed to handle missing store:', e);
                    }
                }
                throw new Error('Database initialization failed');
            }
            if (!this.db) throw new Error('Database not initialized');
        }

        if (navigator.locks) {
            // Only a small batch is bounded (same test as the fast path
            // below): a bulk save can legitimately run for a long time.
            const small = conversations.length <= 10
                && conversations.every(c => c?.id)
                && !conversations.some(c => (c as any)._isShell);
            const body = async () => {
                // FAST PATH: small batch with no shells — skip dedup/getAll overhead
                const hasShells = conversations.some(c => (c as any)._isShell);
                const allHaveIds = conversations.every(c => c?.id);
                if (allHaveIds && !hasShells && conversations.length <= 10) {
                    const tx = this.db!.transaction([STORE_NAME], 'readwrite');
                    const store = tx.objectStore(STORE_NAME);
                    return new Promise<void>((resolve, reject) => {
                        tx.oncomplete = () => resolve();
                        tx.onerror = () => reject(tx.error);
                        tx.onabort = () => reject(new Error('Transaction aborted'));
                        for (const conv of conversations) {
                            // Defensive: hasShells above should guarantee this never
                            // fires, but if a future change ever lets a shell reach
                            // the fast path we want to know loudly rather than
                            // silently blank message content.
                            if ((conv as any)._isShell) {
                                console.error(
                                    `🛡️ FAST_PATH_GUARD: Refusing to write shell for ${conv.id?.substring?.(0, 8)} via fast path. This indicates a regression.`,
                                    new Error('shell-in-fast-path stack')
                                );
                                continue;
                            }
                            const stripped = { ...conv } as any;
                            delete stripped._isShell;
                            delete stripped._fullMessageCount;
                            // Per-record tombstone guard (mirrors the slow path in
                            // _saveConversationsWithLock).  Without this the fast
                            // path could overwrite a populated IDB record with an
                            // empty-messages version and bump _version, stranding
                            // the user with a conversation that shows no messages
                            // on next reload (observed for conv 317c500e).  Uses
                            // the same threshold as the slow path: only preserve
                            // when existing.length > caller.length AND existing
                            // had more than 2 messages (guards against resurrecting
                            // deleted short conversations).
                            // A shrink whose dropped messages are all tombstoned on
                            // the caller's record is a deliberate delete/rewind and
                            // is written as-is (see shouldPreserveExistingMessages).
                            const guardReq = store.get(conv.id);
                            guardReq.onsuccess = () => {
                                try {
                                    const existing = guardReq.result;
                                    const existingLen = Array.isArray(existing?.messages) ? existing.messages.length : 0;
                                    const callerLen = Array.isArray(stripped.messages) ? stripped.messages.length : 0;
                                    if (shouldPreserveExistingMessages(existing?.messages, stripped)) {
                                        console.warn(
                                            `🛡️ FAST_PATH_TOMBSTONE: Preserving ${existingLen} messages ` +
                                            `for ${conv.id.substring(0, 8)} (caller had ${callerLen}). ` +
                                            `Title: "${(conv.title || '').substring(0, 60)}"`,
                                            new Error('fast-path tombstone stack')
                                        );
                                        store.put({ ...stripped, messages: existing.messages, _version: conv._version || Date.now() }, conv.id);
                                    } else {
                                        store.put({ ...stripped, _version: conv._version || Date.now() }, conv.id);
                                    }
                                } catch (e) {
                                    // Transaction may have finished/aborted between get and put.
                                    // Swallow — tx.onerror/onabort will reject the outer promise.
                                    console.debug('FAST_PATH guard put skipped (tx inactive):', e);
                                }
                            };
                            guardReq.onerror = () => {
                                // get() failed — the transaction is almost certainly aborting.
                                // Attempting store.put() here throws TransactionInactiveError
                                // synchronously and escapes as an uncaught global error.
                                try {
                                    store.put({ ...stripped, _version: conv._version || Date.now() }, conv.id);
                                } catch (e) {
                                    console.debug('FAST_PATH guard put-on-error skipped (tx inactive):', e);
                                }
                            };
                        }
                    });
                }
                try {
                    return await this._saveConversationsWithLock(conversations);
                } catch (error) {
                    // If database connection error, try to recover once
                    if (error instanceof Error &&
                        (error.message.includes('closing') || error.message.includes('InvalidStateError'))) {
                        console.warn('Database connection error, attempting recovery');
                        await this.init();
                        return await this._saveConversationsWithLock(conversations);
                    }

                    // If this is a missing store error, attempt recovery
                    if (error instanceof Error &&
                        error.name === 'NotFoundError' &&
                        error.message.includes('object stores was not found')) {
                        console.warn('Missing store during save, attempting recovery');
                        const recovered = await this.handleMissingStore();
                        if (!recovered) {
                            console.error('Failed to recover database during save');
                            // Try emergency recovery as a last resort
                            await this.forceReset();
                            await this.init();

                            // Force reload to reinitialize everything
                            setTimeout(() => {
                                window.location.reload();
                            }, 100);
                        }
                        return this._saveConversationsWithLock(conversations);
                    }
                    throw error;
                }
            };
            return small
                ? this.withBoundedWriteLock('saveConversations', body)
                : navigator.locks.request(LOCK.write, body);
        }
        return this._saveConversationsWithLock(conversations);
    }

    private async _saveConversationsWithLock(conversations: Conversation[]): Promise<void> {
        console.debug('Starting _saveConversationsWithLock with', conversations.length, 'conversations');

        // CRITICAL: Deduplicate conversations before saving
        const deduped = new Map<string, Conversation>();
        const shellMetadataUpdates = new Map<string, Conversation>();
        conversations.forEach(conv => {
            // CRITICAL: Strip shell markers before persisting — they are
            // transient metadata that must never reach IndexedDB.
            // Also reject shell conversations outright if they would
            // downgrade the message count (data loss prevention).
            if ((conv as any)._isShell) {
                const fullCount = (conv as any)._fullMessageCount || 0;
                // Shells ALWAYS have stripped message content (content: '').
                // Writing them to IDB blanks the real content even when
                // messages.length matches _fullMessageCount (short chats) or
                // when _fullMessageCount got cleared upstream.  Block
                // unconditionally and route through the metadata-only merge
                // path so folderId/version/lastAccessedAt are still persisted.
                // Capture a stack so we can identify which caller fed a shell
                // into queueSave — shells should never reach persistence paths
                // and the caller is the real bug to fix.
                console.warn(
                    `🛡️ SAVE_GUARD: Blocking shell write for ${conv.id.substring(0, 8)} (messages=${conv.messages.length}, fullCount=${fullCount}). Metadata will be merged separately.`,
                    new Error('shell-write-caller stack')
                );
                shellMetadataUpdates.set(conv.id, conv);
                return; // Skip this conversation entirely — IDB keeps the full record
            }

            const existing = deduped.get(conv.id);
            if (!existing) {
                deduped.set(conv.id, conv);
            } else if ((conv as any)._isShell && !(existing as any)._isShell) {
                // Never let a shell overwrite a non-shell entry in the same batch
                console.warn(`🛡️ DEDUP_GUARD: Keeping non-shell version of ${conv.id.substring(0, 8)} (shell had ${conv.messages?.length || 0}, non-shell has ${existing.messages?.length || 0})`);
            } else {
                // Keep the one with more messages or newer version
                const existingMsgCount = existing.messages?.length || 0;
                const currentMsgCount = conv.messages?.length || 0;
                const existingVersion = existing._version || 0;
                const currentVersion = conv._version || 0;

                if (currentMsgCount > existingMsgCount ||
                    (currentMsgCount === existingMsgCount && currentVersion > existingVersion)) {
                    console.warn('🔄 Replacing duplicate conversation:', conv.id.substring(0, 8),
                        `(${existingMsgCount} -> ${currentMsgCount} messages)`);
                    deduped.set(conv.id, conv);
                } else {
                    console.warn('⚠️ Skipping duplicate conversation:', conv.id.substring(0, 8),
                        `(keeping ${existingMsgCount} messages, discarding ${currentMsgCount})`);
                }
            }
        });

        const uniqueConversations = Array.from(deduped.values());
        if (uniqueConversations.length !== conversations.length) {
            console.warn(`🔧 Deduplicated: ${conversations.length} -> ${uniqueConversations.length} conversations`);
        }

        // Check if database is available and not closing
        if (!this.db || this.initializing) {
            console.warn('Database not ready, attempting to initialize');
            await this.init();
            if (!this.db) throw new Error('Database initialization failed');
        }

        if (this.saveInProgress) {
            console.warn('Save already in progress, skipping');
            return;
        }

        this.saveInProgress = true;
        let saveCompleted = false;

        // Check if the store exists before attempting to save
        if (!this.db.objectStoreNames.contains(STORE_NAME)) {
            console.error('Cannot save - conversations store not found');
            this.saveInProgress = false;
            throw new Error('Conversations store not found');
        }

        try {
            // Merge metadata from blocked shell writes onto existing IDB records.
            // This ensures folderId, _version, lastAccessedAt etc. are persisted
            // even when the SAVE_GUARD blocks the full conversation write to
            // protect against message data loss.
            if (shellMetadataUpdates.size > 0) {
                const metaTx = this.db!.transaction([STORE_NAME], 'readwrite');
                const metaStore = metaTx.objectStore(STORE_NAME);
                for (const [id, shellConv] of shellMetadataUpdates) {
                    const getReq = metaStore.get(id);
                    getReq.onsuccess = () => {
                        const existing = getReq.result;
                        if (existing) {
                            existing.folderId = shellConv.folderId;
                            existing._version = shellConv._version || existing._version;
                            existing.lastAccessedAt = shellConv.lastAccessedAt || existing.lastAccessedAt;
                        existing.groupId = (shellConv as any).groupId !== undefined ? (shellConv as any).groupId : existing.groupId;
                            existing.isGlobal = shellConv.isGlobal !== undefined ? shellConv.isGlobal : existing.isGlobal;
                            metaStore.put(existing, id);
                            console.log(`🔧 SAVE_GUARD: Merged metadata for ${id.substring(0, 8)} (folderId: ${shellConv.folderId})`);
                        }
                    };
                }
                await new Promise<void>((resolve, reject) => {
                    metaTx.oncomplete = () => resolve();
                    metaTx.onerror = () => reject(metaTx.error);
                    metaTx.onabort = () => reject(metaTx.error || new Error('Transaction was aborted'));
                });
            }

            const tx = this.db!.transaction([STORE_NAME], 'readwrite');
            console.debug('Transaction created successfully');
            const store = tx.objectStore(STORE_NAME);

            return new Promise<void>((resolve, reject) => {
                console.debug('📝 Conversations being saved:', uniqueConversations.length);

                const conversationsToSave = uniqueConversations.map(conv => ({
                    ...conv,
                    _version: conv._version || Date.now(),
                    messages: conv.messages.map(msg => ({
                        ...msg,
                        _timestamp: msg._timestamp || Date.now()
                    })),
                    lastAccessedAt: conv.lastAccessedAt || Date.now(),
                    isActive: conv.isActive !== false
                }));

                // Write each conversation as its own record with per-record guard
                for (const conv of conversationsToSave) {
                    const guardReq = store.get(conv.id);
                    guardReq.onsuccess = () => {
                        try {
                            const existing = guardReq.result;
                            // Per-record message-count guard.  A tombstoned shrink
                            // (delete / rewind) is a deliberate write and goes through.
                            if (existing?.id
                                && shouldPreserveExistingMessages(existing.messages, conv)) {
                                console.warn(
                                    `🛡️ IDB_WRITE_GUARD: Preserving ${existing.messages.length} messages ` +
                                    `for ${conv.id.substring(0, 8)} (caller had ${conv.messages?.length || 0})`
                                );
                                store.put({ ...conv, messages: existing.messages }, conv.id);
                            } else {
                                store.put(conv, conv.id);
                            }
                        } catch (e) {
                            // Transaction may have finished between get and put.
                            console.debug('SAVE_GUARD put skipped (tx inactive):', e);
                        }
                    };
                    guardReq.onerror = () => {
                        // get() failed — transaction is likely aborting.  Synchronous
                        // put() would throw TransactionInactiveError and escape globally.
                        try {
                            store.put(conv, conv.id);
                        } catch (e) {
                            console.debug('SAVE_GUARD put-on-error skipped (tx inactive):', e);
                        }
                    };
                }

                // Also clean up legacy 'current' key if it still exists
                // (belt-and-suspenders alongside migration)
                try { store.delete('current'); } catch { /* ignore */ }

                tx.oncomplete = () => {
                    saveCompleted = true;
                    console.debug('Save completed:', conversationsToSave.length, 'conversations');
                    resolve();
                };

                tx.onerror = () => {
                    console.error('Transaction error:', tx.error);
                    // Provide more specific error information
                    const errorMsg = tx.error?.message || 'Unknown transaction error';
                    reject(new Error(`Transaction failed: ${errorMsg}`));
                };

                tx.onabort = () => {
                    console.error('Transaction aborted');
                    reject(new Error('Transaction was aborted'));
                };
            });
        } finally {
            this.saveInProgress = false;
        }
    }

    // Add a method to restore from backup if needed
    async restoreFromBackup(): Promise<Conversation[]> {
        // Server-side recovery: INIT_SYNC in ChatContext fetches from
        // /api/v1/projects/{pid}/chats and merges into IndexedDB.
        // This method is a last-resort fallback that returns empty —
        // the real recovery happens in ChatContext's initialization flow.
        console.warn('restoreFromBackup called — server sync in ChatContext handles recovery');
        try {
            // Clean up legacy localStorage backup if it exists
            localStorage.removeItem('ZIYA_CONVERSATION_BACKUP');
        } catch (e) {
            // Ignore — localStorage may not be available
        }

        // Return empty array if no backup or error
        return [];
    }

    /**
     * Read a single conversation by ID.  O(1) with per-record storage.
     */
    async getConversation(id: string): Promise<Conversation | null> {
        // A stalled cache read must not block on-open hydration or shell
        // recovery forever. Include initialization and lock acquisition in
        // the deadline, not just store.get(). Null means no usable cache
        // result; callers can still ask the server.
        return new Promise(resolve => {
            let settled = false;
            let tx: IDBTransaction | undefined;
            let releaseRead: (() => void) | undefined;
            const controller = new AbortController();
            const finish = (record: Conversation | null) => {
                if (settled) return;
                settled = true;
                clearTimeout(timer);
                resolve(record);
            };
            const timer = setTimeout(() => {
                console.warn(`IDB read timed out for ${id}; allowing server fallback`);
                finish(null);
                // Cancel only this request. Never close/reset the shared
                // database or abort another conversation's transaction.
                controller.abort();
                try { tx?.abort(); } catch { /* already completed */ }
                releaseRead?.();
            }, 8_000);

            const readFn = (): Promise<void> => new Promise(done => {
                releaseRead = done;
                // Initialization or a lock grant can arrive after timeout.
                if (settled) { done(); return; }
                try {
                    tx = this.db!.transaction([STORE_NAME], 'readonly');
                    tx.oncomplete = () => { finish(null); done(); };
                    tx.onabort = tx.onerror = () => { finish(null); done(); };
                    const request = tx.objectStore(STORE_NAME).get(id);
                    request.onsuccess = () => {
                        const result = request.result;
                        finish(result && result.id && Array.isArray(result.messages)
                            ? result : null);
                        done();
                    };
                    request.onerror = () => { finish(null); done(); };
                } catch {
                    finish(null);
                    done();
                }
            });

            const run = async () => {
                if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
                    await this.init();
                }
                if (settled) return;
                if (!this.db) { finish(null); return; }
                if (navigator.locks) {
                    await navigator.locks.request(LOCK.read,
                        { mode: 'shared', signal: controller.signal }, readFn);
                } else {
                    await readFn();
                }
            };
            void run().catch(() => finish(null));
        });
    }

    /**
     * Write a single conversation.  Includes a per-record message-count
     * guard to prevent regressions.
     */
    async saveConversation(conversation: Conversation): Promise<void> {
        return this.withShellsDirty(
            conversation?.id ? [conversation.id] : [],
            () => this._saveConversationUnmarked(conversation));
    }

    private async _saveConversationUnmarked(conversation: Conversation): Promise<void> {
        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try { await this.init(); } catch { throw new Error('Database not initialized'); }
            if (!this.db) throw new Error('Database not initialized');
        }

        const writeFn = async (): Promise<void> => {
            const tx = this.db!.transaction([STORE_NAME], 'readwrite');
            const store = tx.objectStore(STORE_NAME);

        // Strip transient shell markers — they must never reach IndexedDB.
        // saveConversations (bulk path) already blocks shell writes;
        // this single-record path needs the same protection.
        // Capture the flag first: the guard below needs to know the caller
        // passed a shell (content-stripped, max 2 messages) so it can
        // preserve existing messages unconditionally.  The count-based
        // heuristic alone misses the case where the existing record has
        // ≤2 messages — equal counts let the shell's blanked content
        // overwrite real content.
        const wasShell = !!(conversation as any)._isShell;
        const toWrite = { ...conversation } as any;
        delete toWrite._isShell;
        delete toWrite._fullMessageCount;
        conversation = toWrite;

            // Per-record guard: check existing message count before overwriting
            const getReq = store.get(conversation.id);
            getReq.onsuccess = () => {
                try {
                    const existing = getReq.result;
                    // Shell: preserve unconditionally (content is stripped).
                    // Full record: preserve only an UNEXPLAINED shrink — a
                    // delete / rewind tombstones what it drops and is written.
                    const preserve = wasShell
                        ? (existing?.messages?.length > 0)
                        : shouldPreserveExistingMessages(existing?.messages, conversation);
                    if (preserve) {
                        console.warn(
                            `🛡️ SAVE_GUARD: Preserving ${existing.messages.length} messages ` +
                            `for ${conversation.id.substring(0, 8)} (caller had ${conversation.messages?.length || 0})`
                        );
                        conversation = { ...conversation, messages: existing.messages };
                    }
                    store.put(conversation, conversation.id);
                } catch (e) {
                    console.debug('saveConversation guard put skipped (tx inactive):', e);
                }
            };
            getReq.onerror = () => {
                // get() failed — transaction is likely aborting.
                try {
                    store.put(conversation, conversation.id);
                } catch (e) {
                    console.debug('saveConversation put-on-error skipped (tx inactive):', e);
                }
            };

            return new Promise<void>((resolve, reject) => {
                tx.oncomplete = () => resolve();
                tx.onerror = () => reject(tx.error);
                // An abort with no request error (quota at commit, a forced
                // close) fires only this event.
                tx.onabort = () => reject(tx.error || new Error('Transaction was aborted'));
            });
        };

        return this.withBoundedWriteLock('saveConversation', writeFn);
    }

    /**
     * Persist that a conversation has been read (hasUnreadResponse = false).
     *
     * loadConversation clears the flag in React state only, and queueSave
     * writes just the ids it is given, so without this the cleared flag
     * reached IDB only when that conversation was next saved for some other
     * reason, and the checkmark came back on reload.  Patches the one IDB
     * record, the in-memory shell cache and the localStorage shell snapshot
     * (what a reload within five minutes seeds from).  The version stamp and
     * access time are left alone; see utils/unreadState.ts.
     * Returns true if the IDB record was changed.
     */
    async markConversationRead(id: string): Promise<boolean> {
        if (this.shellCache) {
            const cached = withUnreadCleared(this.shellCache.get(id));
            if (cached) this.shellCache.set(id, cached);
        }
        try {
            const patched = clearUnreadInShellSnapshot(
                localStorage.getItem(this.shellCacheLSKey), id);
            if (patched) localStorage.setItem(this.shellCacheLSKey, patched);
        } catch {
            // localStorage may be full or blocked; not fatal.
        }

        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try { await this.init(); } catch { return false; }
            if (!this.db) return false;
        }

        const writeFn = (): Promise<boolean> => new Promise<boolean>((resolve) => {
            let wrote = false;
            const tx = this.db!.transaction([STORE_NAME], 'readwrite');
            const store = tx.objectStore(STORE_NAME);
            const req = store.get(id);
            req.onsuccess = () => {
                const existing = req.result;
                // Same validity check getConversation applies.
                if (!existing?.id || !Array.isArray(existing.messages)) return;
                const next = withUnreadCleared(existing);
                if (!next) return;
                try {
                    store.put(next, id);
                    wrote = true;
                } catch (e) {
                    console.debug('markConversationRead put skipped (tx inactive):', e);
                }
            };
            tx.oncomplete = () => resolve(wrote);
            tx.onerror = () => resolve(false);
            tx.onabort = () => resolve(false);
        });

        return this.withBoundedWriteLock('markConversationRead', writeFn);
    }

    /**
     * Delete a single conversation by ID.
     */
    async deleteConversation(id: string): Promise<void> {
        this.markShellDirty(id);  // Refresh on next read will see the deletion (store.get returns undefined → cache.delete).
        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try { await this.init(); } catch { return; }
            if (!this.db) return;
        }

        const tx = this.db.transaction([STORE_NAME], 'readwrite');
        const store = tx.objectStore(STORE_NAME);
        store.delete(id);

        return new Promise<void>((resolve, reject) => {
            tx.oncomplete = () => { this.markShellDirty(id); resolve(); };
            tx.onerror = () => reject(tx.error);
            tx.onabort = () => reject(tx.error || new Error('Transaction was aborted'));
        });
    }

    async getConversations(): Promise<Conversation[]> {
        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try {
                await this.init();
            } catch (error) {
                if (!this.isUnavailable) {
                    console.warn('Failed to initialize database, returning empty conversations array');
                    console.error('Failed to initialize database:', error);
                }
                return this.restoreFromBackup();
            }
            if (!this.db) throw new Error('Database not initialized');
        }

        if (navigator.locks) {
            return navigator.locks.request(LOCK.read, { mode: 'shared' }, async _lock => {
                return this._getConversationsWithLock();
            });
        }
        return this._getConversationsWithLock();
    }

    private async _getConversationsWithLock(): Promise<Conversation[]> {
        if (!this.db) {
            console.warn('Database not initialized in _getConversationsWithLock');
            return [];
        }

        // Check if the store exists
        if (!this.db.objectStoreNames.contains(STORE_NAME)) {
            console.warn(`${STORE_NAME} store not found, attempting recovery`);
            const recovered = await this.handleMissingStore();
            if (recovered) {
                return this.getConversations(); // Try again with recovered database
            }
            return this.restoreFromBackup(); // Try to restore from backup
        }

        let tx;
        try {
            tx = this.db.transaction([STORE_NAME], 'readonly');
        } catch (error) {
            console.error('Error creating transaction:', error);
            const recovered = await this.handleMissingStore();
            if (recovered) {
                return this.getConversations(); // Try again with recovered database
            }
            return this.restoreFromBackup(); // Try to restore from backup
        }

        const store = tx.objectStore(STORE_NAME);

        return new Promise<Conversation[]>((resolve, reject) => {
            const request = store.getAll();

            request.onsuccess = () => {
                const allRecords = request.result || [];
                // getAll() returns every record in the store.  Filter to
                // valid conversation objects — skip legacy 'current' array
                // (if migration hasn't run yet) and any other artifacts.
                const conversations: Conversation[] = [];
                for (const record of allRecords) {
                    if (!record || typeof record !== 'object') continue;
                    if (Array.isArray(record)) continue;
                    if (record.id && typeof record.id === 'string' && Array.isArray(record.messages)) {
                        conversations.push(record);
                    }
                }

                if (conversations.length > 0) {
                    resolve(conversations);
                } else {
                    this.restoreFromBackup().then(backup =>
                        resolve(backup.length > 0 ? backup : [])
                    ).catch(() => resolve([]));
                }
            };

            request.onerror = () => {
                reject(request.error);
            };
        });
    }

    /**
     * Load conversations without message content — only metadata needed for
     * the sidebar, folder tree, and routing.  Messages for the active
     * conversation are loaded on-demand by the full getConversations() path
     * or by the server sync that fetches individual chats.
     */
    async getConversationShells(): Promise<Conversation[]> {
        // Cache structure: Map<id, shell>.  Two refresh modes:
        //   1. Full rebuild: cursor-scan every record (cold path).
        //   2. Incremental: re-read only IDs in shellCacheDirtyIds via
        //      store.get(id), patch the cache, then return.
        //
        // Shallow-clone each shell on the way out so callers
        // that mutate fields on returned objects (e.g. ChatContext's sync
        // merge patches messages onto local entries) don't poison the cache
        // for subsequent reads.  The clone is cheap because shells already
        // have message bodies stripped.

        const cacheNow = Date.now();
        const ttlMs = this.shellChannel
            ? ConversationDB.SHELL_CACHE_CHANNEL_TTL_MS
            : ConversationDB.SHELL_CACHE_TTL_MS;
        const ttlExpired = cacheNow - this.shellCacheTs >= ttlMs;

        // Fast path: cache valid, no dirty IDs.
        if (this.shellCache !== null
            && !ttlExpired
            && this.shellCacheDirtyIds.size === 0) {
            return Array.from(this.shellCache.values()).map(c => ({ ...c }));
        }

        if (!this.db || !this.db.objectStoreNames.contains(STORE_NAME)) {
            try { await this.init(); } catch { return []; }
            if (!this.db) return [];
        }

        // Incremental refresh: cache is fresh enough, but some IDs are dirty.
        // Re-read only those IDs from IDB and patch in place.
        if (this.shellCache !== null && !ttlExpired) {
            const dirty = Array.from(this.shellCacheDirtyIds);
            this.shellCacheDirtyIds.clear();
            const refreshFn = async (): Promise<void> => {
                const tx = this.db!.transaction([STORE_NAME], 'readonly');
                const store = tx.objectStore(STORE_NAME);
                await Promise.all(dirty.map(id => new Promise<void>((resolveOne) => {
                    const req = store.get(id);
                    req.onsuccess = () => {
                        const result = req.result;
                        if (!result) {
                            // Record was deleted between mutation and read.
                            this.shellCache!.delete(id);
                        } else {
                            const shell = stripToShell(result);
                            if (shell) this.shellCache!.set(id, shell);
                            else this.shellCache!.delete(id);
                        }
                        resolveOne();
                    };
                    req.onerror = () => resolveOne();  // Skip on error; will refresh next cycle.
                })));
                return new Promise<void>((resolve) => {
                    tx.oncomplete = () => resolve();
                    tx.onerror = () => resolve();
                });
            };
            if (navigator.locks) {
                await navigator.locks.request(LOCK.read, { mode: 'shared' }, () => refreshFn());
            } else {
                await refreshFn();
            }
            this.shellCacheTs = cacheNow;
            this._persistShellCacheToLS();
            return Array.from(this.shellCache.values()).map(c => ({ ...c }));
        }

        // Before running the expensive full cursor scan, check if localStorage
        // has a recent snapshot we can use instead.
        //
        // Skipped when mutations are pending.  The snapshot predates anything
        // recorded in shellCacheDirtyIds, and unlike the incremental path
        // above this branch does not re-read those ids — so serving it hands
        // back the pre-mutation record (a renamed conversation reverting to
        // its old title).  The staleness is also self-perpetuating:
        // _seedShellCacheFromLS restores shellCacheTs to the snapshot's own
        // timestamp, which is already past SHELL_CACHE_TTL_MS, so the tiers
        // above stay disabled and every subsequent call re-seeds the same
        // stale data until the snapshot ages out of the 5-minute window.
        // The full scan below is the correct source in that case, and it
        // clears the dirty set, so this costs one scan rather than one per call.
        if (this.shellCacheDirtyIds.size === 0 && this._seedShellCacheFromLS()) {
            bumpFlightCounter('shellLsSeed');
            return Array.from(this.shellCache!.values()).map(c => ({ ...c }));
        }

        // Full rebuild: cursor-scan everything (cold start, TTL expired,
        // or cache was explicitly invalidated).
        const readFn = async (): Promise<Conversation[]> => {
            const tx = this.db!.transaction([STORE_NAME], 'readonly');
            const store = tx.objectStore(STORE_NAME);
            const shells: Conversation[] = [];

            return new Promise<Conversation[]>((resolve) => {
                const cursorReq = store.openCursor();

                cursorReq.onsuccess = () => {
                    const cursor = cursorReq.result;
                    if (!cursor) {
                        // Cursor exhausted — return collected shells
                        resolve(shells);
                        return;
                    }

                    const conv = cursor.value;
                    const shell = stripToShell(conv);
                    if (shell) shells.push(shell);

                    cursor.continue();
                };

                cursorReq.onerror = () => resolve([]);
            });
        };

        // Ids marked while the scan runs belong to writes it may not have
        // seen, so only the ids that were dirty before it are cleared.
        const dirtyBeforeScan = Array.from(this.shellCacheDirtyIds);
        const shells = navigator.locks
            ? await navigator.locks.request(LOCK.read, { mode: 'shared' }, () => readFn())
            : await readFn();
        // Every record's message bodies were cloned to build this list.
        bumpFlightCounter('shellFullScan');
        this.shellCache = new Map(shells.map(s => [s.id, s]));
        this.shellCacheTs = Date.now();
        for (const id of dirtyBeforeScan) this.shellCacheDirtyIds.delete(id);
        this._persistShellCacheToLS();
        // Return a clone so caller mutations don't affect the cached copy.
        return shells.map(c => ({ ...c }));
    }

    private async handleMissingStore(): Promise<boolean> {
        // When the backing store is permanently unavailable, don't log or retry.
        if (this.isUnavailable) return false;

        console.warn('Handling missing store issue (seen in Safari migration)');

        // Close any existing connection
        if (this.db) {
            this.db.close();
            this.db = null;
        }

        // Force version increment to trigger schema recreation
        currentVersion++;
        this.initPromise = null;
        localStorage.removeItem(DB_NAME_KEY); // Clear any custom DB name

        try {
            // Reinitialize with new version
            await this.init();

            // Check if we have the required stores now
            if (this.db &&
                (this.db as IDBDatabase).objectStoreNames.contains(STORE_NAME) &&
                (this.db as IDBDatabase).objectStoreNames.contains('folders')) {

                console.log('Database recovery successful - schema restored with version', (this.db as any).version);
                return true;
            }

            console.warn('Recovery attempt failed - stores still missing');
            return false;
        } catch (error) {
            console.error('Error during store recovery:', error);
            return false;
        }
    }

    async exportConversations(): Promise<string> {
        if (navigator.locks) {
            return navigator.locks.request(LOCK.read, { mode: 'shared' }, async _lock => {
                return this._exportConversations();
            });
        }
        return this._exportConversations();
    }
    private async _exportConversations(): Promise<string> {
        if (!this.db) {
            throw new Error('Database not initialized');
        }
        try {
            const tx = this.db.transaction([STORE_NAME], 'readonly');
            const store = tx.objectStore(STORE_NAME);
            const request = store.getAll();
            return new Promise((resolve, reject) => {
                request.onsuccess = () => {
                    const allRecords = request.result || [];
                    // Filter to valid conversation objects
                    const activeConversations = allRecords.filter(record =>
                        record &&
                        !Array.isArray(record) &&
                        record.id &&
                        typeof record.id === 'string' &&
                        Array.isArray(record.messages) &&
                        record.isActive !== false
                    );

                    // Also export folders to maintain hierarchy
                    this.getFolders().then(folders => {
                        const exportData = {
                            version: '1.0',
                            exportDate: new Date().toISOString(),
                            conversations: activeConversations,
                            folders: folders
                        };
                        resolve(JSON.stringify(exportData, null, 2));
                    }).catch(error => {
                        console.warn('Failed to export folders, exporting conversations only:', error);
                        // Fallback to conversations only for backward compatibility
                        resolve(JSON.stringify(activeConversations, null, 2));
                    });
                };
                request.onerror = () => reject(request.error);
            });
        } catch (error) {
            throw new Error(`Export failed: ${error instanceof Error ? error.message : 'Unknown error'}`);
        }
    }

    async importConversations(data: string, importRootFolderId?: string): Promise<void> {
        if (navigator.locks) {
            return navigator.locks.request(LOCK.write, async _lock => {
                return this._importConversations(data, importRootFolderId);
            });
        }
        return this._importConversations(data, importRootFolderId);
    }

    private validateImportedConversation(conv: any): boolean {
        return !!(
            conv &&
            typeof conv === 'object' &&
            conv.id &&
            typeof conv.id === 'string' &&
            conv.id.length > 0 &&
            conv.title &&
            typeof conv.title === 'string' &&
            conv.messages &&
            Array.isArray(conv.messages)
        );
    }

    private async _importConversations(data: string, importRootFolderId?: string): Promise<void> {
        if (!this.db) {
            throw new Error('Database not initialized');
        }
        try {
            // Parse and validate the imported data
            const parsedData = JSON.parse(data);
            let importedConversations: Conversation[] = [];
            let importedFolders: ConversationFolder[] = [];

            // Handle both old format (array of conversations) and new format (object with conversations and folders)
            if (Array.isArray(parsedData)) {
                // Old format - just conversations
                importedConversations = parsedData;
                console.log('Importing legacy format:', data.length, 'conversations');

                // Validate all conversations before importing
                importedConversations = importedConversations.filter(c => {
                    const valid = this.validateImportedConversation(c);
                    if (!valid) console.warn('⚠️ Skipping invalid conversation:', c.id?.substring(0, 8) || 'no-id');
                    return valid;
                });
            } else if (parsedData && typeof parsedData === 'object') {
                // New format - object with conversations and folders
                if (parsedData.conversations && Array.isArray(parsedData.conversations)) {
                    importedConversations = parsedData.conversations;
                }
                if (parsedData.folders && Array.isArray(parsedData.folders)) {
                    importedFolders = parsedData.folders;
                }
                console.log('Importing new format with folders:', {
                    conversations: importedConversations.length,
                    folders: importedFolders.length
                });

                // Validate all conversations
                const invalidCount = importedConversations.length;
                importedConversations = importedConversations.filter(c => {
                    const valid = this.validateImportedConversation(c);
                    if (!valid) console.warn('⚠️ Skipping invalid conversation:', c.id?.substring(0, 8) || 'no-id');
                    return valid;
                });

                if (importedConversations.length < invalidCount) {
                    console.warn(`⚠️ IMPORT: Filtered out ${invalidCount - importedConversations.length} invalid conversations`);
                }
            } else {
                throw new Error('Invalid import format - expected array or object with conversations');
            }

            // Get existing conversations to prevent duplicates
            const existingConversations = await this.getConversations();
            const existingIds = new Set(existingConversations.map(c => c.id));

            // Only import conversations that don't already exist
            const newConversations = importedConversations.filter(c => !existingIds.has(c.id));
            const duplicateCount = importedConversations.length - newConversations.length;

            if (duplicateCount > 0) {
                console.warn(`⚠️ IMPORT: Skipping ${duplicateCount} duplicate conversations`);
            }

            if (newConversations.length === 0) {
                console.log('ℹ️ IMPORT: No new conversations to import');
                return;
            }

            // Ensure all imported conversations are marked as active with explicit versions
            // Build folder ID remapping when importing under a root folder.
            // Every imported folder gets a fresh UUID so re-importing the same
            // file twice doesn't collide.  Parent references are rewritten to
            // preserve the original hierarchy underneath importRootFolderId.
            const folderIdMap = new Map<string, string>();
            if (importRootFolderId && importedFolders.length > 0) {
                for (const folder of importedFolders) {
                    folderIdMap.set(folder.id, uuidv4());
                }
            }

            const processedConversations = newConversations.map(conv => ({
                ...conv,
                isActive: true,
                _version: conv._version || Date.now(),
                // Always stamp lastAccessedAt to now. The original value reflects
                // when the conversation was last used before export — which may be
                // months old. The server's retention policy uses lastActiveAt
                // (derived from lastAccessedAt) to decide expiry, so an old
                // timestamp causes the server to delete the conversation on its
                // first sync. Stamping now correctly records "user just imported this".
                lastAccessedAt: Date.now(),
                folderId: importRootFolderId
                    ? (conv.folderId && folderIdMap.has(conv.folderId)
                        ? folderIdMap.get(conv.folderId)
                        : importRootFolderId)
                    : conv.folderId
            }));

            // Final validation
            const validConversations = processedConversations.filter(conv =>
                this.validateConversations([conv])
            );

            if (validConversations.length === 0) {
                console.warn('⚠️ IMPORT: No valid conversations after filtering');
                return;
            }

            console.log(`📥 IMPORT: Validated ${validConversations.length} conversations for import`);

            // Import folders first (if any)
            if (importedFolders.length > 0 && importRootFolderId && folderIdMap.size > 0) {
                // Remap folder IDs and reparent under the import root folder,
                // preserving the original hierarchy as sub-folders.
                console.log(`📁 IMPORT: Remapping ${importedFolders.length} folders under import root`);

                for (const folder of importedFolders) {
                    const newId = folderIdMap.get(folder.id);
                    if (!newId) continue;

                    const newParentId = folder.parentId && folderIdMap.has(folder.parentId)
                        ? folderIdMap.get(folder.parentId)!
                        : importRootFolderId;

                    try {
                        await this.saveFolder({
                            ...folder,
                            id: newId,
                            parentId: newParentId,
                            createdAt: folder.createdAt || Date.now(),
                            updatedAt: Date.now()
                        });
                    } catch (error) {
                        console.warn(`Failed to import folder ${folder.name}:`, error);
                    }
                }
            } else if (importedFolders.length > 0) {
                // No import root — legacy behaviour: import folders as-is, skip duplicates
                const existingFolders = await this.getFolders();
                const existingFolderIds = new Set(existingFolders.map(f => f.id));
                const newFolders = importedFolders.filter(f => !existingFolderIds.has(f.id));
                console.log(`📁 IMPORT: Adding ${newFolders.length} new folders (legacy mode)`);
                for (const folder of newFolders) {
                    try {
                        await this.saveFolder({
                            ...folder,
                            createdAt: folder.createdAt || Date.now(),
                            updatedAt: Date.now()
                        });
                    } catch (error) {
                        console.warn(`Failed to import folder ${folder.name}:`, error);
                    }
                }
            }

            // Write imported conversations as individual records
            const tx = this.db.transaction([STORE_NAME], 'readwrite');
            this.invalidateShellCache();
            const store = tx.objectStore(STORE_NAME);

            for (const conv of validConversations) {
                store.put(conv, conv.id);
            }

            return new Promise((resolve, reject) => {
                tx.oncomplete = () => {
                    console.log(`✅ IMPORT COMPLETE: Wrote ${validConversations.length} conversations`);
                    resolve();
                };

                tx.onerror = () => {
                    console.error('❌ Import transaction failed:', tx.error);
                    reject(tx.error);
                };
                // A quota failure at commit fires only this event.  Without
                // it the import never settled and kept the cross-tab write
                // lock, so no tab could save to IndexedDB until this one was
                // reloaded.
                tx.onabort = () => {
                    console.error('❌ Import transaction aborted:', tx.error);
                    reject(tx.error || new Error('Import transaction was aborted'));
                };
            });
        } catch (error) {
            console.error('Import error:', error);
            throw new Error(error instanceof Error ? error.message : 'Failed to import conversations');
        }
    }

    async getFolders(): Promise<ConversationFolder[]> {
        if (!this.db) {
            try {
                await this.init();
            } catch (error) {
                if (!this.isUnavailable) console.error('Failed to initialize database:', error);
                return [];
            }
        }

        try {
            // Check if the 'folders' object store exists
            if (!this.db!.objectStoreNames.contains('folders')) {
                console.warn("Folders object store doesn't exist yet. Will be created on next database upgrade.");
                return [];
            } else {
                return new Promise((resolve, reject) => {
                    const tx = this.db!.transaction('folders', 'readonly');
                    const store = tx.objectStore('folders');
                    const request = store.getAll();
                    request.onsuccess = () => resolve(request.result || []);
                    request.onerror = () => reject(request.error);
                });
            }
        } catch (error) {
            console.error('Error getting folders:', error);
            return [];
        }
    }

    async saveFolder(folder: ConversationFolder): Promise<void> {
        if (!this.db) await this.init();

        // Check if the 'folders' object store exists
        if (!this.db!.objectStoreNames.contains('folders')) {
            console.warn("Folders object store doesn't exist yet. Cannot save folder until database is upgraded.");
            return;
        }

        return new Promise<void>((resolve, reject) => {
            const tx = this.db!.transaction('folders', 'readwrite');
            const store = tx.objectStore('folders');
            const request = store.put(folder);

            request.onsuccess = () => {
                // signal other tabs that folder data has changed
                try {
                    localStorage.setItem('ziyaDbLastFolderUpdate', Date.now().toString());
                } catch (e) { console.warn("Could not signal folder update via localStorage", e); }
                resolve();
            };
            request.onerror = () => reject(request.error);
            tx.oncomplete = () => resolve();
        });
    }

    async deleteFolder(id: string): Promise<void> {
        await this.init();

        try {
            // Delete the folder
            const tx = this.db!.transaction('folders', 'readwrite');
            const store = tx.objectStore('folders');
            await store.delete(id);
            const request = store.delete(id);

            await new Promise<void>((resolve, reject) => { // Wrap in promise for async/await
                request.onsuccess = () => {
                    // Signal other tabs that folder data has changed
                    try {
                        localStorage.setItem('ziyaDbLastFolderUpdate', Date.now().toString());
                    } catch (e) { console.warn("Could not signal folder update via localStorage", e); }
                    resolve();
                };
                request.onerror = () => reject(request.error);
            });

            console.log(`Folder ${id} deleted from database`);
        } catch (error) {
            console.error(`Error deleting folder ${id}:`, error);
            throw error;
        }
    }

    async moveConversationToFolder(conversationId: string, folderId: string | null): Promise<boolean> {
        await this.init();
        const tx = this.db!.transaction(STORE_NAME, 'readwrite');
        this.markShellDirty(conversationId);
        const store = tx.objectStore(STORE_NAME);

        return new Promise((resolve, reject) => {
            const getRequest = store.get(conversationId);

            getRequest.onsuccess = () => {
                const conv = getRequest.result;
                if (!conv?.id) {
                    resolve(false);
                    return;
                }

                // Log the conversation being moved
                console.log('Moving conversation to folder:', { conversationId, folderId });

                const putRequest = store.put(
                    { ...conv, folderId, lastAccessedAt: Date.now(), _version: Date.now() },
                    conversationId
                );
                putRequest.onsuccess = () => { this.markShellDirty(conversationId); resolve(true); };
                putRequest.onerror = () => reject(putRequest.error);
            };

            getRequest.onerror = () => reject(getRequest.error);
        });
    }

    async repairDatabase(): Promise<void> {
        if (navigator.locks) {
            return navigator.locks.request(LOCK.write, async _lock => {
                return this._repairDatabase();
            });
        }
        return this._repairDatabase();
    }
    private async _repairDatabase(): Promise<void> {
        console.debug('Starting database repair...');

        if (this.db) {
            this.db.close();
            this.db = null;
        }

        this.initPromise = null;
        await this.init();

        const conversations = await this.getConversations();
        const validConversations = conversations.filter(conv =>
            this.validateConversations([conv])
        );

        if (validConversations.length < conversations.length) {
            // Not saveConversations: repairDatabase already holds the write
            // lock, which is not reentrant, so that call queued behind this
            // one and neither ever finished.
            this.invalidateShellCache();
            await this._saveConversationsWithLock(validConversations);
            message.success('Database repaired successfully');
        }
    }

    async clearDatabase(): Promise<void> {
        if (navigator.locks) {
            return navigator.locks.request(LOCK.write, async _lock => {
                return this._clearDatabase();
            });
        }
        return this._clearDatabase();
    }

    private async _clearDatabase(): Promise<void> {
        if (!this.db) throw new Error('Database not initialized');

        const tx = this.db.transaction([STORE_NAME], 'readwrite');
        this.invalidateShellCache();
        const store = tx.objectStore(STORE_NAME);

        return new Promise((resolve, reject) => {
            const clearRequest = store.clear();

            clearRequest.onsuccess = () => {
                console.debug('Database cleared successfully');
                resolve();
            };

            clearRequest.onerror = () => {
                console.error('Error clearing database:', clearRequest.error);
                reject(clearRequest.error);
            };

            tx.oncomplete = () => {
                console.debug('Clear transaction completed');
            };

            tx.onerror = () => {
                reject(tx.error);
            };
        });
    }

    async forceReset(): Promise<void> {
        return new Promise((resolve, reject) => {
            // Close existing connection if any
            if (this.db) {
                this.db.close();
                this.db = null;
            }

            // Delete the entire database
            const deleteRequest = indexedDB.deleteDatabase(currentDbName);

            deleteRequest.onsuccess = async () => {
                console.log('Database deleted successfully');
                try {
                    // Reset internal state
                    this.lastKnownVersion = 0;
                    this.initPromise = null;
                    this.saveInProgress = false;
                    this.migrated = false;
                    this.invalidateShellCache();

                    // Reinitialize the database
                    await this.init();
                    resolve();
                } catch (error) {
                    reject(error);
                }
            };

            deleteRequest.onerror = () => {
                reject(new Error('Failed to delete database'));
            };

            deleteRequest.onblocked = () => {
                reject(new Error('Database deletion blocked'));
            };
        });
    }

    async checkDatabaseHealth(): Promise<DatabaseHealth> {
        const health: DatabaseHealth = {
            isHealthy: false,
            errors: [],
            canRecover: true
        };

        try {
            // Check database connection
            if (!this.db) {
                try {
                    await this.init();
                } catch (error) {
                    health.errors.push('Failed to initialize database connection');
                    return health;
                }
            }

            // Check required stores exist
            const hasRequiredStores = this.db!.objectStoreNames.contains(STORE_NAME);
            if (!hasRequiredStores) {
                health.errors.push('Missing required object stores');
                return health;
            }

            // Try to read conversations
            try {
                const conversations = await this.getConversations();
                // Check if we can read data
                if (!Array.isArray(conversations)) {
                    health.errors.push('Invalid data structure in database');
                    return health;
                }

                // Validate conversations
                const invalidConversations = conversations.filter(
                    conv => !this.validateConversations([conv])
                );
                if (invalidConversations.length > 0) {
                    health.errors.push(`Found ${invalidConversations.length} invalid conversations`);
                    health.canRecover = true;
                }
            } catch (error) {
                health.errors.push('Failed to read conversations from database');
                return health;
            }

            // If we got here with no errors, database is healthy
            if (health.errors.length === 0) {
                health.isHealthy = true;
            }

            return health;
        } catch (error) {
            health.errors.push(`Unexpected error: ${error instanceof Error ? error.message : 'Unknown error'}`);
            return health;
        }
    }

    async searchConversations(query: string, options: SearchOptions = {}): Promise<SearchResult[]> {
        if (!query || query.trim().length === 0) {
            return [];
        }

        // Server-side search is the primary path: the backend streams chat
        // files one at a time, so we never pull every conversation's full
        // message bodies into the browser just to substring-scan them.
        // `projectId` set => search strictly that project; unset => all
        // projects (matches the sidebar's "all projects" toggle).
        try {
            const { searchChats } = await import('../api/conversationSyncApi');
            const pid = options.projectId
                ?? (window as any).__ZIYA_CURRENT_PROJECT_ID__;
            if (pid) {
                const server = await searchChats(pid, query, {
                    allProjects: !options.projectId,
                    caseSensitive: options.caseSensitive,
                    maxSnippetLength: options.maxSnippetLength,
                    sort: options.sort,
                    signal: options.signal,
                });
                if (server !== null) {
                    this.lastSearchSource = 'server';
                    return server as SearchResult[];
                }
            }
        } catch (e) {
            // A cancelled search has no result to stand in for.
            if ((e as any)?.name === 'AbortError' || options.signal?.aborted) throw e;
            console.debug('Server search unavailable, falling back to local IndexedDB scan:', e);
        }

        // Fallback: local IndexedDB scan (offline, or chats not yet synced
        // to the server).  Reads full message bodies — only used when the
        // server path is unavailable.
        this.lastSearchSource = 'local';
        return this._searchConversationsLocal(query, options);
    }

    private async _searchConversationsLocal(query: string, options: SearchOptions = {}): Promise<SearchResult[]> {
        if (!query || query.trim().length === 0) {
            return [];
        }

        const { caseSensitive = false, maxSnippetLength = 150, projectId,
            sort = 'relevance' } = options;
        // Whitespace-tolerant pattern shared with the server scan and the
        // highlighters (see utils/searchPattern.ts).
        const { buildSearchPattern } = await import('./searchPattern');
        const pattern = buildSearchPattern(query, { caseSensitive });
        if (!pattern) return [];

        // Mirrors app/storage/chat_search._relevance_score.  The two paths must
        // agree, or results silently reorder whenever the server is briefly
        // unreachable and this fallback runs instead.
        const TITLE_WEIGHT = 8.0;
        const OPENING_MESSAGE_COUNT = 2;
        const OPENING_MULTIPLIER = 2.0;
        const TF_K1 = 1.2;
        const LENGTH_NORM_FREE_MESSAGES = 10;
        // Per-message bounds, as in chat_search.py: a one-letter query
        // otherwise builds an object for every character it matches.
        const MAX_OCCURRENCES_PER_MESSAGE = 50;
        const WIRE_HIGHLIGHTS = 5;
        const scoreOf = (ms: MessageMatch[], titleHit: boolean, total: number): number => {
            let body = 0;
            for (const m of ms) {
                const occ = Math.max(1, m.occurrences ?? m.highlightPositions?.length ?? 0);
                let w = occ * (TF_K1 + 1) / (occ + TF_K1);
                if (m.messageIndex < OPENING_MESSAGE_COUNT) w *= OPENING_MULTIPLIER;
                body += w;
            }
            const norm = Math.max(1, Math.sqrt(Math.max(1, total) / LENGTH_NORM_FREE_MESSAGES));
            return (titleHit ? TITLE_WEIGHT : 0) + body / norm;
        };

        // Message.content is typed as string but at runtime can be an array
        // of content blocks (multimodal / tool / image messages) or undefined.
        // Calling .toLowerCase() on a non-string throws, and because the whole
        // search runs inside one try/catch that returns [], a single poisoned
        // record silently zeroes out ALL search results. Coerce to a searchable
        // string here: extract text from block arrays, drop everything else.
        const toSearchableText = (c: unknown): string => {
            if (typeof c === 'string') return c;
            if (Array.isArray(c)) {
                return c
                    .map(b => (b && typeof b === 'object' && typeof (b as any).text === 'string') ? (b as any).text : '')
                    .join(' ');
            }
            return '';
        };

        try {
            // Get all active conversations
            const conversations = await this.getConversations();
            const activeConversations = conversations.filter(conv => conv.isActive !== false);

            // Filter by project if requested
            const filteredConversations = projectId
                ? activeConversations.filter(conv => conv.projectId === projectId)
                : activeConversations;
            const results: SearchResult[] = [];

            for (const conv of filteredConversations) {
                const matches: MessageMatch[] = [];

                // Search through conversation title
                const titleStr = typeof conv.title === 'string' ? conv.title : '';
                pattern.lastIndex = 0;
                const titleMatches = pattern.test(titleStr);

                // Search through messages
                conv.messages.forEach((msg, index) => {
                    const contentStr = toSearchableText(msg.content);

                    pattern.lastIndex = 0;
                    if (pattern.test(contentStr)) {
                        // Count occurrences up to the cap and keep the
                        // first few. Each carries its own length: a
                        // whitespace-tolerant hit can span more characters
                        // than the query.
                        const occurrences: Array<{ start: number; length: number }> = [];
                        let occurrenceCount = 0;
                        pattern.lastIndex = 0;
                        for (const m of contentStr.matchAll(pattern)) {
                            if (m[0].length === 0) continue;
                            if (occurrences.length < WIRE_HIGHLIGHTS) {
                                occurrences.push({ start: m.index ?? 0, length: m[0].length });
                            }
                            if (++occurrenceCount >= MAX_OCCURRENCES_PER_MESSAGE) break;
                        }

                        if (occurrences.length > 0) {
                            // Create snippet around first occurrence
                            const firstOccurrence = occurrences[0];
                            const snippetStart = Math.max(0, firstOccurrence.start - 50);
                            const snippetEnd = Math.min(
                                contentStr.length,
                                firstOccurrence.start + firstOccurrence.length + 100
                            );

                            let snippet = contentStr.substring(snippetStart, snippetEnd);

                            // Add ellipsis if truncated
                            if (snippetStart > 0) snippet = '...' + snippet;
                            if (snippetEnd < contentStr.length) snippet = snippet + '...';

                            // Limit snippet length
                            if (snippet.length > maxSnippetLength) {
                                snippet = snippet.substring(0, maxSnippetLength) + '...';
                            }

                            matches.push({
                                messageIndex: index,
                                messageRole: msg.role,
                                snippet,
                                // The snippet, as the server sends: holding
                                // every matching message's body kept them all
                                // alive for as long as the results were shown.
                                fullContent: snippet,
                                timestamp: msg._timestamp || conv.lastAccessedAt || Date.now(),
                                highlightPositions: occurrences,
                                occurrences: occurrenceCount
                            });
                        }
                    }
                });

                // Add to results if there are matches in messages or title
                if (matches.length > 0 || titleMatches) {
                    // Age is last activity, not last access: conv.lastAccessedAt
                    // moves when a chat is merely opened, so prefer the newest
                    // message stamp and fall back only if there is none.
                    const newestMsgTs = conv.messages.reduce(
                        (acc, m) => Math.max(acc, (m as any)._timestamp || 0), 0);
                    results.push({
                        conversationId: conv.id,
                        conversationTitle: conv.title,
                        folderId: conv.folderId,
                        projectId: conv.projectId,
                        matches,
                        totalMatches: matches.length + (titleMatches ? 1 : 0),
                        relevanceScore: scoreOf(matches, titleMatches, conv.messages.length),
                        lastActivityAt: newestMsgTs || conv.lastAccessedAt || 0,
                        lastAccessedAt: conv.lastAccessedAt || 0
                    });
                }
            }

            // Same ordering rules as the server (app/storage/chat_search.py).
            const age = (r: SearchResult) => r.lastActivityAt ?? r.lastAccessedAt ?? 0;
            const rel = (r: SearchResult) => r.relevanceScore ?? r.totalMatches;
            if (sort === 'newest') {
                results.sort((a, b) => (age(b) - age(a)) || (rel(b) - rel(a)));
            } else if (sort === 'oldest') {
                // 0 means unknown; push those last rather than first.
                results.sort((a, b) =>
                    ((age(a) || Infinity) - (age(b) || Infinity)) || (rel(b) - rel(a)));
            } else {
                results.sort((a, b) => (rel(b) - rel(a)) || (age(b) - age(a)));
            }

            console.log(`🔍 Search completed: found ${results.length} conversations with matches`);
            return results;
        } catch (error) {
            console.error('Error searching conversations:', error);
            return [];
        }
    }
}

export const db = new ConversationDB();

// Flight-recorder gauge: shells held by the cache beside those in React
// state.  Each is a shallow clone, so its strings and nested objects are
// shared with state and only the top-level objects are extra.
registerFlightGauge('idb', () => db.shellCacheStats());
