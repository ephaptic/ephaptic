import asyncio
import collections.abc
import datetime
import decimal
import enum
import logging
import sys
import threading
import types
import typing
import uuid

import msgpack
import pydantic
import pytest
import websockets
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, Response

import ephaptic as package
from ephaptic import Ephaptic, ServiceError, active_user, connect, is_http, is_rpc
from ephaptic.ephaptic import CHANNEL_NAME, ConnectionManager
from ephaptic.errors import EphapticError

from support import FakeTransport, open_connection, settle, soon, until

INTERNAL = {'code': 'INTERNAL', 'message': 'Internal server error.', 'data': None}


@pytest.fixture
def eph():
    instance = Ephaptic()
    instance.identity_loader(lambda auth: auth)
    return instance


class Item(pydantic.BaseModel):
    name: str
    count: int = 1


# --- Connections and identity -------------------------------------------------

async def test_the_identity_from_the_init_frame_is_visible_to_the_handler(eph):
    @eph.expose
    async def whoami(): return [active_user(), is_rpc(), is_http()]

    async with open_connection(eph, auth='alice') as peer:
        assert await peer.call('whoami') == {'result': ['alice', True, False]}
        assert eph.manager.active == {'s:alice': {peer.transport}}
        await peer.hang_up()

    assert eph.manager.active == {}


async def test_an_async_identity_loader_is_awaited(eph):
    @eph.identity_loader
    async def load(auth): return auth['token']

    eph.expose_all({'whoami': lambda: active_user()})
    async with open_connection(eph, auth={'token': 5}) as peer:
        assert await peer.call('whoami') == {'result': 5}


async def test_without_a_loader_a_connection_is_anonymous():
    eph = Ephaptic()
    eph.expose_all({'whoami': lambda: active_user()})
    async with open_connection(eph, auth='alice') as peer:
        assert await peer.call('whoami') == {'result': None}
        assert eph.manager.active == {}


async def test_a_connection_without_an_init_frame_is_anonymous_and_its_first_call_is_served(eph):
    eph.expose_all({'whoami': lambda: active_user()})
    async with open_connection(eph, init=False) as peer:
        assert await peer.call('whoami') == {'result': None}
        assert eph.manager.active == {}


async def test_a_second_init_frame_cannot_change_the_identity(eph):
    eph.expose_all({'whoami': lambda: active_user()})
    async with open_connection(eph, auth='alice') as peer:
        peer.transport.feed({'type': 'init', 'auth': 'admin'})
        assert await peer.call('whoami') == {'result': 'alice'}
        assert list(eph.manager.active) == ['s:alice']


@pytest.mark.parametrize('identity', [object(), {'id': 1}, ('org', 5)])
async def test_an_identity_which_cannot_be_a_key_leaves_the_connection_anonymous(eph, identity, caplog):
    eph.identity_loader(lambda auth: identity)
    eph.expose_all({'whoami': lambda: active_user()})
    eph.expose(name='secret', requires_login=True)(lambda: 'secret')

    async with open_connection(eph, auth='x') as peer:
        assert await peer.call('whoami') == {'result': None}
        assert (await peer.call('secret'))['error']['code'] == 'UNAUTHORIZED'
        assert eph.manager.active == {}
    assert 'cannot be used as a registry key' in caplog.text


async def test_a_loader_which_raises_leaves_the_connection_anonymous(eph, caplog):
    @eph.identity_loader
    def load(auth): raise ValueError('bad token')

    eph.expose_all({'whoami': lambda: active_user()})
    async with open_connection(eph, auth='x') as peer:
        assert await peer.call('whoami') == {'result': None}
        assert eph.manager.active == {}
    assert 'The identity loader raised' in caplog.text


@pytest.mark.parametrize('identity', [0, '', False])
async def test_a_falsy_identity_still_counts_as_logged_in(eph, identity):
    eph.expose(name='secret', requires_login=True)(lambda: active_user())
    async with open_connection(eph, auth=identity) as peer:
        assert await peer.call('secret') == {'result': identity}


async def test_simultaneous_calls_never_see_each_others_identity(eph):
    inside, release = [], asyncio.Event()

    @eph.expose
    async def whoami():
        before = active_user()
        inside.append(before)
        await release.wait()
        return [before, active_user()]

    async with open_connection(eph, auth='alice') as alice, open_connection(eph, auth='bob') as bob, open_connection(eph) as anon:
        replies = [asyncio.create_task(peer.call('whoami')) for peer in (alice, bob, anon)]
        await until(lambda: len(inside) == 3)
        release.set()
        assert await asyncio.gather(*replies) == [
            {'result': ['alice', 'alice']}, {'result': ['bob', 'bob']}, {'result': [None, None]},
        ]


async def test_the_invocation_context_does_not_outlive_the_call(eph):
    eph.expose_all({'whoami': lambda: active_user()})
    transport = FakeTransport()
    await eph._handle_rpc(transport, {'type': 'rpc', 'id': 1, 'name': 'whoami'}, 'alice')
    assert transport.sent == [{'id': 1, 'result': 'alice'}]
    assert active_user() is None and not is_rpc()


