/**
 * Dango Dashboard - Main JavaScript
 *
 * Handles:
 * - WebSocket connection for real-time updates
 * - API calls to backend
 * - UI updates and interactions
 */

// HTML entity escaping for safe innerHTML usage
function formatSourceType(type) {
    const names = {
        'csv': 'CSV',
        'local_files': 'Local Files',
        'dlt_native': 'dlt Native',
        'rest_api': 'REST API',
        'sql_database': 'SQL Database',
        'filesystem': 'Filesystem',
    };
    return names[type] || type.charAt(0).toUpperCase() + type.slice(1).replace(/_/g, ' ');
}

// Global state
let ws = null;
let reconnectInterval = null;
let wsDisconnectedLogged = false;
let sources = [];
let activityLog = [];
const MAX_LOG_ENTRIES = 50; // Keep compact for quick scanning
let isLoadingSources = false;
let isLoadingStatus = false;
// Track active syncs: Map<sourceName, startTimestamp>
let activeSyncs = new Map();
let postSyncSources = new Set();  // sources currently in post-sync hook phase
// Track pending loadSources retry timeout
let loadSourcesRetryTimeout = null;
// Track active upload/delete operations to prevent premature loadSources() retries
// Maps sourceName to Set of operation IDs
let activeFileOperations = new Map();
// Track elapsed time intervals for active syncs: Map<sourceName, intervalId>
let syncTimers = new Map();
let syncResults = new Map();  // Stores sync_completed data for in-place updates

// Sort/filter state for Sources table (persisted in localStorage)
let sourceSortColumn = localStorage.getItem('dango-sources-sort-column') || 'name';
let sourceSortDirection = localStorage.getItem('dango-sources-sort-direction') || 'asc';
let sourceFilterText = localStorage.getItem('dango-sources-filter') || '';

// Sort/filter state for Models table (persisted in localStorage)
let modelSortColumn = localStorage.getItem('dango-models-sort-column') || 'name';
let modelSortDirection = localStorage.getItem('dango-models-sort-direction') || 'asc';
let modelFilterText = localStorage.getItem('dango-models-filter') || '';

/**
 * Shared table sort utility for Alpine.js components. Returns properties
 * and methods to spread into a component's data object.
 *
 * config: {
 *   storageKey: string,          // localStorage key (single JSON object)
 *   defaultSortField: string,    // initial sort field
 *   defaultSortDir: 'asc'|'desc',
 *   filterFields: string[],      // item fields to match against filterText
 * }
 *
 * Migration: Automatically migrates old two-key format (column + direction)
 * to new single-key JSON format for seamless upgrades.
 */
function createTableSorter(config) {
    let stored = JSON.parse(localStorage.getItem(config.storageKey) || '{}');

    // Migrate from old two-key format to new single-key format
    if (!stored.sortField) {
        const oldFieldKey = config.storageKey.replace('-sort', '-sort-column');
        const oldDirKey = config.storageKey.replace('-sort', '-sort-direction');
        const oldFilterKey = config.storageKey.replace('-sort', '-filter');
        const oldField = localStorage.getItem(oldFieldKey);
        const oldDir = localStorage.getItem(oldDirKey);
        if (oldField) {
            stored.sortField = oldField;
            stored.sortDir = oldDir || config.defaultSortDir;
            // Save in new format
            localStorage.setItem(config.storageKey, JSON.stringify(stored));
        }
        // Clean up all old keys (sort column, sort direction, filter)
        localStorage.removeItem(oldFieldKey);
        localStorage.removeItem(oldDirKey);
        localStorage.removeItem(oldFilterKey);
    }

    return {
        sortField: stored.sortField ?? config.defaultSortField,
        sortDir: stored.sortDir ?? config.defaultSortDir,
        filterText: '',

        toggleSort(field) {
            if (this.sortField === field) {
                if (this.sortDir === 'asc') this.sortDir = 'desc';
                else { this.sortField = config.defaultSortField; this.sortDir = 'asc'; }
            } else {
                this.sortField = field;
                this.sortDir = 'asc';
            }
            localStorage.setItem(config.storageKey, JSON.stringify({
                sortField: this.sortField,
                sortDir: this.sortDir,
            }));
        },

        sortArrow(field) {
            if (this.sortField !== field) return '';
            return this.sortDir === 'asc' ? ' ▲' : ' ▼';
        },

        matchesFilter(item) {
            if (!this.filterText) return true;
            const q = this.filterText.toLowerCase();
            return config.filterFields.some(f => {
                const val = (item[f] ?? '').toString().toLowerCase();
                return val.includes(q);
            });
        },
    };
}

/**
 * Format a file size in bytes to a human-readable string (B/KB/MB/GB).
 * @param {number} bytes - Size in bytes
 * @returns {string} Formatted size string
 */
