import { normalizeSpsaUpdates, normalizeUpdatesProgress } from '@/modules/spsa/services/normalizers';
import { INITIAL_UPDATE_IDX } from '@/modules/spsa/types';
import type {
    NormalizedSpsaUpdateDetail,
    NormalizedSpsaUpdateEntry,
    SpsaDetailInclude,
    SpsaUpdateEntry,
    SpsaUpdateProgress,
    SpsaUpdatesResponse,
} from '@/modules/spsa/types';

import {
    SpsaConsistencyError,
    assertUpdateDetailConsistency,
    type SnapshotSource,
} from '@/modules/spsa/services/consistency';

import { clearInitialUpdateArtifacts, getInitialUpdateDetail as getInitialDetail } from './initial-artifacts';
import { state, MAX_TREND_POINTS, MAX_UPDATE_CACHE_ENTRIES } from './store';
import type { SpsaPhaseWdlEntry, SpsaPhaseWdlMap } from '@/modules/spsa/types';

export function resetUpdates(): void {
    state.updates.entries = [];
    state.updates.total = 0;
    state.updates.offset = 0;
    state.updates.hasMore = false;
    state.updates.lastUpdateIdx = -1;
    state.updates.cache.clear();
    clearInitialUpdateArtifacts();
    state.updates.detailCache.clear();
    state.updates.expanded.clear();
    state.updates.progress = null;
    resetTrend();
}

const normalizeCount = (value: unknown, label: string, strict: boolean, min = 0): number => {
    const num = Number(value);
    if (!Number.isFinite(num)) {
        if (strict) {
            throw new SpsaConsistencyError(`SpsaUpdatesResponse.${label} must be a finite number`);
        }
        return Math.max(min, 0);
    }
    const normalized = Math.trunc(num);
    if (strict && normalized < min) {
        throw new SpsaConsistencyError(`SpsaUpdatesResponse.${label} must be >= ${min}`);
    }
    return Math.max(min, normalized);
};

const normalizeHasMore = (value: unknown, strict: boolean): boolean => {
    if (typeof value === 'boolean') {
        return value;
    }
    if (strict) {
        throw new SpsaConsistencyError('SpsaUpdatesResponse.has_more must be boolean');
    }
    return Boolean(value);
};

export function applyUpdatesResponse(response: SpsaUpdatesResponse, options: { strict?: boolean } = {}): void {
    const strict = Boolean(options.strict);
    const limit = normalizeCount(response.limit, 'limit', strict, 1);
    const total = normalizeCount(response.total, 'total', strict, 0);
    const offset = normalizeCount(response.offset, 'offset', strict, 0);
    const hasMore = normalizeHasMore(response.has_more, strict);
    const progressSnapshot = normalizeUpdatesProgress(response.progress, { strict });

    const updatesArray = Array.isArray(response.updates)
        ? response.updates
        : (() => {
              if (strict) {
                  throw new SpsaConsistencyError('SpsaUpdatesResponse.updates must be an array');
              }
              return [] as SpsaUpdateEntry[];
          })();
    const normalizedUpdates = normalizeSpsaUpdates(updatesArray, { strict });
    if (strict && normalizedUpdates.length > limit) {
        throw new SpsaConsistencyError(
            `SpsaUpdatesResponse: updates length ${normalizedUpdates.length} exceeds limit ${limit}`,
        );
    }

    if (progressSnapshot) {
        updateProgressSnapshot(progressSnapshot);
    }

    state.updates.entries = normalizedUpdates;
    state.updates.total = total;
    state.updates.limit = limit;
    state.updates.offset = offset;
    state.updates.progress = progressSnapshot ?? state.updates.progress;
    state.updates.hasMore = hasMore;
    ensureUpdateCacheCapacity(limit);
    updateCacheFromEntries(state.updates.entries);
    pruneUpdateCache();
    recomputeTrend();
}

