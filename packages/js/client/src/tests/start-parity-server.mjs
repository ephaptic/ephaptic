import { execFileSync, spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

export async function startServer(t, target) {
    let dir, child, closed;
    t.after(async () => {
        if (child) {
            child.kill();
            const force = setTimeout(() => child.kill('SIGKILL'), 5_000);
            await closed;
            clearTimeout(force);
        }
        if (dir) rmSync(dir, { recursive: true, force: true });
    });

    let command = process.execPath;
    let args = ['src/tests/parity-server.mjs'];
    let cwd = new URL('../../../server/', import.meta.url);
    if (target === 'go') {
        // Own the listening process directly so test teardown can always stop it.
        cwd = new URL('../../../../go/', import.meta.url);
        dir = mkdtempSync(join(tmpdir(), 'ephaptic-go-'));
        command = join(dir, 'parity-server');
        args = [];
        execFileSync('go', ['build', '-buildvcs=false', '-o', command, './cmd/parity-server'], { cwd, timeout: 180_000 });
    }

    child = spawn(command, args, {
        cwd, env: { PARITY_PORT: '0', GOMAXPROCS: '2' }, stdio: ['ignore', 'pipe', 'pipe'],
    });
    closed = new Promise(resolve => child.once('close', resolve));
    // Keep draining both pipes after READY, including expected handler error logs.
    let diagnostics = '';
    child.stderr.setEncoding('utf8').on('data', text => {
        diagnostics = (diagnostics + text).slice(-4096);
    });
    const lines = createInterface({ input: child.stdout });
    let timer;
    return new Promise((resolve, reject) => {
        timer = setTimeout(() => reject(new Error(`${target} startup timed out: ${diagnostics}`)), 10_000);
        child.once('error', reject);
        closed.then(code => reject(new Error(`${target} exited (${code}) before READY: ${diagnostics}`)));
        lines.on('line', line => {
            const match = /^READY (\d{1,5})$/.exec(line);
            if (match && +match[1] > 0 && +match[1] <= 65535) {
                resolve(`ws://127.0.0.1:${match[1]}/_ephaptic`);
            }
        });
    }).finally(() => clearTimeout(timer));
}
