import { once } from 'node:events';
import { encode, decode } from '@msgpack/msgpack';
import { afterEach, it, vi } from 'vitest';
import WebSocket from 'ws';
import type { Ephaptic } from '../ephaptic.js';
import type { AttachOptions } from '../ephaptic.js';

/** The test describes the right behaviour, and production code doesn't do that yet. Fails as soon as it does. */
export const knownBug: (name: string, fn: () => unknown) => void = it.fails;

const cleanups: (() => unknown)[] = [];

afterEach(async () => {
    for (const cleanup of cleanups.splice(0).reverse()) await cleanup();
});

export function onCleanup(fn: () => unknown) { cleanups.push(fn); }

/** Resolves once the condition holds. */
export const until = (condition: () => unknown) => vi.waitFor(() => {
    if (!condition()) throw new Error(`still waiting for ${condition}`);
}, { timeout: 5000, interval: 2 });

/** Serves an instance on a free port. */
export async function serve(ephaptic: Ephaptic, opts?: AttachOptions): Promise<string> {
    const server = ephaptic.listen(0, opts) as any;
    onCleanup(() => { server.closeAllConnections(); server.close(); });
    await once(server, 'listening');
    return `ws://127.0.0.1:${server.address().port}`;
}

type Frame = Record<string, any>;

/** A client which speaks raw frames. */
export class Peer {
    frames: Frame[] = [];
    private lastId = 0;

    constructor(readonly ws: WebSocket) {
        ws.on('message', data => { this.frames.push(decode(data as Buffer) as Frame); });
        ws.on('error', () => {});
    }

    send(frame: unknown) { this.ws.send(encode(frame)); }

    start(name: unknown, args?: unknown, kwargs?: unknown): number {
        const id = ++this.lastId;
        this.send({ type: 'rpc', id, name, args, kwargs });
        return id;
    }

    /** Every frame belonging to a call, without its id. */
    replies(id: number): Frame[] {
        return this.frames.filter(f => f.id === id).map(({ id: _, ...rest }) => rest);
    }

    async call(name: unknown, args: unknown = [], kwargs?: unknown): Promise<Frame> {
        const id = this.start(name, args, kwargs);
        await until(() => this.replies(id).length);
        return this.replies(id)[0];
    }

    async stream(name: string, args: unknown[] = []): Promise<Frame[]> {
        const id = this.start(name, args);
        await until(() => this.replies(id).some(f => 'done' in f || 'error' in f));
        return this.replies(id);
    }

    get events() { return this.frames.filter(f => f.type === 'event'); }

    async hangUp() {
        if (this.ws.readyState === WebSocket.CLOSED) return;
        this.ws.terminate();
        await once(this.ws, 'close');
    }
}

export async function connectTo(url: string, init: unknown = { type: 'init' }, headers = {}): Promise<Peer> {
    const ws = new WebSocket(url, { headers });
    const peer = new Peer(ws);
    onCleanup(() => peer.hangUp());
    await once(ws, 'open');
    if (init) peer.send(init);
    return peer;
}

/** Serves the instance and connects to it. */
export async function open(ephaptic: Ephaptic, auth?: unknown, headers = {}): Promise<Peer> {
    return connectTo(`${await serve(ephaptic)}/_ephaptic`, auth === undefined ? { type: 'init' } : { type: 'init', auth }, headers);
}
