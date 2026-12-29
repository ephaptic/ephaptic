import { once } from 'node:events';
import { createServer } from 'node:http';
import { encode } from '@msgpack/msgpack';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import WebSocket from 'ws';
import {
    attach, ConnectionManager, Ephaptic, EphapticTarget, RESERVED_CODES, ServiceError, activeUser, emit, isHttp, isRpc,
} from '../index.js';
import { connectTo, onCleanup, open, serve, until } from './harness.js';

const INTERNAL = { code: 'INTERNAL', message: 'Internal server error.', data: null };
const chunks = (...values: unknown[]) => [{ stream: true }, ...values.map(chunk => ({ chunk })), { done: true }];

let logged: any, warned: any;
beforeEach(() => {
    logged = vi.spyOn(console, 'error').mockImplementation(() => {});
    warned = vi.spyOn(console, 'warn').mockImplementation(() => {});
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.useRealTimers(); });

const active = (ephaptic: Ephaptic): Map<string, Set<unknown>> => (ephaptic.manager as any).active;

/** An instance whose identities are whatever was sent as auth. */
const create = (options = {}) => new Ephaptic(options).identityLoader(auth => auth).exposeAll({
    ping: () => 'pong',
    whoami: () => [activeUser(), isRpc(), isHttp()],
});

describe('connections and identity', () => {
    it('loads the identity, and forgets the connection once it closes', async () => {
        const ephaptic = create();
        const peer = await open(ephaptic, 'alice');
        expect(await peer.call('whoami')).toEqual({ result: ['alice', true, false] });
        expect([...active(ephaptic).keys()]).toEqual(['s:alice']);
        await peer.hangUp();
        await until(() => active(ephaptic).size === 0);
    });

    it('treats connections without an init frame, a loader or a usable identity as anonymous', async () => {
        const anonymous = { result: [null, true, false] };
        const withoutInit = await connectTo(`${await serve(create())}/_ephaptic`, null);
        expect(await withoutInit.call('whoami')).toEqual(anonymous);

        const noLoader = new Ephaptic().expose('whoami', () => [activeUser(), isRpc(), isHttp()]);
        expect(await (await open(noLoader, 'alice')).call('whoami')).toEqual(anonymous);
        expect(await (await open(create(), { id: 1 })).call('whoami')).toEqual(anonymous);
        expect(logged.mock.calls[0][0]).toContain('cannot be used as a registry key');

        const broken = create().identityLoader(() => { throw new Error('bad token'); });
        expect(await (await open(broken, 'x')).call('whoami')).toEqual(anonymous);
        expect(logged.mock.calls[1][0]).toContain('identity loader threw');
        for (const ephaptic of [noLoader, broken]) expect(active(ephaptic).size).toBe(0);
    });

    it.each([[0, 'i:0'], [1.5, 'n:1.5'], [2 ** 60, 'i:1152921504606846976'], ['', 's:'], [false, 'b:0'], [true, 'b:1']])('accepts %j as an identity', async (identity, key) => {
        const ephaptic = create().expose('secret', () => activeUser(), { requiresLogin: true });
        expect(await (await open(ephaptic, identity)).call('secret')).toEqual({ result: identity });
        expect([...active(ephaptic).keys()]).toEqual([key]);
    });

    it('makes calls wait for the identity, and keeps simultaneous callers apart', async () => {
        let release!: () => void;
        const gate = new Promise<void>(resolve => { release = resolve; });
        const ephaptic = create().identityLoader(async auth => { await gate; return auth; });
        const url = `${await serve(ephaptic)}/_ephaptic`;
        const peers = await Promise.all(['alice', 'bob'].map(auth => connectTo(url, { type: 'init', auth })));
        const calls = peers.map(peer => peer.call('whoami'));
        release();
        expect((await Promise.all(calls)).map(r => r.result[0])).toEqual(['alice', 'bob']);
    });

    it('does not register a user who left while their identity was loading', async () => {
        let release!: () => void;
        const gate = new Promise<void>(resolve => { release = resolve; });
        const loaded = vi.fn();
        const ephaptic = create().identityLoader(async auth => { loaded(); await gate; return auth; });
        const remove = vi.spyOn((ephaptic as any).manager, 'add');
        const peer = await open(ephaptic, 'alice');
        await until(() => loaded.mock.calls.length);
        const server = (ephaptic as any);
        await peer.hangUp();
        // a second connection which came and went shows that the server has seen the first one leave
        const second = await connectTo(peer.ws.url, null);
        await second.call('ping');
        release();
        await gate;
        await second.call('ping');
        expect(server.manager.active.size).toBe(0);
        expect(remove).not.toHaveBeenCalled();
    });

    it('ignores malformed and unknown frames', async () => {
        const peer = await open(create());
        peer.ws.send(Buffer.from([0xc1]));
        for (const frame of [null, 5, [1], { type: 'mystery', id: 50 }]) peer.send(frame);
        expect(await peer.call('ping')).toEqual({ result: 'pong' });
        expect(peer.frames).toHaveLength(1);
        expect(warned).toHaveBeenCalledTimes(1);
    });

    it('accepts fragmented and ArrayBuffer messages', async () => {
        const ephaptic = create();
        const server = createServer();
        const wss = ephaptic.attach(server) as any;
        onCleanup(() => server.close());
        const frame = Buffer.from(encode({ type: 'rpc', id: 1, name: 'ping' }));
        for (const data of [[frame.subarray(0, 4), frame.subarray(4)], frame.buffer.slice(frame.byteOffset, frame.byteOffset + frame.length)]) {
            const listeners: Record<string, any> = {};
            const send = vi.fn((_data, done) => done());
            wss.emit('connection', { readyState: 1, send, on: (name: string, fn: any) => { listeners[name] = fn; } }, undefined);
            listeners.message(data, true);
            await until(() => send.mock.calls.length);
            listeners.error(new Error('reset'));
            listeners.close();
        }
    });
});

