/**
 * Tests for /firestore.rules, run against the local Firestore emulator.
 *
 *   cd tests/rules && npm ci && npm test
 *
 * `npm test` starts the emulator (needs Java), runs this file and stops it.
 * Nothing here talks to a real Firebase project: the project id has the
 * `demo-` prefix, which the Firebase tools treat as offline-only.
 *
 * The rules are not tied to a database name, so the emulator's default
 * database stands in for the named database used in production.
 *
 * All addresses below are made up (example.com).
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, beforeEach, describe, it } from 'vitest';
import {
    assertFails,
    assertSucceeds,
    initializeTestEnvironment,
    type RulesTestEnvironment,
} from '@firebase/rules-unit-testing';

const RULES_PATH = fileURLToPath(new URL('../../firestore.rules', import.meta.url));

const ALICE = 'alice@example.com';
const BOB = 'bob@example.com';
const NEWCOMER = 'newcomer@example.com';

let env: RulesTestEnvironment;

/** Firestore as a user who signed in with an email link (verified). */
function as(email: string, claims: Record<string, unknown> = {}) {
    return env
        .authenticatedContext(`uid-${email}`, { email, email_verified: true, ...claims })
        .firestore();
}

/** Firestore as a signed-in user whose email is not verified. */
function asUnverified(email: string) {
    return env.authenticatedContext(`uid-${email}`, { email, email_verified: false }).firestore();
}

function anonymous() {
    return env.unauthenticatedContext().firestore();
}

beforeAll(async () => {
    const [host, port] = (process.env.FIRESTORE_EMULATOR_HOST ?? '127.0.0.1:8089').split(':');
    env = await initializeTestEnvironment({
        projectId: 'demo-peb-rules',
        firestore: { rules: readFileSync(RULES_PATH, 'utf8'), host, port: Number(port) },
    });
});

afterAll(async () => {
    await env?.cleanup();
});

beforeEach(async () => {
    await env.clearFirestore();
    // Seed the way the backend (Admin SDK, no rules) would.
    await env.withSecurityRulesDisabled(async (ctx) => {
        const db = ctx.firestore();
        for (const email of [ALICE, BOB]) {
            await db.doc(`users/${email}`).set({
                firstName: 'Sam',
                activeScenarioId: 'scenario_a',
                activeAttemptId: 'pending1',
            });
            await db.doc(`users/${email}/attempts/pending1`).set({
                scenarioId: 'scenario_a',
                status: 'pending',
                startedAt: new Date('2026-01-02T00:00:00Z'),
            });
            await db.doc(`users/${email}/attempts/graded1`).set({
                scenarioId: 'scenario_b',
                status: 'graded',
                startedAt: new Date('2026-01-01T00:00:00Z'),
                gradedAt: new Date('2026-01-01T00:05:00Z'),
                score: 20,
                maxScore: 25,
                feedback: 'placeholder',
                rubricScores: [{ name: 'Tone', score: 4, maxScore: 5 }],
            });
        }
        await db.doc('system/gmail_sync').set({ historyId: '1' });
        await db.doc('system/watch_status').set({ expiration: 1 });
        await db.doc('mail_log/m1').set({ outcome: 'graded' });
        await db.doc('rate_limits/k1').set({ count: 1 });
    });
});

describe('what the portal does (must keep working)', () => {
    it('reads its own user document', async () => {
        await assertSucceeds(as(ALICE).doc(`users/${ALICE}`).get());
    });

    it('lists its own attempts ordered by start time', async () => {
        await assertSucceeds(
            as(ALICE).collection(`users/${ALICE}/attempts`).orderBy('startedAt', 'desc').get(),
        );
    });

    it('reads one of its own attempts, graded fields included', async () => {
        await assertSucceeds(as(ALICE).doc(`users/${ALICE}/attempts/graded1`).get());
    });

    it('saves a first name on an existing user document (merge)', async () => {
        await assertSucceeds(
            as(ALICE).doc(`users/${ALICE}`).set({ firstName: 'Alice' }, { merge: true }),
        );
    });

    it('saves a first name before the backend has created the user document', async () => {
        await assertSucceeds(
            as(NEWCOMER).doc(`users/${NEWCOMER}`).set({ firstName: 'Noor' }, { merge: true }),
        );
    });

    it('accepts names in any script', async () => {
        await assertSucceeds(
            as(ALICE).doc(`users/${ALICE}`).set({ firstName: 'José María 李' }, { merge: true }),
        );
    });
});

describe('who may read', () => {
    it('denies signed-out clients', async () => {
        await assertFails(anonymous().doc(`users/${ALICE}`).get());
        await assertFails(anonymous().collection(`users/${ALICE}/attempts`).get());
    });

    it('denies another student', async () => {
        await assertFails(as(BOB).doc(`users/${ALICE}`).get());
        await assertFails(as(BOB).collection(`users/${ALICE}/attempts`).get());
        await assertFails(as(BOB).doc(`users/${ALICE}/attempts/graded1`).get());
    });

    it('denies the right address when it is not verified', async () => {
        await assertFails(asUnverified(ALICE).doc(`users/${ALICE}`).get());
        await assertFails(asUnverified(ALICE).collection(`users/${ALICE}/attempts`).get());
        await assertFails(
            asUnverified(ALICE).doc(`users/${ALICE}`).set({ firstName: 'Al' }, { merge: true }),
        );
    });

    it('denies a token with no email claim', async () => {
        const db = env.authenticatedContext('uid-no-email').firestore();
        await assertFails(db.doc(`users/${ALICE}`).get());
    });

    it('matches the address exactly: a differently-cased token does not open the lower-case document', async () => {
        await assertFails(as('Alice@Example.com').doc(`users/${ALICE}`).get());
    });

    it('does not allow listing users', async () => {
        await assertFails(as(ALICE).collection('users').get());
    });

    it('does not allow querying attempts across users', async () => {
        await assertFails(as(ALICE).collectionGroup('attempts').get());
    });
});

