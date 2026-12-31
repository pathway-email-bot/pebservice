/**
 * Unit tests for the portal's active-attempt logic (issue #37).
 *
 * The scenarios page derives "which scenario is active" from the user's
 * activeAttemptId and the attempts list. These tests cover the state bugs
 * that came from storing that state separately: a graded attempt still
 * shown as waiting, the page and the backend disagreeing after a switch,
 * and the `grading` status having no display.
 */

import { describe, it, expect } from 'vitest';
import {
    STALE_ATTEMPT_MS,
    groupAttemptsByScenario,
    isOpenAttempt,
    resolveActive,
    type LocalStart,
    type ResolveActiveInput,
} from '../../../portal/src/attempt-state';
import type { Attempt } from '../../../portal/src/firestore-service';

const NOW = Date.UTC(2026, 0, 15, 12, 0, 0);

function attempt(id: string, scenarioId: string, status: Attempt['status'], ageMs = 60_000): Attempt {
    return { id, scenarioId, status, startedAt: new Date(NOW - ageMs) };
}

function resolve(overrides: Partial<ResolveActiveInput>) {
    return resolveActive({
        attempts: [],
        backendActiveAttemptId: null,
        localStart: null,
        acceptedAttemptId: null,
        now: NOW,
        ...overrides,
    });
}

describe('isOpenAttempt', () => {
    it('is true for pending and grading, false for graded and abandoned', () => {
        expect(isOpenAttempt(attempt('a', 's', 'pending'))).toBe(true);
        expect(isOpenAttempt(attempt('a', 's', 'grading'))).toBe(true);
        expect(isOpenAttempt(attempt('a', 's', 'graded'))).toBe(false);
        expect(isOpenAttempt(attempt('a', 's', 'abandoned'))).toBe(false);
    });
});

describe('groupAttemptsByScenario', () => {
    it('groups by scenario and keeps the given order', () => {
        const grouped = groupAttemptsByScenario([
            attempt('a3', 's1', 'pending'),
            attempt('b1', 's2', 'graded'),
            attempt('a2', 's1', 'graded'),
        ]);
        expect(grouped.get('s1')!.map(a => a.id)).toEqual(['a3', 'a2']);
        expect(grouped.get('s2')!.map(a => a.id)).toEqual(['b1']);
        expect(grouped.get('s3')).toBeUndefined();
    });
});

describe('resolveActive: restoring from the backend (page load)', () => {
    it('is null before any data has loaded', () => {
        expect(resolve({ backendActiveAttemptId: undefined })).toBeNull();
    });

    it('restores the attempt the user doc points at', () => {
        const active = resolve({
            attempts: [attempt('a1', 's1', 'pending')],
            backendActiveAttemptId: 'a1',
        });
        expect(active).toEqual({ scenarioId: 's1', attemptId: 'a1', status: 'pending' });
    });

    it('is null when the user doc has no active attempt, even with a recent pending attempt', () => {
        // Start A, start B, B is graded: the backend clears activeAttemptId.
        // A is still pending and under an hour old but must not come back as active.
        const active = resolve({
            attempts: [attempt('b1', 's2', 'graded'), attempt('a1', 's1', 'pending')],
            backendActiveAttemptId: null,
        });
        expect(active).toBeNull();
    });

    it('follows activeAttemptId, not the newest pending attempt', () => {
        const active = resolve({
            attempts: [attempt('b1', 's2', 'pending', 60_000), attempt('a1', 's1', 'pending', 120_000)],
            backendActiveAttemptId: 'a1',
        });
        expect(active?.scenarioId).toBe('s1');
    });

    it('is null once the active attempt is graded', () => {
        // Attempts snapshot can arrive before the user doc is cleared.
        const active = resolve({
            attempts: [attempt('a1', 's1', 'graded')],
            backendActiveAttemptId: 'a1',
            acceptedAttemptId: 'a1',
        });
        expect(active).toBeNull();
    });

    it('is null when the active attempt is not in the attempts list yet', () => {
        expect(resolve({ backendActiveAttemptId: 'a1' })).toBeNull();
    });

    it('does not restore a stale pending attempt', () => {
        const active = resolve({
            attempts: [attempt('a1', 's1', 'pending', STALE_ATTEMPT_MS)],
            backendActiveAttemptId: 'a1',
        });
        expect(active).toBeNull();
    });

    it('keeps an attempt it already showed as active after it passes the stale age', () => {
        const active = resolve({
            attempts: [attempt('a1', 's1', 'pending', STALE_ATTEMPT_MS + 1)],
            backendActiveAttemptId: 'a1',
            acceptedAttemptId: 'a1',
        });
        expect(active?.attemptId).toBe('a1');
    });

    it('reports the grading status, whatever the age of the attempt', () => {
        const active = resolve({
            attempts: [attempt('a1', 's1', 'grading', STALE_ATTEMPT_MS * 2)],
            backendActiveAttemptId: 'a1',
        });
        expect(active).toEqual({ scenarioId: 's1', attemptId: 'a1', status: 'grading' });
    });
});

describe('resolveActive: scenario started in this session', () => {
    const starting: LocalStart = { scenarioId: 's1', attemptId: null, confirmed: false };
    const started: LocalStart = { scenarioId: 's1', attemptId: 'a1', confirmed: false };
    const confirmed: LocalStart = { scenarioId: 's1', attemptId: 'a1', confirmed: true };

    it('is active while the start request is in flight', () => {
        expect(resolve({ localStart: starting })).toEqual({ scenarioId: 's1', attemptId: null, status: 'starting' });
    });

    it('is active before the new attempt reaches the snapshot', () => {
        expect(resolve({ localStart: started })).toEqual({ scenarioId: 's1', attemptId: 'a1', status: 'pending' });
    });

    it('stays active while the user doc still shows the previous attempt', () => {
        // Switched from s0 to s1; the attempts snapshot arrived before the user doc one.
        const active = resolve({
            localStart: started,
            attempts: [attempt('a1', 's1', 'pending'), attempt('z9', 's0', 'pending')],
            backendActiveAttemptId: 'z9',
        });
        expect(active?.scenarioId).toBe('s1');
    });

    it('shows grading once the email has been claimed', () => {
        const active = resolve({
            localStart: confirmed,
            attempts: [attempt('a1', 's1', 'grading')],
            backendActiveAttemptId: 'a1',
        });
        expect(active?.status).toBe('grading');
    });

    it('is no longer active after it is graded (no "waiting for your email" on reopen)', () => {
        // Both orders of the two snapshots: user doc cleared first or last.
        for (const backendActiveAttemptId of ['a1', null]) {
            const active = resolve({
                localStart: confirmed,
                attempts: [attempt('a1', 's1', 'graded')],
                backendActiveAttemptId,
                acceptedAttemptId: 'a1',
            });
            expect(active).toBeNull();
        }
    });

    it('gives way when another tab starts a different scenario', () => {
        const active = resolve({
            localStart: confirmed,
            attempts: [attempt('b1', 's2', 'pending'), attempt('a1', 's1', 'pending')],
            backendActiveAttemptId: 'b1',
            acceptedAttemptId: 'a1',
        });
        expect(active).toEqual({ scenarioId: 's2', attemptId: 'b1', status: 'pending' });
    });

    it('goes back to pending if grading fails and the claim is released', () => {
        const active = resolve({
            localStart: confirmed,
            attempts: [attempt('a1', 's1', 'pending')],
            backendActiveAttemptId: 'a1',
            acceptedAttemptId: 'a1',
        });
        expect(active?.status).toBe('pending');
    });
});
