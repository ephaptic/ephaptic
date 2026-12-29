import { once } from 'node:events';
import { get } from 'node:http';
import express from 'express';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Ephaptic, ServiceError, activeUser, emit, isHttp, isRpc, type Router } from '../index.js';
import { knownBug, onCleanup, open, until } from './harness.js';

let logged: any;
beforeEach(() => { logged = vi.spyOn(console, 'error').mockImplementation(() => {}); });
afterEach(() => { vi.restoreAllMocks(); });

function create(options = {}) {
    const ephaptic = new Ephaptic(options)
        .identityLoader(auth => auth)
        .httpIdentityLoader((req: any) => req.headers?.['x-user']);
    return { ephaptic, router: ephaptic.router() };
}

/** Handles a request without any framework. */
function request(router: Router, path: string, req = {}, method = 'GET') {
    return router.routes().find(r => r.path === path && r.method === method)!.handle(req);
}

async function mount(router: Router) {
    const server = express().use(router.express()).listen(0);
    onCleanup(() => { server.closeAllConnections(); server.close(); });
    await once(server, 'listening');
    return `http://127.0.0.1:${(server.address() as any).port}`;
}

describe('declaring routes', () => {
    it('names the RPC after the option, the function, or the path', () => {
        const { ephaptic, router } = create();
        router
            .get('/one', function named() {}, { name: 'explicit' })
            .get('/two', function named() {})
            .get('/users/{id}/recent-posts', id => id)
            .get('/:legacy/three', () => {});
        expect([...(ephaptic as any).functions.keys()]).toEqual(['explicit', 'named', 'users_recent_posts', 'three']);
        expect(() => router.get('/{id}', id => id)).toThrow("Could not derive an RPC name for 'GET /{id}'");
        expect(() => router.post('/two', function named() {})).toThrow("'named' is already registered");
        expect(() => router.get('/x', () => 1, { limit: '1/m' } as any)).toThrow('Unknown option(s) for router.get: limit');
    });

    it('explains path parameters which the handler cannot receive', () => {
        const { router } = create();
        expect(() => router.get('/a/{id}', function f(other) {})).toThrow(/'id' that handler 'f' does not accept.*read as 'other'/);
        expect(() => router.get('/b/{id}', ({ id }) => id)).toThrow(/handler '\(anonymous\)'.*No parameter names could be read/);
    });
});