async def test_hanging_up_cancels_calls_in_flight(eph):
    started, cancelled = asyncio.Event(), asyncio.Event()

    @eph.expose
    async def slow():
        started.set()
        try: await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with open_connection(eph, auth='alice') as peer:
        peer.start('slow')
        await soon(started.wait())
        await peer.hang_up()
        await soon(cancelled.wait())
        assert peer.transport.sent == []
    assert eph.manager.active == {}


async def test_an_unexpected_transport_failure_is_logged_and_cleaned_up(eph, caplog):
    async with open_connection(eph, auth='alice') as peer:
        await until(lambda: eph.manager.active)
        peer.transport.feed_raw(OSError('cable was unplugged'))
        await soon(peer.task)
    assert eph.manager.active == {}
    assert 'An ephaptic connection failed' in caplog.text


async def test_frames_of_an_unknown_type_are_ignored(eph):
    eph.expose_all({'ping': lambda: 'pong'})
    async with open_connection(eph) as peer:
        peer.transport.feed({'type': 'from-the-future', 'id': 99, 'name': 'ping'})
        assert await peer.call('ping') == {'result': 'pong'}
        assert len(peer.transport.sent) == 1


@pytest.mark.parametrize('raw', [b'\xc1', msgpack.dumps([1, 2])])
async def test_a_malformed_frame_does_not_end_the_connection(eph, raw):
    eph.expose_all({'ping': lambda: 'pong'})
    async with open_connection(eph) as peer:
        assert await peer.call('ping') == {'result': 'pong'}
        peer.transport.feed_raw(raw)
        peer.start('ping')
        await asyncio.wait({peer.task}, timeout=0.05)
        assert not peer.task.done()


# --- Calls --------------------------------------------------------------------

async def test_an_unknown_function(eph):
    async with open_connection(eph) as peer:
        assert await peer.call('nope') == {
            'error': {'code': 'NOT_FOUND', 'message': "Function 'nope' not found.", 'data': None},
        }


async def test_requires_login_refuses_an_anonymous_caller_without_running_the_function(eph):
    ran = []
    eph.expose(name='secret', requires_login=True)(lambda: ran.append(1))
    async with open_connection(eph) as peer:
        assert await peer.call('secret') == {
            'error': {'code': 'UNAUTHORIZED', 'message': 'Unauthorized.', 'data': None},
        }
    assert ran == []


async def test_blocking_functions_run_outside_of_the_event_loop_thread(eph):
    eph.expose_all({'thread': lambda: threading.get_ident()})

    @eph.expose
    async def loop_thread(): return threading.get_ident()

    async with open_connection(eph) as peer:
        assert await peer.call('loop_thread') == {'result': threading.get_ident()}
        assert await peer.call('thread') != {'result': threading.get_ident()}


async def test_arguments_are_validated_and_converted(eph):
    @eph.expose
    def describe(item: Item, times: int = 2, untyped=None): return [type(item).__name__, item.name * times, untyped]

    async with open_connection(eph) as peer:
        assert await peer.call('describe', {'name': 'ab'}) == {'result': ['Item', 'abab', None]}
        assert await peer.call('describe', {'name': 'ab'}, untyped=[1], times='3') == {'result': ['Item', 'ababab', [1]]}

        error = (await peer.call('describe', {'count': 'many'}))['error']
        assert (error['code'], error['message']) == ('VALIDATION_ERROR', 'Input validation failed.')
        assert {(tuple(e['loc']), e['type']) for e in error['data']} == {
            (('item', 'name'), 'missing'), (('item', 'count'), 'int_parsing'),
        }


async def test_arguments_which_do_not_fit_the_signature(eph):
    eph.expose_all({'add': lambda a, b: a + b})
    async with open_connection(eph) as peer:
        missing = (await peer.call('add', 1))['error']
        assert (missing['code'], missing['data']) == ('VALIDATION_ERROR', None)
        assert "'b'" in missing['message']
        assert (await peer.call('add', 1, 2, c=3))['error']['code'] == 'VALIDATION_ERROR'


async def test_every_kind_of_parameter_is_bound(eph):
    @eph.expose
    def only_positional(a: int, /, b: int, *, c: int): return [a, b, c]

    @eph.expose
    def variadic(a: int, *rest, flag: bool = False, **options): return [a, list(rest), flag, options]

    @eph.expose
    def options_only(a: int, **options): return [a, options]

    async with open_connection(eph) as peer:
        assert await peer.call('only_positional', '1', '2', c='3') == {'result': [1, 2, 3]}
        assert await peer.call('variadic', '1', 'x', 'y', flag=True, z=0) == {'result': [1, ['x', 'y'], True, {'z': 0}]}
        assert await peer.call('variadic', 1) == {'result': [1, [], False, {}]}
        assert await peer.call('options_only', 1, z=0) == {'result': [1, {'z': 0}]}