describe('user document writes', () => {
    const invalidNames: Array<[string, unknown]> = [
        ['empty', ''],
        ['too long', 'x'.repeat(101)],
        ['contains an angle bracket', 'A<b>'],
        ['not a string', 42],
        ['null', null],
    ];

    for (const [label, value] of invalidNames) {
        it(`rejects a first name that is ${label}`, async () => {
            await assertFails(
                as(ALICE).doc(`users/${ALICE}`).set({ firstName: value }, { merge: true }),
            );
            await assertFails(as(NEWCOMER).doc(`users/${NEWCOMER}`).set({ firstName: value }));
        });
    }

    it('accepts a name of exactly 100 characters', async () => {
        await assertSucceeds(
            as(ALICE).doc(`users/${ALICE}`).set({ firstName: 'x'.repeat(100) }, { merge: true }),
        );
    });

    it('rejects changes to the active scenario or attempt pointers', async () => {
        const ref = as(ALICE).doc(`users/${ALICE}`);
        await assertFails(ref.set({ activeAttemptId: 'graded1' }, { merge: true }));
        await assertFails(ref.set({ activeScenarioId: 'scenario_b' }, { merge: true }));
        await assertFails(ref.update({ activeAttemptId: null, activeScenarioId: null }));
        await assertFails(
            ref.set({ firstName: 'Alice', activeAttemptId: 'graded1' }, { merge: true }),
        );
    });

    it('rejects extra fields on update and on create', async () => {
        await assertFails(
            as(ALICE).doc(`users/${ALICE}`).set({ firstName: 'Alice', role: 'x' }, { merge: true }),
        );
        await assertFails(
            as(NEWCOMER).doc(`users/${NEWCOMER}`).set({ firstName: 'Noor', activeAttemptId: 'a' }),
        );
        await assertFails(as(NEWCOMER).doc(`users/${NEWCOMER}`).set({ activeScenarioId: 's' }));
    });

    it('rejects creating a user document without a first name', async () => {
        await assertFails(as(NEWCOMER).doc(`users/${NEWCOMER}`).set({}));
    });

    it('rejects a full overwrite that drops backend fields', async () => {
        await assertFails(as(ALICE).doc(`users/${ALICE}`).set({ firstName: 'Alice' }));
    });

    it('rejects deleting the user document', async () => {
        await assertFails(as(ALICE).doc(`users/${ALICE}`).delete());
    });

    it("rejects writing another student's document", async () => {
        await assertFails(as(BOB).doc(`users/${ALICE}`).set({ firstName: 'Bob' }, { merge: true }));
    });
});

describe('attempts are read-only for clients', () => {
    it('rejects creating an attempt', async () => {
        await assertFails(
            as(ALICE).collection(`users/${ALICE}/attempts`).add({
                scenarioId: 'scenario_a',
                status: 'pending',
                startedAt: new Date(),
            }),
        );
    });

    it('rejects changing status', async () => {
        const ref = as(ALICE).doc(`users/${ALICE}/attempts/pending1`);
        for (const status of ['abandoned', 'graded', 'grading', 'pending']) {
            await assertFails(ref.set({ status }, { merge: true }));
        }
        await assertFails(
            as(ALICE).doc(`users/${ALICE}/attempts/graded1`).update({ status: 'pending' }),
        );
    });

    it('rejects changing scores or feedback', async () => {
        const ref = as(ALICE).doc(`users/${ALICE}/attempts/graded1`);
        await assertFails(ref.update({ score: 25 }));
        await assertFails(ref.update({ maxScore: 1 }));
        await assertFails(ref.update({ feedback: 'x' }));
        await assertFails(ref.update({ rubricScores: [] }));
    });

    it('rejects deleting an attempt', async () => {
        await assertFails(as(ALICE).doc(`users/${ALICE}/attempts/graded1`).delete());
    });
});

describe('backend-only collections', () => {
    const paths = ['system/gmail_sync', 'system/watch_status', 'mail_log/m1', 'rate_limits/k1'];

    for (const path of paths) {
        it(`denies read and write on ${path}`, async () => {
            await assertFails(as(ALICE).doc(path).get());
            await assertFails(as(ALICE).doc(path).set({ x: 1 }, { merge: true }));
            await assertFails(as(ALICE).doc(path).delete());
            await assertFails(anonymous().doc(path).get());
        });
    }

    it('denies listing them', async () => {
        for (const name of ['system', 'mail_log', 'rate_limits']) {
            await assertFails(as(ALICE).collection(name).get());
        }
    });

    it('denies a collection nobody has defined yet', async () => {
        await assertFails(as(ALICE).doc('anything_new/doc1').get());
        await assertFails(as(ALICE).doc('anything_new/doc1').set({ x: 1 }));
    });
});