describe('requests without a framework', () => {
    it('maps every method onto the arguments of its handler', async () => {
        const { router } = create();
        const list = (...args: any[]) => args;
        router.get('/items/{id}', (id, q, page = 1) => list(id, q, page), { name: 'read' });
        router.delete('/items/{id}', (id, force) => list(id, force), { name: 'remove' });
        router.post('/items', item => item, { name: 'create' });
        router.put('/items/{id}', (id, name, size) => list(id, name, size), { name: 'replace' });
        router.patch('/items/{id}', (id, changes) => list(id, changes), { name: 'change' });

        const json = async (...args: [string, object, string]) => (await request(router, ...args)).json;
        expect(await json('/items/{id}', { params: { id: 'x' }, query: { q: 'true' } }, 'GET')).toEqual(['x', true, 1]);
        expect(await json('/items/{id}', { params: { id: '5' }, query: { force: 'null' } }, 'DELETE')).toEqual([5, null]);
        expect(await json('/items', { body: { a: 1 } }, 'POST')).toEqual({ a: 1 });
        expect(await json('/items/{id}', { params: { id: '5' }, body: { size: '2', name: 'n' } }, 'PUT')).toEqual([5, 'n', '2']);
        expect(await json('/items/{id}', { params: { id: '5' }, body: { a: 1 } }, 'PATCH')).toEqual([5, { a: 1 }]);
    });

    it('reports missing arguments', async () => {
        const { router } = create();
        router.get('/add', (a, b) => a + b).post('/save', (a, b) => a + b);
        const expected = { status: 422, headers: {}, json: { code: 'VALIDATION_ERROR', message: "Missing required argument 'b'.", data: null } };
        expect(await request(router, '/add', { query: { a: '1' } })).toEqual(expected);
        expect(await request(router, '/save', { body: { a: 1 } }, 'POST')).toEqual(expected);
        expect((await request(router, '/save', { body: 'text' }, 'POST')).status).toBe(422);
    });

    it('provides the context of an HTTP request', async () => {
        const { router } = create();
        router.get('/context', () => [activeUser(), isHttp(), isRpc()]).get('/emit', () => emit('x')).get('/nothing', () => {});
        expect((await request(router, '/context', { headers: { 'x-user': 'alice' } })).json).toEqual(['alice', true, false]);
        expect((await request(router, '/context', { raw: { headers: { 'x-user': 'raw' } } })).json).toEqual(['raw', true, false]);
        expect((await request(router, '/context')).json).toEqual([null, true, false]);
        expect((await request(router, '/emit')).status).toBe(500);
        expect(logged.mock.calls[0][1].message).toContain('from within a HTTP context');
        expect((await request(router, '/nothing')).json).toBeNull();
    });

    it('treats a missing, broken or unusable identity as anonymous', async () => {
        const secret = vi.fn(() => 'secret');
        for (const loader of [null, () => null, () => { throw new Error('bad token'); }, () => ({ id: 1 })]) {
            const ephaptic = new Ephaptic();
            if (loader) ephaptic.httpIdentityLoader(loader);
            const router = ephaptic.router().get('/secret', secret, { requiresLogin: true, name: 'secret' });
            expect(await request(router, '/secret')).toEqual({
                status: 401, headers: {}, json: { code: 'UNAUTHORIZED', message: 'Unauthorized.', data: null },
            });
        }
        expect(secret).not.toHaveBeenCalled();
        const falsy = new Ephaptic().httpIdentityLoader(() => 0).router().get('/secret', secret, { requiresLogin: true, name: 'secret' });
        expect((await request(falsy, '/secret')).json).toBe('secret');
    });

    it('turns errors into responses', async () => {
        const { router } = create();
        router
            .get('/typed', () => { throw new ServiceError('Pay up.', { code: 'BROKE', statusCode: 402, data: { missing: 5 } }); })
            .get('/untyped', () => { throw new Error('hunter2'); });
        expect(await request(router, '/typed')).toEqual({ status: 402, headers: {}, json: { code: 'BROKE', message: 'Pay up.', data: { missing: 5 } } });
        expect(await request(router, '/untyped')).toEqual({ status: 500, headers: {}, json: { code: 'INTERNAL', message: 'Internal server error.', data: null } });
    });

    it('limits by user across HTTP and RPC, and otherwise by address', async () => {
        const { ephaptic, router } = create({ ipHeader: 'X-Real-IP' });
        router.get('/limited', () => 'ok', { rateLimit: '1/d' });
        const status = async (req: object) => (await request(router, '/limited', req)).status;

        const limited = await (async () => { await status({ headers: { 'x-user': 'alice' } }); return request(router, '/limited', { headers: { 'x-user': 'alice' } }); })();
        expect(limited).toMatchObject({ status: 429, json: { code: 'RATELIMIT' } });
        expect(Number(limited.headers['Retry-After'])).toBeGreaterThan(0);
        expect((await (await open(ephaptic, 'alice')).call('limited')).error.code).toBe('RATELIMIT');

        expect(await status({ ip: '1.1.1.1' })).toBe(200);
        expect(await status({ ip: '1.1.1.1', headers: {} })).toBe(429);
        expect(await status({ ip: '1.1.1.1', headers: { 'x-real-ip': '2.2.2.2, 1.1.1.1' } })).toBe(200);
        expect(await status({ headers: { 'x-real-ip': ['2.2.2.2'] } })).toBe(429);
        expect(await status({})).toBe(200);
    });

    it('streams within the context, and lets go of an abandoned generator', async () => {
        const { router } = create();
        const closed = vi.fn();
        router.get('/feed', async function* () {
            try { yield activeUser(); yield isHttp(); } finally { closed(activeUser()); }
        }).get('/sync', function* () { yield 1; });

        const response = await request(router, '/feed', { headers: { 'x-user': 'alice' } });
        expect(response).toMatchObject({ status: 200, headers: { 'content-type': 'application/jsonl' } });
        for await (const item of response.stream!) { expect(item).toBe('alice'); break; }
        expect(closed).toHaveBeenCalledWith('alice');

        const items = [];
        for await (const item of (await request(router, '/sync')).stream!) items.push(item);
        expect(items).toEqual([1]);
    });
});

