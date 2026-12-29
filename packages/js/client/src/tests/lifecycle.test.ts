import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { connect, EphapticClientBase, EphapticError, type EphapticOptions } from '../';
import { AsyncQueue } from '../queue';
import { FakeSocket, settle } from './fake-socket';

let logged: any;
let clients: EphapticClientBase[];

beforeEach(() => {
    FakeSocket.all = [];
    clients = [];
    vi.stubGlobal('WebSocket', FakeSocket);
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    logged = vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
    for (const client of clients) client.disconnect();
    delete window.__ephaptic;
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
});

/** A client, typed loosely so that remote functions can be called on it. */
function create(options?: EphapticOptions): any {
    const client = connect(options);
    clients.push(client);
    return client;
}

function connected(options?: EphapticOptions) {
    const client = create(options);
    const socket = FakeSocket.last;
    socket.open();
    return { client, socket };
}

/** Attaches a handler right away, so that a rejection is never reported as unhandled. */
const outcome = (promise: Promise<any>) => promise.then(value => ({ value }), error => ({ error }));

async function openStream(client: any, socket: FakeSocket) {
    const call = client.numbers();
    await settle();
    const { id } = socket.calls[socket.calls.length - 1];
    socket.receive({ id, stream: true });
    return { id, stream: await call as AsyncQueue<any> };
}

async function collect(stream: AsyncQueue<any>) {
    const items = [];
    for await (const item of stream) items.push(item);
    return items;
}

describe('connecting', () => {
    it.each([
        [undefined, 'ws://localhost:3000/_ephaptic'],
        ['/rpc', 'ws://localhost:3000/rpc'],
        ['rpc', 'ws://localhost:3000/rpc'],
        ['wss://host/x', 'wss://host/x'],
        ['HTTPS://host/x', 'WSs://host/x'], // schemes are case insensitive
    ])('to %s', (url, expected) => {
        create({ url });
        expect(FakeSocket.last.url.toLowerCase()).toBe(expected.toLowerCase());
        expect(FakeSocket.last.binaryType).toBe('arraybuffer');
    });

    it('uses a secure connection on a secure page', () => {
        vi.stubGlobal('window', { location: { protocol: 'https:', host: 'site.example' } });
        create();
        create({ url: '/rpc' });
        expect(FakeSocket.all.map(s => s.url)).toEqual(['wss://site.example/_ephaptic', 'wss://site.example/rpc']);
    });

    it.each([
        [undefined, { type: 'init' }], [{ auth: undefined }, { type: 'init' }],
        [{ auth: null }, { type: 'init', auth: null }], [{ auth: '' }, { type: 'init', auth: '' }], [{ auth: { token: 1 } }, { type: 'init', auth: { token: 1 } }],
    ])('sends %j in the init frame', (options, frame) => {
        expect(connected(options as any).socket.sent).toEqual([frame]);
    });

    it('reports every state', () => {
        const client = create();
        const states: string[] = [client.state];
        client.addEventListener('statechange', (e: any) => states.push(e.detail.state));
        FakeSocket.last.open();
        client.connect(); // does nothing, as it is connected
        FakeSocket.last.drop();
        vi.advanceTimersByTime(1500);
        FakeSocket.last.open();
        client.disconnect();
        expect(states).toEqual(['connecting', 'connected', 'reconnecting', 'connected', 'closed']);
        expect(FakeSocket.all).toHaveLength(2);
    });

    it('sends the init frame right away if the socket is already open', () => {
        vi.stubGlobal('WebSocket', class extends FakeSocket { readyState = 1; });
        create({ auth: 'a' });
        expect(FakeSocket.last.sent).toEqual([{ type: 'init', auth: 'a' }]);
    });
});