function formatFileSize(bytes) {
    if (!bytes || bytes === 0) return '-';
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    if (bytes < 1024 * 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    return (bytes / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}

/**
 * Format elapsed seconds as human-readable (e.g., "1m 23s")
 */
function formatElapsed(seconds) {
    if (seconds < 60) return `${seconds}s`;
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    return `${m}m ${s}s`;
}

/**
 * Start an elapsed timer for a syncing source.
 * Timer audit: paired with stopSyncTimer(). Cleanup on sync_completed,
 * sync_failed, and dbt_error WebSocket events.
 */
function startSyncTimer(sourceName) {
    stopSyncTimer(sourceName);
    const startTime = activeSyncs.get(sourceName) || Date.now();
    const timerId = setInterval(() => {
        const elapsed = Math.floor((Date.now() - startTime) / 1000);
        const btn = document.getElementById(`sync-btn-${sourceName}`);
        if (btn) {
            const isPostSync = postSyncSources.has(sourceName);
            btn.textContent = isPostSync
                ? `Processing... ${formatElapsed(elapsed)}`
                : `Syncing... ${formatElapsed(elapsed)}`;
        }
    }, 1000);
    syncTimers.set(sourceName, timerId);
}

/**
 * Stop an elapsed timer for a source
 */
function stopSyncTimer(sourceName) {
    const timerId = syncTimers.get(sourceName);
    if (timerId) {
        clearInterval(timerId);
        syncTimers.delete(sourceName);
    }
}

/**
 * Add a file operation for tracking
 * @param {string} sourceName - Source name
 * @param {string} operationId - Unique operation ID
 */
function addFileOperation(sourceName, operationId) {
    if (!activeFileOperations.has(sourceName)) {
        activeFileOperations.set(sourceName, new Set());
    }
    activeFileOperations.get(sourceName).add(operationId);
    const totalOps = getTotalFileOperations();
    console.log(`📋 [FileOps] Added ${operationId} for ${sourceName}, total: ${totalOps}`);
}

/**
 * Remove a file operation
 * @param {string} sourceName - Source name
 * @param {string} operationId - Unique operation ID
 */
function removeFileOperation(sourceName, operationId) {
    if (activeFileOperations.has(sourceName)) {
        activeFileOperations.get(sourceName).delete(operationId);
        if (activeFileOperations.get(sourceName).size === 0) {
            activeFileOperations.delete(sourceName);
        }
    }
    const totalOps = getTotalFileOperations();
    console.log(`📋 [FileOps] Removed ${operationId} for ${sourceName}, total: ${totalOps}`);
}

/**
 * Clear all file operations for a source (called when sync completes)
 * @param {string} sourceName - Source name
 */
function clearFileOperations(sourceName) {
    if (activeFileOperations.has(sourceName)) {
        const count = activeFileOperations.get(sourceName).size;
        activeFileOperations.delete(sourceName);
        const totalOps = getTotalFileOperations();
        console.log(`📋 [FileOps] Cleared ${count} operations for ${sourceName}, total: ${totalOps}`);
    }
}

/**
 * Get total number of active file operations across all sources
 * @returns {number}
 */
function getTotalFileOperations() {
    let total = 0;
    for (const ops of activeFileOperations.values()) {
        total += ops.size;
    }
    return total;
}

/**
 * Format a timestamp as relative time (e.g., "2 minutes ago")
 * Returns an HTML string with the relative time and a tooltip with the full timestamp
 *
 * @param {string|Date} timestamp - ISO timestamp string or Date object
 * @returns {string} HTML string with relative time and tooltip
 */
function formatRelativeTime(timestamp) {
    if (!timestamp) return 'Never';

    const text = timeAgoIso(timestamp);
    if (text === '\u2014') return 'Invalid date';

    // Build full timestamp for the tooltip
    let ts = String(timestamp);
    if (!ts.endsWith('Z') && !/[+-]\d{2}:\d{2}$/.test(ts)) ts += 'Z';
    const date = new Date(ts);
    const fullTimestamp = isNaN(date.getTime()) ? String(timestamp) : date.toLocaleString();

    return `<span data-tooltip="${fullTimestamp}" class="tooltip cursor-help">${text}</span>`;
}

// Initialize on page load — conditionally based on which page elements exist
document.addEventListener('DOMContentLoaded', () => {
    console.log('Dango initializing...');

    const hasSources = !!document.getElementById('sources-table-body');
    const hasModels = !!document.getElementById('dbt-models-table-body');
    const hasActivityLog = !!document.getElementById('activity-log');
    const hasHealthWidget = !!document.getElementById('health-widget');
    const hasServiceCards = !!document.getElementById('service-dbt');
    const hasTabNav = !!document.getElementById('tab-navigation');

    // Load config and update dynamic URLs (needed on any page with Metabase links)
    loadConfig();

    // Sources page or legacy dashboard with tabs
    if (hasSources) {
        loadSources();
        initSourcesSortHeaders();
        initSourcesFilter();
    }

    // Models page or legacy dashboard with tabs
    if (hasModels) {
        loadDbtModels();
        initModelsSortHeaders();
        initModelsFilter();
    }

    // Activity log (dashboard overview)
    if (hasActivityLog) {
        loadActivityLogs();
    }

    // Service status cards (dashboard overview)
    // Timer audit: page-level interval — cleared on page navigation (standard browser behavior).
    if (hasServiceCards) {
        loadServiceStatus();
        setInterval(loadServiceStatus, 30000);
    }

    // Health widget (dashboard overview)
    // Timer audit: page-level interval — cleared on page navigation.
    if (hasHealthWidget) {
        fetchPlatformHealth();
        setInterval(fetchPlatformHealth, 30000);
    }

    // Tab navigation (legacy — only if tab structure exists on page)
    if (hasTabNav) {
        const hash = window.location.hash.slice(1) || 'sources';
        switchTab(hash, false);
        window.addEventListener('hashchange', () => {
            const newTab = window.location.hash.slice(1) || 'sources';
            switchTab(newTab, false);
        });
    }

    // Connect WebSocket (needed on pages with real-time updates)
    if (hasSources || hasActivityLog || hasModels) {
        connectWebSocket();
    }

    // Update sync counter periodically (only if sources table exists)
    // Timer audit: page-level 1s interval — lightweight (early-returns when no
    // status text element exists). Cleared on page navigation.
    if (hasSources) {
        setInterval(updateSyncCounter, 1000);
    }
});

// ============================================================================
// Configuration Loading
// ============================================================================

/**
 * Load configuration from API and update dynamic URLs in the page
 */
async function loadConfig() {
    try {
        const response = await fetch('/api/config');
        const config = await response.json();

        // Update dbt docs links (port 8081 is fixed, but fetch from config for consistency)
        const dbtDocsLinks = document.querySelectorAll('a[href="http://localhost:8081"]');
        dbtDocsLinks.forEach(link => {
            link.href = config.dbt_docs_url;
        });

        // Update project subtitle with organization and project name
        const subtitleElement = document.getElementById('project-subtitle');
        if (subtitleElement && config.project_name) {
            let subtitle = '';
            if (config.organization) {
                subtitle = `${config.organization} - ${config.project_name}`;
            } else {
                subtitle = config.project_name;
            }
            subtitleElement.textContent = subtitle;
        }

        // Update Query nav link with database pre-selected for deep-link into SQL editor
        try {
            const metabaseConfigResponse = await fetch('/api/metabase-config');
            if (metabaseConfigResponse.ok) {
                const metabaseConfig = await metabaseConfigResponse.json();
                const databaseId = metabaseConfig.database_id;

                if (databaseId) {
                    const queryState = {
                        "dataset_query": {
                            "database": databaseId,
                            "type": "native",
                            "native": {"query": "", "template-tags": {}}
                        },
                        "display": "table",
                        "visualization_settings": {},
                        "type": "question"
                    };
                    const sqlQueryUrl = `/metabase/question#${btoa(JSON.stringify(queryState))}`;
                    const navQueryLink = document.getElementById('nav-query-database');
                    if (navQueryLink) {
                        navQueryLink.href = sqlQueryUrl;
                    }
                }
            }
        } catch (error) {
            console.warn('Could not load Metabase config for Query link:', error);
            // Query link uses default /metabase/question/new
        }
    } catch (error) {
        console.error('Failed to load config:', error);
        // Links will use hardcoded defaults if config fails
    }
}

// ============================================================================
// WebSocket Connection
// ============================================================================

function connectWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws`;

    console.log('Connecting to WebSocket:', wsUrl);

    ws = new WebSocket(wsUrl);

    ws.onopen = () => {
        console.log('🔌 [WebSocket] Connection OPENED successfully');
        console.log('🔌 [WebSocket] ReadyState:', ws.readyState, '(1 = OPEN)');
        console.log('🔌 [WebSocket] URL:', wsUrl);
        updateConnectionStatus(true);
        if (wsDisconnectedLogged) {
            addLogEntry('info', 'Reconnected to server', 'websocket');
        } else {
            addLogEntry('info', 'Connected to server', 'websocket');
        }
        wsDisconnectedLogged = false;

        // Clear reconnect interval if it exists
        if (reconnectInterval) {
            clearInterval(reconnectInterval);
            reconnectInterval = null;
        }
    };

    ws.onmessage = (event) => {
        console.log('📨 [WebSocket] Raw message received, length:', event.data.length);
        try {
            const data = JSON.parse(event.data);
            console.log('📨 [WebSocket] Parsed successfully:', JSON.stringify(data));
            handleWebSocketMessage(data);
        } catch (error) {
            console.error('❌ [WebSocket] Error parsing message:', error);
            console.error('❌ [WebSocket] Raw data was:', event.data);
        }
    };

    ws.onclose = () => {
        console.log('WebSocket disconnected');
        updateConnectionStatus(false);
        if (!wsDisconnectedLogged) {
            addLogEntry('warning', 'Disconnected from server', 'websocket');
            wsDisconnectedLogged = true;
        }

        // Timer audit: reconnectInterval — cleared on successful ws.onopen.
        // Attempt to reconnect every 5 seconds
        if (!reconnectInterval) {
            reconnectInterval = setInterval(() => {
                console.log('Attempting to reconnect...');
                connectWebSocket();
            }, 5000);
        }
    };

    ws.onerror = (error) => {
        console.error('WebSocket error:', error);
        updateConnectionStatus(false);
    };
}

async function handleWebSocketMessage(data) {
    const { event, message, timestamp } = data;
    const source = data.source || 'Unknown';

    // 🔍 DIAGNOSTIC: Log ALL incoming WebSocket messages
    console.log('🔔 [WebSocket] Received event:', event, {source, message, timestamp});

    switch (event) {
        case 'connected':
            console.log('✅ [WS] Connected to server');
            // Don't show toast - too spammy
            break;

        case 'file_uploaded':
        case 'csv_uploaded':
            console.log('📤 [WS] file_uploaded - File uploaded, sync will start:', source);
            addLogEntry('info', message, source);
            // Don't show toast - optimistic update already showed it
            // Ensure syncing state is set (in case optimistic update didn't happen)
            if (!activeSyncs.has(source)) {
                activeSyncs.set(source, Date.now());
                updateSyncCounter();
                renderSourcesTable();
            }
            startSyncTimer(source);
            break;

        case 'sync_started':
            console.log('🔵 [WS] sync_started - Source:', source);
            addLogEntry('info', `Sync started`, source);
            // Don't show toast - optimistic update already showed it
            // Ensure syncing state is set (in case optimistic update didn't happen)
            if (!activeSyncs.has(source)) {
                activeSyncs.set(source, Date.now());
                updateSyncCounter();
                renderSourcesTable();
            }
            startSyncTimer(source);
            break;

        case 'sync_progress':
            addLogEntry('info', message, source);
            break;

        case 'data_load_complete':
            addLogEntry('success', message || 'Data load complete', source);
            break;

        case 'sync_data_loaded':
            console.log('🔵 [WS] sync_data_loaded - Source:', source);
            addLogEntry('info', message || 'Data loaded, running transforms…', source);
            break;

        case 'sync_completed':
            console.log('✅ [WS] sync_completed - Source:', source);
            // sync_completed is the FINAL event — fires after dbt and post-sync
            // hooks complete (the subprocess has exited). This is where we do
            // ALL cleanup: stop timer, clear activeSyncs, refresh sources.
            addLogEntry('success', message || `Sync completed`, source);
            stopSyncTimer(source);

            // Clean up upload batch operations
            if (activeFileOperations.has(source)) {
                const operations = activeFileOperations.get(source);
                for (const opId of operations) {
                    if (opId.startsWith('upload-batch-')) {
                        removeFileOperation(source, opId);
                    }
                }
                showToast(`${source}: Files synced and transformed successfully`, 'success');
            } else {
                showToast(`${source} synced successfully`, 'success');
            }

            // Clean up sync state and refresh
            activeSyncs.delete(source);
            postSyncSources.delete(source);
            updateSyncCounter();
            loadSources();  // Reload from API to get correct status
            // Fallback: if activeSyncs wasn't set (e.g. upload-triggered sync),
            // the cleanup above is harmless (delete on missing key is a no-op).
            // Fallback: if activeSyncs wasn't cleared (edge case),
            // retry cleanup after 10 seconds.
            setTimeout(() => {
                if (activeSyncs.has(source)) {
                    console.log('⏰ [WS] Fallback cleanup:', source);
                    activeSyncs.delete(source);
                    stopSyncTimer(source);
                    updateSyncCounter();
                    if (!isLoadingSources) loadSources();
                }
            }, 10000);
            break;

        case 'sync_failed':
            console.log('❌ [WS] sync_failed - Source:', source);
            stopSyncTimer(source);
            activeSyncs.delete(source);
            postSyncSources.delete(source);
            updateSyncCounter();  // Update header counter
            addLogEntry('error', message || `Sync failed`, source);
            showToast(`${source} sync failed`, 'error');
            // Refresh from backend to show error status
            // Add small delay to ensure backend has persisted the failure
            setTimeout(() => {
                if (!isLoadingSources) {
                    console.log('❌ [WS] [DELAYED] Calling loadSources() to get error status');
                    loadSources();
                }
            }, 200);
            break;

        case 'csv_deleted':
            console.log('🗑️ [WS] csv_deleted - File deleted, dbt will run:', source);
            addLogEntry('info', message || 'File deleted', source);
            // Don't show toast - optimistic update already showed it
            // Ensure syncing state is set (in case optimistic update didn't happen)
            if (!activeSyncs.has(source)) {
                activeSyncs.set(source, Date.now());
                updateSyncCounter();
                renderSourcesTable();
            }
            break;

        case 'dbt_run_started':
            console.log('🟡 [WS] dbt_run_started - Individual model:', source);
            addLogEntry('info', message, source);
            // Extract model name from source (format: "dbt:model_name")
            if (source && source.startsWith('dbt:')) {
                const modelName = source.substring(4); // Remove "dbt:" prefix
                updateDbtModelStatus(modelName, true);
            }
            break;

        case 'dbt_run_all_started':
            console.log('🟡 [WS] dbt_run_all_started - Setting flag and refreshing');
            dbtRunStartTime = Date.now();
            console.log('🟡 [WS] dbtRunStartTime set to:', dbtRunStartTime);
            addLogEntry('info', message, source || 'dbt');
            showDbtBuildBanner('building', 'Building models…');
            renderSourcesTable();  // Update status pills to show "Building models..."
            // Don't show toast - reduces spam
            // Always update UI to show running state, but avoid querying DB during file operations
            const totalFileOpsStart = getTotalFileOperations();
            if (totalFileOpsStart === 0) {
                loadDbtModels();  // Query DB and refresh
            } else {
                console.log('🟡 [WS] Skipping DB query - just updating UI to show running state');
                renderDbtModelsTable();  // Just refresh UI with existing data to show "Running..." status
            }
            break;

        case 'dbt_run_progress':
            addLogEntry('info', message, source);
            break;

        case 'dbt_run_completed':
            console.log('✅ [WS] dbt_run_completed - Individual model:', source);
            addLogEntry('success', message, source);
            // Clear running state for this specific model
            if (source && source.startsWith('dbt:')) {
                const modelName = source.substring(4); // Remove "dbt:" prefix
                updateDbtModelStatus(modelName, false);
            }
            // Refresh to show updated status (only if no active file operations)
            const totalFileOpsRunComplete = getTotalFileOperations();
            if (totalFileOpsRunComplete === 0) {
                loadDbtModels();
            } else {
                console.log('✅ [WS] Skipping loadDbtModels() - active file operations:', totalFileOpsRunComplete);
            }
            break;

        case 'dbt_run_all_completed':
            console.log('🟢 [WS] dbt_run_all_completed - Clearing flag and refreshing');
            console.log('🟢 [WS] dbtRunStartTime before clear:', dbtRunStartTime);
            dbtRunStartTime = null;

            // Extract source name if this was triggered by a source operation
            // Format: "dbt (triggered by source_name)" or "dbt (triggered by source_name delete)"
            const sourceMatch = source?.match(/triggered by (\w+)/);
            const triggeredSource = sourceMatch ? sourceMatch[1] : null;

            console.log('🟢 [WS] dbt complete. Refreshing models list.');
            addLogEntry('success', message, source || 'dbt');
            showDbtBuildBanner('success', 'Models built successfully');
            _dbtBannerHideTimer = setTimeout(hideDbtBuildBanner, 5000);
            renderSourcesTable();  // Revert status pills from "Building models..."

            // Refresh dbt models list only — do NOT clear activeSyncs or
            // stop timers here.  The subprocess is still running post-sync
            // hooks (profiling, PII scan, etc.).  sync_completed is the
            // final event that does all cleanup.
            loadDbtModels();
            break;

        case 'post_sync_started':
            console.log('🟣 [WS] post_sync_started - Source:', source);
            postSyncSources.add(source);
            renderSourcesTable();
            break;

        case 'post_sync_completed':
            console.log('🟣 [WS] post_sync_completed - Source:', source);
            postSyncSources.delete(source);
            renderSourcesTable();
            break;

        case 'dbt_run_failed':
            console.log('❌ [WS] dbt_run_failed - Individual model:', source);
            addLogEntry('error', message, source);
            // Clear running state for this specific model
            if (source && source.startsWith('dbt:')) {
                const modelName = source.substring(4);
                updateDbtModelStatus(modelName, false);
            }
            // Don't show toast - reduces spam, error visible in activity log
            // Refresh to show error status (only if no active file operations)
            const totalFileOpsRunFailed = getTotalFileOperations();
            if (totalFileOpsRunFailed === 0) {
                loadDbtModels();
            } else {
                console.log('❌ [WS] Skipping loadDbtModels() - active file operations:', totalFileOpsRunFailed);
            }
            break;

        case 'dbt_run_all_failed':
            console.log('🔴 [WS] dbt_run_all_failed - Clearing flag and refreshing');
            console.log('🔴 [WS] dbtRunStartTime before clear:', dbtRunStartTime);
            dbtRunStartTime = null;
            showDbtBuildBanner('error', message || 'dbt build failed');

            // Extract source name if this was triggered by a source operation
            const sourceMatchFailed = source?.match(/triggered by (\w+)/);
            if (sourceMatchFailed) {
                const triggeredSource = sourceMatchFailed[1];
                console.log('🔴 [WS] dbt failure was triggered by source:', triggeredSource);
                // DON'T clear file operations here - batch timeout will handle it
                // DO clear activeSyncs since the operation failed
                if (activeSyncs.has(triggeredSource)) {
                    activeSyncs.delete(triggeredSource);
                    postSyncSources.delete(triggeredSource);
                    stopSyncTimer(triggeredSource);
                    const btn = document.getElementById(`sync-btn-${triggeredSource}`);
                    if (btn) btn.textContent = 'Sync Now';
                    updateSyncCounter();
                    console.log('🔴 [WS] Cleared activeSyncs for:', triggeredSource);
                }
            }

            console.log('🔴 [WS] Cleared flag. Now refreshing UI...');
            addLogEntry('error', message, source || 'dbt');
            // Don't show toast - error visible in activity log and status will show
            // Refresh both dbt models and sources (only if no active file operations)
            const totalFileOpsAllFailed = getTotalFileOperations();
            if (totalFileOpsAllFailed === 0) {
                loadDbtModels();
                if (!isLoadingSources) {
                    console.log('🔴 [WS] Also calling loadSources()');
                    loadSources();
                }
            } else {
                console.log('🔴 [WS] Skipping refresh - active file operations:', totalFileOpsAllFailed);
            }
            break;

        default:
            console.log('❓ [WS] Unknown WebSocket event:', event);
    }
}

function updateConnectionStatus(connected) {
    const indicator = document.getElementById('status-indicator');
    const text = document.getElementById('status-text');
    if (!indicator || !text) return;

    if (connected) {
        indicator.className = 'h-2 w-2 bg-green-500 rounded-full';
        text.textContent = 'Connected';
        text.className = 'text-xs sm:text-sm text-green-600';
    } else {
        indicator.className = 'h-2 w-2 bg-red-500 rounded-full animate-pulse';
        text.textContent = 'Disconnected';
        text.className = 'text-xs sm:text-sm text-red-600';
    }
}

function updateSyncCounter() {
    const count = activeSyncs.size;
    const text = document.getElementById('status-text');

    if (!text) return;

    // If syncing, show count
    if (count > 0) {
        const allInPostSync = postSyncSources.size > 0 && postSyncSources.size === count;
        const prefix = allInPostSync ? 'Processing' : 'Syncing';
        const plural = count === 1 ? 'source' : 'sources';
        text.textContent = `${prefix} ${count} ${plural}...`;
        text.className = 'text-xs sm:text-sm text-blue-600 font-medium animate-pulse-slow';
    } else if (ws && ws.readyState === WebSocket.OPEN) {
        // Connected and not syncing
        text.textContent = 'Connected';
        text.className = 'text-xs sm:text-sm text-green-600';
    }
}

// ============================================================================
// API Calls
// ============================================================================

async function apiCall(endpoint, method = 'GET', body = null, timeoutMs = 5000) {
    // Create abort controller for timeout
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

    const options = {
        method,
        headers: {
            'Content-Type': 'application/json',
            'X-Requested-With': 'XMLHttpRequest',
        },
        signal: controller.signal,
    };

    if (body) {
        options.body = JSON.stringify(body);
    }

    try {
        const response = await fetch(endpoint, options);
        clearTimeout(timeoutId);

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}: ${response.statusText}`);
        }

        return await response.json();
    } catch (error) {
        clearTimeout(timeoutId);
        if (error.name === 'AbortError') {
            console.warn(`API call timed out after ${timeoutMs}ms: ${endpoint}`);
            throw new Error(`Request timed out (database may be busy)`);
        }
        console.error(`API call failed: ${endpoint}`, error);
        throw error;
    }
}

async function loadServiceStatus() {
    if (isLoadingStatus) return;

    // Skip polling if syncs are active (DuckDB locked, will timeout)
    const totalFileOps = getTotalFileOperations();
    if (activeSyncs.size > 0 || dbtRunStartTime !== null || totalFileOps > 0) {
        console.log('⏸️ [Status Poll] Skipping - active operations:', {
            syncs: activeSyncs.size,
            dbt: dbtRunStartTime !== null,
            fileOps: totalFileOps
        });
        return;
    }

    isLoadingStatus = true;

    try {
        // Longer timeout for service status check (Windows Docker Desktop is slower)
        const status = await apiCall('/api/status', 'GET', null, 15000);

        // Update service indicators
        updateServiceIndicator('service-api', status.services.api);
        updateServiceIndicator('service-duckdb', status.services.duckdb);
        updateServiceIndicator('service-metabase', status.services.metabase);
        updateServiceIndicator('service-dbt', status.services.dbt_docs);
    } catch (error) {
        console.error('Error loading service status:', error);
        showToast('Failed to load service status', 'error');

        // Set all services to unknown state
        ['service-api', 'service-duckdb', 'service-metabase', 'service-dbt'].forEach(id => {
            updateServiceIndicator(id, 'unknown');
        });
    } finally {
        isLoadingStatus = false;
    }
}

