import { encode, decode } from '@msgpack/msgpack';
import { it, vi } from 'vitest';

/** The test describes the right behaviour, and production code doesn't do that yet. Fails as soon as it does. */
export const knownBug: (name: string, fn: () => unknown) => void = it.fails;

/** A WebSocket whose other end is the test. */
export class FakeSocket extends EventTarget {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;

    static all: FakeSocket[] = [];
    static get last() { return FakeSocket.all[FakeSocket.all.length - 1]; }

    readyState = FakeSocket.CONNECTING;
    binaryType = 'blob';
    onopen: any = null;
    onmessage: any = null;
    onclose: any = null;
    onerror: any = null;
    sent: any[] = [];
    failSending = false;
    close = vi.fn(() => { this.readyState = FakeSocket.CLOSING; });

    constructor(readonly url: string) {
        super();
        if (url.includes('invalid')) throw new SyntaxError('invalid url');
        FakeSocket.all.push(this);
    }

    send(data: Uint8Array) {
        if (this.failSending) throw new Error('InvalidStateError');
        this.sent.push(decode(data));
    }

    private fire(type: string, event: Event = new Event(type)) {
        this.dispatchEvent(event);
        (this as any)[`on${type}`]?.(event);
    }

    open() { this.readyState = FakeSocket.OPEN; this.fire('open'); }

    drop() { this.readyState = FakeSocket.CLOSED; this.fire('close'); }

    receiveRaw(data: Uint8Array) { this.onmessage?.({ data: data.slice().buffer }); }

    receive(frame: unknown) { this.receiveRaw(encode(frame)); }

    get calls() { return this.sent.filter(frame => frame.type === 'rpc'); }
}

/** Lets everything which is waiting for a promise continue. */
export async function settle() {
    for (let i = 0; i < 20; i++) await Promise.resolve();
}
