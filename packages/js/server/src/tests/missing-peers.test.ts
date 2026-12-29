import { expect, it, vi } from 'vitest';

vi.mock('node:module', () => ({
    createRequire: () => () => { throw new Error('Cannot find module'); },
}));

import { Ephaptic } from '../index.js';

it('names the optional package which has to be installed', () => {
    const ephaptic = new Ephaptic();
    expect(() => ephaptic.attach({})).toThrow("The 'ws' package is required");
    expect(() => ephaptic.router().express()).toThrow("The 'express' package is required");
});