export function updateProgressSnapshot(progress: SpsaUpdateProgress | null | undefined): void {
    if (!progress) {
        return;
    }
    const completed = Number(progress.completed ?? 0);
    const totalRaw = progress.total;
    const total = typeof totalRaw === 'number' && Number.isFinite(totalRaw) ? totalRaw : null;
    const percent = typeof progress.percent === 'number' && Number.isFinite(progress.percent) ? progress.percent : null;
    state.updates.progress = {
        completed,
        total,
        percent,
    };
}

export function getUpdateFromCache(updateIdx: number): NormalizedSpsaUpdateEntry | null {
    const value = state.updates.cache.get(updateIdx);
    return value ?? null;
}

export function getCachedUpdateDetail(updateIdx: number): NormalizedSpsaUpdateDetail | null {
    const key = Number.isFinite(updateIdx) && updateIdx === INITIAL_UPDATE_IDX ? INITIAL_UPDATE_IDX : updateIdx;
    if (key === INITIAL_UPDATE_IDX) {
        const existing = state.updates.detailCache.get(INITIAL_UPDATE_IDX);
        if (existing) return existing;
        return getInitialDetail();
    }
    const value = state.updates.detailCache.get(key);
    return value ?? null;
}

export function cacheUpdateDetail(detail: NormalizedSpsaUpdateDetail, source: SnapshotSource = 'rest'): void {
    const key = detail.isInitial ? INITIAL_UPDATE_IDX : detail.updateIdx;
    const existing = state.updates.detailCache.get(key) ?? null;
    if (existing) {
        assertUpdateDetailConsistency(detail, existing, source);
    }
    const mergedDetail = mergeDetailSnapshots(existing, detail);
    state.updates.detailCache.set(key, mergedDetail);
    const cachedEntry = state.updates.cache.get(key);
    const mergedPhaseWdl = mergePhaseWdl(cachedEntry?.phaseWdl, detail.phaseWdl);
    if (cachedEntry) {
        cachedEntry.phaseWdl = mergedPhaseWdl;
        if (Number.isFinite(detail.gamesCount)) {
            cachedEntry.gamesCompleted = detail.gamesCount;
        }
        if (!detail.isPending) {
            cachedEntry.isPending = false;
        }
        if (detail.perturbations) {
            cachedEntry.perturbations = detail.perturbations;
        }
        if (detail.ltcRegression !== undefined) {
            cachedEntry.ltcRegression = detail.ltcRegression;
            cachedEntry.hasLtcRegression = detail.hasLtcRegression ?? Boolean(detail.ltcRegression);
        }
    }
    state.updates.entries = state.updates.entries.map((entry) =>
        entry.updateIdx === key
            ? {
                  ...entry,
                  phaseWdl: mergedPhaseWdl,
                  gamesCompleted: Number.isFinite(detail.gamesCount) ? detail.gamesCount : entry.gamesCompleted,
                  isPending: detail.isPending ? entry.isPending : false,
                  ltcRegression: detail.ltcRegression ?? entry.ltcRegression,
                  hasLtcRegression: detail.hasLtcRegression ?? entry.hasLtcRegression,
              }
            : entry,
    );
    if (state.updates.initialEntry && key === INITIAL_UPDATE_IDX) {
        state.updates.initialEntry = {
            ...state.updates.initialEntry,
            phaseWdl: mergedPhaseWdl,
            gamesCompleted: Number.isFinite(detail.gamesCount)
                ? detail.gamesCount
                : state.updates.initialEntry.gamesCompleted,
            isPending: detail.isPending ? state.updates.initialEntry.isPending : false,
            ltcRegression: detail.ltcRegression ?? state.updates.initialEntry.ltcRegression,
            hasLtcRegression: detail.hasLtcRegression ?? state.updates.initialEntry.hasLtcRegression,
        };
    }
}

export function setUpdateExpanded(updateIdx: number, expanded: boolean): void {
    const key = updateIdx === INITIAL_UPDATE_IDX ? INITIAL_UPDATE_IDX : updateIdx;
    if (expanded) {
        state.updates.expanded.clear();
        state.updates.expanded.add(key);
    } else {
        state.updates.expanded.delete(key);
    }
}