async def test_results_are_serialised(eph):
    identifier = uuid.UUID(int=5)

    @eph.expose
    def model() -> Item: return Item(name='a')

    @eph.expose
    def nested() -> typing.List[Item]: return [Item(name='a')]

    @eph.expose
    def from_attributes() -> Item: return types.SimpleNamespace(name='b', count=3, extra=1)

    @eph.expose
    def unannotated(): return Item(name='c')

    @eph.expose(response_model=Item)
    def overridden() -> dict: return {'name': 'd', 'password': 'hunter2'}

    @eph.expose
    def scalars(): return [datetime.date(2025, 1, 2), datetime.datetime(2025, 1, 2, 3, 4), identifier, None]

    async with open_connection(eph) as peer:
        assert await peer.call('model') == {'result': {'name': 'a', 'count': 1}}
        assert await peer.call('nested') == {'result': [{'name': 'a', 'count': 1}]}
        assert await peer.call('from_attributes') == {'result': {'name': 'b', 'count': 3}}
        assert await peer.call('unannotated') == {'result': {'name': 'c', 'count': 1}}
        assert await peer.call('overridden') == {'result': {'name': 'd', 'count': 1}}
        assert await peer.call('scalars') == {'result': ['2025-01-02', '2025-01-02T03:04:00', str(identifier), None]}


@pytest.mark.parametrize('debug, message', [(False, 'Server returned an invalid type.'), (True, 'Server returned invalid type: ')])
async def test_a_result_of_the_wrong_type(eph, debug, message, capsys):
    eph.debug = debug

    @eph.expose
    def broken() -> int: return 'hunter2'

    async with open_connection(eph) as peer:
        error = (await peer.call('broken'))['error']
    assert (error['code'], error['data']) == ('RETURN_VALIDATION_ERROR', None)
    assert error['message'].startswith(message)
    assert ('hunter2' in error['message']) is debug
    assert 'ValidationError' in capsys.readouterr().err


@pytest.mark.parametrize('value', [object(), [iter([1])]])
async def test_a_result_which_cannot_be_encoded_is_reported(eph, value):
    eph.expose_all({'broken': lambda: value})
    async with open_connection(eph) as peer:
        assert await peer.call('broken') == {'error': INTERNAL}


class Colour(enum.Enum):
    RED = 'red'


@pytest.mark.parametrize('annotation, value, expected', [
    (Colour, Colour.RED, 'red'),
    (datetime.time, datetime.time(1, 2), '01:02:00'),
    (datetime.timedelta, datetime.timedelta(days=1), 'P1D'),
    (typing.Set[int], {1}, [1]),
    (decimal.Decimal, decimal.Decimal('1.50'), '1.50'),
    (typing.Set[bytes], {b'\xff'}, [b'\xff']),
])
async def test_results_of_every_schema_type_are_serialised(eph, annotation, value, expected):
    eph.expose(name='get', response_model=annotation)(lambda: value)
    async with open_connection(eph) as peer:
        assert await peer.call('get') == {'result': expected}


async def test_aliased_fields_are_sent_the_way_the_schema_describes_them(eph):
    class User(pydantic.BaseModel):
        first_name: str = pydantic.Field(alias='firstName')

    @eph.expose
    def user() -> User: return User(firstName='Ada')

    async with open_connection(eph) as peer:
        assert await peer.call('user') == {'result': {'firstName': 'Ada'}}


async def test_a_none_default_can_be_left_out(eph):
    @eph.expose
    def page(size: int = None): return size

    async with open_connection(eph) as peer:
        assert await peer.call('page') == {'result': None}


async def test_a_parameter_may_start_with_an_underscore(eph):
    @eph.expose
    def ignore(_unused: int): return 'ok'

    async with open_connection(eph) as peer:
        assert await peer.call('ignore', 1) == {'result': 'ok'}


async def test_a_function_exposed_twice_keeps_both_sets_of_options(eph):
    def report(): return 'numbers'

    eph.expose(name='private_report', requires_login=True)(report)
    eph.expose(name='public_report', requires_login=False)(report)

    async with open_connection(eph) as peer:
        assert await peer.call('public_report') == {'result': 'numbers'}
        assert 'error' in await peer.call('private_report')


async def test_a_function_can_be_assigned_to_the_registry_directly(eph):
    def report(): return 'numbers'
    eph.expose(name='private', requires_login=True)(report)
    eph._exposed_functions['private'] = lambda: 'public' # a different function, which the options weren't meant for
    async with open_connection(eph) as peer:
        assert await peer.call('private') == {'result': 'public'}


async def test_a_bound_method_can_be_exposed(eph):
    class Service:
        def ping(self): return 'pong'

    eph.expose(Service().ping)
    async with open_connection(eph) as peer:
        assert await peer.call('ping') == {'result': 'pong'}


async def test_a_second_expose_never_drops_a_login_by_accident(eph):
    def report(): return 'numbers'
    eph.expose(requires_login=True)(report)
    eph.expose(name='alias')(report) # doesn't mention the login, so it keeps it
    async with open_connection(eph) as peer:
        assert (await peer.call('alias'))['error']['code'] == 'UNAUTHORIZED'