describe('mounting', () => {
    it('serves a custom path on an existing server', async () => {
        const server = createServer();
        attach(create(), server, { path: '/rpc' });
        server.listen(0);
        onCleanup(() => { server.closeAllConnections(); server.close(); });
        await once(server, 'listening');
        const url = `ws://127.0.0.1:${(server.address() as any).port}`;
        expect(await (await connectTo(`${url}/rpc`)).call('ping')).toEqual({ result: 'pong' });
        const refused = new WebSocket(`${url}/_ephaptic`);
        const [error] = await once(refused, 'error');
        expect(error.message).toContain('400');
    });

    it('only accepts allowed origins', async () => {
        const url = `${await serve(create({ allowedOrigins: ['https://good.example'] }))}/_ephaptic`;
        const good = await connectTo(url, null, { Origin: 'https://good.example' });
        expect(await good.call('ping')).toEqual({ result: 'pong' });
        for (const headers of [{ Origin: 'https://evil.example' }, {}]) {
            const [code] = await once(new WebSocket(url, { headers }), 'close');
            expect(code).toBe(1008);
        }
    });
});

describe('calls', () => {
    it('reports unknown functions, missing logins and missing arguments', async () => {
        const secret = vi.fn();
        const ephaptic = create().expose('secret', secret, { requiresLogin: true }).expose('add', (a, b) => a + b);
        const peer = await open(ephaptic);
        expect(await peer.call('nope')).toEqual({ error: { code: 'NOT_FOUND', message: "Function 'nope' not found.", data: null } });
        expect(await peer.call('secret')).toEqual({ error: { code: 'UNAUTHORIZED', message: 'Unauthorized.', data: null } });
        expect(secret).not.toHaveBeenCalled();
        expect(await peer.call('add', [1])).toEqual({
            error: { code: 'VALIDATION_ERROR', message: "Function 'add' expects at least 2 argument(s), got 1.", data: null },
        });
    });

    it('binds arguments by position and by name', async () => {
        const ephaptic = create()
            .expose('join', (a: any, b: any, c = 'c') => [a, b, c])
            .expose('rest', (...all: any[]) => all);
        const peer = await open(ephaptic);
        expect(await peer.call('join', ['a', 'b'])).toEqual({ result: ['a', 'b', 'c'] });
        expect(await peer.call('join', ['a'], { c: 'z', b: 'y' })).toEqual({ result: ['a', 'y', 'z'] });
        expect(await peer.call('rest', [1, 2], { x: 1 })).toEqual({ result: [1, 2] });
        expect(await peer.call('ping', 'not a list', 'not a map')).toEqual({ result: 'pong' });
    });

    it('a required argument which is missing before a named one is reported, not passed as undefined', async () => {
        const handler = vi.fn((_a, _b) => 'ran');
        const peer = await open(create().expose('two', (a, b) => handler(a, b)));
        expect((await peer.call('two', [], { b: 1 })).error?.code).toBe('VALIDATION_ERROR');
    });

    it('refuses duplicate names and unknown options', () => {
        const ephaptic = create();
        expect(() => ephaptic.expose('ping', () => 1)).toThrow("'ping' is already registered");
        expect(() => ephaptic.expose('other', () => 1, { name: 'ping' })).toThrow('already registered');
        expect(() => ephaptic.expose('x', () => 1, { requireLogin: true, auth: 1 } as any))
            .toThrow('Unknown option(s) for expose: auth, requireLogin. Valid options are: name, rateLimit, requiresLogin.');
        expect(() => ephaptic.expose('x', () => 1, null as any)).toThrow();
    });

    // Every call has to be answered, or the caller waits until its own timeout.
    async function answered(ephaptic: Ephaptic, name: string) {
        const peer = await open(ephaptic);
        const id = peer.start(name, []);
        for (let i = 0; i < 3; i++) await peer.call('ping');
        return peer.replies(id);
    }

    it('a result which cannot be encoded is reported to the caller', async () => {
        const [reply] = await answered(create().expose('broken', () => ({ fn() {} })), 'broken');
        expect(reply).toEqual({ error: INTERNAL });
    });

    it('error data which cannot be encoded does not leave the caller waiting', async () => {
        const fail = () => { throw new ServiceError('No.', { code: 'NO', data: { fn() {} } }); };
        const [reply] = await answered(create().expose('broken', fail), 'broken');
        expect(reply).toEqual({ error: INTERNAL });
    });

    it('a chunk which cannot be encoded ends the stream', async () => {
        const peer = await open(create().expose('broken', function* () { try { yield 1; yield () => {}; } finally { throw new Error('cleanup failed'); } }));
        expect(await peer.stream('broken')).toEqual([{ stream: true }, { chunk: 1 }, { error: INTERNAL }]);
    });

    it('an EPIPE raised by a handler is reported, not mistaken for a closed connection', async () => {
        const fail = () => { throw Object.assign(new Error('write EPIPE'), { code: 'EPIPE' }); };
        const [reply] = await answered(create().expose('broken', fail), 'broken');
        expect(reply).toEqual({ error: INTERNAL });
    });
});

