// @vitest-environment node
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { connect, EphapticClientBase } from '../';
import { FakeSocket, settle } from './fake-socket';

beforeEach(() => { FakeSocket.all = []; vi.stubGlobal('WebSocket', FakeSocket); });
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it('connects lazily outside of a browser', async () => {
    const client = connect({ url: 'ws://server/_ephaptic' }) as any;
    expect(FakeSocket.all).toHaveLength(0);
    const call = client.echo('x');
    FakeSocket.last.open();
    await settle();
    expect(FakeSocket.last.sent).toEqual([{ type: 'init' }, { type: 'rpc', id: 1, name: 'echo', args: ['x'] }]);
    FakeSocket.last.receive({ id: 1, result: 'x' });
    expect(await call).toBe('x');
    client.disconnect();
    expect(client.state).toBe('closed');
});

it('needs an address outside of a browser', async () => {
    const client = new EphapticClientBase({ url: '/relative' });
    const disconnected = vi.fn();
    client.addEventListener('disconnected', disconnected);
    for (let i = 0; i < 2; i++) await expect(client.call('echo')).rejects.toMatchObject({ code: 'CONNECT_FAILED', message: expect.stringContaining('No server address given') });
    expect(disconnected).toHaveBeenCalledTimes(1);
    expect(client.state).toBe('disconnected');

    client.options!.url = 'ws://server'; // connecting again starts over
    client.connect();
    expect([client.state, FakeSocket.last.url]).toEqual(['connecting', 'ws://server']);
    client.disconnect();
});

it('cannot reach Electron outside of a renderer', async () => {
    await expect(new EphapticClientBase({ transport: 'electron' }).call('x')).rejects.toMatchObject({ code: 'TRANSPORT_UNAVAILABLE' });
});
