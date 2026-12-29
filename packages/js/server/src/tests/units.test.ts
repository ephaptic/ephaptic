import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ConnectionManager, parseLimit } from '../index.js';
import { checkRateLimit } from '../ratelimit.js';
import { SendQueue } from '../transport.js';
import { coerceScalar, getParamNames, hasRestParameter } from '../util.js';

beforeEach(() => { vi.useFakeTimers({ toFake: ['Date'], now: Date.UTC(2100, 0, 1, 0, 0, 40) }); });
afterEach(() => { vi.useRealTimers(); });

describe('parseLimit', () => {
    it.each([['5/m', [5, 60]], ['100/hour', [100, 3600]], ['10 per 30s', [10, 30]], ['1/2 days', [1, 172800]]])('%s', (text, limit) => {
        expect(parseLimit(text)).toEqual(limit);
    });

    it.each([['5', 'Invalid rate limit: 5'], ['x/m', 'count: x'], ['5/fortnight', 'unit: fortnight'], ['5/!', 'period: !']])('refuses %s', (text, message) => {
        expect(() => parseLimit(text)).toThrow(message);
    });

    it('refuses units it does not know, instead of going by their first letter', () => {
        expect(() => parseLimit('100/month')).toThrow(); // is taken for 100 per minute
    });

    it('refuses a count followed by garbage', () => {
        expect(() => parseLimit('5x/m')).toThrow();
    });
});

describe('checkRateLimit', () => {
    const hits = async (manager: ConnectionManager, name: string, identity: object) => {
        try { await checkRateLimit(manager, name, [1, 60], identity); return 'ok'; }
        catch (err: any) { return err.data; }
    };

    it('counts per function, identity and window', async () => {
        const manager = new ConnectionManager();
        const firstWindow = Math.floor(Date.now() / 60_000);
        expect(await hits(manager, 'a', { uid: 's:alice' })).toBe('ok');
        expect(await hits(manager, 'a', { uid: 's:alice' })).toEqual({ retry_after: 20 });
        expect(await hits(manager, 'a', { uid: 's:bob' })).toBe('ok');
        expect(await hits(manager, 'b', { uid: 's:alice' })).toBe('ok');
        expect(await hits(manager, 'a', {})).toBe('ok');
        expect(await hits(manager, 'a', { ip: null })).toEqual({ retry_after: 20 }); // unknown addresses share a counter
        vi.setSystemTime(Date.now() + 20_000);
        expect(await hits(manager, 'a', { uid: 's:alice' })).toBe('ok');
        vi.setSystemTime(Date.now() + 120_000);
        const evict = vi.spyOn(Map.prototype, 'delete');
        expect(await hits(manager, 'a', { uid: 's:alice' })).toBe('ok');
        expect(evict.mock.calls.flat()).toContain(`ephaptic:rl:b:u:s:alice:${firstWindow}`);
        evict.mockRestore();
        expect(await hits(manager, 'a', { uid: 's:alice' })).toEqual({ retry_after: 60 });
    });

    it('counts in Redis with every supported client', async () => {
        const counters = new Map<string, number>(), expiries: number[] = [];
        const incr = async (key: string) => { counters.set(key, (counters.get(key) ?? 0) + 1); return counters.get(key)!; };
        const expire = async (_key: string, seconds: number) => { expiries.push(seconds); };
        const batch = (wrap: (n: number) => unknown) => () => {
            let key = '';
            return { incr: (k: string) => { key = k; }, expire, exec: async () => [wrap(await incr(key))] };
        };
        const clients: any[] = [
            { pipeline: batch(n => [null, n]) }, // ioredis
            { multi: batch(n => n) }, // node-redis
            { incr, expire },
            { incr },
        ];
        for (const [i, client] of clients.entries()) {
            const manager = new ConnectionManager();
            manager.redis = client;
            expect(await hits(manager, `redis${i}`, { uid: 's:alice' })).toBe('ok');
            expect(await hits(manager, `redis${i}`, { uid: 's:alice' })).toEqual({ retry_after: 20 });
        }
        expect(counters.get(`ephaptic:rl:redis0:u:s:alice:${Math.floor(Date.now() / 60_000)}`)).toBe(2);
        expect(new Set(expiries)).toEqual(new Set([61]));

        const incapable = new ConnectionManager();
        incapable.redis = {} as any;
        expect([await hits(incapable, 'x', {}), await hits(incapable, 'x', {})]).toEqual(['ok', 'ok']);
    });
});

