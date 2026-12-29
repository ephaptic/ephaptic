"""Python client against the TS (default), Go, or both parity servers."""

import asyncio
import os
import re
import shutil
import subprocess
from collections import deque
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Thread

import pytest

from ephaptic import connect
from ephaptic.errors import EphapticError

REPO = Path(__file__).resolve().parents[3]
TS_DIR = REPO / 'packages' / 'js' / 'server'
GO_DIR = REPO / 'packages' / 'go'
TARGET = os.environ.get('EPHAPTIC_PARITY_SERVER', 'ts')
if TARGET not in ('ts', 'go', 'both'):
    raise pytest.UsageError('EPHAPTIC_PARITY_SERVER must be ts, go, or both')


@contextmanager
def _running_server(command, cwd, timeout=10):
    # Drain both streams throughout the run, keeping only a bounded diagnostic tail.
    output = deque(maxlen=8)
    started = Event()
    port = None

    def drain():
        nonlocal port
        for line in iter(lambda: proc.stdout.readline(1024), b''):
            output.append(line)
            match = re.fullmatch(rb'READY ([0-9]{1,5})\r?\n', line)
            if match and port is None:
                port = int(match[1])
                started.set()
        started.set()  # EOF before readiness

    with subprocess.Popen(
        command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={**os.environ, 'PARITY_PORT': '0'},
    ) as proc:
        reader = Thread(target=drain, daemon=True)
        reader.start()
        try:
            ready = started.wait(timeout)
            if ready and port and port <= 65535 and proc.poll() is None:
                yield f'ws://127.0.0.1:{port}/_ephaptic'
                return
        finally:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    proc.kill()
                proc.wait()
            reader.join()

    reason = 'did not start' if ready else 'timed out starting'
    diagnostics = b''.join(output).decode(errors='replace')
    pytest.fail(f'{command[0]} {reason} (exit {proc.returncode}): {diagnostics}')


@pytest.fixture(scope='module', params=['ts', 'go'] if TARGET == 'both' else [TARGET])
def parity_server(request, tmp_path_factory):
    if request.param == 'ts':
        harness = TS_DIR / 'src' / 'tests' / 'parity-server.mjs'
        if not shutil.which('node'):
            pytest.skip('node is not installed')
        if not (TS_DIR / 'dist' / 'index.js').exists():
            pytest.skip("run 'npm run build' in packages/js/server first")
        if not harness.exists():
            pytest.skip('parity harness is absent')
        command = ['node', str(harness)]
        cwd = TS_DIR
    else:
        if not shutil.which('go'):
            pytest.fail('Go is required for the Go parity server')
        # Run the binary directly so teardown owns the listening process.
        binary = tmp_path_factory.mktemp('go') / 'parity-server'
        subprocess.run(
            ['go', 'build', '-buildvcs=false', '-o', binary, './cmd/parity-server'],
            cwd=GO_DIR, check=True, timeout=180,
        )
        command = [str(binary)]
        cwd = GO_DIR

    with _running_server(command, cwd) as url:
        yield url


@pytest.fixture
async def client(parity_server):
    c = await connect(parity_server, auth={'token': 'user-1'})
    try:
        yield c
    finally:
        await c.disconnect()


async def test_scalar_and_container_results_cross(client):
    assert await client.add(2, 3) == 5
    assert await client.echo('hi') == 'hi'
    assert await client.echo({'a': [1, 2], 'b': None}) == {'a': [1, 2], 'b': None}


async def test_a_null_result_is_a_value_not_an_error(client):
    assert await client.returns_null() is None


async def test_identity_crosses_the_init_frame(client):
    assert await client.whoami() == 'user-1'


async def test_named_values_are_applied_by_name(client):
    # these kwargs should be parsed correctly and put first before second
    assert await client.named(second='B', first='A') == 'A|B'


async def test_a_typed_error_crosses_with_its_code_and_data(client):
    with pytest.raises(EphapticError) as excinfo:
        await client.boom()
    assert excinfo.value.code == 'INSUFFICIENT_FUNDS'
    assert excinfo.value.data == {'available': 3}


async def test_an_untyped_error_crosses_masked(client):
    with pytest.raises(EphapticError) as excinfo:
        await client.kaboom()
    assert excinfo.value.code == 'INTERNAL'
    assert 'sk-proj' not in excinfo.value.message


async def test_requires_login_admits_an_authenticated_caller(client):
    assert await client.secret() == 'sk-proj-1234'


async def test_requires_login_refuses_an_anonymous_caller(parity_server):
    anon = await connect(parity_server)
    try:
        with pytest.raises(EphapticError) as excinfo:
            await anon.secret()
        assert excinfo.value.code == 'UNAUTHORIZED'
    finally:
        await anon.disconnect()


async def test_a_stream_yields_every_chunk_in_order(client):
    assert [v async for v in await client.countdown(4)] == [4, 3, 2, 1]


async def test_a_falsy_chunk_is_not_treated_as_completion(client):
    assert [v async for v in await client.falsy_stream()] == [0, None, 1]


async def test_a_mid_stream_error_reaches_the_consumer(client):
    received = []
    with pytest.raises(EphapticError) as excinfo:
        async for value in await client.badstream():
            received.append(value)
    assert excinfo.value.code == 'INSUFFICIENT_FUNDS'
    assert received == [1]


async def test_an_event_crosses_with_its_payload(client):
    seen = asyncio.get_running_loop().create_future()

    def record(**kwargs):
        if not seen.done():
            seen.set_result(kwargs)

    client.on('pong', record)
    assert await client.ping() == 'sent'
    assert await asyncio.wait_for(seen, timeout=10) == {'ok': True}


async def test_many_parallel_calls_share_one_connection(client):
    # Well above the Go server's limit of 64 handlers at once.
    results = await asyncio.gather(*(client.echo(i) for i in range(300)))
    assert results == list(range(300))


async def test_an_unknown_function_is_named(client):
    with pytest.raises(EphapticError) as excinfo:
        await client.no_such_method()
    assert excinfo.value.code == 'NOT_FOUND'
    assert excinfo.value.message == "Function 'no_such_method' not found."


@pytest.mark.parametrize('token', [{}, [], {'id': 1}])
async def test_an_unsupported_identity_is_anonymous(parity_server, token):
    c = await connect(parity_server, auth={'token': token})
    try:
        assert await c.whoami() is None
        with pytest.raises(EphapticError) as excinfo:
            await c.secret()
        assert excinfo.value.code == 'UNAUTHORIZED'
    finally:
        await c.disconnect()