export function ensureUpdateCacheCapacity(limit: number): void {
    state.updates.limit = limit;
    if (state.updates.entries.length > limit) {
        state.updates.entries = state.updates.entries.slice(0, limit);
    }
}

export function recomputeTrend(): void {
    const candidates = Array.from(state.updates.cache.values()).filter((entry) => !entry.isInitial && !entry.isPending);
    if (!candidates.length) {
        resetTrend();
        return;
    }
    candidates.sort((a, b) => {
        const tsA = timestampSortKey(a);
        const tsB = timestampSortKey(b);
        if (tsA !== tsB) return tsA - tsB;
        return a.updateIdx - b.updateIdx;
    });
    const limit = Number.isFinite(MAX_TREND_POINTS) ? Math.trunc(MAX_TREND_POINTS) : null;
    const recent = limit !== null && limit > 0 ? candidates.slice(-limit) : candidates;
    const deltaNorm: number[] = [];
    const deltaStep: number[] = [];
    const gainAk: number[] = [];
    const timestamps: number[] = [];
    const variantIndices: number[] = [];
    for (const entry of recent) {
        const norm = resolveDeltaNorm(entry);
        const step = resolveDeltaStep(entry);
        deltaNorm.push(norm ?? 0);
        deltaStep.push(step ?? 0);
        gainAk.push(resolveGainAk(entry) ?? Number.NaN);
        timestamps.push(resolveTimestamp(entry));
        variantIndices.push(Number.isFinite(entry.updateIdx) ? (entry.updateIdx as number) : Number.NaN);
    }
    state.trend.deltaNorm = deltaNorm;
    state.trend.deltaStep = deltaStep;
    state.trend.gainAk = gainAk;
    state.trend.timestamps = timestamps;
    state.trend.variantIndices = variantIndices;
}

export function applyMobilitySeries(series?: { gain_ak?: number[]; variant_indices?: number[] } | null): void {
    if (!series || typeof series !== 'object') {
        return;
    }
    const gainSeries = Array.isArray(series.gain_ak) ? series.gain_ak : [];
    const indexSeries = Array.isArray(series.variant_indices) ? series.variant_indices : [];
    state.trend.gainAk = gainSeries.map((value) => (Number.isFinite(value) ? (value as number) : Number.NaN));
    state.trend.variantIndices = indexSeries.map((value) =>
        Number.isFinite(value) ? Math.trunc(value as number) : Number.NaN,
    );
}

export { getInitialUpdateDetail } from './initial-artifacts';

function resetTrend(): void {
    state.trend.deltaNorm = [];
    state.trend.deltaStep = [];
    state.trend.gainAk = [];
    state.trend.timestamps = [];
    state.trend.variantIndices = [];
}

function updateCacheFromEntries(entries: readonly NormalizedSpsaUpdateEntry[]): void {
    for (const entry of entries) {
        const idx = entry.updateIdx;
        if (!Number.isFinite(idx)) continue;
        state.updates.cache.set(idx, entry);
        state.updates.lastUpdateIdx = Math.max(state.updates.lastUpdateIdx, idx);
    }
}

function pruneUpdateCache(): void {
    const rawLimit = MAX_UPDATE_CACHE_ENTRIES;
    if (!Number.isFinite(rawLimit)) {
        return;
    }
    const limit = Math.trunc(rawLimit);
    if (limit <= 0) {
        return;
    }
    const cache = state.updates.cache;
    if (cache.size <= limit) {
        return;
    }
    const entries = Array.from(cache.values());
    entries.sort((a, b) => {
        const tsA = timestampSortKey(a);
        const tsB = timestampSortKey(b);
        if (tsA !== tsB) {
            return tsA - tsB;
        }
        return a.updateIdx - b.updateIdx;
    });
    const excess = cache.size - limit;
    for (let index = 0; index < excess && index < entries.length; index += 1) {
        const entry = entries[index];
        if (!Number.isFinite(entry.updateIdx)) {
            continue;
        }
        cache.delete(entry.updateIdx);
    }
}

function resolveTimestamp(entry: NormalizedSpsaUpdateEntry): number {
    if (Number.isFinite(entry.timestamp)) {
        return entry.timestamp as number;
    }
    return Date.now();
}