it('SendQueue never lets writes overlap, and survives a failed one', async () => {
    const queue = new SendQueue(), log: string[] = [];
    const write = (name: string, fails = false) => () => new Promise<void>((resolve, reject) => {
        log.push(`${name} starts`);
        setImmediate(() => { log.push(`${name} ends`); fails ? reject(new Error(name)) : resolve(); });
    });
    const results = await Promise.allSettled([queue.enqueue(write('a')), queue.enqueue(write('b', true)), queue.enqueue(write('c'))]);
    expect(results.map(r => r.status)).toEqual(['fulfilled', 'rejected', 'fulfilled']);
    expect(log).toEqual(['a starts', 'a ends', 'b starts', 'b ends', 'c starts', 'c ends']);
});

describe('reading signatures', () => {
    const service = { method(a: any, b: any) {}, async *stream(a: any) {} };

    it.each<[string, any, string[]]>([
        ['bare arrow', (a: any) => (a), ['a']],
        ['async arrow', async (a: any, b = 2) => {}, ['a', 'b']],
        ['nested parentheses', (a: any, b = Math.max(1, 2)) => {}, ['a', 'b']],
        ['function', function named(a: any, /* , b */ c: any) {}, ['a', 'c']],
        ['generator', async function* (a: any) {}, ['a']],
        ['method', service.method, ['a', 'b']],
        ['generator method', service.stream, ['a']],
        ['rest', (a: any, ...rest: any[]) => {}, ['a', 'rest']],
        ['nothing', () => {}, []],
        ['destructured', ({ a }: any) => {}, []],
        ['class', class { constructor(a: any) {} }, []],
        ['native', Math.max, []],
        ['unreadable', { toString() { throw new Error(); } }, []],
        ['unterminated', { toString: () => '(a, b' }, []],
        ['fewer names than parameters', { toString: () => '(a) => 1', length: 2 }, []],
    ])('%s', (_name, fn, names) => { expect(getParamNames(fn)).toEqual(names); });

    it('knows a rest parameter from a spread', () => {
        expect([
            (...a: any[]) => a, function (a: any, ...b: any[]) {}, (a: any) => [...a], (a: any, b: any) => [...a],
            class {}, { toString() { throw new Error(); } },
        ].map(fn => hasRestParameter(fn as any))).toEqual([true, true, false, false, false, false]);
        const bare = { toString: () => 'x => [...x]' };
        expect(hasRestParameter(bare as any)).toBe(false);
        expect(getParamNames({ toString: () => 'x => f(x, 1)' } as any)).toEqual(['x']);
    });
});

describe('coerceScalar', () => {
    it.each([['true', true], ['false', false], ['null', null], ['-5', -5], ['1.5', 1.5], ['', ''], ['1e3', '1e3'], ['x', 'x'], [5, 5]])('%j', (from, to) => {
        expect(coerceScalar(from)).toBe(to);
    });

    it('leaves digits alone which a number cannot hold, such as long ids', () => {
        expect(String(coerceScalar('12345678901234567890'))).toBe('12345678901234567890');
    });

    it('leaves digits alone which are not a number, such as postcodes', () => {
        expect(String(coerceScalar('02134'))).toBe('02134');
        expect(coerceScalar('0')).toBe(0);
        expect(coerceScalar('-0.5')).toBe(-0.5);
    });
});
