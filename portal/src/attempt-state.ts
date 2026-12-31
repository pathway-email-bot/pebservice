/**
 * Which attempt (if any) the scenarios page should show as active.
 *
 * Pure functions, no DOM or Firebase, so they can be unit tested.
 *
 * The backend decides which attempt an incoming email is graded against by
 * the user's `activeAttemptId`, and clears it when the attempt is graded.
 * The page follows that field instead of guessing from "newest pending
 * attempt", so the two cannot disagree after a student switches scenarios.
 */
import type { Attempt } from './firestore-service';

/** A pending attempt older than this is not restored as active on page load. */
export const STALE_ATTEMPT_MS = 60 * 60 * 1000;

/** A scenario the student started in this page session. */
export interface LocalStart {
    scenarioId: string;
    /** null while the start request is still in flight */
    attemptId: string | null;
    /** true once the user doc has been seen pointing at this attempt */
    confirmed: boolean;
}

export interface ActiveState {
    scenarioId: string;
    /** null while the start request is still in flight */
    attemptId: string | null;
    status: 'starting' | 'pending' | 'grading';
}

export interface ResolveActiveInput {
    /** All of the user's attempts (any order) */
    attempts: Attempt[];
    /** `activeAttemptId` from the user doc; undefined until the doc has loaded */
    backendActiveAttemptId: string | null | undefined;
    /** Scenario started in this session, if any */
    localStart: LocalStart | null;
    /** Attempt this page already showed as active (never goes stale mid-session) */
    acceptedAttemptId: string | null;
    /** Current time, ms since epoch */
    now: number;
}

/** An attempt that can still receive a grade (waiting for the email, or being graded). */
export function isOpenAttempt(attempt: Attempt): boolean {
    return attempt.status === 'pending' || attempt.status === 'grading';
}

/** Group attempts by scenario, keeping the order they were given in. */
export function groupAttemptsByScenario(attempts: Attempt[]): Map<string, Attempt[]> {
    const grouped = new Map<string, Attempt[]>();
    for (const attempt of attempts) {
        const existing = grouped.get(attempt.scenarioId) || [];
        existing.push(attempt);
        grouped.set(attempt.scenarioId, existing);
    }
    return grouped;
}

/**
 * Work out the active attempt from the data the page has.
 * Returns null when no scenario should be shown as active.
 */
export function resolveActive(input: ResolveActiveInput): ActiveState | null {
    const { attempts, backendActiveAttemptId, localStart, acceptedAttemptId, now } = input;

    // 1. A scenario started in this session.
    if (localStart) {
        if (localStart.attemptId === null) {
            return { scenarioId: localStart.scenarioId, attemptId: null, status: 'starting' };
        }
        const attempt = attempts.find(a => a.id === localStart.attemptId);
        if (!attempt) {
            // Created server-side, not in our snapshot yet.
            return { scenarioId: localStart.scenarioId, attemptId: localStart.attemptId, status: 'pending' };
        }
        // Once the backend has confirmed this attempt as the active one, it stays
        // active only while the backend still points at it (it may be replaced
        // from another tab). Before that, trust the start response.
        const stillBackendActive = !localStart.confirmed || backendActiveAttemptId === attempt.id;
        if (isOpenAttempt(attempt) && stillBackendActive) {
            return {
                scenarioId: attempt.scenarioId,
                attemptId: attempt.id,
                status: attempt.status === 'grading' ? 'grading' : 'pending',
            };
        }
        // Graded, abandoned or replaced: fall through to what the backend says.
    }

    // 2. The attempt the backend holds as active.
    if (!backendActiveAttemptId) return null;
    const attempt = attempts.find(a => a.id === backendActiveAttemptId);
    if (!attempt || !isOpenAttempt(attempt)) return null;

    if (attempt.status === 'grading') {
        return { scenarioId: attempt.scenarioId, attemptId: attempt.id, status: 'grading' };
    }

    const ageMs = now - attempt.startedAt.getTime();
    if (attempt.id !== acceptedAttemptId && ageMs >= STALE_ATTEMPT_MS) return null;

    return { scenarioId: attempt.scenarioId, attemptId: attempt.id, status: 'pending' };
}
