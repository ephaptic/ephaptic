"""FastAPI dependencies on a Router. Whatever protects a route over HTTP has to protect it over RPC as well."""

import functools
import threading
import typing
from typing import Annotated

import pydantic
import pytest
from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, FastAPI, Header, HTTPException, Path, Query, Request, Security
from fastapi.security import SecurityScopes
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection

import msgpack

from ephaptic import Ephaptic, Router, active_user

from support import open_connection

HTTP_ONLY = {'error': {
    'code': 'HTTP_ONLY', 'message': 'This function depends on an HTTP request, so it cannot be called over RPC.', 'data': None,
}}


def new_app(**options):
    app = FastAPI(**options)
    eph = Ephaptic.from_app(app)
    eph.identity_loader(lambda auth: auth)
    eph.http_identity_loader(lambda request: request.headers.get('X-User'))
    return app, eph


async def call(eph, name, *args, auth=None, **kwargs):
    async with open_connection(eph, auth=auth) as peer:
        return await peer.call(name, *args, **kwargs)


def admin_only():
    if active_user() != 'admin': raise HTTPException(403, 'admins only')

GUARD = [Depends(admin_only)]


def on_the_route():
    app, eph = new_app()
    router = Router(eph)
    router.get('/data', dependencies=GUARD)(data)
    eph.include(router)
    return app, eph

def on_the_router():
    app, eph = new_app()
    router = Router(eph, dependencies=GUARD)
    router.get('/data')(data)
    eph.include(router)
    return app, eph

def on_include():
    app, eph = new_app()
    router = Router(eph)
    router.get('/data')(data)
    eph.include(router, dependencies=GUARD)
    return app, eph

def on_the_app():
    app, eph = new_app(dependencies=GUARD)
    router = Router(eph)
    router.get('/data')(data)
    eph.include(router)
    return app, eph

def on_a_parent_router():
    app, eph = new_app()
    router, parent = Router(eph), APIRouter(dependencies=GUARD)
    router.get('/data')(data)
    parent.include_router(router)
    app.include_router(parent)
    return app, eph

def on_an_inner_include():
    app, eph = new_app()
    router, parent = Router(eph), APIRouter()
    router.get('/data')(data)
    parent.include_router(router, dependencies=GUARD)
    app.include_router(parent)
    return app, eph

def on_a_decoupled_router():
    app, eph = new_app()
    router = Router(dependencies=GUARD)
    router.get('/data')(data)
    eph.include(router)
    return app, eph

def data(): return 'secret'


@pytest.mark.parametrize('setup', [
    on_the_route, on_the_router, on_include, on_the_app, on_a_parent_router, on_an_inner_include, on_a_decoupled_router,
])
async def test_a_guard_protects_rpc_wherever_it_is_declared(setup):
    app, eph = setup()
    client = TestClient(app)
    assert client.get('/data').status_code == 403
    assert client.get('/data', headers={'X-User': 'admin'}).json() == 'secret'

    assert (await call(eph, 'data', auth='bob'))['error']['code'] == 'HTTP_403'
    assert await call(eph, 'data', auth='admin') == {'result': 'secret'}


async def test_a_route_which_was_never_included_is_still_guarded():
    app, eph = new_app()
    router = Router(eph, dependencies=GUARD)
    router.get('/data')(data)
    assert (await call(eph, 'data'))['error']['code'] == 'HTTP_403'

    alone = Ephaptic() # not attached to an app at all
    router = Router(alone, dependencies=GUARD)
    router.get('/data')(data)
    assert (await call(alone, 'data'))['error']['code'] == 'HTTP_403'


async def test_a_guard_also_protects_streams():
    app, eph = new_app()
    router = Router(eph, dependencies=GUARD)
    @router.get('/numbers')
    def numbers() -> typing.Iterator[int]: yield 1
    eph.include(router)

    async with open_connection(eph, auth='bob') as peer:
        frames = await peer.stream('numbers')
    assert not any('chunk' in frame for frame in frames)
    assert frames[-1]['error']['code'] == 'HTTP_403'


@pytest.fixture
def eph():
    return new_app()[1]


@pytest.fixture
def router(eph):
    return eph.router()


async def test_injected_parameters_come_from_the_dependency_and_never_from_the_caller(eph, router):
    def current_user(): return active_user()

    @router.get('/classic')
    def classic(greeting: str, user=Depends(current_user)): return [greeting, user]

    @router.get('/annotated')
    def annotated(user: Annotated[str, Depends(current_user)], greeting: str): return [greeting, user]
    eph.include(router)

    for name in ('classic', 'annotated'):
        assert await call(eph, name, 'hi', auth='bob') == {'result': ['hi', 'bob']} # positions don't count it either
        assert (await call(eph, name, 'hi', 'admin', auth='bob'))['error']['code'] == 'VALIDATION_ERROR'
        assert (await call(eph, name, 'hi', user='admin', auth='bob'))['error']['code'] == 'VALIDATION_ERROR'