async function loadSources() {
    if (isLoadingSources) return;

    // Cancel any pending retry from previous call
    if (loadSourcesRetryTimeout) {
        console.log('⏸️ [loadSources] Cancelling pending retry');
        clearTimeout(loadSourcesRetryTimeout);
        loadSourcesRetryTimeout = null;
    }

    isLoadingSources = true;
    showSourcesLoading();

    try {
        // Longer timeout for sources (includes DuckDB queries for row counts)
        sources = await apiCall('/api/sources', 'GET', null, 15000);
        renderSourcesTable();
        await renderAttentionBanner();
    } catch (error) {
        console.log('⏸️ [loadSources] Error (expected during sync):', error.message);

        // If timeout (database busy), show a helpful message and retry
        if (error.message.includes('timed out')) {
            const tbody = document.getElementById('sources-table-body');
            if (!tbody) return;

            // Only show loading message if we actually have active operations
            const totalFileOps = getTotalFileOperations();
            const hasActiveWork = activeSyncs.size > 0 || totalFileOps > 0 || dbtRunStartTime !== null;
            if (hasActiveWork) {
                tbody.innerHTML = `
                    <tr>
                        <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                            <div class="flex flex-col items-center space-y-3">
                                <div class="spinner"></div>
                                <p>Processing files...</p>
                                <p class="text-sm text-gray-400">${totalFileOps > 0 ? 'Syncing and transforming data' : 'Please wait'}</p>
                            </div>
                        </td>
                    </tr>
                `;
            }

            // DON'T retry if there are active syncs, dbt runs, or file operations
            // This prevents cascading retry attempts when multiple files are uploading
            if (activeSyncs.size > 0 || dbtRunStartTime !== null || totalFileOps > 0) {
                console.log('⏸️ [loadSources] Skipping retry - active operations:', {
                    syncs: activeSyncs.size,
                    dbt: dbtRunStartTime !== null,
                    fileOps: totalFileOps
                });
                isLoadingSources = false;
                return;
            }

            // Only retry if no active operations (might be a stale lock)
            isLoadingSources = false;
            console.log('⏸️ [loadSources] Scheduling retry in 3s (no active operations)');
            loadSourcesRetryTimeout = setTimeout(() => {
                loadSourcesRetryTimeout = null;
                loadSources();
            }, 3000);
            return;
        }

        showToast('Failed to load data sources', 'error');
        showSourcesError();
    } finally {
        isLoadingSources = false;
    }
}

async function loadActivityLogs() {
    try {
        // Load up to 50 most recent logs from backend for quick scanning
        const logs = await apiCall('/api/logs?limit=50');

        // Convert backend log format to frontend format - preserve all fields
        activityLog = logs.map(log => ({
            timestamp: new Date(log.timestamp).toLocaleTimeString(),
            level: log.level || 'info',
            source: log.source || 'system',
            message: log.message || ''
        }));

        renderActivityLog();
        console.log(`Loaded ${activityLog.length} activity log entries`);
    } catch (error) {
        console.error('Error loading activity logs:', error);
        // Don't show toast - non-critical error, logs will populate from WebSocket
    }
}

async function triggerSync(sourceName) {
    // Prevent duplicate sync requests
    if (activeSyncs.has(sourceName)) {
        showToast(`${sourceName} is already syncing`, 'warning');
        return;
    }

    // Prevent sync if there are active file operations for this source
    if (activeFileOperations.has(sourceName)) {
        const count = activeFileOperations.get(sourceName).size;
        console.log(`⏸️ [triggerSync] Blocking sync for ${sourceName} - ${count} file operation(s) in progress`);
        showToast(`${sourceName} has ${count} file operation(s) in progress, please wait`, 'warning');
        return;
    }

    try {
        // Optimistically update UI
        activeSyncs.set(sourceName, Date.now());
        updateSourceStatus(sourceName, 'syncing');
        addLogEntry('info', `Triggering sync`, sourceName);

        const response = await apiCall(`/api/sources/${sourceName}/sync`, 'POST', {
            full_refresh: false
        }, 30000);  // 30s timeout for sync operations

        if (response.success) {
            showToast(`Sync started for ${sourceName}`, 'info');
        } else {
            // Handle non-successful response
            throw new Error(response.message || 'Unknown error');
        }
    } catch (error) {
        console.error('Error triggering sync:', error);
        showToast(`Failed to start sync for ${sourceName}`, 'error');
        addLogEntry('error', `Failed to trigger sync: ${error.message}`, sourceName);

        // Revert optimistic update
        activeSyncs.delete(sourceName);
        updateSourceStatus(sourceName, 'failed');
    }
}

// ============================================================================
// Sync Menu & Options
// ============================================================================

function toggleSyncMenu(sourceName) {
    // Close all other menus first
    document.querySelectorAll('[id^="sync-dropdown-"]').forEach(el => {
        if (el.id !== `sync-dropdown-${sourceName}`) {
            el.classList.add('hidden');
        }
    });
    const dropdown = document.getElementById(`sync-dropdown-${sourceName}`);
    if (dropdown) {
        const wasHidden = dropdown.classList.contains('hidden');
        dropdown.classList.toggle('hidden');
        // Position the fixed dropdown relative to its trigger button
        if (wasHidden) {
            const btn = document.getElementById(`sync-btn-${sourceName}`);
            if (btn) {
                const rect = btn.getBoundingClientRect();
                dropdown.style.top = (rect.bottom + 4) + 'px';
                dropdown.style.left = Math.max(0, rect.right - dropdown.offsetWidth) + 'px';
            }
        }
    }
}

// Close sync dropdowns on scroll since they use fixed positioning
window.addEventListener('scroll', closeSyncMenus, { passive: true });

function closeSyncMenus() {
    document.querySelectorAll('[id^="sync-dropdown-"]').forEach(el => {
        el.classList.add('hidden');
    });
}

async function triggerFullRefresh(sourceName) {
    if (activeSyncs.has(sourceName)) {
        showToast(`${sourceName} is already syncing`, 'warning');
        return;
    }

    if (activeFileOperations.has(sourceName)) {
        const count = activeFileOperations.get(sourceName).size;
        showToast(`${sourceName} has ${count} file operation(s) in progress, please wait`, 'warning');
        return;
    }

    // A full refresh can lose rows, so one click on the menu item must not start it
    if (!confirm(`Full refresh of "${sourceName}"?\n\nThe tables this source loads are replaced with what the source returns now. Rows the source can no longer return are lost.`)) {
        return;
    }

    try {
        activeSyncs.set(sourceName, Date.now());
        updateSourceStatus(sourceName, 'syncing');
        addLogEntry('info', 'Triggering full refresh sync', sourceName);

        const response = await apiCall(`/api/sources/${sourceName}/sync`, 'POST', {
            full_refresh: true
        }, 30000);

        if (response.success) {
            showToast(`Full refresh started for ${sourceName}`, 'info');
        } else {
            throw new Error(response.message || 'Unknown error');
        }
    } catch (error) {
        console.error('Error triggering full refresh:', error);
        showToast(`Failed to start full refresh for ${sourceName}`, 'error');
        addLogEntry('error', `Failed to trigger full refresh: ${error.message}`, sourceName);
        activeSyncs.delete(sourceName);
        updateSourceStatus(sourceName, 'failed');
    }
}

function openDateRangeModal(sourceName) {
    const modal = document.getElementById('date-range-modal');
    if (!modal) return;
    const srcEl = document.getElementById('date-range-source');
    const startEl = document.getElementById('sync-start-date');
    const endEl = document.getElementById('sync-end-date');
    if (srcEl) srcEl.value = sourceName;
    if (startEl) startEl.value = '';
    if (endEl) endEl.value = '';
    modal.classList.remove('hidden');
}

function closeDateRangeModal() {
    document.getElementById('date-range-modal')?.classList.add('hidden');
}

async function syncWithDateRange() {
    const srcEl = document.getElementById('date-range-source');
    const startEl = document.getElementById('sync-start-date');
    const endEl = document.getElementById('sync-end-date');
    if (!srcEl || !startEl || !endEl) return;
    const sourceName = srcEl.value;
    const startDate = startEl.value;
    const endDate = endEl.value;

    if (!startDate) {
        showToast('Please select a start date', 'warning');
        return;
    }

    closeDateRangeModal();

    if (activeSyncs.has(sourceName)) {
        showToast(`${sourceName} is already syncing`, 'warning');
        return;
    }

    if (activeFileOperations.has(sourceName)) {
        const count = activeFileOperations.get(sourceName).size;
        showToast(`${sourceName} has ${count} file operation(s) in progress, please wait`, 'warning');
        return;
    }

    try {
        activeSyncs.set(sourceName, Date.now());
        updateSourceStatus(sourceName, 'syncing');
        addLogEntry('info', `Triggering sync with date range: ${startDate} to ${endDate || 'now'}`, sourceName);

        const response = await apiCall(`/api/sources/${sourceName}/sync`, 'POST', {
            full_refresh: false,
            start_date: startDate,
            end_date: endDate || null
        }, 30000);

        if (response.success) {
            showToast(`Date range sync started for ${sourceName}`, 'info');
        } else {
            throw new Error(response.message || 'Unknown error');
        }
    } catch (error) {
        console.error('Error triggering date range sync:', error);
        showToast(`Failed to start sync for ${sourceName}`, 'error');
        addLogEntry('error', `Failed to trigger date range sync: ${error.message}`, sourceName);
        activeSyncs.delete(sourceName);
        updateSourceStatus(sourceName, 'failed');
    }
}

// Close sync menus when clicking outside
document.addEventListener('click', function(event) {
    if (!event.target.closest('[id^="sync-menu-"]')) {
        closeSyncMenus();
    }
});

// ============================================================================
// UI Updates
// ============================================================================

function updateServiceIndicator(elementId, status) {
    const element = document.getElementById(elementId);
    if (!element) return;

    const indicator = element.querySelector('.rounded-full');
    if (!indicator) return;

    // Remove existing classes
    indicator.className = 'inline-block h-2 w-2 rounded-full';

    // Add status-specific class
    switch (status) {
        case 'running':
        case 'healthy':
            indicator.classList.add('bg-green-500');
            break;
        case 'not_initialized':
            indicator.classList.add('bg-yellow-500');
            break;
        case 'stopped':
        case 'not_found':
            indicator.classList.add('bg-red-500');
            break;
        default:
            indicator.classList.add('bg-gray-400');
    }
}

async function fetchPlatformHealth() {
    try {
        // Longer timeout for platform health (includes DuckDB queries and disk checks)
        const health = await apiCall('/api/health/platform', 'GET', null, 15000);
        updateHealthWidget(health);
    } catch (error) {
        console.error('Error fetching platform health:', error);
        // Silently fail - health widget is optional
    }
}

function updateHealthWidget(health) {
    const widget = document.getElementById('health-widget');
    const icon = document.getElementById('health-icon');
    const statusText = document.getElementById('health-status-text');
    if (!widget || !icon || !statusText) return;

    // Remove existing border colors
    widget.classList.remove('border-green-500', 'border-yellow-500', 'border-red-500', 'border-gray-400');

    // Update based on status
    if (health.status === 'healthy') {
        widget.classList.add('border-green-500');
        icon.textContent = '✅';
        statusText.textContent = 'All Systems Healthy';
        statusText.className = 'text-lg font-semibold text-green-800';
    } else if (health.status === 'warning') {
        widget.classList.add('border-yellow-500');
        icon.textContent = '⚠️';
        const warningCount = health.warnings.length;
        statusText.textContent = `${warningCount} Warning${warningCount > 1 ? 's' : ''}`;
        statusText.className = 'text-lg font-semibold text-yellow-800';
    } else if (health.status === 'critical') {
        widget.classList.add('border-red-500');
        icon.textContent = '❌';
        const issueCount = health.critical_issues.length + health.warnings.length;
        statusText.textContent = `${issueCount} Issue${issueCount > 1 ? 's' : ''} Detected`;
        statusText.className = 'text-lg font-semibold text-red-800';
    } else {
        widget.classList.add('border-gray-400');
        icon.textContent = '⏳';
        statusText.textContent = 'Unknown Status';
        statusText.className = 'text-lg font-semibold text-gray-800';
    }

    // OAuth expiry warning banner
    const oauthBanner = document.getElementById('oauth-expiry-banner');
    if (oauthBanner && health.oauth_health) {
        const expiring = health.oauth_health.filter(
            t => t.is_expired || (t.days_until_expiry !== null && t.days_until_expiry <= 7)
        );
        if (expiring.length > 0 && !oauthBanner.dataset.dismissed) {
            oauthBanner.classList.remove('hidden');
            const text = document.getElementById('oauth-banner-text');
            if (text) {
                const names = expiring.map(t => t.source_type).join(', ');
                text.textContent = `OAuth token${expiring.length > 1 ? 's' : ''} expiring soon: ${names}`;
            }
        }
    }
}

function showSourcesLoading() {
    const tbody = document.getElementById('sources-table-body');
    if (!tbody) return;
    tbody.innerHTML = `
        <tr>
            <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                <div class="flex flex-col items-center space-y-3">
                    <div class="spinner"></div>
                    <p>Loading sources...</p>
                </div>
            </td>
        </tr>
    `;
}

// ============================================================================
// Sources Table Sort & Filter
// ============================================================================

function applySourcesSort(srcs) {
    if (!sourceSortColumn || !sourceSortDirection || sourceSortDirection === 'none') return srcs;
    const sortable = {
        'name': 'name',
        'type': 'type',
        'rows': 'row_count',
        'last-sync': 'last_sync',
    };
    if (sourceSortColumn === 'status') {
        const dir = sourceSortDirection === 'desc' ? -1 : 1;
        return [...srcs].sort((a, b) => {
            const va = sourceStatusOrder(a), vb = sourceStatusOrder(b);
            return (va - vb) * dir;
        });
    }
    const accessor = sortable[sourceSortColumn];
    return accessor ? sortByProp(srcs, accessor, sourceSortDirection) : srcs;
}

function sourceStatusOrder(src) {
    if (activeSyncs.has(src.name)) return 0;
    if (postSyncSources.has(src.name)) return 1;
    const order = { 'synced': 10, 'stale': 15, 'partial': 20, 'empty': 30, 'not_synced': 40, 'failed': 50, 'never_synced': 60 };
    // Check src.status first (backend-computed staleness overrides freshness.status)
    if (order[src.status] != null) return order[src.status];
    return order[src.freshness?.status] != null ? order[src.freshness.status] : 99;
}

function applySourcesFilter(srcs) {
    if (!sourceFilterText) return srcs;
    return filterByText(srcs, sourceFilterText, ['name', 'type', 'type_display']);
}