describe('losing the connection', () => {
    it('fails pending work, then reconnects with a growing delay', async () => {
        const { client, socket } = connected();
        const { stream } = await openStream(client, socket);
        const call = outcome(client.echo());
        await settle();
        socket.drop();
        expect((await call as any).error).toMatchObject({ code: 'DISCONNECTED' });
        await expect(collect(stream)).rejects.toMatchObject({ code: 'DISCONNECTED' });

        for (const delay of [1500, 2500, 4500]) {
            const count = FakeSocket.all.length;
            vi.advanceTimersByTime(delay - 1);
            expect(FakeSocket.all).toHaveLength(count);
            vi.advanceTimersByTime(1);
            expect(FakeSocket.all).toHaveLength(count + 1);
            if (delay < 4500) FakeSocket.last.drop();
        }

        // ids and the delay start over
        FakeSocket.last.open();
        void outcome(client.echo());
        await settle();
        expect(FakeSocket.last.calls[0].id).toBe(1);
        expect(client.retryCount).toBe(0);
    });

    it('caps the delay', () => {
        connected();
        for (let i = 0; i < 8; i++) { FakeSocket.last.drop(); vi.advanceTimersByTime(30_500); }
        const count = FakeSocket.all.length;
        FakeSocket.last.drop();
        vi.advanceTimersByTime(30_499);
        expect(FakeSocket.all).toHaveLength(count);
        vi.advanceTimersByTime(1);
        expect(FakeSocket.all).toHaveLength(count + 1);
    });

    it('retries if the socket cannot even be created', async () => {
        const client = create({ url: 'ws://invalid' });
        expect(client.state).toBe('reconnecting');
        const call = outcome(client.echo());
        await settle();
        vi.advanceTimersByTime(2500);
        expect((await call as any).error.code).toBe('CONNECT_FAILED');
        client.options.url = 'ws://valid';
        vi.advanceTimersByTime(8500);
        expect(FakeSocket.last.url).toBe('ws://valid');
    });

    it('reconnects early when something is called', async () => {
        const { client, socket } = connected();
        socket.drop();
        const call = client.echo('x');
        expect(FakeSocket.all).toHaveLength(2);
        FakeSocket.last.open();
        await settle();
        FakeSocket.last.receive({ id: 1, result: 'x' });
        expect(await call).toBe('x');
        vi.advanceTimersByTime(60_000); // the scheduled attempt was dropped
        expect(FakeSocket.all).toHaveLength(2);
    });

    it('stays closed after disconnect(), until connect() is called', async () => {
        const { client, socket } = connected();
        const { stream } = await openStream(client, socket);
        const call = outcome(client.echo());
        await settle();
        client.disconnect();
        expect((await call as any).error.code).toBe('DISCONNECTED');
        await expect(collect(stream)).rejects.toMatchObject({ code: 'DISCONNECTED' });
        expect(socket.close).toHaveBeenCalledWith(1000, 'Client disconnected');
        await expect(client.echo()).rejects.toMatchObject({ code: 'DISCONNECTED' });
        socket.drop();
        vi.advanceTimersByTime(60_000);
        expect(FakeSocket.all).toHaveLength(1);

        client.connect();
        FakeSocket.last.open();
        expect(client.state).toBe('connected');
        FakeSocket.last.close.mockImplementation(() => { throw new Error('already closing'); });
        expect(() => client.disconnect()).not.toThrow();
    });

    it('cancels a scheduled attempt on disconnect()', () => {
        const { client, socket } = connected();
        socket.drop();
        client.disconnect();
        vi.advanceTimersByTime(60_000);
        expect([client.state, FakeSocket.all.length]).toEqual(['closed', 1]);
    });

    it('stays closed if the app disconnects as soon as it hears about the loss', () => {
        const { client, socket } = connected();
        client.addEventListener('disconnected', () => client.disconnect(), { once: true });
        socket.drop();
        vi.advanceTimersByTime(60_000);
        expect([client.state, FakeSocket.all.length]).toEqual(['closed', 1]);
    });

    it('disconnects when the page is left for good', () => {
        const { client } = connected();
        const leave = (persisted: boolean) => window.dispatchEvent(Object.assign(new Event('pagehide'), { persisted }));
        leave(true); // may come back from the cache
        expect(client.state).toBe('connected');
        leave(false);
        expect(client.state).toBe('closed');
    });
});