describe('streams', () => {
    it('sends every chunk, within the context of the caller', async () => {
        const ephaptic = create()
            .expose('asynchronous', async function* () { yield 0; await null; yield activeUser(); yield null; })
            .expose('synchronous', function* () { yield 1; yield activeUser(); });
        const peer = await open(ephaptic, 'alice');
        expect(await peer.stream('asynchronous')).toEqual(chunks(0, 'alice', null));
        expect(await peer.stream('synchronous')).toEqual(chunks(1, 'alice'));
    });

    it('ends with the error if the generator fails', async () => {
        const ephaptic = create().expose('broken', async function* () {
            yield 1;
            throw new ServiceError('It broke.', { code: 'BROKEN' });
        });
        expect(await (await open(ephaptic)).stream('broken')).toEqual([
            { stream: true }, { chunk: 1 }, { error: { code: 'BROKEN', message: 'It broke.', data: null } },
        ]);
    });

    it('finalises running generators when the connection closes', async () => {
        const closed: string[] = [];
        let produced = 0;
        const big = new Uint8Array(1 << 20); // small writes complete at once, and would never let the server notice the close
        const ephaptic = create()
            .expose('asynchronous', async function* () {
                try { while (true) { produced++; yield big; } }
                finally { closed.push('async'); }
            })
            .expose('synchronous', function* () {
                try { while (true) { produced++; yield big; } }
                finally { closed.push('sync'); }
            });
        for (const name of ['asynchronous', 'synchronous']) {
            const peer = await open(ephaptic);
            const id = peer.start(name, []);
            await until(() => peer.replies(id).length > 2);
            await peer.hangUp();
            await until(() => closed.length);
            expect(closed.splice(0)).toEqual([name === 'asynchronous' ? 'async' : 'sync']);
        }
        const before = produced;
        await (await open(create())).call('ping');
        expect(produced).toBe(before);
    });

    /** Closes the connection of a stream which is waiting for something other than its socket. */
    async function leaveWhileBusy(generator: () => any) {
        const wss = create().expose('busy', generator).attach(createServer()) as any;
        const listeners: Record<string, any> = {};
        const send = vi.fn(); // never calls back, like a reader which stalled
        wss.emit('connection', { readyState: 1, send, on: (name: string, fn: any) => { listeners[name] = fn; } }, {});
        listeners.message(Buffer.from(encode({ type: 'rpc', id: 1, name: 'busy' })), true);
        await until(() => send.mock.calls.length === 1);
        send.mockImplementation((_data, done) => { send.mockImplementation(() => {}); done(); });
        send.mock.calls[0][1]();
        return { close: () => listeners.close(), sent: () => send.mock.calls.length };
    }

    it('finalises a generator which is not sending when the connection closes', async () => {
        const closed: string[] = [];
        const connection = await leaveWhileBusy(function* () {
            try { yield 1; yield 2; yield 3; } finally { closed.push('sync'); throw new Error('cleanup failed'); }
        });
        await until(() => connection.sent() === 3); // now stalled on its second chunk
        connection.close();
        expect(closed).toEqual(['sync']);
    });

    it('a generator whose cleanup fails after the client left does not crash the server', async () => {
        const handlers = process.listeners('unhandledRejection');
        const unhandled = vi.fn();
        process.removeAllListeners('unhandledRejection').on('unhandledRejection', unhandled); // by default this ends the process
        onCleanup(() => {
            process.removeAllListeners('unhandledRejection');
            for (const handler of handlers) process.on('unhandledRejection', handler);
        });
        let proceed!: () => void;
        const work = new Promise<void>(resolve => { proceed = resolve; });
        const finalised = vi.fn();
        const connection = await leaveWhileBusy(async function* () {
            try { yield 1; await work; yield 2; } finally { finalised(); throw new Error('cleanup failed'); }
        });
        await until(() => connection.sent() === 2);
        await new Promise(resolve => setImmediate(resolve));
        connection.close();
        proceed();
        await until(() => finalised.mock.calls.length);
        await new Promise(resolve => setImmediate(resolve));
        expect(unhandled).not.toHaveBeenCalled();
    });

    // measured with two processes: 200k small chunks to one client delayed a ping from another by 12 seconds
    it('a stream leaves the event loop time for other connections', async () => {
        const total = 1000;
        let produced = 0, whenOthersRan = Infinity;
        const ephaptic = create().expose('numbers', function* () {
            setImmediate(() => { whenOthersRan = produced; });
            while (produced < total) yield produced++;
        });
        await (await open(ephaptic)).stream('numbers');
        expect(whenOthersRan).toBeLessThan(total);
    });
});