function updateSourcesSortArrows() {
    const table = document.querySelector('#sources-table-body')?.closest('table');
    if (!table) return;
    table.querySelectorAll('thead th[data-sort-key]').forEach((th) => {
        const colKey = th.dataset.sortKey;
        // Use a dedicated span for the arrow to avoid mutating label text
        let arrow = th.querySelector('.sort-arrow');
        if (!arrow) {
            arrow = document.createElement('span');
            arrow.className = 'sort-arrow';
            th.appendChild(arrow);
        }
        if (colKey === sourceSortColumn && sourceSortDirection && sourceSortDirection !== 'none') {
            arrow.textContent = sourceSortDirection === 'asc' ? ' ▲' : ' ▼';
        } else {
            arrow.textContent = '';
        }
    });
}

function initSourcesSortHeaders() {
    const table = document.querySelector('#sources-table-body')?.closest('table');
    if (!table) return;
    const thead = table.querySelector('thead');
    if (!thead || thead.dataset.sortInit) return;
    thead.dataset.sortInit = '1';

    thead.addEventListener('click', (e) => {
        const th = e.target.closest('th[data-sort-key]');
        if (!th) return;
        const colKey = th.dataset.sortKey;

        if (sourceSortColumn === colKey) {
            if (sourceSortDirection === 'asc') sourceSortDirection = 'desc';
            else if (sourceSortDirection === 'desc') { sourceSortColumn = 'name'; sourceSortDirection = 'asc'; }
            else { sourceSortColumn = colKey; sourceSortDirection = 'asc'; }
        } else {
            sourceSortColumn = colKey;
            sourceSortDirection = 'asc';
        }
        localStorage.setItem('dango-sources-sort-column', sourceSortColumn || '');
        localStorage.setItem('dango-sources-sort-direction', sourceSortDirection || '');
        renderSourcesTable();
    });
}

function initSourcesFilter() {
    const input = document.getElementById('sources-filter-input');
    if (!input) return;
    const clearBtn = document.getElementById('sources-filter-clear');

    input.value = sourceFilterText || '';
    if (clearBtn) {
        clearBtn.classList.toggle('invisible', !sourceFilterText);
    }

    input.addEventListener('input', () => {
        sourceFilterText = input.value;
        localStorage.setItem('dango-sources-filter', sourceFilterText);
        if (clearBtn) clearBtn.classList.toggle('invisible', !sourceFilterText);
        renderSourcesTable();
    });

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            input.value = '';
            sourceFilterText = '';
            localStorage.setItem('dango-sources-filter', '');
            clearBtn.classList.add('invisible');
            renderSourcesTable();
        });
    }
}

function renderSourcesTable() {
    console.log('🎨 [renderSourcesTable] Called with sources:', sources.length, 'activeSyncs:', activeSyncs.size);
    const tbody = document.getElementById('sources-table-body');
    if (!tbody) return;

    if (!sources || sources.length === 0) {
        console.log('🎨 [renderSourcesTable] No sources to render!');

        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                    <div class="flex flex-col items-center space-y-2">
                        <svg class="w-12 h-12 text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20 13V6a2 2 0 00-2-2H6a2 2 0 00-2 2v7m16 0v5a2 2 0 01-2 2H6a2 2 0 01-2-2v-5m16 0h-2.586a1 1 0 00-.707.293l-2.414 2.414a1 1 0 01-.707.293h-3.172a1 1 0 01-.707-.293l-2.414-2.414A1 1 0 006.586 13H4"></path>
                        </svg>
                        <p>No sources configured</p>
                        <p class="text-sm">Run <code class="bg-gray-100 px-2 py-1 rounded">dango source add</code> to add a source</p>
                    </div>
                </td>
            </tr>
        `;
        return;
    }

    const canSync = window.DANGO_USER_ROLE === 'admin' || window.DANGO_USER_ROLE === 'editor';

    sources.forEach(s => { s.type_display = formatSourceType(s.type); });

    // Apply sort and filter
    const sorted = applySourcesSort(sources);
    const filtered = applySourcesFilter(sorted);

    if (filtered.length === 0 && sourceFilterText) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                    <p>No sources match "<span class="font-medium">${escapeHtml(sourceFilterText)}</span>"</p>
                </td>
            </tr>
        `;
        updateSourcesSortArrows();
        return;
    }

    tbody.innerHTML = filtered.map(source => {
        const isSyncing = activeSyncs.has(source.name);
        const hasFileOps = activeFileOperations.has(source.name);
        const isPostSync = postSyncSources.has(source.name);
        const isDisabled = isSyncing || hasFileOps;

        console.log(`🎨 [renderSourcesTable] Source "${source.name}": isSyncing=${isSyncing}, hasFileOps=${hasFileOps}, isPostSync=${isPostSync}, status="${source.status}"`);

        const buttonDisabled = isDisabled ? 'disabled' : '';
        const buttonText = isSyncing
            ? (isPostSync ? 'Processing...' : 'Syncing...')
            : (hasFileOps ? 'Processing...' : 'Sync Now');

        // For file sources (csv/local_files), clicking the row opens upload modal
        // For other sources, clicking the row opens detail modal
        const isFileSource = source.type === 'csv' || source.type === 'local_files';
        const rowClickHandler = isFileSource
            ? `openCsvUploadModal('${source.name}')`
            : `openSourceDetail('${source.name}')`;

        const rowClickHelp = isFileSource
            ? (canSync ? 'Click to upload files' : 'Click to view files')
            : 'Click to view details';

        // Action column: sync button for editors/admins, dash for viewers
        let actionColumn;
        if (!canSync) {
            actionColumn = '<span class="inline-block w-full text-center text-gray-300">—</span>';
        } else if (isFileSource) {
            // File sources: single "Sync Now" button, no dropdown
            actionColumn = `
                <button
                    onclick="event.stopPropagation(); triggerSync('${source.name}')"
                    class="text-blue-600 hover:text-blue-900 disabled:text-gray-400 disabled:cursor-not-allowed transition-colors duration-150"
                    id="sync-btn-${source.name}"
                    ${buttonDisabled}
                >
                    ${buttonText}
                </button>`;
        } else if (source.sync_mode === 'full_refresh' && !source.supports_date_range && !source.lookback_days) {
            // Full-refresh source without date range or lookback: simple button (no dropdown)
            actionColumn = `
                <button
                    onclick="event.stopPropagation(); triggerSync('${source.name}')"
                    class="text-blue-600 hover:text-blue-900 disabled:text-gray-400 disabled:cursor-not-allowed transition-colors duration-150"
                    id="sync-btn-${source.name}"
                    ${buttonDisabled}
                >
                    ${buttonText}
                </button>`;
        } else {
            // API sources with incremental or date range: split button
            actionColumn = `
                <div class="relative inline-flex" id="sync-menu-${source.name}">
                    <button
                        onclick="event.stopPropagation(); triggerSync('${source.name}')"
                        class="text-blue-600 hover:text-blue-900 disabled:text-gray-400 disabled:cursor-not-allowed transition-colors duration-150 rounded-l-md"
                        id="sync-btn-${source.name}"
                        ${buttonDisabled}
                    >
                        ${buttonText}
                    </button>
                    <button
                        onclick="event.stopPropagation(); toggleSyncMenu('${source.name}')"
                        class="text-blue-600 hover:text-blue-900 disabled:text-gray-400 disabled:cursor-not-allowed transition-colors duration-150 pl-1 ml-1"
                        ${buttonDisabled}
                    >
                        ▾
                    </button>
                    <div id="sync-dropdown-${source.name}" class="hidden fixed w-48 rounded-md shadow-lg bg-white ring-1 ring-black ring-opacity-5 z-50">
                        <div class="py-1">
                            <a href="#" onclick="event.preventDefault(); event.stopPropagation(); closeSyncMenus(); triggerFullRefresh('${source.name}')" class="block px-4 py-2 text-sm text-gray-700 hover:bg-gray-100">Full Refresh</a>
                            ${source.supports_date_range ? `<a href="#" onclick="event.preventDefault(); event.stopPropagation(); closeSyncMenus(); openDateRangeModal('${source.name}')" class="block px-4 py-2 text-sm text-gray-700 hover:bg-gray-100">Custom Date Range...</a>` : ''}
                        </div>
                    </div>
                </div>`;
        }

        return `
        <tr id="source-${source.name}" class="hover:bg-gray-50 transition-colors duration-150">
            <td class="px-6 py-4 whitespace-nowrap text-left text-sm font-medium">
                ${actionColumn}
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-left cursor-pointer tooltip" onclick="${rowClickHandler}" data-tooltip="${rowClickHelp}">
                <div class="flex items-center">
                    <div class="text-sm font-medium text-gray-900">${escapeHtml(source.name)}</div>
                    ${source.needs_attention ? '<span class="ml-2 px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">Needs Attention</span>' : ''}
                </div>
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-left cursor-pointer tooltip" data-col="status" onclick="event.stopPropagation(); openSyncHistory('${source.name}')" data-tooltip="Click to view sync history">
                ${renderStatusPill(source, isSyncing, hasFileOps)}
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-left text-sm text-gray-500" data-col="last-sync">
                ${formatRelativeTime(source.last_sync)}
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-left text-sm text-gray-400">
                ${source.has_schedule ? `<span class="tooltip" data-tooltip="${source.schedule_display || ''}">${source.schedule_display || 'Scheduled'}</span>` : '<span class="inline-block w-full text-center text-gray-300">—</span>'}
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-left">
                <span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-gray-100 text-gray-800">
                    ${formatSourceType(source.type)}
                </span>
                <div class="text-xs text-gray-400 mt-0.5">${source.lookback_days ? `Incremental (${source.lookback_days}d lookback)` : source.sync_mode === 'full_refresh' ? 'Full Refresh' : 'Incremental'}</div>
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-right text-sm text-gray-500" data-col="rows">
                ${renderRowCount(source)}
            </td>
        </tr>
        `;
    }).join('');
    updateSourcesSortArrows();
}

function getStatusBadge(status) {
    const badges = {
        'synced': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-green-100 text-green-800">Synced</span>',
        'syncing': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-blue-100 text-blue-800 animate-pulse">⏳ Syncing...</span>',
        'processing': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-purple-100 text-purple-800 animate-pulse">⚙️ Processing...</span>',
        'partial': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">⚠ Partial</span>',
        'empty': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">Empty</span>',
        'not_synced': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-gray-100 text-gray-800">Not Synced</span>',
        'failed': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-red-100 text-red-800">Failed</span>',
        'stale': '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">⚠ Stale</span>',
    };

    return badges[status] || badges['not_synced'];
}

/**
 * Render row count with table breakdown for multi-resource sources
 *
 * @param {object} source - Source object with row_count and optional tables array
 * @returns {string} HTML for row count display
 */
function renderRowCount(source) {
    if (source.row_count === null || source.row_count === undefined) {
        return '-';
    }

    // If no tables breakdown or single table, show simple count
    if (!source.tables || source.tables.length <= 1) {
        return `1 table, ${source.row_count.toLocaleString()} rows`;
    }

    // Multi-resource source: show breakdown with clean bullets (no monospace needed)
    const tablesList = source.tables
        .map(t => `<div class="text-xs text-gray-600 pl-4 py-0.5">• <a href="/catalog?model=${encodeURIComponent(t.name)}" class="font-medium text-blue-600 hover:text-blue-800 hover:underline" onclick="event.stopPropagation()">${escapeHtml(t.name)}</a>: ${t.row_count.toLocaleString()} rows</div>`)
        .join('');

    return `
        <div class="flex flex-col">
            <div class="font-medium text-sm">${source.tables.length} tables, ${source.row_count.toLocaleString()} total rows</div>
            <div class="mt-1">${tablesList}</div>
        </div>
    `;
}

/**
 * Render status pill with freshness information
 *
 * @param {object} source - Source object with freshness data
 * @param {boolean} isSyncing - Whether source is currently syncing
 * @param {boolean} hasFileOps - Whether source has file operations in progress
 * @returns {string} HTML for status pill
 */
function renderStatusPill(source, isSyncing, hasFileOps) {
    // Handle active states first
    if (isSyncing) {
        // Distinguish dbt-building from data-loading
        if (dbtRunStartTime !== null) {
            return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800 animate-pulse">🔨 Building models...</span>';
        }
        if (postSyncSources.has(source.name)) {
            return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-purple-100 text-purple-800 animate-pulse">⚙️ Processing...</span>';
        }
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-blue-100 text-blue-800 animate-pulse">⏳ Syncing...</span>';
    }

    if (hasFileOps) {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-purple-100 text-purple-800 animate-pulse">⚙️ Processing...</span>';
    }

    // Check source.status for backend-computed staleness
    if (source.status === 'stale') {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">⚠ Stale</span>';
    }

    // Use freshness data if available
    const freshness = source.freshness;

    if (!freshness || freshness.status === 'never_synced') {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-gray-100 text-gray-800">⚪ Never Synced</span>';
    }

    if (freshness.status === 'failed') {
        return `<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-red-100 text-red-800">❌ Failed</span>`;
    }

    if (freshness.status === 'partial') {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">⚠ Partial</span>';
    }

    if (freshness.status === 'empty') {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-yellow-100 text-yellow-800">⚪ No Data</span>';
    }

    // All successful syncs show uniform status (timestamp shown in Last Sync column)
    if (freshness.status === 'synced') {
        return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-green-100 text-green-800">✓ Synced</span>';
    }

    // Fallback for any other status
    return '<span class="px-2 inline-flex text-xs leading-5 font-semibold rounded-full bg-gray-100 text-gray-800">✓ Synced</span>';
}

function updateSourceStatus(sourceName, newStatus) {
    console.log(`🔄 [updateSourceStatus] Setting ${sourceName} to "${newStatus}"`);

    // Update the sources array if it exists (for consistency)
    const source = sources.find(s => s.name === sourceName);
    if (source) {
        source.status = newStatus;
        console.log(`🔄 [updateSourceStatus] Updated sources array for ${sourceName}`);
    }

    // ALWAYS update the DOM directly, regardless of array state
    // This ensures status updates work even before sources array is loaded
    const row = document.getElementById(`source-${sourceName}`);
    console.log(`🔄 [updateSourceStatus] Row element found:`, !!row);

    if (row) {
        const statusCell = row.querySelector('td[data-col="status"]');
        if (statusCell) {
            statusCell.innerHTML = getStatusBadge(newStatus);
        }

        // Disable/enable sync button
        const syncBtn = document.getElementById(`sync-btn-${sourceName}`);
        if (syncBtn) {
            syncBtn.disabled = newStatus === 'syncing';
            syncBtn.innerHTML = newStatus === 'syncing' ? 'Syncing...' : 'Sync Now';
        }
    } else {
        // Row doesn't exist yet - table hasn't been rendered
        // Force a re-render of the table if we have sources data
        if (sources && sources.length > 0) {
            renderSourcesTable();
        }
    }
}