describe('the Express adapter', () => {
    it('serves JSON, errors and JSONL', async () => {
        const { router } = create();
        router
            .get('/greet/{name}', (name, times) => [name, times])
            .post('/echo', body => body)
            .get('/nothing', () => undefined)
            .get('/later', () => { throw new ServiceError('Later.', { statusCode: 429, data: { retry_after: 9 } }); })
            .get('/broken', () => 1n)
            .get('/feed', async function* () { yield { n: 1 }; yield undefined; })
            .get('/failing', async function* () { yield 1; throw new Error('oops'); });
        const base = await mount(router);

        const greeting = await fetch(`${base}/greet/bob?times=2`);
        expect(greeting.headers.get('content-type')).toContain('application/json');
        expect(await greeting.json()).toEqual(['bob', 2]);
        const echo = await fetch(`${base}/echo`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{"a":[1]}' });
        expect(await echo.json()).toEqual({ a: [1] });
        expect(await (await fetch(`${base}/nothing`)).json()).toBeNull();
        const later = await fetch(`${base}/later`);
        expect([later.status, later.headers.get('retry-after')]).toEqual([429, '9']);
        const broken = await fetch(`${base}/broken`);
        expect([broken.status, (await broken.json()).code]).toEqual([500, 'INTERNAL']);

        const feed = await fetch(`${base}/feed`);
        expect(feed.headers.get('content-type')).toBe('application/jsonl');
        expect(await feed.text()).toBe('{"n":1}\nnull\n');
        expect(await (await fetch(`${base}/failing`)).text()).toBe('1\n');
    });

    it('waits for slow readers, and stops the generator once they leave', async () => {
        const { router } = create();
        const closed = vi.fn();
        let produced = 0;
        const line = 'x'.repeat(1 << 20);
        router.get('/endless', async function* () {
            try { while (true) { produced++; yield line; } } finally { closed(); }
        });
        const [response] = await once(get(`${await mount(router)}/endless`), 'response');
        response.pause();
        await until(() => produced > 1);
        // nobody is reading, so production stalls as soon as the buffers are full
        let seen = -1;
        await until(() => { const stalled = seen === produced; seen = produced; return stalled; });
        response.resume();
        await until(() => produced > seen);
        response.destroy();
        await until(() => closed.mock.calls.length);
    });

    it('limits by the address of the socket or the proxy header', async () => {
        const { router } = create({ ipHeader: 'X-Real-IP' });
        router.get('/express-limited', () => 'ok', { rateLimit: '1/d' });
        const base = await mount(router);
        const status = async (headers: Record<string, string>) => (await fetch(`${base}/express-limited`, { headers })).status;
        expect([await status({}), await status({}), await status({ 'x-real-ip': '7.7.7.7' }), await status({ 'x-real-ip': '7.7.7.7' })])
            .toEqual([200, 429, 200, 429]);
    });

    it('finds the address of requests from other frameworks', () => {
        const plain = new Ephaptic(), proxied = new Ephaptic({ ipHeader: 'X-Real-IP' });
        expect(plain._clientIp({ ip: '1.1.1.1', headers: { 'x-real-ip': '2.2.2.2' } })).toBe('1.1.1.1');
        expect(plain._clientIp({})).toBeNull();
        expect(proxied._clientIp({ headers: { 'x-real-ip': ['2.2.2.2'] } })).toBe('2.2.2.2');
        expect(proxied._clientIp({ headers: { 'x-real-ip': '' }, socket: { remoteAddress: '3.3.3.3' } })).toBe('3.3.3.3');
    });
});
