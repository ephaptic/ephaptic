import pytest

from ephaptic import ephaptic as server_module


@pytest.fixture(autouse=True)
def isolated_globals():
    """The top-level decorators and the in-memory rate limiter write to module globals. Put them back after each test."""
    registries = [
        server_module._EXPOSED_FUNCTIONS,
        server_module._EXPOSED_EVENTS,
        server_module._EXCEPTION_HANDLERS,
        server_module._ERRORS,
        server_module._LOCAL_RATELIMIT_CACHE,
    ]
    names = ['_IDENTITY_LOADER', '_HTTP_IDENTITY_LOADER', '_LAST_CACHE_CLEANUP']

    contents = [dict(registry) for registry in registries]
    values = {name: getattr(server_module, name) for name in names}
    yield
    for registry, content in zip(registries, contents):
        registry.clear()
        registry.update(content)
    for name, value in values.items():
        setattr(server_module, name, value)


@pytest.fixture
def redis_broker(monkeypatch):
    """Replaces Redis with an in-memory broker shared by every instance created with a `redis_url`."""
    from support import FakeBroker

    broker = FakeBroker()
    monkeypatch.setattr(server_module.redis, 'from_url', broker.connect)
    return broker


@pytest.fixture
def clock(monkeypatch):
    """A clock for the rate limiter which only moves when it is told to."""
    from support import FakeClock

    fake = FakeClock()
    monkeypatch.setattr(server_module, 'time', fake)
    monkeypatch.setattr(server_module, '_LAST_CACHE_CLEANUP', fake.now)
    return fake