function updateSourceRowAfterSync(sourceName, result) {
    const row = document.getElementById(`source-${sourceName}`);
    if (!row) {
        loadSources();
        return;
    }

    // Reload full source data from API to get correct status
    // (sync may have succeeded with 0 rows = "empty", or failed)
    loadSources();
    return;

    // Update row count
    if (result.rows_loaded !== undefined && result.rows_loaded !== null) {
        const rowCountCell = row.querySelector('td[data-col="rows"]');
        if (rowCountCell) {
            rowCountCell.textContent = result.rows_loaded.toLocaleString();
        }
    }

    // Update last sync time
    const lastSyncCell = row.querySelector('td[data-col="last-sync"]');
    if (lastSyncCell) {
        lastSyncCell.textContent = 'Just now';
    }

    // Re-enable sync button
    const syncBtn = document.getElementById(`sync-btn-${sourceName}`);
    if (syncBtn) {
        syncBtn.disabled = false;
        syncBtn.innerHTML = 'Sync Now';
    }

    // Update sources array for consistency with future renders
    const sourceObj = sources.find(s => s.name === sourceName);
    if (sourceObj) {
        sourceObj.freshness = { status: 'synced', last_sync_time: result.timestamp };
        sourceObj.last_sync = result.timestamp;
        if (result.rows_loaded !== undefined) sourceObj.row_count = result.rows_loaded;
    }
}

function showSourcesError() {
    const tbody = document.getElementById('sources-table-body');
    if (!tbody) return;
    tbody.innerHTML = `
        <tr>
            <td colspan="7" class="px-6 py-8 text-center text-red-500">
                <div class="flex flex-col items-center space-y-2">
                    <svg class="w-12 h-12" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>
                    </svg>
                    <p>Error loading sources</p>
                    <button onclick="loadSources()" class="text-sm text-blue-600 hover:text-blue-800">Retry</button>
                </div>
            </td>
        </tr>
    `;
}

// ============================================================================
// Activity Log
// ============================================================================

function addLogEntry(level, message, source = 'system') {
    const timestamp = new Date().toLocaleTimeString();
    const entry = { timestamp, level, source, message };

    activityLog.unshift(entry);

    // Limit log size
    if (activityLog.length > MAX_LOG_ENTRIES) {
        activityLog = activityLog.slice(0, MAX_LOG_ENTRIES);
    }

    renderActivityLog();
}

function renderActivityLog() {
    const logContainer = document.getElementById('activity-log');
    if (!logContainer) return;

    if (activityLog.length === 0) {
        logContainer.innerHTML = '<tr><td colspan="4" class="px-6 py-8 text-center text-gray-500 text-sm">No recent activity</td></tr>';
        return;
    }

    logContainer.innerHTML = activityLog.map(entry => {
        const levelBadge = getLevelBadge(entry.level);
        const sourceDisplay = formatSource(entry.source);
        // Keep original formatting - don't trim whitespace, preserve newlines
        const formattedMessage = escapeHtml(entry.message || '');

        return `
            <tr class="hover:bg-gray-50 transition-colors duration-150">
                <td class="px-4 py-3 whitespace-nowrap">${levelBadge}</td>
                <td class="px-4 py-3 text-sm text-gray-600">${sourceDisplay}</td>
                <td class="px-4 py-3 whitespace-nowrap text-xs text-gray-500">${escapeHtml(entry.timestamp)}</td>
                <td class="px-4 py-3 text-sm text-gray-900"><pre class="log-message">${formattedMessage}</pre></td>
            </tr>
        `;
    }).join('');
}

function getLevelBadge(level) {
    const badges = {
        'info': '<span class="px-2 py-1 text-xs rounded-full bg-blue-100 text-blue-800">Info</span>',
        'success': '<span class="px-2 py-1 text-xs rounded-full bg-green-100 text-green-800">Success</span>',
        'warning': '<span class="px-2 py-1 text-xs rounded-full bg-yellow-100 text-yellow-800">Warning</span>',
        'error': '<span class="px-2 py-1 text-xs rounded-full bg-red-100 text-red-800">Error</span>',
    };
    return badges[level] || badges['info'];
}

function clearLog() {
    activityLog = [];
    renderActivityLog();
}

// ============================================================================
// Toast Notifications
// ============================================================================

function showToast(message, type = 'info') {
    let container = document.getElementById('toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toast-container';
        container.className = 'fixed bottom-4 right-4 space-y-2 z-50';
        document.body.appendChild(container);
    }

    const bgColors = {
        'info': 'bg-blue-500',
        'success': 'bg-green-500',
        'warning': 'bg-yellow-500',
        'error': 'bg-red-500',
    };

    const toast = document.createElement('div');
    toast.className = `${bgColors[type] || bgColors.info} text-white px-6 py-3 rounded-lg shadow-lg transform transition-all duration-300 ease-in-out opacity-0 translate-x-full`;
    toast.textContent = message;

    container.appendChild(toast);

    // Timer audit: fire-and-forget animation timeouts. Toast self-removes from DOM.
    // Trigger animation
    setTimeout(() => {
        toast.classList.remove('opacity-0', 'translate-x-full');
    }, 10);

    // Remove after 4 seconds
    setTimeout(() => {
        toast.classList.add('opacity-0', 'translate-x-full');
        setTimeout(() => {
            container.removeChild(toast);
        }, 300);
    }, 4000);
}

// ============================================================================
// Global Functions (called from HTML)
// ============================================================================

function refreshSources() {
    showToast('Refreshing sources...', 'info');
    loadSources();
}

// ============================================================================
// CSV Upload Modal
// ============================================================================

async function openCsvUploadModal(sourceName) {
    // Find the source
    const source = sources.find(s => s.name === sourceName);
    if (!source || (source.type !== 'csv' && source.type !== 'local_files')) {
        showToast('Invalid file source', 'error');
        return;
    }

    // Show modal
    const modal = document.getElementById('upload-modal');
    if (!modal) return;
    modal.classList.remove('hidden');

    // Set source name
    const sourceNameEl = document.getElementById('upload-source-name');
    if (sourceNameEl) sourceNameEl.textContent = sourceName;

    // Reset form and clear previous error/progress state
    document.getElementById('csv-upload-form')?.reset();
    document.getElementById('upload-error')?.classList.add('hidden');
    document.getElementById('upload-progress')?.classList.add('hidden');

    // Hide upload form for viewers (read-only modal)
    const canEdit = window.DANGO_USER_ROLE === 'admin' || window.DANGO_USER_ROLE === 'editor';
    const uploadForm = document.getElementById('csv-upload-form');
    if (uploadForm) uploadForm.style.display = canEdit ? '' : 'none';

    // Update file input accept attribute for local_files sources
    const fileInput = document.getElementById('csv-file-input');
    if (fileInput) {
        fileInput.accept = source.type === 'local_files'
            ? '.csv,.json,.jsonl,.ndjson,.parquet'
            : '.csv';
    }

    // Populate configuration from source details
    try {
        const details = await apiCall(`/api/sources/${sourceName}/details`);
        const configKey = source.type === 'local_files' ? 'local_files' : 'csv';
        const fileConfig = details.config[configKey] || {};

        // Display directory
        const dirEl = document.getElementById('upload-directory');
        if (dirEl) dirEl.textContent = fileConfig.directory || 'data';

        // Display file pattern
        const patternEl = document.getElementById('upload-file-pattern');
        if (patternEl) patternEl.textContent = fileConfig.file_pattern || (source.type === 'local_files' ? '*' : '*.csv');

        // Display regeneration notes (if present)
        const notesContainer = document.getElementById('upload-notes-container');
        const notesSpan = document.getElementById('upload-notes');
        if (!notesContainer || !notesSpan) {
            // Notes elements not on this page
        } else if (fileConfig.notes && fileConfig.notes.trim()) {
            notesSpan.textContent = fileConfig.notes;
            notesContainer.style.display = 'block';
        } else {
            notesContainer.style.display = 'none';
        }

    } catch (error) {
        console.error('Error loading source config:', error);
        showToast('Failed to load source configuration', 'error');
    }

    // Load CSV files
    loadCsvFilesList(sourceName);
}

async function loadCsvFilesList(sourceName) {
    const container = document.getElementById('csv-files-list');
    if (!container) return;

    try {
        const data = await apiCall(`/api/sources/${sourceName}/csv-files`);

        if (!data.files || data.files.length === 0) {
            container.innerHTML = `
                <p class="text-gray-500 text-center py-2">No files found</p>
            `;
            return;
        }

        // Group files by status
        const canDelete = window.DANGO_USER_ROLE === 'admin' || window.DANGO_USER_ROLE === 'editor';
        const filesHtml = data.files.map(file => {
            let statusBadge = '';
            let statusColor = '';
            let statusIcon = '';

            if (file.on_disk && file.loaded) {
                statusBadge = 'Loaded';
                statusColor = 'bg-green-100 text-green-800';
                statusIcon = '✓';
            } else if (file.on_disk && !file.loaded) {
                statusBadge = 'Not loaded';
                statusColor = 'bg-yellow-100 text-yellow-800';
                statusIcon = '◉';
            } else if (!file.on_disk && file.loaded) {
                statusBadge = 'Deleted';
                statusColor = 'bg-red-100 text-red-800';
                statusIcon = '⚠';
            }

            const sizeDisplay = formatFileSize(file.size);
            const rowsDisplay = file.rows_loaded ? `${file.rows_loaded.toLocaleString()} rows` : '';

            // Add delete button for files on disk (editors/admins only)
            const safeFilename = file.filename.replace(/[^a-zA-Z0-9]/g, '_');
            const deleteButton = (file.on_disk && canDelete) ?
                `<button
                    id="delete-btn-${safeFilename}"
                    data-source="${escapeHtml(sourceName)}"
                    data-path="${escapeHtml(file.path)}"
                    data-filename="${escapeHtml(file.filename)}"
                    data-safe="${safeFilename}"
                    onclick="handleFileDelete(this.dataset.source, this.dataset.path, this.dataset.filename, this.dataset.safe)"
                    class="ml-2 text-red-600 hover:text-red-800 text-xs font-medium tooltip"
                    data-tooltip="Delete file">
                    Delete
                </button>` : '';

            return `
                <div class="flex items-center justify-between py-2 border-b border-blue-100 last:border-0">
                    <div class="flex-1 min-w-0">
                        <div class="font-medium text-gray-900 truncate">${escapeHtml(file.filename)}</div>
                        <div class="text-xs text-gray-500">${sizeDisplay}${rowsDisplay ? ' • ' + rowsDisplay : ''}</div>
                    </div>
                    <div class="flex items-center gap-2">
                        <span class="inline-flex items-center px-2 py-1 rounded text-xs font-medium ${statusColor}">
                            ${statusIcon} ${statusBadge}
                        </span>
                        ${deleteButton}
                    </div>
                </div>
            `;
        }).join('');

        container.innerHTML = `
            <div class="max-h-48 overflow-y-auto space-y-1">
                ${filesHtml}
            </div>
            <div class="mt-2 pt-2 border-t border-blue-200 text-xs text-gray-500">
                ${data.files_on_disk} file(s) on disk • ${data.files_loaded} file(s) loaded
            </div>
        `;

    } catch (error) {
        console.error('Error loading CSV files:', error);
        container.innerHTML = `
            <p class="text-red-500 text-center py-2">Failed to load file list</p>
        `;
    }
}

async function handleFileDelete(sourceName, filePath, filename, safeFilename) {
    // Confirm deletion
    const confirmed = confirm(`Are you sure you want to delete "${filename}"?\n\nThis will immediately:\n• Remove the file from disk\n• Remove all associated data from the database\n\nThis action cannot be undone.`);

    if (!confirmed) {
        return;
    }

    // Track this delete operation to prevent premature loadSources() retries
    const operationId = `delete-${Date.now()}`;
    addFileOperation(sourceName, operationId);

    // Close modal immediately to prevent user from clicking other actions
    showToast(`Deleting ${filename}...`, 'info');
    closeUploadModal();
    addLogEntry('info', `Deleting file: ${filename}`, sourceName);

    // OPTIMISTIC UPDATE: Show syncing BEFORE delete starts
    console.log('🗑️ [Delete] Setting optimistic syncing state BEFORE fetch');
    activeSyncs.set(sourceName, Date.now());
    updateSyncCounter();
    renderSourcesTable();

    try {
        // Call DELETE endpoint
        const response = await fetch(`/api/sources/${sourceName}/csv-files?file_path=${encodeURIComponent(filePath)}`, {
            method: 'DELETE',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
            }
        });

        const result = await response.json();

        if (response.ok && result.success) {
            showToast(result.message, 'success');
            addLogEntry('success', `Deleted file: ${filename}`, sourceName);
            // Syncing state already set optimistically before delete
            // WebSocket events will take over and eventually clear it

            // Don't call loadSources immediately - let WebSocket events handle updates
            // This prevents page freeze from querying locked DuckDB during sync
        } else {
            throw new Error(result.detail || 'Delete failed');
        }
    } catch (error) {
        console.error('Error deleting file:', error);
        showToast(`Failed to delete file: ${error.message}`, 'error');
        addLogEntry('error', `Failed to delete file: ${filename} - ${error.message}`, sourceName);
        // Revert optimistic update on error
        activeSyncs.delete(sourceName);
        updateSyncCounter();
        renderSourcesTable();
    } finally {
        // Note: Don't remove the operation here - it will be cleared by the WebSocket
        // event handler when dbt_run_all_completed fires for this source
        // This ensures we don't trigger premature loadSources() retries
    }
}

// Make function available globally
window.handleFileDelete = handleFileDelete;

function closeUploadModal() {
    document.getElementById('upload-modal')?.classList.add('hidden');
    document.getElementById('upload-progress')?.classList.add('hidden');
    document.getElementById('upload-error')?.classList.add('hidden');

    // Clear selected files display
    const filesList = document.getElementById('selected-files');
    const filesListContainer = document.getElementById('selected-files-list');
    if (filesList) filesList.innerHTML = '';
    if (filesListContainer) filesListContainer.classList.add('hidden');
}