async def test_validation_errors_name_the_parameter(eph):
    @eph.expose
    def f(_id: int, name: str = pydantic.Field(alias='fullName')): return [_id, name]
    async with open_connection(eph) as peer:
        assert (await peer.call('f', 'x', 'bob'))['error']['data'][0]['loc'] == ['_id']
        assert await peer.call('f', 1, 'bob') == {'result': [1, 'bob']}
        missing, = (await peer.call('f', 1))['error']['data']
        assert (missing['loc'], missing['input']) == (['fullName'], {'_id': 1})


async def test_constraints_and_defaults(eph):
    class Options(pydantic.BaseModel): size: int = 3

    @eph.expose
    def f(n: typing.Annotated[int, pydantic.Field(gt=0)], options: Options = {}, limit: int = pydantic.Field(5)):
        return [n, options.size, limit]
    async with open_connection(eph) as peer:
        assert (await peer.call('f', 0))['error']['data'][0]['type'] == 'greater_than'
        assert await peer.call('f', 1) == {'result': [1, 3, 5]}


async def test_renamed_events_reach_the_caller_under_their_registered_name(eph):
    renamed = eph.event(name='renamed')(type('Original', (Notification,), {}))
    @eph.expose
    async def go(): await eph.emit(renamed(message='hi'))
    async with open_connection(eph) as peer:
        await peer.call('go')
        assert [e['name'] for e in peer.events] == ['renamed']


# --- Streams --------------------------------------------------------------------

def chunks(*values):
    return [{'stream': True}, *({'chunk': v} for v in values), {'done': True}]


async def test_streams_send_every_chunk_in_order(eph):
    @eph.expose
    async def asynchronous() -> typing.AsyncGenerator[typing.Optional[int], None]:
        for value in (0, None, '2'): yield value

    @eph.expose
    def synchronous() -> typing.Generator[Item, None, None]:
        yield {'name': 'a'}
        yield Item(name='b', count=2)

    @eph.expose
    def unannotated():
        yield Item(name='c')
        yield 'd'

    @eph.expose
    def bare() -> typing.Generator:
        yield 'e'

    @eph.expose(response_model=Item)
    async def overridden():
        yield {'name': 'f', 'password': 'hunter2'}

    async with open_connection(eph) as peer:
        assert await peer.stream('asynchronous') == chunks(0, None, 2)
        assert await peer.stream('synchronous') == chunks({'name': 'a', 'count': 1}, {'name': 'b', 'count': 2})
        assert await peer.stream('unannotated') == chunks({'name': 'c', 'count': 1}, 'd')
        assert await peer.stream('bare') == chunks('e')
        assert await peer.stream('overridden') == chunks({'name': 'f', 'count': 1})


async def test_the_context_is_available_for_the_whole_stream(eph):
    @eph.expose
    async def asynchronous():
        yield active_user()
        await asyncio.sleep(0)
        yield is_rpc()

    @eph.expose
    def synchronous():
        yield active_user()
        yield threading.get_ident() != main_thread

    main_thread = threading.get_ident()
    async with open_connection(eph, auth='alice') as peer:
        assert await peer.stream('asynchronous') == chunks('alice', True)
        assert await peer.stream('synchronous') == chunks('alice', True)


async def test_a_stream_which_fails_ends_with_the_error_and_is_finalised(eph):
    closed = []

    @eph.expose
    async def raises():
        yield 1
        raise ServiceError('It broke.', code='BROKEN', data=[1])

    @eph.expose
    async def bad_chunk() -> typing.AsyncGenerator[int, None]:
        try:
            yield 1
            yield 'x'
        finally: closed.append('async')

    @eph.expose
    def bad_sync_chunk() -> typing.Generator[int, None, None]:
        try:
            yield 1
            yield 'x'
        finally: closed.append('sync')

    async with open_connection(eph) as peer:
        assert await peer.stream('raises') == [
            {'stream': True}, {'chunk': 1}, {'error': {'code': 'BROKEN', 'message': 'It broke.', 'data': [1]}},
        ]
        assert await peer.stream('bad_chunk') == [{'stream': True}, {'chunk': 1}, {'error': INTERNAL}]
        assert await peer.stream('bad_sync_chunk') == [{'stream': True}, {'chunk': 1}, {'error': INTERNAL}]
    assert closed == ['async', 'sync']


async def test_an_error_while_finalising_does_not_hide_the_original_one(eph, caplog):
    @eph.expose
    async def broken() -> typing.AsyncGenerator[int, None]:
        try: yield 'not a number'
        finally: raise RuntimeError('the cleanup broke too')

    caplog.set_level(logging.DEBUG, 'ephaptic')
    async with open_connection(eph) as peer:
        assert await peer.stream('broken') == [{'stream': True}, {'error': INTERNAL}]
    assert 'A generator raised while being finalised' in caplog.text