/**
 * Deterministic ordering key for sorting/pruning update entries.
 *
 * resolveTimestamp() falls back to Date.now() for display, but using that inside a sort
 * comparator returns a different value on every call, violating the comparator contract and
 * making cache pruning non-deterministic. Untimestamped entries sort as oldest here; the
 * updateIdx secondary key keeps their relative order stable.
 */
function timestampSortKey(entry: NormalizedSpsaUpdateEntry): number {
    return Number.isFinite(entry.timestamp) ? (entry.timestamp as number) : Number.NEGATIVE_INFINITY;
}

function resolveDeltaNorm(entry: NormalizedSpsaUpdateEntry): number | null {
    return Number.isFinite(entry.deltaNorm) ? (entry.deltaNorm as number) : null;
}

function resolveDeltaStep(entry: NormalizedSpsaUpdateEntry): number | null {
    return Number.isFinite(entry.deltaStep) ? (entry.deltaStep as number) : null;
}

function resolveGainAk(entry: NormalizedSpsaUpdateEntry): number | null {
    return Number.isFinite(entry.gainAk) ? (entry.gainAk as number) : null;
}

function mergePhaseWdl(existing: SpsaPhaseWdlMap | undefined, incoming: SpsaPhaseWdlMap | undefined): SpsaPhaseWdlMap {
    if (!incoming || Object.keys(incoming).length === 0) {
        return existing ?? ({} as SpsaPhaseWdlMap);
    }
    const result: Record<string, SpsaPhaseWdlEntry> = existing ? { ...existing } : {};
    for (const [key, value] of Object.entries(incoming)) {
        if (!value) continue;
        result[key] = {
            wins: Number.isFinite(value.wins) ? value.wins : 0,
            losses: Number.isFinite(value.losses) ? value.losses : 0,
            draws: Number.isFinite(value.draws) ? value.draws : 0,
        };
    }
    return result as SpsaPhaseWdlMap;
}

function mergeDetailSnapshots(
    existing: NormalizedSpsaUpdateDetail | null,
    incoming: NormalizedSpsaUpdateDetail,
): NormalizedSpsaUpdateDetail {
    if (!existing) {
        return incoming;
    }
    const availableSet = new Set<SpsaDetailInclude>(incoming.availableIncludes);
    for (const include of existing.availableIncludes) {
        availableSet.add(include);
    }
    const loadedSet = new Set<SpsaDetailInclude>(incoming.loadedIncludes);
    const merged: NormalizedSpsaUpdateDetail = {
        ...existing,
        ...incoming,
        availableIncludes: Array.from(availableSet),
        loadedIncludes: incoming.loadedIncludes,
    };

    preserveVariantGamesSection(existing, merged, loadedSet);
    preserveLtcGamesSection(existing, merged, loadedSet);

    merged.loadedIncludes = Array.from(loadedSet);
    return merged;
}

function preserveVariantGamesSection(
    existing: NormalizedSpsaUpdateDetail,
    merged: NormalizedSpsaUpdateDetail,
    loadedSet: Set<SpsaDetailInclude>,
): void {
    if (loadedSet.has('variant_games')) {
        return;
    }
    if (!existing.loadedIncludes.includes('variant_games')) {
        return;
    }
    const countsMatch = merged.gamesCount === existing.gamesCount;
    merged.games = existing.games;
    if (countsMatch) {
        loadedSet.add('variant_games');
    }
}

function preserveLtcGamesSection(
    existing: NormalizedSpsaUpdateDetail,
    merged: NormalizedSpsaUpdateDetail,
    loadedSet: Set<SpsaDetailInclude>,
): void {
    if (loadedSet.has('ltc_games')) {
        return;
    }
    if (!existing.loadedIncludes.includes('ltc_games')) {
        return;
    }
    const countsMatch = merged.ltcGamesCount === existing.ltcGamesCount;
    merged.ltcGames = existing.ltcGames;
    if (countsMatch) {
        loadedSet.add('ltc_games');
    }
}