async def test_every_kind_of_dependency(eph, router):
    log = []

    class Paging:
        def __init__(self, size: int = 10): self.size = size

    class Callable:
        def __call__(self): return 'instance'

    class AsyncStream:
        async def __call__(self): yield 'async instance'

    async def coroutine(): return threading.get_ident()
    def function(): return threading.get_ident()

    async def async_resource():
        log.append('open async')
        try: yield 'async'
        finally: log.append('close async')

    def sync_resource(outer=Depends(async_resource)):
        log.append('open sync')
        yield f'{outer} > sync'
        log.append('close sync')

    @router.get('/all')
    async def everything(
        inferred: Annotated[Paging, Depends()], explicit=Depends(Paging), instance=Depends(Callable()), stream=Depends(AsyncStream()),
        partial=Depends(functools.partial(lambda value: value, value='partial')),
        on_loop=Depends(coroutine), in_thread=Depends(function), resource=Depends(sync_resource),
    ):
        log.append('call')
        here = threading.get_ident()
        return [inferred.size, explicit.size, instance, stream, partial, on_loop == here, in_thread == here, resource]
    eph.include(router)

    assert await call(eph, 'everything') == {'result': [10, 10, 'instance', 'async instance', 'partial', True, False, 'async > sync']}
    assert log == ['open async', 'open sync', 'call', 'close sync', 'close async']


async def test_a_dependency_runs_once_per_call_unless_told_otherwise(eph, router):
    runs = []
    def cached(): runs.append('cached')
    def fresh(): runs.append('fresh')
    def nested(a=Depends(cached), b=Depends(fresh, use_cache=False)): ...

    @router.get('/f', dependencies=[Depends(cached), Depends(fresh, use_cache=False)])
    def f(n=Depends(nested)): ...
    eph.include(router)
    await call(eph, 'f')
    assert sorted(runs) == ['cached', 'fresh', 'fresh']


async def test_overrides_apply_to_rpc_too():
    app, eph = on_the_route()
    app.dependency_overrides[admin_only] = lambda: None
    assert await call(eph, 'data') == {'result': 'secret'}


async def test_a_dependency_sees_the_arguments_it_shares_with_the_route(eph, router):
    def owner(item_id: int, limit: Annotated[int, Query()] = 5, note: str = Query('none'), tags: list = Query(default_factory=list)):
        if item_id != 1: raise HTTPException(404)
        return [item_id, limit, note, tags]

    @router.get('/items/{item_id}')
    def item(item_id: int, access=Depends(owner)): return access
    eph.include(router)
    assert await call(eph, 'item', 1) == {'result': [1, 5, 'none', []]}
    assert (await call(eph, 'item', 2))['error']['code'] == 'HTTP_404'


def needs_request(request: Request): ...
def needs_background(tasks: BackgroundTasks): ...
def needs_scopes(scopes: SecurityScopes): ...
def needs_query(q: str): ...
def needs_path(org_id: Annotated[int, Path()]): ...
def needs_header(x_key: str = Header()): ...
def needs_cookie(session: Annotated[str, Cookie()]): ...
def needs_nested(inner=Depends(needs_request)): ...


@pytest.mark.parametrize('dependency', [
    needs_request, needs_background, needs_scopes, needs_query, needs_path, needs_header, needs_cookie, needs_nested,
])
async def test_a_dependency_which_cannot_run_over_rpc_refuses_the_call(eph, router, dependency):
    ran = []
    router.get('/orgs/{org_id}/f', name='f', dependencies=[Security(dependency)])(lambda: ran.append(1))
    assert await call(eph, 'f') == HTTP_ONLY
    assert ran == []


async def test_an_rpc_argument_is_not_a_header(eph, router):
    def verify(x_key: str = Header()): ...
    @router.get('/f', dependencies=[Depends(verify)])
    def f(x_key: str): return 'ran'
    assert await call(eph, 'f', 'made up') == HTTP_ONLY


async def test_a_route_which_takes_the_request_itself_is_http_only(eph, router):
    router.get('/raw', name='raw')(needs_request)
    assert await call(eph, 'raw') == HTTP_ONLY
    assert (await call(eph, 'raw', 'fake'))['error']['code'] == 'VALIDATION_ERROR'


def test_the_connection_itself_is_available():
    app, eph = new_app()
    router = eph.router()
    def language(connection: HTTPConnection): return connection.headers['Accept-Language']
    router.get('/greet', name='greet')(lambda lang=Depends(language): lang)
    eph.include(router)

    with TestClient(app).websocket_connect('/_ephaptic', headers={'Accept-Language': 'tlh'}) as ws:
        ws.send_bytes(msgpack.dumps({'type': 'rpc', 'id': 1, 'name': 'greet'}))
        assert msgpack.loads(ws.receive_bytes()) == {'id': 1, 'result': 'tlh'}


async def test_the_connection_is_not_available_to_other_transports(eph, router):
    def language(connection: HTTPConnection): ...
    router.get('/greet', name='greet', dependencies=[Depends(language)])(lambda: 'hi')
    assert await call(eph, 'greet') == HTTP_ONLY


async def test_a_dependency_with_unresolvable_annotations_still_runs(eph, router):
    def odd(value: 'Missing' = 3): return value
    router.get('/odd', name='odd', dependencies=[Depends(odd)])(lambda: 'ran')
    assert await call(eph, 'odd') == {'result': 'ran'}


async def test_response_options_also_apply_to_rpc(eph, router):
    class Account(pydantic.BaseModel):
        name: str = pydantic.Field(alias='userName')
        password: str
        note: typing.Optional[str] = None

    @router.get('/a', name='a', response_model_exclude={'password'}, response_model_by_alias=False, response_model_exclude_none=True)
    def account() -> Account: return Account(userName='bob', password='hunter2')
    eph.include(router)
    assert TestClient(eph._app).get('/a').json() == {'name': 'bob'}
    assert await call(eph, 'a') == {'result': {'name': 'bob'}}


def test_injected_parameters_are_not_part_of_the_schema(eph, router):
    @router.get('/f')
    def f(a: int, request: Request, user=Depends(admin_only)): ...
    assert list(eph._exposed_functions.options('f')['sig'].parameters) == ['a']