function syncSourceFromModal() {
    const sourceEl = document.getElementById('upload-source-name');
    if (!sourceEl) return;
    const sourceName = sourceEl.textContent;
    if (sourceName) {
        // Close modal first
        closeUploadModal();
        // Trigger sync
        triggerSync(sourceName);
    }
}

window.openCsvUploadModal = openCsvUploadModal;
window.syncSourceFromModal = syncSourceFromModal;

async function handleCsvUpload() {
    const fileInput = document.getElementById('csv-file');
    const sourceEl = document.getElementById('upload-source-name');
    if (!fileInput || !sourceEl) return;
    const sourceName = sourceEl.textContent;

    if (!fileInput.files || fileInput.files.length === 0) {
        showToast('Please select at least one CSV file', 'error');
        return;
    }

    const files = Array.from(fileInput.files);
    const fileNames = files.map(f => f.name).join(', ');

    // Track this upload batch to prevent premature loadSources() retries
    // Files are uploaded to disk first, then ONE sync runs for all files at the end
    const operationId = `upload-batch-${Date.now()}`;
    const fileCount = files.length;
    addFileOperation(sourceName, operationId);
    console.log(`📤 [Upload] Tracking batch of ${fileCount} files under operation ${operationId}`);

    // Show progress, hide previous errors, disable buttons during upload
    const progressEl = document.getElementById('upload-progress');
    if (progressEl) progressEl.classList.remove('hidden');
    const errorEl = document.getElementById('upload-error');
    if (errorEl) errorEl.classList.add('hidden');
    const submitBtn = document.querySelector('#csv-upload-form button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    const syncBtn = document.getElementById('modal-sync-btn');
    if (syncBtn) syncBtn.disabled = true;

    let successCount = 0;
    let failCount = 0;
    const failedDetails = [];

    try {
        // Upload each file sequentially
        for (const file of files) {
            const formData = new FormData();
            formData.append('file', file);

            try {
                const response = await fetch(`/api/sources/${sourceName}/upload-csv`, {
                    method: 'POST',
                    headers: {
                        'X-Requested-With': 'XMLHttpRequest',
                    },
                    body: formData
                });

                const result = await response.json();

                if (response.ok && result.success) {
                    successCount++;
                    addLogEntry('success', `File uploaded: ${file.name}`, sourceName);
                } else {
                    failCount++;
                    const reason = result.detail || 'Unknown error';
                    failedDetails.push(`${file.name}: ${reason}`);
                    addLogEntry('error', `Upload failed: ${file.name} - ${reason}`, sourceName);
                }
            } catch (error) {
                failCount++;
                failedDetails.push(`${file.name}: ${error.message}`);
                addLogEntry('error', `Upload failed: ${file.name} - ${error.message}`, sourceName);
            }
        }

        // Show error details in modal (escaped to prevent XSS from filenames)
        if (failCount > 0 && errorEl) {
            const maxShown = 3;
            const shown = failedDetails.slice(0, maxShown).map(d => escapeHtml(d));
            const extra = failCount > maxShown ? `...and ${failCount - maxShown} more` : '';
            const label = successCount > 0
                ? `<strong>${failCount} file(s) failed:</strong>`
                : '<strong>Upload failed:</strong>';
            errorEl.innerHTML = label + '<br>' + shown.join('<br>') + (extra ? '<br>' + extra : '');
            errorEl.classList.remove('hidden');
        }

        // Handle results based on success/failure
        if (successCount > 0 && failCount === 0) {
            // All files succeeded — close modal and show success toast
            closeUploadModal();
            const fileWord = successCount === 1 ? 'file' : 'files';
            showToast(`Successfully uploaded ${successCount} ${fileWord} to disk. Syncing...`, 'success');
        } else if (failCount > 0 && successCount === 0) {
            // All files failed — clean up operation tracking
            removeFileOperation(sourceName, operationId);
        }

        // Trigger sync if any files succeeded
        if (successCount > 0) {
            console.log(`📤 [Upload] Triggering sync for ${successCount} uploaded files`);
            try {
                const syncResponse = await apiCall(`/api/sources/${sourceName}/sync`, 'POST', {
                    full_refresh: false
                }, 30000);
                console.log('📤 [Upload] Sync triggered successfully, WebSocket events will track progress');
            } catch (syncError) {
                console.error('Error triggering sync:', syncError);
                if (failCount === 0) {
                    showToast(`Files uploaded but sync failed: ${syncError.message}`, 'error');
                }
                removeFileOperation(sourceName, operationId);
            }
        }
    } catch (error) {
        console.error('Error uploading file:', error);
        // Show error in modal instead of toast
        if (errorEl) {
            errorEl.innerHTML = `<strong>Upload failed:</strong> ${escapeHtml(error.message)}`;
            errorEl.classList.remove('hidden');
        }
        addLogEntry('error', `Upload failed: ${error.message}`, sourceName);
        // Clear operation on error
        removeFileOperation(sourceName, operationId);
    } finally {
        // Hide progress, re-enable buttons
        if (progressEl) progressEl.classList.add('hidden');
        if (submitBtn) submitBtn.disabled = false;
        if (syncBtn) syncBtn.disabled = false;

        // Clean up file input
        fileInput.value = '';

        // Clear the displayed selected files list
        const filesList = document.getElementById('selected-files');
        const filesListContainer = document.getElementById('selected-files-list');
        if (filesList) filesList.innerHTML = '';
        if (filesListContainer) filesListContainer.classList.add('hidden');
    }
}

// Handle CSV upload form submission - set up on page load
document.addEventListener('DOMContentLoaded', () => {
    const uploadForm = document.getElementById('csv-upload-form');
    if (uploadForm) {
        uploadForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            await handleCsvUpload();
        });
    }

    // Handle file selection display
    const fileInput = document.getElementById('csv-file');
    if (fileInput) {
        fileInput.addEventListener('change', (e) => {
            const files = e.target.files;
            const filesList = document.getElementById('selected-files');
            const filesListContainer = document.getElementById('selected-files-list');
            if (!filesList || !filesListContainer) return;

            if (files.length > 0) {
                // Clear previous list
                filesList.innerHTML = '';

                // Add each file to the list
                Array.from(files).forEach(file => {
                    const li = document.createElement('li');
                    li.textContent = file.name;
                    filesList.appendChild(li);
                });

                // Show the list
                filesListContainer.classList.remove('hidden');
            } else {
                // Hide the list if no files selected
                filesListContainer.classList.add('hidden');
            }
        });
    }
});

// ============================================================================
// Source Detail Modal
// ============================================================================