describe('calls', () => {
    it('match replies by id', async () => {
        const { client, socket } = connected();
        const calls = [client.first(1, 'a'), outcome(client.call('second')), outcome(client.third()), outcome(client.fourth()), outcome(client.fifth())];
        await settle();
        expect(socket.calls.slice(0, 2)).toEqual([
            { type: 'rpc', id: 1, name: 'first', args: [1, 'a'] }, { type: 'rpc', id: 2, name: 'second', args: [] },
        ]);
        socket.receive({ id: 5, done: false });
        socket.receive({ id: 4, error: null });
        socket.receive({ id: 3, error: 'text' });
        socket.receive({ id: 2, error: { code: 'NOPE', message: 'm', data: 1 } });
        socket.receive({ id: 1, result: null });
        const [first, ...errors] = await Promise.all(calls);
        expect(first).toBeNull();
        expect(errors.map(({ error }: any) => [error.code, error.message, error.data])).toEqual([
            ['NOPE', 'm', 1], ['ERROR', 'text', undefined], ['ERROR', 'The server reported an error.', undefined],
            ['PROTOCOL_ERROR', expect.any(String), undefined],
        ]);
        expect(errors[0].error).toBeInstanceOf(EphapticError);
        expect(client.pendingCalls.size).toBe(0);
    });

    it('fill in missing parts of an error', async () => {
        const { client, socket } = connected();
        const call = outcome(client.echo());
        await settle();
        socket.receive({ id: 1, error: {} });
        expect((await call as any).error).toMatchObject({ code: 'ERROR', message: '' });
    });

    it('time out, and ignore the late reply', async () => {
        const { client, socket } = connected({ timeout: 100 });
        const call = outcome(client.slow());
        await settle();
        vi.advanceTimersByTime(100);
        expect((await call as any).error).toMatchObject({ code: 'TIMEOUT', message: 'slow timed out; exceeded 100ms.' });
        for (const frame of [{ result: 1 }, { stream: true }, { chunk: 1 }, { done: true }, { error: 'x' }]) socket.receive({ id: 1, ...frame });
        expect([client.pendingCalls.size, client._pendingStreams.size]).toEqual([0, 0]);
    });

    it('time out while connecting as well', async () => {
        const call = outcome(create({ timeout: 100 }).slow());
        await settle();
        vi.advanceTimersByTime(100);
        expect((await call as any).error).toMatchObject({ code: 'TIMEOUT', message: expect.stringContaining('while connecting') });
    });

    it('never time out with a timeout of Infinity, as documented', async () => {
        const { client } = connected({ timeout: Infinity });
        const settled = vi.fn();
        void outcome(client.slow()).then(settled);
        await settle();
        vi.advanceTimersByTime(60_000); // it silently falls back to 30 seconds
        await settle();
        expect(settled).not.toHaveBeenCalled();
    });

    it('allow timeouts which are too long for a timer', async () => {
        const { client } = connected({ timeout: 2 ** 40 });
        const settled = vi.fn();
        void outcome(client.slow()).then(settled);
        await settle();
        vi.advanceTimersByTime(60_000);
        await settle();
        expect(settled).not.toHaveBeenCalled();
    });

    it('wait for a connection as long as they are allowed to', async () => {
        const client = create({ timeout: Infinity });
        const call = outcome(client.echo());
        await settle();
        vi.advanceTimersByTime(60_000);
        FakeSocket.last.open();
        await settle();
        FakeSocket.last.receive({ id: 1, result: 'late' });
        expect(await call).toEqual({ value: 'late' });
    });

    it('fail if the connection cannot be opened', async () => {
        const call = outcome(create().echo());
        await settle();
        FakeSocket.last.drop();
        expect((await call as any).error.code).toBe('CONNECT_FAILED');
    });

    it('report arguments which cannot be encoded, and sockets which cannot send', async () => {
        const { client, socket } = connected();
        await expect(client.save(() => {})).rejects.toMatchObject({ code: 'ENCODE_ERROR', message: expect.stringContaining("'save'") });
        expect(client.callId).toBe(0);
        socket.failSending = true;
        await expect(client.save()).rejects.toMatchObject({ code: 'DISCONNECTED', message: expect.stringContaining("'save'") });
        expect(client.pendingCalls.size).toBe(0);
    });
});