describe('errors', () => {
    const errorOf = (ephaptic: Ephaptic, error: unknown) => ephaptic.resolveError(error);
    class Specific extends TypeError {}

    it('masks unexpected errors unless debugging', async () => {
        expect(await errorOf(create(), new Error('hunter2'))).toEqual(INTERNAL);
        const wire = await errorOf(create({ debug: true }), new TypeError('hunter2')) as any;
        expect(wire).toMatchObject({ code: 'INTERNAL', message: 'TypeError: hunter2' });
        expect(wire.data.stack).toContain('server.test.ts');
        expect(await errorOf(create({ debug: true }), 'text')).toEqual({ code: 'INTERNAL', message: 'Error: text', data: { stack: null } });
    });

    it('follows NODE_ENV unless it is told otherwise', () => {
        vi.stubEnv('NODE_ENV', 'development');
        expect([new Ephaptic().debug, new Ephaptic({ debug: false }).debug]).toEqual([true, false]);
        vi.stubEnv('NODE_ENV', 'production');
        expect(new Ephaptic().debug).toBe(false);
        vi.stubEnv('NODE_ENV', '');
        expect(new Ephaptic().debug).toBe(false);
    });

    it('prefers the most specific handler, and predicates last', async () => {
        const ephaptic = create()
            .exceptionHandler(() => { throw new Error('broken predicate'); }, () => 'never')
            .exceptionHandler(err => err === 'text', () => 'predicate')
            .exceptionHandler(Error, () => 'any error')
            .exceptionHandler(Specific, async () => 'specific')
            .exceptionHandler(TypeError, () => 'type error');
        const message = async (error: unknown) => (await errorOf(ephaptic, error)).message;
        expect(await message(new Specific())).toBe('specific');
        expect(await message(new TypeError())).toBe('type error');
        expect(await message(new RangeError())).toBe('any error');
        expect(await message('text')).toBe('predicate');
    });

    it('normalises whatever a handler returns', async () => {
        const via = (result: any) => errorOf(create().exceptionHandler(Error, () => result), new Error());
        expect(await via(new ServiceError('m', { code: 'C', data: 1 }))).toEqual({ code: 'C', message: 'm', data: 1 });
        expect(await via('text')).toEqual({ code: 'ERROR', message: 'text', data: null });
        expect(await via({ code: 5, message: 6 })).toEqual({ code: '5', message: '', data: null });
        expect(await via({ code: 'C', message: 'm', data: 0 })).toEqual({ code: 'C', message: 'm', data: 0 });
        expect(await via(undefined)).toEqual(INTERNAL);
        expect(await via({ message: 'no code' })).toEqual(INTERNAL);
        const broken = create().exceptionHandler(Error, () => { throw new Error('oops'); });
        expect(await errorOf(broken, new Error('hunter2'))).toEqual(INTERNAL);
    });

    it('uses the defaults of a ServiceError subclass', () => {
        class Missing extends ServiceError {
            static code = 'MISSING';
            static message = 'Not there.';
            static statusCode = 404;
        }
        const error = new Missing();
        expect(error).toBeInstanceOf(Missing);
        expect([error.name, error.statusCode, error.toWire()]).toEqual(['Missing', 404, { code: 'MISSING', message: 'Not there.', data: null }]);
        expect(new Missing('Custom.', { code: 'X', statusCode: 410, data: 0 })).toMatchObject({ code: 'X', statusCode: 410, data: 0, message: 'Custom.' });
        expect(RESERVED_CODES.has('INTERNAL')).toBe(true);
    });
});

