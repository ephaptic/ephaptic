import { encode, decode } from '@msgpack/msgpack';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { CHANNEL_NAME } from '../connection-manager.js';
import { ConnectionManager, Ephaptic } from '../index.js';
import { until } from './harness.js';

/** Both Redis clients, as far as the connection manager uses them. */
const redis = vi.hoisted(() => ({
    installed: '' as string,
    listeners: [] as ((message: unknown) => void)[],
    published: [] as Uint8Array[],
    connects: 0,
    alreadyConnected: false,
}));

const publish = async (_channel: string, message: Uint8Array) => {
    redis.published.push(message);
    for (const listener of redis.listeners) listener(message);
};

vi.mock('ioredis', () => ({
    get default() {
        if (redis.installed !== 'ioredis') throw new Error('not installed');
        return class {
            publish = publish;
            private buffered?: (channel: unknown, message: unknown) => void;
            duplicate() { return new (this.constructor as any)(); }
            on(event: string, fn: any) { if (event === 'messageBuffer') this.buffered = fn; }
            async subscribe(channel: string) { redis.listeners.push(message => this.buffered!(Buffer.from(channel), message)); }
        };
    },
}));

vi.mock('redis', () => ({
    createClient() {
        if (redis.installed !== 'redis') throw new Error('not installed');
        const client: any = {
            isOpen: false, publish, on() {}, pSubscribe() {},
            async connect() {
                redis.connects++;
                if (redis.alreadyConnected && redis.connects > 1) throw new Error('Socket already opened');
                client.isOpen = true;
            },
            duplicate: () => ({ ...client, isOpen: false }),
            async subscribe(_channel: string, listener: any, binary: boolean) {
                expect(binary).toBe(true);
                redis.listeners.push(listener);
            },
        };
        return client;
    },
}));

const socket = () => {
    const frames: any[] = [];
    return { frames, isOpen: true, send: async (data: Uint8Array) => { frames.push(decode(data)); } };
};

beforeEach(() => {
    Object.assign(redis, { installed: '', connects: 0, alreadyConnected: false });
    redis.listeners.length = redis.published.length = 0;
});
afterEach(() => { vi.restoreAllMocks(); });

describe.each(['ioredis', 'redis'])('with %s', installed => {
    beforeEach(() => { redis.installed = installed; });

    it('delivers a broadcast once to every server, without naming its targets', async () => {
        const [here, there] = [new ConnectionManager(), new ConnectionManager()];
        await here.initRedis('redis://fake');
        await there.initRedis('redis://fake');
        const [local, remote, bystander] = [socket(), socket(), socket()];
        here.add('s:alice', local);
        there.add('s:alice', remote);
        there.add('s:bob', bystander);

        await here.broadcast(['s:alice'], 'note', [], { a: 1 });
        const frame = { type: 'event', name: 'note', payload: { args: [], kwargs: { a: 1 } } };
        expect([local.frames, remote.frames, bystander.frames]).toEqual([[frame], [frame], []]);
        expect((decode(redis.published[0]) as any).target_users).toEqual(['s:alice']);
    });

    it('survives malformed envelopes, and accepts those of the Python server', async () => {
        const warned = vi.spyOn(console, 'warn').mockImplementation(() => {});
        const manager = new ConnectionManager(), alice = socket();
        await manager.initRedis('redis://fake');
        manager.add('s:alice', alice);
        const [listener] = redis.listeners;

        listener(Buffer.from([0xc1]));
        listener(null);
        listener(encode({ message: new Uint8Array() }));
        expect(warned).toHaveBeenCalledTimes(1);
        const envelope = encode({ target_users: ['s:alice'], message: encode({ type: 'event' }) }); // has no origin
        listener(envelope);
        listener(Buffer.from(envelope).toString('binary'));
        expect(alice.frames).toEqual([{ type: 'event' }, { type: 'event' }]);
    });
});

it('tolerates a subscriber which is already connected', async () => {
    Object.assign(redis, { installed: 'redis', alreadyConnected: true });
    const manager = new ConnectionManager();
    await manager.initRedis('redis://fake');
    expect(redis.listeners).toHaveLength(1);
});

it('says so if no client is installed', async () => {
    const logged = vi.spyOn(console, 'error').mockImplementation(() => {});
    await expect(new ConnectionManager().initRedis('redis://fake')).rejects.toThrow("requires 'ioredis' or 'redis' to be installed");
    new Ephaptic({ redisUrl: 'redis://fake' });
    await until(() => logged.mock.calls.length);
    expect(logged.mock.calls[0][0]).toContain('failed to init Redis');
});

it('still delivers locally if publishing fails', async () => {
    const logged = vi.spyOn(console, 'error').mockImplementation(() => {});
    const manager = new ConnectionManager(), alice = socket();
    manager.add('s:alice', alice);
    manager.redis = { publish: async () => { throw new Error('down'); } };
    await manager.broadcast(['s:alice'], 'note', [], {});
    expect(alice.frames).toHaveLength(1);
    expect(logged.mock.calls[0][0]).toContain('failed to publish');
});

it('works without subscriptions if the client has none', async () => {
    for (const client of [{}, { duplicate: () => ({}) }]) {
        await expect((new ConnectionManager() as any).startRedis(client)).resolves.toBeUndefined();
    }
    expect(redis.listeners).toEqual([]);
});