async def test_hanging_up_finalises_running_generators(eph):
    closed = []
    more = threading.Event()

    @eph.expose
    async def asynchronous():
        try:
            yield 1
            await asyncio.Event().wait()
        finally: closed.append('async')

    @eph.expose
    def synchronous():
        try:
            while True:
                yield 1
                more.wait()
        finally: closed.append('sync')

    async with open_connection(eph) as peer:
        for name in ('asynchronous', 'synchronous'):
            call_id = peer.start(name)
            await peer.transport.wait(lambda f: f.get('id') == call_id and 'chunk' in f)
        peer.transport.closed = True # from here on, sending fails
        more.set()
        await until(lambda: closed == ['sync'])
        await peer.hang_up()
        await until(lambda: closed == ['sync', 'async'])
        assert not any('done' in f or 'error' in f for f in peer.transport.sent)


@pytest.mark.parametrize('annotation', [typing.Iterator[int], typing.AsyncIterator[int], collections.abc.Iterator[int]])
async def test_a_generator_may_be_annotated_as_an_iterator(eph, annotation):
    eph.expose(name='numbers', hints={'return': annotation})(lambda: (n for n in (1, 2)))
    async with open_connection(eph) as peer:
        assert await peer.stream('numbers') == chunks(1, 2)


# --- Errors -------------------------------------------------------------------

def raiser(exc):
    async def fail(): raise exc
    return fail


async def error_of(eph, exc):
    eph.expose(name='fail')(raiser(exc))
    async with open_connection(eph) as peer:
        return (await peer.call('fail'))['error']


async def test_debug_mode_sends_the_traceback(eph):
    eph.debug = True
    error = await error_of(eph, ValueError('hunter2'))
    assert (error['code'], error['message']) == ('INTERNAL', 'ValueError: hunter2')
    assert 'in fail' in error['data']['traceback']


async def test_an_exception_handler_covers_subclasses_and_the_closest_one_wins(eph):
    @eph.exception_handler(Exception)
    def fallback(exc): return f'fallback: {exc}'

    @eph.exception_handler(LookupError)
    async def lookup(exc): return {'code': 'LOOKUP', 'data': [1]}

    assert await error_of(eph, KeyError('k')) == {'code': 'LOOKUP', 'message': '', 'data': [1]}
    assert await error_of(eph, ValueError('v')) == {'code': 'ERROR', 'message': 'fallback: v', 'data': None}


async def test_an_exception_handler_which_raises_falls_back_to_a_masked_error(eph, caplog):
    @eph.exception_handler(ValueError)
    def handler(exc): raise RuntimeError('oops')

    assert await error_of(eph, ValueError('hunter2')) == INTERNAL
    assert 'An ephaptic exception handler itself raised' in caplog.text


@pytest.mark.parametrize('response, expected', [
    (JSONResponse({'code': 'TEAPOT', 'message': 'short and stout', 'data': 1}, 418), {'code': 'TEAPOT', 'message': 'short and stout', 'data': 1}),
    (JSONResponse({'detail': 'gone'}, 410), {'code': 'HTTP_410', 'message': 'gone', 'data': {'detail': 'gone'}}),
    (JSONResponse({'message': 'gone'}, 410), {'code': 'HTTP_410', 'message': 'gone', 'data': {'message': 'gone'}}),
    (JSONResponse([1], 400), {'code': 'HTTP_400', 'message': 'Error', 'data': [1]}),
    (PlainTextResponse('plain', 503), {'code': 'HTTP_503', 'message': 'plain', 'data': None}),
    (Response(b'\xff\xfe', 500), {'code': 'HTTP_500', 'message': 'Error', 'data': None}),
    (types.SimpleNamespace(status_code=502, body='text'), {'code': 'HTTP_502', 'message': 'text', 'data': None}),
    (types.SimpleNamespace(status_code=504, body=None), {'code': 'HTTP_504', 'message': 'Error', 'data': None}),
])
async def test_a_handler_may_return_a_response_object(eph, response, expected):
    eph.exception_handler(ValueError)(lambda exc: response)
    assert await error_of(eph, ValueError()) == expected


async def test_the_exception_handlers_of_the_app_are_used_last():
    app = FastAPI()

    @app.exception_handler(LookupError)
    def sync_handler(request, exc): return JSONResponse({'detail': 'app'}, 404)

    @app.exception_handler(ArithmeticError)
    async def broken_handler(request, exc): return request.headers # there is no request during an RPC

    eph = Ephaptic.from_app(app)
    assert (await error_of(eph, KeyError()))['code'] == 'HTTP_404'
    assert await error_of(eph, ZeroDivisionError()) == INTERNAL
    assert await error_of(eph, ValueError()) == INTERNAL

    eph.exception_handler(LookupError)(lambda exc: 'ephaptic')
    assert (await error_of(eph, KeyError()))['message'] == 'ephaptic'


async def test_an_http_exception_keeps_its_status_and_detail(eph):
    assert await error_of(eph, HTTPException(404, 'No such item')) == {
        'code': 'HTTP_404', 'message': 'No such item', 'data': {'status_code': 404},
    }