describe('events', () => {
    it('emit() reaches only the caller', async () => {
        const ephaptic = create().expose('notify', () => { emit('note', { a: 1 }); emit('empty'); emit('scalar', 5); emit('list', [1]); });
        const url = `${await serve(ephaptic)}/_ephaptic`;
        const [caller, other] = await Promise.all([1, 2].map(() => connectTo(url, { type: 'init', auth: 'alice' })));
        await caller.call('notify');
        await other.call('ping');
        expect(caller.events.map(e => [e.name, e.payload])).toEqual([
            ['note', { args: [], kwargs: { a: 1 } }], ['empty', { args: [], kwargs: {} }],
            ['scalar', { args: [], kwargs: { value: 5 } }], ['list', { args: [], kwargs: { value: [1] } }],
        ]);
        expect(other.events).toEqual([]);
    });

    it('emit() needs a call', () => {
        expect(() => emit('note')).toThrow('emit("note") called outside of an RPC context');
        expect([activeUser(), isRpc(), isHttp()]).toEqual([null, false, false]);
    });

    it('to() reaches every connection of its targets, and nobody else', async () => {
        const ephaptic = create();
        const url = `${await serve(ephaptic)}/_ephaptic`;
        const peers = await Promise.all(['alice', 'alice', 'bob', 1].map(auth => connectTo(url, { type: 'init', auth })));
        await Promise.all(peers.map(peer => peer.call('ping')));

        const target = ephaptic.to('alice', [1, 'offline']);
        expect(target).toBeInstanceOf(EphapticTarget);
        await target.emit('note', { a: 1 });
        await ephaptic.to(1n).emit('big');
        await Promise.all(peers.map(peer => peer.call('ping')));
        expect(peers.map(peer => peer.events.map(e => e.name))).toEqual([['note'], ['note'], [], ['note', 'big']]);
    });

    it('to() refuses identities which cannot be keys', () => {
        expect(() => create().to(null)).toThrow('An identity of type null');
        expect(() => create().to({})).toThrow('An identity of type object');
        expect((create().to(NaN) as any).userIds).toEqual(['n:NaN']);
    });

    it('a dead connection does not stop a broadcast', async () => {
        const manager = new ConnectionManager();
        const dead = { isOpen: false, send: vi.fn().mockRejectedValue(new Error('gone')) };
        const alive = { isOpen: true, send: vi.fn().mockResolvedValue(undefined) };
        manager.add('u', dead);
        manager.add('u', alive);
        await manager.broadcast(['u'], 'note', [], {});
        expect(alive.send).toHaveBeenCalledTimes(1);

        manager.remove('nobody', dead);
        manager.remove('u', dead);
        await manager.broadcast(['u'], 'note', [], {});
        expect([dead.send.mock.calls.length, alive.send.mock.calls.length]).toEqual([1, 2]);
    });
});