async function openSourceDetail(sourceName) {
    // Show modal and loading state
    const modal = document.getElementById('source-detail-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    document.getElementById('detail-loading')?.classList.remove('hidden');
    document.getElementById('detail-content')?.classList.add('hidden');
    const nameEl = document.getElementById('detail-source-name');
    if (nameEl) nameEl.textContent = sourceName;

    try {
        // Fetch source details
        const details = await apiCall(`/api/sources/${sourceName}/details`);

        // Update stats with table breakdown if applicable
        const detailRowCountElement = document.getElementById('detail-row-count');
        if (detailRowCountElement) {
            if (details.row_count === null) {
                detailRowCountElement.textContent = '-';
            } else if (details.tables && details.tables.length > 1) {
                // Multi-resource source: show table breakdown
                const tablesList = details.tables
                    .map(t => `<div class="text-xs text-gray-600 pl-4 py-0.5">• <a href="/catalog?model=${encodeURIComponent(t.name)}" class="font-medium text-blue-600 hover:text-blue-800 hover:underline">${escapeHtml(t.name)}</a>: ${t.row_count.toLocaleString()} rows</div>`)
                    .join('');

                detailRowCountElement.innerHTML = `
                    <div class="flex flex-col">
                        <div class="font-medium text-sm">${details.tables.length} tables, ${details.row_count.toLocaleString()} total rows</div>
                        <div class="mt-1">${tablesList}</div>
                    </div>
                `;
            } else {
                // Single resource or no breakdown: show simple count
                detailRowCountElement.textContent = '1 table, ' + details.row_count.toLocaleString() + ' rows';
            }
        }

        // Display freshness information
        const freshnessElement = document.getElementById('detail-freshness');
        if (freshnessElement && details.freshness) {
            const freshness = details.freshness;
            let freshnessHTML = '';

            if (freshness.status === 'never_synced') {
                freshnessHTML = '<span class="px-3 py-1 text-sm font-semibold rounded-full bg-gray-100 text-gray-800">⚪ Never Synced</span>';
            } else if (freshness.status === 'failed') {
                const timeAgo = formatRelativeTime(freshness.last_sync_time);
                freshnessHTML = `<span class="px-3 py-1 text-sm font-semibold rounded-full bg-red-100 text-red-800">❌ Failed ${timeAgo}</span>`;
            } else {
                // All successful syncs show uniform status
                const hoursAgo = freshness.hours_since_sync;

                if (hoursAgo !== null) {
                    const hoursText = hoursAgo < 1 ? `${Math.round(hoursAgo * 60)}m` : `${Math.round(hoursAgo)}h`;
                    freshnessHTML = `<span class="px-3 py-1 text-sm font-semibold rounded-full bg-green-100 text-green-800">✓ Synced (${hoursText} ago)</span>`;
                } else {
                    freshnessHTML = '<span class="px-3 py-1 text-sm font-semibold rounded-full bg-green-100 text-green-800">✓ Synced</span>';
                }
            }

            freshnessElement.innerHTML = freshnessHTML;
        }

        const syncModeEl = document.getElementById('detail-sync-mode');
        if (syncModeEl) {
            const mode = details.lookback_days ? 'Incremental' : (details.sync_mode === 'incremental' ? 'Incremental' : 'Full Refresh');
            const lookback = details.lookback_days ? ` (${details.lookback_days}d lookback)` : '';
            syncModeEl.textContent = mode + lookback;
        }

        const history = details.history || [];
        const syncCountEl = document.getElementById('detail-sync-count');
        if (syncCountEl) syncCountEl.textContent = history.length;

        if (history.length > 0) {
            // Check if last sync failed and display error prominently
            if (history[0].status === 'failed' && history[0].error_message) {
                const errorAlert = document.getElementById('detail-error-alert');
                const errorMsgContainer = document.getElementById('detail-error-message');
                if (!errorMsgContainer || !errorAlert) {
                    // Error display elements not on this page
                } else {
                    const errorMessage = errorMsgContainer.querySelector('pre');
                    if (errorMessage) {
                        errorAlert.classList.remove('hidden');
                        errorMessage.textContent = history[0].error_message;
                    }
                }
            } else {
                document.getElementById('detail-error-alert')?.classList.add('hidden');
            }
        } else {
            document.getElementById('detail-error-alert')?.classList.add('hidden');
        }

        // Saved warning that some rows may be loaded twice (plain text, never HTML)
        const duplicatesText = details.possible_duplicates_message || '';
        const duplicatesMessage = document.getElementById('detail-duplicates-message');
        if (duplicatesMessage) {
            duplicatesMessage.textContent = duplicatesText;
        }
        const duplicatesAlert = document.getElementById('detail-duplicates-alert');
        if (duplicatesAlert) {
            duplicatesAlert.classList.toggle('hidden', !duplicatesText);
        }

        // Display configuration with custom rendering for different source types
        const configElement = document.getElementById('detail-config');
        if (!configElement) {
            // Config element not on this page
        } else if (details.config.type === 'stripe' && details.config.stripe) {
            // Clean rendering for Stripe sources - only show user-relevant info
            const stripeConfig = details.config.stripe;
            const endpoints = stripeConfig.endpoints || [];
            const startDate = stripeConfig.start_date ? new Date(stripeConfig.start_date).toLocaleDateString('en-US', { year: 'numeric', month: 'long', day: 'numeric' }) : 'Not specified';

            configElement.innerHTML = `<div class="space-y-3">
<div><span class="font-semibold text-gray-700">Data Sources:</span> <span class="text-gray-900">${escapeHtml(endpoints.join(', '))}</span></div>
<div><span class="font-semibold text-gray-700">Syncing From:</span> <span class="text-gray-900">${escapeHtml(startDate)}</span></div>
${details.config.description ? `<div><span class="font-semibold text-gray-700">Notes:</span> <span class="text-gray-900">${escapeHtml(details.config.description)}</span></div>` : ''}
</div>`;
        } else if ((details.config.type === 'csv' && details.config.csv) || (details.config.type === 'local_files' && details.config.local_files)) {
            // Clean rendering for file sources - only show user-relevant info
            const fileConfig = details.config.type === 'local_files' ? details.config.local_files : details.config.csv;
            const defaultPattern = details.config.type === 'local_files' ? '*' : '*.csv';

            configElement.innerHTML = `<div class="space-y-3">
<div><span class="font-semibold text-gray-700">Upload Location:</span> <span class="text-gray-900">${escapeHtml(fileConfig.directory || 'data')}</span></div>
<div><span class="font-semibold text-gray-700">File Pattern:</span> <span class="text-gray-900">${escapeHtml(fileConfig.file_pattern || defaultPattern)}</span></div>
${details.config.type === 'local_files' ? '<div><span class="font-semibold text-gray-700">Formats:</span> <span class="text-gray-900">CSV, JSON, JSONL, Parquet</span></div>' : ''}
${details.config.description ? `<div><span class="font-semibold text-gray-700">Notes:</span> <span class="text-gray-900">${escapeHtml(details.config.description)}</span></div>` : ''}
</div>`;
        } else {
            // Fallback: formatted JSON for other source types
            configElement.textContent = JSON.stringify(details.config, null, 2);
        }

        // Render history table
        renderSourceHistory(history);

        // Set catalog link
        const catalogLinkEl = document.getElementById('detail-catalog-link');
        if (catalogLinkEl) {
            catalogLinkEl.innerHTML = `<a href="/catalog?source=${encodeURIComponent(sourceName)}" class="text-sm text-indigo-600 hover:text-indigo-800 hover:underline">View in Catalog &rarr;</a>`;
        }

        // Show content, hide loading
        document.getElementById('detail-loading')?.classList.add('hidden');
        document.getElementById('detail-content')?.classList.remove('hidden');

    } catch (error) {
        console.error('Error loading source details:', error);
        showToast(`Failed to load details for ${sourceName}`, 'error');
        closeSourceDetail();
    }
}

function closeSourceDetail() {
    document.getElementById('source-detail-modal')?.classList.add('hidden');
}

// Badge for a sync history entry. A status not listed here is shown as a failure.
function syncStatusBadge(status) {
    if (status === 'success') return { short: 'OK', long: 'Success', classes: 'bg-green-100 text-green-800' };
    if (status === 'partial') return { short: 'Partial', long: 'Partial', classes: 'bg-yellow-100 text-yellow-800' };
    if (status === 'interrupted') return { short: 'Interrupted', long: 'Interrupted', classes: 'bg-gray-100 text-gray-800' };
    return { short: 'Fail', long: 'Failed', classes: 'bg-red-100 text-red-800' };
}

async function openSyncHistory(sourceName) {
    const modal = document.getElementById('sync-history-modal');
    if (!modal) {
        // Fallback: open full detail modal scrolled to history
        await openSourceDetail(sourceName);
        setTimeout(() => {
            const el = document.getElementById('detail-history');
            if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }, 200);
        return;
    }

    // Show compact sync history modal
    modal.classList.remove('hidden');
    const nameEl = document.getElementById('sync-history-source-name');
    if (nameEl) nameEl.textContent = sourceName;

    const tbody = document.getElementById('sync-history-body');
    const noHistory = document.getElementById('sync-history-empty');
    if (tbody) tbody.innerHTML = '<tr><td colspan="4" class="px-4 py-3 text-center text-gray-500 text-sm">Loading...</td></tr>';
    if (noHistory) noHistory.classList.add('hidden');

    try {
        const response = await fetch(`/api/sources/${encodeURIComponent(sourceName)}/details`);
        if (!response.ok) throw new Error('Failed to load');
        const data = await response.json();
        const history = (data.history || []).slice(0, 5);

        if (!history.length) {
            if (tbody) tbody.innerHTML = '';
            if (noHistory) noHistory.classList.remove('hidden');
            return;
        }

        if (tbody) {
            tbody.innerHTML = history.map(entry => {
                const badge = syncStatusBadge(entry.status);
                const duration = entry.duration_seconds != null ? entry.duration_seconds.toFixed(1) + 's' : '-';
                const rows = entry.rows_processed != null ? entry.rows_processed.toLocaleString() : '-';
                const time = formatRelativeTime(entry.timestamp);
                return `<tr class="border-t border-gray-100">
                    <td class="px-4 py-2 text-sm text-gray-600">${time}</td>
                    <td class="px-4 py-2"><span class="px-2 py-0.5 text-xs font-medium rounded-full ${badge.classes}">${badge.short}</span></td>
                    <td class="px-4 py-2 text-sm text-gray-600">${escapeHtml(duration)}</td>
                    <td class="px-4 py-2 text-sm text-gray-600">${escapeHtml(rows)}</td>
                </tr>`;
            }).join('');
        }
    } catch (error) {
        console.error('Error loading sync history:', error);
        if (tbody) tbody.innerHTML = '<tr><td colspan="4" class="px-4 py-3 text-center text-red-500 text-sm">Failed to load history</td></tr>';
    }

    // Wire up "View full details" link
    const fullDetailsBtn = document.getElementById('sync-history-full-details');
    if (fullDetailsBtn) {
        fullDetailsBtn.onclick = () => {
            closeSyncHistory();
            openSourceDetail(sourceName);
        };
    }
}

function closeSyncHistory() {
    document.getElementById('sync-history-modal')?.classList.add('hidden');
}

function renderSourceHistory(history) {
    const tbody = document.getElementById('detail-history');
    const noHistory = document.getElementById('detail-no-history');
    if (!tbody || !noHistory) return;

    if (!history || history.length === 0) {
        tbody.innerHTML = '';
        noHistory.classList.remove('hidden');
        return;
    }

    noHistory.classList.add('hidden');

    tbody.innerHTML = history.map(entry => {
        const timestamp = new Date(entry.timestamp).toLocaleString();
        const badge = syncStatusBadge(entry.status);
        const statusBadge = `<span class="px-2 py-1 text-xs rounded-full ${badge.classes}">${badge.long}</span>`;

        const duration = entry.duration_seconds
            ? `${entry.duration_seconds}s`
            : '-';

        const syncType = entry.full_refresh ? 'Full Refresh' : 'Incremental';

        let rowContent = `
            <tr class="hover:bg-gray-50">
                <td class="px-4 py-3 text-sm text-gray-900">${timestamp}</td>
                <td class="px-4 py-3">${statusBadge}</td>
                <td class="px-4 py-3 text-sm text-gray-900">${duration}</td>
                <td class="px-4 py-3 text-sm text-gray-600">${syncType}</td>
            </tr>
        `;

        // Add error row if there's an error message
        if (entry.error_message) {
            rowContent += `
                <tr class="bg-red-50">
                    <td colspan="4" class="px-4 py-2 text-sm text-red-700">
                        <strong>Error:</strong>
                        <pre class="log-message mt-1">${escapeHtml(entry.error_message)}</pre>
                    </td>
                </tr>
            `;
        }

        // The data loaded, but its staging models could not be generated
        if (entry.staging_error) {
            rowContent += `
                <tr class="bg-yellow-50">
                    <td colspan="4" class="px-4 py-2 text-sm text-yellow-800">
                        <strong>Data loaded, but staging models were not generated:</strong>
                        <pre class="log-message mt-1">${escapeHtml(entry.staging_error)}</pre>
                    </td>
                </tr>
            `;
        }

        return rowContent;
    }).join('');
}

// ============================================================================
// dbt Models
// ============================================================================

let dbtModels = [];
// Track if dbt is currently running (timestamp when started, or null)
let dbtRunStartTime = null;
// Track individual models that are currently running (for per-model status)
let runningModels = new Set();

async function loadDbtModels(retryCount = 0) {
    try {
        const response = await apiCall('/api/dbt/models');
        dbtModels = response.models || [];
        renderDbtModelsTable();
        return dbtModels;  // Return the models array for WebSocket handler
    } catch (error) {
        console.error('Error loading dbt models:', error);

        // If timeout (database busy) and haven't retried too many times, retry
        if (error.message.includes('timed out') && retryCount < 3) {
            console.log(`Database busy, retrying dbt models load (attempt ${retryCount + 1}/3)...`);
            // Wait a bit before retrying (exponential backoff)
            await new Promise(resolve => setTimeout(resolve, 1000 * (retryCount + 1)));
            return loadDbtModels(retryCount + 1);
        }

        showDbtModelsError();
        return [];  // Return empty array on error
    }
}

// ============================================================================
// Models Table Sort & Filter
// ============================================================================

function applyModelsSort(models) {
    if (!modelSortColumn || !modelSortDirection || modelSortDirection === 'none') return models;
    const sortable = {
        'name': 'name',
        'schema': 'schema',
        'materialization': 'materialization',
        'rows': 'row_count',
        'last_run': 'last_run',
    };
    if (modelSortColumn === 'status') {
        const dir = modelSortDirection === 'desc' ? -1 : 1;
        return [...models].sort((a, b) => {
            const va = modelStatusOrder(a), vb = modelStatusOrder(b);
            return (va - vb) * dir;
        });
    }
    const accessor = sortable[modelSortColumn];
    return accessor ? sortByProp(models, accessor, modelSortDirection) : models;
}

function modelStatusOrder(model) {
    if (runningModels.has(model.name) || dbtRunStartTime !== null) return 0;
    const order = { 'success': 10, 'stale': 20, 'error': 30, 'skipped': 40 };
    return order[model.status] != null ? order[model.status] : 99;
}

function applyModelsFilter(models) {
    if (!modelFilterText) return models;
    return filterByText(models, modelFilterText, ['name', 'schema', 'materialization']);
}

function updateModelsSortArrows() {
    const table = document.querySelector('#dbt-models-table-body')?.closest('table');
    if (!table) return;
    table.querySelectorAll('thead th[data-sort-key]').forEach((th) => {
        const colKey = th.dataset.sortKey;
        // Use a dedicated span for the arrow to avoid mutating label text
        let arrow = th.querySelector('.sort-arrow');
        if (!arrow) {
            arrow = document.createElement('span');
            arrow.className = 'sort-arrow';
            th.appendChild(arrow);
        }
        if (colKey === modelSortColumn && modelSortDirection && modelSortDirection !== 'none') {
            arrow.textContent = modelSortDirection === 'asc' ? ' ▲' : ' ▼';
        } else {
            arrow.textContent = '';
        }
    });
}

function initModelsSortHeaders() {
    const table = document.querySelector('#dbt-models-table-body')?.closest('table');
    if (!table) return;
    const thead = table.querySelector('thead');
    if (!thead || thead.dataset.sortInit) return;
    thead.dataset.sortInit = '1';

    thead.addEventListener('click', (e) => {
        const th = e.target.closest('th[data-sort-key]');
        if (!th) return;
        const colKey = th.dataset.sortKey;

        if (modelSortColumn === colKey) {
            if (modelSortDirection === 'asc') modelSortDirection = 'desc';
            else if (modelSortDirection === 'desc') { modelSortColumn = 'name'; modelSortDirection = 'asc'; }
            else { modelSortColumn = colKey; modelSortDirection = 'asc'; }
        } else {
            modelSortColumn = colKey;
            modelSortDirection = 'asc';
        }
        localStorage.setItem('dango-models-sort-column', modelSortColumn || '');
        localStorage.setItem('dango-models-sort-direction', modelSortDirection || '');
        renderDbtModelsTable();
    });
}

function initModelsFilter() {
    const input = document.getElementById('models-filter-input');
    if (!input) return;
    const clearBtn = document.getElementById('models-filter-clear');

    input.value = modelFilterText || '';
    if (clearBtn) {
        clearBtn.classList.toggle('invisible', !modelFilterText);
    }

    input.addEventListener('input', () => {
        modelFilterText = input.value;
        localStorage.setItem('dango-models-filter', modelFilterText);
        if (clearBtn) clearBtn.classList.toggle('invisible', !modelFilterText);
        renderDbtModelsTable();
    });

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            input.value = '';
            modelFilterText = '';
            localStorage.setItem('dango-models-filter', '');
            clearBtn.classList.add('invisible');
            renderDbtModelsTable();
        });
    }
}