async def test_errors_are_resolved_without_starlette_installed(eph, monkeypatch):
    monkeypatch.setitem(sys.modules, 'starlette.exceptions', None)
    assert await error_of(eph, ValueError('hunter2')) == INTERNAL


async def test_an_error_for_a_caller_who_left_is_dropped(eph):
    transport = FakeTransport()

    @eph.expose
    async def fail():
        transport.closed = True
        raise ServiceError('too late')

    await eph._handle_rpc(transport, {'type': 'rpc', 'id': 1, 'name': 'fail'}, None)
    assert transport.sent == []


# --- Rate limits ----------------------------------------------------------------

async def test_a_rate_limit_applies_per_user_and_resets_with_its_window(eph, clock):
    eph.expose(name='limited', rate_limit='2/m')(lambda: 'ok')
    clock.now = 90.0

    async with open_connection(eph, auth='alice') as alice, open_connection(eph, auth='alice') as other_tab, open_connection(eph, auth='bob') as bob:
        assert await alice.call('limited') == {'result': 'ok'}
        assert await other_tab.call('limited') == {'result': 'ok'}
        assert await alice.call('limited') == {'error': {
            'code': 'RATELIMIT',
            'message': 'Rate Limit exceeded. Try again in 30 seconds.',
            'data': {'retry_after': 30},
        }}
        assert await bob.call('limited') == {'result': 'ok'}
        clock.now = 119.9
        assert (await alice.call('limited'))['error']['data'] == {'retry_after': 1}
        clock.now = 120.0
        assert await alice.call('limited') == {'result': 'ok'}


async def test_anonymous_callers_are_limited_by_address_and_functions_are_counted_separately(eph, clock):
    eph.expose(name='one', rate_limit='1/m')(lambda: 'ok')
    eph.expose(name='two', rate_limit='1/m')(lambda: 'ok')

    async with open_connection(eph, transport=FakeTransport('1.1.1.1')) as first, open_connection(eph, transport=FakeTransport('2.2.2.2')) as second:
        assert await first.call('one') == {'result': 'ok'}
        assert (await first.call('one'))['error']['code'] == 'RATELIMIT'
        assert await first.call('two') == {'result': 'ok'}
        assert await second.call('one') == {'result': 'ok'}


async def test_expired_counters_are_evicted_from_memory(eph, clock):
    cache = package.ephaptic._LOCAL_RATELIMIT_CACHE
    cache.clear()
    await eph._check_ratelimit('minutely', (5, 60), uid='alice')
    await eph._check_ratelimit('daily', (5, 86400), uid='alice')
    assert len(cache) == 2

    clock.now += 61
    await eph._check_ratelimit('other', (5, 60), uid='alice')
    assert {key.split(':')[2] for key in cache} == {'daily', 'other'}


async def test_with_redis_the_counters_are_shared_between_servers(redis_broker, clock):
    servers = [Ephaptic.from_app(FastAPI(), redis_url='redis://fake') for _ in range(2)]
    for server in servers: server.expose(name='limited', rate_limit='1/m')(lambda: 'ok')

    async with open_connection(servers[0]) as first, open_connection(servers[1]) as second:
        assert await first.call('limited') == {'result': 'ok'}
        assert (await second.call('limited'))['error']['code'] == 'RATELIMIT'

    [(key, seconds)] = redis_broker.expiries.items()
    assert key == f'ephaptic:rl:limited:ip:10.0.0.1:{int(clock.now // 60)}'
    assert seconds == 61
    assert not package.ephaptic._LOCAL_RATELIMIT_CACHE


# --- Events ---------------------------------------------------------------------

class Notification(pydantic.BaseModel):
    message: str


def event(name, *args, **kwargs):
    return {'type': 'event', 'name': name, 'payload': {'args': list(args), 'kwargs': kwargs}}


async def test_emit_reaches_only_the_calling_connection(eph):
    @eph.expose
    async def notify(): await eph.emit(Notification(message='hi'))

    async with open_connection(eph, auth='alice') as caller, open_connection(eph, auth='alice') as other_tab:
        assert await caller.call('notify') == {'result': None}
        assert caller.events == [event('Notification', message='hi')]
        assert other_tab.events == []


async def test_emit_outside_of_a_call_is_refused(eph):
    with pytest.raises(RuntimeError, match='outside RPC context'):
        await eph.emit(Notification(message='hi'))


async def test_a_broadcast_reaches_every_connection_of_its_targets_and_nobody_else(eph):
    async with open_connection(eph, auth='alice') as alice, open_connection(eph, auth='alice') as other_tab, open_connection(eph, auth='bob') as bob, open_connection(eph, auth=1) as number, open_connection(eph) as anon:
        await until(lambda: sum(map(len, eph.manager.active.values())) == 4)
        await eph.to('alice', 1, 'offline').emit(Notification(message='hi'))
        await eph.to(['bob']).custom_event(1, key='value')
        await settle()

        for peer in (alice, other_tab, number): assert peer.transport.sent == [event('Notification', message='hi')]
        assert bob.transport.sent == [event('custom_event', 1, key='value')]
        assert anon.transport.sent == []