describe('malformed frames', () => {
    it('are discarded', async () => {
        const { client, socket } = connected();
        const call = client.echo();
        await settle();
        socket.receiveRaw(new Uint8Array([0xc1]));
        for (const frame of [null, 5, 'text', {}, { id: 1 }, { type: 'event', name: 'e', payload: null }]) socket.receive(frame);
        const dispatch = vi.spyOn(EphapticClientBase.prototype, '_dispatchFrame').mockImplementationOnce(() => { throw new Error('confusing'); });
        socket.receive({ id: 1, result: 'lost' });
        dispatch.mockRestore();
        expect(console.warn).toHaveBeenCalledTimes(2);
        socket.receive({ id: 1, result: 'ok' });
        expect(await call).toBe('ok');
    });
});

describe('streams', () => {
    it('yield every chunk and then end', async () => {
        const { client, socket } = connected();
        const { id, stream } = await openStream(client, socket);
        vi.advanceTimersByTime(60_000); // the timeout only covers the first reply
        for (const chunk of [0, null]) socket.receive({ id, chunk });
        const items = collect(stream);
        await settle();
        socket.receive({ id, chunk: 'live' });
        socket.receive({ id, done: true });
        expect(await items).toEqual([0, null, 'live']);
        expect(client._pendingStreams.size).toBe(0);
    });

    it('surface an error after the chunks before it', async () => {
        const { client, socket } = connected();
        const { id, stream } = await openStream(client, socket);
        socket.receive({ id, chunk: 1 });
        socket.receive({ id, error: { code: 'BROKEN', message: 'm' } });
        expect(await stream.next()).toEqual({ value: 1, done: false });
        await expect(stream.next()).rejects.toMatchObject({ code: 'BROKEN' });
        expect(client._pendingStreams.size).toBe(0);
    });

    it('are released when the consumer stops early', async () => {
        const { client, socket } = connected();
        const { id, stream } = await openStream(client, socket);
        socket.receive({ id, chunk: 1 });
        for await (const _ of stream) break;
        expect(client._pendingStreams.size).toBe(0);
        socket.receive({ id, chunk: 2 });
        expect(await stream.next()).toEqual({ value: undefined, done: true });
    });

    it('leave a stream of the next connection alone, even though ids start over', async () => {
        const { client, socket } = connected();
        const old = await openStream(client, socket);
        socket.receive({ id: old.id, chunk: 'buffered' });
        socket.drop();
        vi.advanceTimersByTime(1500);
        FakeSocket.last.open();
        const current = await openStream(client, FakeSocket.last);
        if (current.id !== old.id) return; // the scenario needs equal ids, so let the test fail as an unexpected pass
        for await (const _ of old.stream) break;
        expect(client._pendingStreams.size).toBe(1); // otherwise `current` never ends
    });
});

describe('AsyncQueue', () => {
    it('settles whoever is waiting', async () => {
        const closing = new AsyncQueue<number>(), failing = new AsyncQueue<number>(), leaving = new AsyncQueue<number>();
        const waiting = [closing, failing, leaving].map(queue => outcome(queue.next()));
        closing.close();
        failing.fail('reason');
        await leaving.return();
        expect(await Promise.all(waiting)).toEqual([{ value: { value: undefined, done: true } }, { error: 'reason' }, { value: { value: undefined, done: true } }]);
    });

    it('ignores everything after its end', async () => {
        const queue = new AsyncQueue<number>();
        queue.push(1);
        queue.close();
        queue.close();
        queue.push(2);
        expect(await collect(queue)).toEqual([1]);

        const failed = new AsyncQueue<number>();
        failed.fail('first');
        failed.fail('second');
        await expect(failed.next()).rejects.toBe('first');
    });
});

