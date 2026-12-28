import assert from 'node:assert/strict';
import { test } from 'node:test';
import { connect, EphapticError } from '@ephaptic/client';
import { startServer } from './start-parity-server.mjs';

const target = process.env.EPHAPTIC_PARITY_SERVER ?? 'go';
if (!['go', 'ts', 'both'].includes(target)) {
    throw new Error('EPHAPTIC_PARITY_SERVER must be go, ts, or both');
}
if (typeof WebSocket === 'undefined') throw new Error('Use Node 22+ with WebSocket support');

function rejectsWith(call, code, details = {}) {
    return assert.rejects(call, { constructor: EphapticError, code, ...details });
}

for (const server of target === 'both' ? ['go', 'ts'] : [target]) {
    test(`@ephaptic/client against ${server}`, async t => {
        const url = await startServer(t, server);
        // The client's RPC timeout ends when a stream starts; bound iteration too.
        function check(name, run) {
            return t.test(name, { timeout: 10_000 }, subtest => {
                function open(auth) {
                    const client = connect({ url, auth, timeout: 5_000 });
                    subtest.after(() => client.disconnect());
                    return client;
                }
                return run(open);
            });
        }

        await check('isolates identities and login requirements on concurrent sockets', async open => {
            const alice = open({ token: 'alice' });
            const zero = open({ token: 0 });
            const anon = open();
            assert.deepEqual(await Promise.all([alice.whoami(), zero.whoami(), anon.whoami()]),
                ['alice', 0, null]);
            const allowed = await alice.secret();
            assert.equal(allowed, 'sk-proj-1234');
            await rejectsWith(anon.secret(), 'UNAUTHORIZED');
            assert.equal(await zero.secret(), allowed);
            assert.equal(await anon.whoami(), null);
        });

        await check('distinguishes supplied falsy and empty arguments from missing ones', async open => {
            const client = open();
            const values = [null, false, 0, '', [], {}, { nested: [0, false, null] }, new Uint8Array([0, 255])];
            assert.deepEqual(await Promise.all(values.map(value => client.echo(value))), values);
            assert.equal(await client.returns_null(), null);
            await rejectsWith(client.echo(), 'VALIDATION_ERROR');
        });

        await check('preserves public error details and masks internal failures', async open => {
            const client = open();
            await rejectsWith(client.boom(), 'INSUFFICIENT_FUNDS', {
                message: 'You are broke.', data: { available: 3 },
            });
            await rejectsWith(client.kaboom(), 'INTERNAL', {
                message: 'Internal server error.', data: null,
            });
            await rejectsWith(client.no_such_method(), 'NOT_FOUND');
            assert.equal(await client.add(2, 3), 5);
        });

        await check('completes concurrent streams independently, including an empty stream', async open => {
            const client = open();
            const [countdown, falsy, empty] = await Promise.all([
                client.countdown(4), client.falsy_stream(), client.countdown(0),
            ]);
            assert.deepEqual(await Array.fromAsync(countdown), [4, 3, 2, 1]);
            assert.deepEqual(await Array.fromAsync(falsy), [0, null, 1]);
            assert.equal((await empty.next()).done, true);
            assert.equal((await countdown.next()).done, true);
        });

        await check('delivers the first chunk before a terminal stream error', async open => {
            const client = open();
            const stream = await client.badstream();
            assert.deepEqual(await stream.next(), { value: 1, done: false });
            await rejectsWith(stream.next(), 'INSUFFICIENT_FUNDS', { message: 'stream broke' });
            assert.equal(await client.echo('still connected'), 'still connected');
        });

        await check('delivers pong with its payload only to the calling socket', async open => {
            const caller = open({ token: 'same-user' });
            const observer = open({ token: 'same-user' });
            const seen = [];
            observer.on('pong', (...args) => seen.push(args));
            assert.equal(await observer.whoami(), 'same-user');
            const pong = new Promise(resolve => caller.once('pong', (...args) => resolve(args)));
            assert.equal(await caller.ping(), 'sent');
            assert.deepEqual(await pong, [{ ok: true }]);
            // Read a subsequent reply on the other socket to drain earlier events.
            assert.equal(await observer.whoami(), 'same-user');
            assert.deepEqual(seen, []);
        });

        await check('automatically reconnects and sends fresh init auth after socket loss', async open => {
            const auth = { token: 'first' };
            const client = open(auth);
            assert.equal(await client.whoami(), 'first');
            auth.token = 'second';
            assert.equal(await client.whoami(), 'first');
            const connected = new Promise(resolve => client.addEventListener('connected', resolve, { once: true }));
            client.ws.close();
            await connected;
            assert.equal(await client.whoami(), 'second');
        });
    });
}