async def test_a_dead_connection_does_not_stop_a_broadcast(eph):
    async with open_connection(eph, auth='alice') as dead, open_connection(eph, auth='alice') as alive:
        await until(lambda: len(eph.manager.active.get('s:alice', ())) == 2)
        dead.transport.closed = True
        await eph.to('alice').ping()
        await settle()
        assert dead.events == [] and alive.events == [event('ping')]


async def test_a_renamed_event_is_sent_under_its_registered_name(eph):
    renamed = eph.event(name='renamed')(type('Original', (Notification,), {}))
    async with open_connection(eph, auth='alice') as alice:
        await until(lambda: eph.manager.active)
        await eph.to('alice').emit(renamed(message='hi'))
        await settle()
        assert [e['name'] for e in alice.events] == ['renamed']


def test_the_registry_drops_a_user_with_their_last_connection():
    manager = ConnectionManager()
    first, second = object(), object()
    manager.add('u', first)
    manager.add('u', second)
    manager.remove('u', first)
    assert manager.active == {'u': {second}}
    manager.remove('nobody', first)
    manager.remove('u', second)
    assert manager.active == {}


def test_init_redis_uses_the_given_url():
    manager = ConnectionManager()
    manager.init_redis('redis://redis.invalid:6390/3') # does not connect until it is used
    options = manager.redis.connection_pool.connection_kwargs
    assert (options['host'], options['port'], options['db']) == ('redis.invalid', 6390, 3)


async def test_listening_without_redis_returns_immediately():
    assert await soon(ConnectionManager().start_redis()) is None


async def test_with_redis_a_broadcast_reaches_users_on_other_servers(redis_broker):
    here, there = [Ephaptic.from_app(FastAPI(), redis_url='redis://fake') for _ in range(2)]
    listeners = []
    for server in (here, there):
        server.identity_loader(lambda auth: auth)
        listeners.append(asyncio.create_task(server.manager.start_redis()))

    async with open_connection(here, auth='alice') as alice, open_connection(there, auth='alice') as remote_alice, open_connection(there, auth='bob') as bob:
        await until(lambda: len(redis_broker.subscribers.get(CHANNEL_NAME, ())) == 2)
        await until(lambda: here.manager.active and len(there.manager.active) == 2)
        await here.to('alice').emit(Notification(message='hi'))
        await alice.transport.wait(lambda f: True)
        await remote_alice.transport.wait(lambda f: True)
        await settle()

        # exactly one copy each, and nothing about who else received it
        assert alice.transport.sent == remote_alice.transport.sent == [event('Notification', message='hi')]
        assert bob.transport.sent == []
    for listener in listeners: listener.cancel()


async def test_the_listener_reconnects_when_redis_goes_away(redis_broker, monkeypatch):
    real_sleep, delays = asyncio.sleep, []
    async def sleep(seconds):
        if seconds >= 1: delays.append(seconds)
        await real_sleep(0 if seconds >= 1 else seconds)
    monkeypatch.setattr(asyncio, 'sleep', sleep)

    eph = Ephaptic.from_app(FastAPI(), redis_url='redis://fake')
    eph.identity_loader(lambda auth: auth)
    listener = asyncio.create_task(eph.manager.start_redis())
    await until(lambda: redis_broker.subscribers.get(CHANNEL_NAME))
    lost, = redis_broker.subscribers[CHANNEL_NAME]
    redis_broker.drop_subscribers()
    await until(lambda: redis_broker.subscribers.get(CHANNEL_NAME) not in ([], [lost]))
    assert delays == [1]

    async with open_connection(eph, auth='alice') as alice:
        await until(lambda: eph.manager.active)
        await eph.to('alice').ping()
        await alice.transport.wait(lambda f: f == event('ping'))
    listener.cancel()


async def test_the_listener_survives_redis_being_down_at_startup(monkeypatch):
    attempts, delays = [], []

    class Down:
        async def subscribe(self, channel):
            attempts.append(channel)
            raise ConnectionError('refused')
        async def aclose(self): raise ConnectionError('refused')

    class Stop(BaseException): ...
    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 7: raise Stop
    monkeypatch.setattr(asyncio, 'sleep', sleep)

    manager = ConnectionManager()
    manager.redis = type('Redis', (), {'pubsub': lambda self: Down()})()
    with pytest.raises(Stop): await manager.start_redis()
    assert delays == [1, 2, 4, 8, 16, 30, 30] and len(attempts) == 7


async def test_a_malformed_redis_message_does_not_stop_the_listener(redis_broker):
    manager = ConnectionManager()
    manager.init_redis('redis://fake')
    listener = asyncio.create_task(manager.start_redis())
    await until(lambda: redis_broker.subscribers)
    redis_broker.deliver(CHANNEL_NAME, b'\xc1')
    await settle()
    died = listener.done()
    if died: assert isinstance(listener.exception(), ValueError)
    listener.cancel()
    assert not died