describe('events', () => {
    const event = (name: string, args?: unknown[], kwargs?: object) => ({ type: 'event', name, payload: args && { args, kwargs } });

    it('reach every callback, even if one fails', async () => {
        const { client, socket } = connected();
        const received = vi.fn(), native = vi.fn();
        client.on('news', () => { throw new Error('sync'); });
        client.on('news', async () => { throw new Error('async'); });
        client.on('news', received);
        client.addEventListener('event:news', (e: any) => native(e.detail));
        socket.receive(event('news', [1], { a: 2 }));
        socket.receive(event('news'));
        await settle();
        expect(received.mock.calls).toEqual([[1, { a: 2 }], [{}]]);
        expect(native).toHaveBeenCalledWith({ args: [1], kwargs: { a: 2 } });
        expect(logged.mock.calls.map(([e]: any) => e.message).sort()).toEqual(['async', 'async', 'sync', 'sync']);
    });

    it('stop after off()', () => {
        const { client } = connected();
        const [first, second] = [vi.fn(), vi.fn()];
        client.off('news', first);
        client.on('news', first);
        client.on('news', second);
        client.off('news', first);
        client._emit('news');
        client.off('news', second);
        client._emit('news');
        expect([first.mock.calls.length, second.mock.calls.length, client._emitter.size]).toEqual([0, 1, 0]);
    });

    it('run a once() callback a single time per registration', () => {
        const { client } = connected();
        const [once, always] = [vi.fn(), vi.fn()];
        client.on('news', always);
        client.once('news', once);
        client.once('news', once);
        client._emit('news');
        expect(once).toHaveBeenCalledTimes(2);

        const removed = vi.fn();
        client.once('news', removed);
        client.once('news', removed);
        client.off('news', removed);
        client._emit('news');
        expect(removed).not.toHaveBeenCalled();
        expect(client._onceWrappers.size).toBe(0);
        expect(client._emitter.get('news').size).toBe(1);

        client.once('other', removed);
        const [wrapper] = client._emitter.get('other');
        client.off('other', removed);
        wrapper(); // somebody was still holding on to it
        expect(client._emitter.has('other')).toBe(false);
    });

    it('report a rejected once() callback like any other', async () => {
        const { client } = connected();
        // a thenable instead of a real promise, whose rejection would be unhandled and fail the whole run
        const handled = vi.fn();
        client.once('news', () => ({ catch: handled }));
        client._emit('news');
        expect(handled).toHaveBeenCalled();
    });
});

describe('the proxy', () => {
    it('only turns unknown names into remote functions', async () => {
        const { client, socket } = connected();
        expect([client.then, client.toJSON, client.inspect, client.constructor, client[Symbol.iterator]]).toEqual(Array(5).fill(undefined));
        expect(client.state).toBe('connected');
        expect(client.queries).toBe(client.queries);

        const query = client.queries.getUser(1);
        expect(query.queryKey).toEqual(['getUser', 1]);
        const result = query.queryFn();
        await settle();
        expect(socket.calls[0]).toMatchObject({ name: 'getUser', args: [1] });
        socket.receive({ id: 1, result: 'user' });
        expect(await result).toBe('user');
    });
});

describe('Electron', () => {
    it('invokes over IPC and keeps errors typed', async () => {
        const client = create({ transport: 'electron' });
        expect(FakeSocket.all).toHaveLength(0);
        await expect(client.add(1)).rejects.toMatchObject({ code: 'TRANSPORT_UNAVAILABLE' });

        const invoke = vi.fn().mockResolvedValueOnce(3);
        window.__ephaptic = { invoke };
        expect(await client.add(1, 2)).toBe(3);
        expect(invoke).toHaveBeenCalledWith('add', 1, 2);

        const typed = new EphapticError('TYPED', 'm');
        invoke.mockRejectedValueOnce(typed);
        await expect(client.add()).rejects.toBe(typed);
        invoke.mockRejectedValueOnce({ code: 'C', message: 'm', data: 1 });
        await expect(client.add()).rejects.toMatchObject({ name: 'EphapticError', code: 'C', message: 'm', data: 1 });
        invoke.mockRejectedValueOnce('text');
        await expect(client.add()).rejects.toMatchObject({ code: 'INTERNAL', message: 'text' });
    });

    it('is only detected where there are no WebSockets', () => {
        window.__ephaptic = { invoke: vi.fn() };
        create();
        expect(FakeSocket.all).toHaveLength(1);
        vi.stubGlobal('WebSocket', undefined);
        const client = new EphapticClientBase();
        expect([client.ws, client.state, FakeSocket.all.length]).toEqual([undefined, 'disconnected', 1]);
        vi.stubGlobal('WebSocket', FakeSocket); // for the cleanup
    });
});