describe('rate limits', () => {
    it('counts per address, honouring the proxy header', async () => {
        const ephaptic = new Ephaptic({ ipHeader: 'X-Forwarded-For' }).expose('limited', () => 'ok', { rateLimit: '1/d' });
        const url = `${await serve(ephaptic)}/_ephaptic`;
        const attempt = async (headers: object) => {
            const reply = await (await connectTo(url, null, headers)).call('limited');
            return reply.result ?? reply.error.code;
        };
        expect(await attempt({ 'X-Forwarded-For': '1.1.1.1' })).toBe('ok');
        expect(await attempt({ 'X-Forwarded-For': '1.1.1.1, 10.0.0.1' })).toBe('RATELIMIT');
        expect(await attempt({ 'X-Forwarded-For': '2.2.2.2' })).toBe('ok');
        expect(await attempt({})).toBe('ok');
    });
});

it('a send which fails is swallowed, because the caller is gone', async () => {
    const wss = create().attach(createServer()) as any;
    const listeners: Record<string, any> = {};
    const send = vi.fn((_data, done) => done(new Error('gone')));
    wss.emit('connection', { readyState: 3, send, on: (name: string, fn: any) => { listeners[name] = fn; } }, {});
    listeners.message(Buffer.from(encode({ type: 'rpc', id: 1, name: 'ping' })), true);
    await until(() => send.mock.calls.length === 1);
});