# --- Setup ----------------------------------------------------------------------

def test_from_app_refuses_unknown_frameworks():
    with pytest.raises(TypeError, match='Unsupported app type: builtins'):
        Ephaptic.from_app(object())


def test_debug_mode_follows_the_app_unless_it_is_given():
    assert Ephaptic.from_app(FastAPI(debug=True)).debug is True
    assert Ephaptic.from_app(FastAPI()).debug is False
    assert Ephaptic.from_app(FastAPI(debug=True), debug=False).debug is False


@pytest.mark.parametrize('create', [Ephaptic, lambda: Ephaptic.from_app(FastAPI())])
def test_an_instance_starts_with_the_global_registrations_and_keeps_its_own_to_itself(create):
    package.identity_loader(lambda auth: 'global')
    package.http_identity_loader(lambda request: 'global http')
    package.event(Notification)
    package.exception_handler(ValueError)(str)
    package.error(ServiceError)

    eph = create()
    assert eph._identity_loader(None) == 'global'
    assert eph._http_identity_loader(None) == 'global http'
    assert eph._exposed_events['Notification'] is Notification
    assert eph._exception_handlers[ValueError] is str
    assert eph._errors['ERROR'] is ServiceError

    eph.identity_loader(lambda auth: 'own')
    eph.http_identity_loader(lambda request: 'own http')
    eph.exception_handler(KeyError)(str)
    eph.expose(name='own_function')(lambda: 1)
    assert (eph._identity_loader(None), eph._http_identity_loader(None)) == ('own', 'own http')

    other = create()
    assert (other._identity_loader(None), other._http_identity_loader(None)) == ('global', 'global http')
    assert KeyError not in other._exception_handlers
    assert 'own_function' not in other._exposed_functions


# --- Without a framework ----------------------------------------------------------

@pytest.fixture
async def listen(monkeypatch):
    """Runs `eph.listen()` on a free port and returns its address."""
    tasks, real_serve = [], websockets.serve

    async def start(eph, **kwargs):
        bound = asyncio.get_running_loop().create_future()

        class Serve:
            def __init__(self, *args): self.serving = real_serve(*args)

            async def __aenter__(self):
                server = await self.serving.__aenter__()
                bound.set_result(server.sockets[0].getsockname()[1])

            async def __aexit__(self, *exc): await self.serving.__aexit__(*exc)

        monkeypatch.setattr(websockets, 'serve', Serve)
        tasks.append(asyncio.create_task(eph.listen(port=0, **kwargs)))
        return f'ws://127.0.0.1:{await soon(bound)}'

    yield start
    for task in tasks: task.cancel()
    await soon(asyncio.gather(*tasks, return_exceptions=True))


async def test_listen_serves_a_real_client(eph, listen):
    eph.expose_all({'whoami': lambda: active_user(), 'add': lambda a, b: a + b})

    @eph.expose
    async def count(to: int):
        for n in range(to): yield n

    client = await connect(await listen(eph) + '/_ephaptic?ignored=1', auth='alice')
    assert await client.add(1, b=2) == 3
    assert await client.whoami() == 'alice'
    assert [n async for n in await client.count(3)] == [0, 1, 2]
    with pytest.raises(EphapticError) as caught: await client.nope()
    assert caught.value.code == 'NOT_FOUND'

    assert list(eph.manager.active) == ['s:alice']
    await client.disconnect()
    await until(lambda: not eph.manager.active)


async def test_listen_refuses_other_paths_and_origins(eph, listen):
    eph.allowed_origins = ['https://good.example']
    eph.expose_all({'ping': lambda: 'pong'})
    url = await listen(eph, path='/rpc')

    async def close_reason(path, origin):
        async with websockets.connect(url + path, origin=origin) as ws:
            await soon(ws.wait_closed())
            return ws.close_code, ws.close_reason

    assert await close_reason('/other', 'https://good.example') == (1008, 'Unknown path')
    assert await close_reason('/rpc', 'https://evil.example') == (1008, 'Origin not allowed')
    assert await close_reason('/rpc', None) == (1008, 'Origin not allowed')

    async with websockets.connect(url + '/rpc', origin='https://good.example') as ws:
        await ws.send(msgpack.dumps({'type': 'rpc', 'id': 1, 'name': 'ping'}))
        assert msgpack.loads(await soon(ws.recv())) == {'id': 1, 'result': 'pong'}


async def test_listen_starts_the_redis_listener(eph, listen, redis_broker):
    eph.manager.init_redis('redis://fake')
    url = await listen(eph)
    await until(lambda: redis_broker.subscribers.get(CHANNEL_NAME))

    client = await connect(url + '/_ephaptic', auth='alice')
    received = asyncio.Queue()
    client.on('Notification', lambda **data: received.put_nowait(data))
    await until(lambda: eph.manager.active)
    await eph.to('alice').emit(Notification(message='hi'))
    assert await soon(received.get()) == {'message': 'hi'}
    await client.disconnect()