function renderDbtModelsTable() {
    const tbody = document.getElementById('dbt-models-table-body');
    if (!tbody) return;

    // If dbt is running but we don't have models data yet, show running state
    if (dbtRunStartTime !== null && (!dbtModels || dbtModels.length === 0)) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                    <p class="text-blue-600">dbt is running...</p>
                    <p class="text-sm mt-2">Loading model information</p>
                </td>
            </tr>
        `;
        return;
    }

    if (!dbtModels || dbtModels.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                    <p>No dbt models found</p>
                    <p class="text-sm mt-2">Run <code class="bg-gray-100 px-2 py-1 rounded">dbt compile</code> to generate manifest</p>
                </td>
            </tr>
        `;
        return;
    }

    const canRun = window.DANGO_USER_ROLE === 'admin' || window.DANGO_USER_ROLE === 'editor';

    // Apply sort and filter
    const sorted = applyModelsSort(dbtModels);
    const filtered = applyModelsFilter(sorted);

    if (filtered.length === 0 && modelFilterText) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="px-6 py-8 text-center text-gray-500">
                    <p>No models match "<span class="font-medium">${escapeHtml(modelFilterText)}</span>"</p>
                </td>
            </tr>
        `;
        updateModelsSortArrows();
        return;
    }

    tbody.innerHTML = filtered.map(model => {
        // Disable ALL buttons if ANY model is running (prevents concurrent runs and DuckDB locking)
        const anyModelRunning = runningModels.size > 0 || dbtRunStartTime !== null;
        const buttonDisabled = anyModelRunning ? 'disabled' : '';
        const buttonText = anyModelRunning ? 'Running...' : 'Run';

        // Only show "Running" badge for the specific model(s) that are actually running
        const isThisModelRunning = runningModels.has(model.name) || dbtRunStartTime !== null;

        // Format row count
        const rowCount = model.row_count !== null && model.row_count !== undefined
            ? model.row_count.toLocaleString()
            : '-';

        // Format last run timestamp
        let lastRun = '-';
        if (model.last_run) {
            try {
                const runDate = new Date(model.last_run);
                const now = new Date();
                const diffMs = now - runDate;
                const diffMins = Math.floor(diffMs / 60000);
                const diffHours = Math.floor(diffMs / 3600000);
                const diffDays = Math.floor(diffMs / 86400000);

                if (diffMins < 1) {
                    lastRun = 'Just now';
                } else if (diffMins < 60) {
                    lastRun = `${diffMins}m ago`;
                } else if (diffHours < 24) {
                    lastRun = `${diffHours}h ago`;
                } else if (diffDays < 7) {
                    lastRun = `${diffDays}d ago`;
                } else {
                    lastRun = runDate.toLocaleDateString();
                }
            } catch (e) {
                lastRun = '-';
            }
        }

        // Status badge - use actual status from run_results.json
        let statusBadge;
        if (isThisModelRunning) {
            // Currently running via UI
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-yellow-100 text-yellow-800"><span class="inline-block animate-pulse mr-1">●</span>Running</span>';
        } else if (model.status === 'success') {
            // Last run succeeded
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-green-100 text-green-800">✓ Success</span>';
        } else if (model.status === 'stale') {
            // Upstream source failed — data may be outdated
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-yellow-100 text-yellow-800">Stale</span>';
        } else if (model.status === 'error') {
            // Last run failed
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-red-100 text-red-800">✗ Error</span>';
        } else if (model.status === 'skipped') {
            // Was skipped in last run
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-gray-100 text-gray-600">⊘ Skipped</span>';
        } else {
            // Never run or status unknown
            statusBadge = '<span class="px-2 py-1 text-xs rounded-full bg-gray-100 text-gray-600">Not Run</span>';
        }

        // Action buttons: Run/Run+ for editors/admins, docs link for all
        const actionButtons = canRun ? `
                    <button
                        onclick="runDbtModel('${model.name}', false)"
                        class="text-blue-600 hover:text-blue-900 disabled:text-gray-400 disabled:cursor-not-allowed mr-3"
                        id="dbt-btn-${model.name}"
                        ${buttonDisabled}
                    >
                        ${buttonText}
                    </button>
                    <button
                        onclick="runDbtModel('${model.name}', true)"
                        class="text-green-600 hover:text-green-900 disabled:text-gray-400 disabled:cursor-not-allowed mr-3 tooltip"
                        ${buttonDisabled}
                        data-tooltip="Run with downstream models"
                    >
                        Run+
                    </button>` : '';

        return `
            <tr class="hover:bg-gray-50 transition-colors duration-150">
                <td class="px-6 py-4 whitespace-nowrap">
                    <div class="text-sm font-medium text-gray-900">${escapeHtml(model.name)}</div>
                </td>
                <td class="px-6 py-4 whitespace-nowrap" data-column="status">
                    ${statusBadge}
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-gray-600">
                    ${lastRun}
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-right text-sm font-medium">
                    ${actionButtons}
                    <a
                        href="/catalog?model=${encodeURIComponent(model.name)}"
                        target="_blank" rel="noopener noreferrer"
                        class="text-blue-600 hover:text-blue-900 tooltip"
                        data-tooltip="View documentation"
                    >
                        📖
                    </a>
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-gray-600">
                    ${escapeHtml(model.schema || '-')}
                </td>
                <td class="px-6 py-4 whitespace-nowrap">
                    <span class="px-2 py-1 text-xs rounded-full bg-blue-100 text-blue-800">
                        ${model.materialization || 'view'}
                    </span>
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-gray-600">
                    ${rowCount}
                </td>
            </tr>
        `;
    }).join('');
    updateModelsSortArrows();
}

async function runDbtModel(modelName, cascade) {
    // Server-side locking will prevent concurrent runs
    // No client-side blocking needed - server returns error if locked
    try {
        // Optimistically disable button
        updateDbtModelStatus(modelName, true);
        addLogEntry('info', `Triggering model run`, `dbt:${modelName}`);

        // Use longer timeout for dbt operations (30s) - actual status updates come via WebSocket
        const response = await apiCall(`/api/dbt/models/${modelName}/run?cascade=${cascade}`, 'POST', null, 30000);

        if (response.success) {
            const action = cascade ? 'with cascade' : '';
            showToast(`dbt model ${modelName} started ${action}`, 'info');
            addLogEntry('info', `Running model ${action}`, `dbt:${modelName}`);
            // WebSocket events will update the UI when model completes
        } else {
            throw new Error(response.message || 'Unknown error');
        }
    } catch (error) {
        console.error('Error running dbt model:', error);
        showToast(`Failed to run ${modelName}`, 'error');
        addLogEntry('error', `Failed to run: ${error.message}`, `dbt:${modelName}`);
        // Revert optimistic update
        updateDbtModelStatus(modelName, false);
        renderDbtModelsTable();
    }
}

function updateDbtModelStatus(modelName, running) {
    // Update button state
    const btn = document.getElementById(`dbt-btn-${modelName}`);
    if (btn) {
        btn.disabled = running;
        btn.textContent = running ? 'Running...' : 'Run';

        // Update status badge in the same row
        const row = btn.closest('tr');
        if (row) {
            const statusCell = row.querySelector('td[data-column="status"]');
            if (statusCell && running) {
                // Show running badge with pulsing dot
                statusCell.innerHTML = '<span class="px-2 py-1 text-xs rounded-full bg-yellow-100 text-yellow-800"><span class="inline-block animate-pulse mr-1">●</span>Running</span>';
            }
            // If not running, leave badge as-is (will be updated by full reload)
        }
    }

    // Track running state
    if (running) {
        runningModels.add(modelName);
    } else {
        runningModels.delete(modelName);
    }
}

function showDbtModelsError() {
    const tbody = document.getElementById('dbt-models-table-body');
    if (!tbody) return;
    tbody.innerHTML = `
        <tr>
            <td colspan="5" class="px-6 py-8 text-center text-red-500">
                <p>Error loading dbt models</p>
                <button onclick="loadDbtModels()" class="text-sm text-blue-600 hover:text-blue-800 mt-2">Retry</button>
            </td>
        </tr>
    `;
}

// ---------------------------------------------------------------------------
// dbt build banner (models page)
// ---------------------------------------------------------------------------

let _dbtBannerHideTimer = null;

function _escapeText(str) {
    const el = document.createElement('span');
    el.textContent = str;
    return el.innerHTML;
}

function showDbtBuildBanner(type, message) {
    const banner = document.getElementById('dbt-build-banner');
    if (!banner) return;

    // Cancel any pending auto-hide so a new build isn't hidden by a stale timer
    if (_dbtBannerHideTimer) {
        clearTimeout(_dbtBannerHideTimer);
        _dbtBannerHideTimer = null;
    }

    const safe = _escapeText(message);
    banner.className = 'mb-4 rounded-lg px-4 py-3 text-sm font-medium flex items-center justify-between';
    if (type === 'building') {
        banner.className += ' bg-blue-50 text-blue-800';
        banner.innerHTML = '<span class="flex items-center"><span class="inline-block animate-spin mr-2 text-base">⟳</span>' + safe + '</span>';
    } else if (type === 'success') {
        banner.className += ' bg-green-50 text-green-800';
        banner.innerHTML = '<span>✓ ' + safe + '</span>';
    } else if (type === 'error') {
        banner.className += ' bg-red-50 text-red-800';
        banner.innerHTML = '<span>✗ ' + safe + '</span>'
            + '<button onclick="hideDbtBuildBanner()" class="ml-4 text-red-600 hover:text-red-800 font-bold" aria-label="Dismiss">✕</button>';
    }
}

function hideDbtBuildBanner() {
    if (_dbtBannerHideTimer) {
        clearTimeout(_dbtBannerHideTimer);
        _dbtBannerHideTimer = null;
    }
    const banner = document.getElementById('dbt-build-banner');
    if (!banner) return;
    banner.className = 'hidden mb-4 rounded-lg px-4 py-3 text-sm font-medium';
    banner.innerHTML = '';
}

function refreshDbtModels() {
    showToast('Refreshing dbt models...', 'info');
    loadDbtModels();
}

// ============================================================================
// Tab Navigation
// ============================================================================

function switchTab(tabName, updateHash = true) {
    // Valid tabs
    const validTabs = ['sources', 'models', 'activity'];
    if (!validTabs.includes(tabName)) {
        tabName = 'sources';
    }

    // Hide all tabs
    document.querySelectorAll('.tab-content').forEach(tab => {
        tab.classList.add('hidden');
    });

    // Remove active state from all buttons
    document.querySelectorAll('.tab-btn').forEach(btn => {
        btn.classList.remove('active', 'border-blue-600', 'text-blue-600');
        btn.classList.add('border-transparent', 'text-gray-600');
    });

    // Show selected tab
    const selectedTab = document.getElementById(`tab-${tabName}`);
    if (selectedTab) {
        selectedTab.classList.remove('hidden');
    }

    // Activate selected button
    const selectedBtn = document.getElementById(`tab-btn-${tabName}`);
    if (selectedBtn) {
        selectedBtn.classList.add('active', 'border-blue-600', 'text-blue-600');
        selectedBtn.classList.remove('border-transparent', 'text-gray-600');
    }

    // Update URL hash if requested (for tab persistence on refresh)
    if (updateHash) {
        window.history.replaceState(null, null, `#${tabName}`);
    }

    // Trigger data load if needed
    if (tabName === 'sources' && sources.length === 0) {
        loadSources();
    } else if (tabName === 'models' && dbtModels.length === 0) {
        loadDbtModels();
    }
}

// ============================================================================
// Metabase Credentials Helper
// ============================================================================

let metabaseCredentials = null;

async function loadMetabaseCredentials() {
    try {
        metabaseCredentials = await apiCall('/api/metabase/credentials');

        const emailEl = document.getElementById('metabase-email');
        const pwEl = document.getElementById('metabase-password');
        if (emailEl) emailEl.textContent = metabaseCredentials.email;
        if (pwEl) pwEl.textContent = metabaseCredentials.password;

        // Show banner if not previously dismissed
        const dismissed = localStorage.getItem('metabase-credentials-dismissed');
        if (!dismissed) {
            document.getElementById('metabase-credentials-banner')?.classList.remove('hidden');
        }
    } catch (error) {
        console.error('Failed to load Metabase credentials:', error);
        // Don't show banner if credentials can't be loaded
    }
}

function openMetabase() {
    if (!metabaseCredentials) {
        // Credentials not loaded yet, just open Metabase
        window.open('http://localhost:3000', '_blank');
        return;
    }

    // Open new window and auto-submit login form
    const metabaseWindow = window.open('', '_blank');

    const autoLoginHtml = `
        <!DOCTYPE html>
        <html>
        <head>
            <title>Logging in to Metabase...</title>
            <style>
                body {
                    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    height: 100vh;
                    margin: 0;
                    background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                }
                .container {
                    background: white;
                    border-radius: 16px;
                    padding: 48px;
                    text-align: center;
                    box-shadow: 0 20px 60px rgba(0,0,0,0.3);
                }
                .spinner {
                    border: 4px solid #f3f4f6;
                    border-top: 4px solid #667eea;
                    border-radius: 50%;
                    width: 40px;
                    height: 40px;
                    animation: spin 1s linear infinite;
                    margin: 0 auto 20px;
                }
                @keyframes spin {
                    0% { transform: rotate(0deg); }
                    100% { transform: rotate(360deg); }
                }
                h2 { color: #1f2937; margin: 0 0 8px 0; }
                p { color: #6b7280; margin: 0; }
            </style>
        </head>
        <body>
            <div class="container">
                <div class="spinner"></div>
                <h2>Logging in to Metabase...</h2>
                <p>You'll be redirected in a moment</p>
            </div>
            <form id="loginForm" method="POST" action="http://localhost:3000/auth/login" style="display:none;">
                <input type="text" name="username" value="${metabaseCredentials.email}">
                <input type="password" name="password" value="${metabaseCredentials.password}">
            </form>
            <script>
                // Auto-submit after brief delay
                setTimeout(() => {
                    document.getElementById('loginForm').submit();
                }, 500);
            </script>
        </body>
        </html>
    `;

    metabaseWindow.document.write(autoLoginHtml);
    metabaseWindow.document.close();
}

function copyMetabaseField(field) {
    const element = document.getElementById(`metabase-${field}`);
    if (!element) return;
    const text = element.textContent;

    navigator.clipboard.writeText(text).then(() => {
        const originalText = element.nextElementSibling.textContent;
        element.nextElementSibling.textContent = 'Copied!';
        element.nextElementSibling.classList.add('text-green-600');

        setTimeout(() => {
            element.nextElementSibling.textContent = originalText;
            element.nextElementSibling.classList.remove('text-green-600');
        }, 2000);
    });
}

function dismissMetabaseBanner() {
    document.getElementById('metabase-credentials-banner')?.classList.add('hidden');
    localStorage.setItem('metabase-credentials-dismissed', 'true');
}

// ============================================================================
// Schema Drift Attention
// ============================================================================

/**
 * Render attention banner for sources with breaking schema drift.
 * Called after loadSources() completes.
 */
async function renderAttentionBanner() {
    const banner = document.getElementById('attention-banner');
    if (!banner) return;

    try {
        const attentionSources = await apiCall('/api/governance/attention');
        if (!attentionSources || attentionSources.length === 0) {
            banner.innerHTML = '';
            return;
        }

        const canManage = window.DANGO_USER_ROLE === 'admin';
        const sourceItems = attentionSources.map(s => {
            const acceptBtn = canManage
                ? `<button onclick="acceptDrift('${escapeHtml(s.source)}')" class="ml-2 text-xs px-3 py-1 bg-yellow-100 text-yellow-800 rounded hover:bg-yellow-200 font-medium">Accept</button>`
                : '';
            return `<span class="font-medium">${escapeHtml(s.source)}</span>: ${escapeHtml(s.reason)}${acceptBtn}`;
        }).join('<br>');

        banner.innerHTML = `
            <div class="mb-4 rounded-lg bg-yellow-50 border border-yellow-200 p-4">
                <div class="flex">
                    <div class="flex-shrink-0">
                        <svg class="h-5 w-5 text-yellow-400" viewBox="0 0 20 20" fill="currentColor">
                            <path fill-rule="evenodd" d="M8.485 2.495c.673-1.167 2.357-1.167 3.03 0l6.28 10.875c.673 1.167-.17 2.625-1.516 2.625H3.72c-1.347 0-2.189-1.458-1.515-2.625L8.485 2.495zM10 5a.75.75 0 01.75.75v3.5a.75.75 0 01-1.5 0v-3.5A.75.75 0 0110 5zm0 8a1 1 0 100-2 1 1 0 000 2z" clip-rule="evenodd" />
                        </svg>
                    </div>
                    <div class="ml-3">
                        <h3 class="text-sm font-medium text-yellow-800">Breaking Schema Drift Detected</h3>
                        <div class="mt-2 text-sm text-yellow-700">${sourceItems}</div>
                        <p class="mt-1 text-xs text-yellow-600">Accept changes to update the schema baseline, or run <code class="bg-yellow-100 px-1 rounded">dango governance accept &lt;source&gt;</code> from the CLI.</p>
                    </div>
                </div>
            </div>
        `;
    } catch (error) {
        // Non-critical — don't show banner on error
        banner.innerHTML = '';
    }
}

/**
 * Accept schema drift for a source.
 * @param {string} sourceName - The source to accept drift for
 */
async function acceptDrift(sourceName) {
    try {
        await apiCall(`/api/governance/drift/${encodeURIComponent(sourceName)}/accept`, 'POST');
        showToast(`Schema changes accepted for '${escapeHtml(sourceName)}'.`, 'success');
        // loadSources() already calls renderAttentionBanner()
        await loadSources();
    } catch (error) {
        showToast(`Failed to accept drift: ${escapeHtml(error.message)}`, 'error');
    }
}

// Make functions available globally
window.triggerSync = triggerSync;
window.refreshSources = refreshSources;
window.clearLog = clearLog;
window.closeUploadModal = closeUploadModal;
window.openSourceDetail = openSourceDetail;
window.closeSourceDetail = closeSourceDetail;
window.openSyncHistory = openSyncHistory;
window.closeSyncHistory = closeSyncHistory;
window.runDbtModel = runDbtModel;
window.refreshDbtModels = refreshDbtModels;
window.switchTab = switchTab;
window.openMetabase = openMetabase;
window.copyMetabaseField = copyMetabaseField;
window.dismissMetabaseBanner = dismissMetabaseBanner;
window.toggleSyncMenu = toggleSyncMenu;
window.closeSyncMenus = closeSyncMenus;
window.triggerFullRefresh = triggerFullRefresh;
window.openDateRangeModal = openDateRangeModal;
window.closeDateRangeModal = closeDateRangeModal;
window.syncWithDateRange = syncWithDateRange;
window.acceptDrift = acceptDrift;
