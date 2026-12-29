import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Ephaptic, ServiceError } from '../index.js';

const electron = vi.hoisted(() => ({
    handlers: new Map<string, (event: unknown, ...args: any[]) => any>(),
    world: {} as Record<string, any>,
}));

vi.mock('electron', () => ({
    ipcMain: { handle: (channel: string, fn: any) => { electron.handlers.set(channel, fn); } },
    ipcRenderer: { invoke: async (channel: string, ...args: any[]) => electron.handlers.get(channel)!({}, ...args) },
    contextBridge: { exposeInMainWorld: (name: string, api: any) => { electron.world[name] = api; } },
}));

import { exposeIPC } from '../adapters/electron.js';
import { exposeEphaptic } from '../adapters/preload.js';

beforeEach(() => { vi.spyOn(console, 'error').mockImplementation(() => {}); exposeEphaptic(); });
afterEach(() => { vi.restoreAllMocks(); });

it('invokes handlers from the renderer', async () => {
    const routes = { add: (a: number, b: number) => a + b };
    expect(exposeIPC(routes)).toBe(routes);
    expect(await electron.world.__ephaptic.invoke('add', 1, 2)).toBe(3);
});

// This is what the main process throws. Electron's own serialisation is not part of this test.
it('resolves errors like the WebSocket server does', async () => {
    const ephaptic = new Ephaptic({ debug: false }).exceptionHandler(RangeError, () => ({ code: 'RANGE', message: 'out of range', data: 1 }));
    exposeIPC({
        typed: () => { throw new ServiceError('m', { code: 'TYPED', data: 5 }); },
        async handled() { throw new RangeError(); },
        untyped: () => { throw new Error('hunter2'); },
    }, ephaptic);
    const invoke = electron.world.__ephaptic.invoke;
    await expect(invoke('typed')).rejects.toMatchObject({ code: 'TYPED', message: 'm', data: 5 });
    await expect(invoke('handled')).rejects.toMatchObject({ code: 'RANGE', message: 'out of range', data: 1 });
    await expect(invoke('untyped')).rejects.toMatchObject({ code: 'INTERNAL', message: 'Internal server error.', data: null });
});
