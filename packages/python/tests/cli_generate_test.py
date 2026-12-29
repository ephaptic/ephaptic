"""The parts of the CLI which cli_test.py doesn't reach. Every app here lives in a temporary directory."""

import json
import os
import runpy
import subprocess
import sys
import textwrap
import typing
from importlib.metadata import version
from pathlib import Path

import pytest
import watchfiles
from pydantic.errors import PydanticSchemaGenerationError
from typer.testing import CliRunner

from ephaptic import Ephaptic
from ephaptic.cli import __main__ as cli
from ephaptic.cli.__main__ import KT_resolve_type, TS_resolve_type, format_type, kt_literal, kt_name, validate

from support import known_bug

runner = CliRunner()


@pytest.fixture(autouse=True)
def workdir(tmp_path, monkeypatch):
    """The CLI writes to the current directory, imports from it, and keeps a module level log."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    modules = set(sys.modules)
    cli.clear_log()
    yield tmp_path
    cli.clear_log()
    for name in set(sys.modules) - modules:
        if (getattr(sys.modules[name], '__file__', None) or '').startswith(str(tmp_path)): del sys.modules[name]


HEADER = '''
import enum, typing
import pydantic
from ephaptic import Ephaptic, ServiceError
client = Ephaptic()
'''

def write_app(source, name='app.py'):
    Path(name).write_text(HEADER + textwrap.dedent(source))


def generate(*args):
    result = runner.invoke(cli.app, ['generate', *map(str, args)])
    if result.exception and not isinstance(result.exception, SystemExit): raise result.exception
    return result


def generate_from(source, lang, *args):
    write_app(source)
    result = generate('app:client', '-l', lang, '-o', '-', *args)
    assert result.exit_code == 0, result.output
    return result.stdout


def schema_of(source):
    return json.loads(generate_from(source, 'json'))


def lines_of(text):
    return [line.strip() for line in text.splitlines()]


# --- Type mapping ---------------------------------------------------------------------

@pytest.mark.parametrize('schema, ts, kt', [
    ({}, 'any', 'Any?'),
    ({'const': 'a'}, '"a"', 'String'),
    ({'const': True}, 'true', 'Boolean'),
    ({'const': 5}, '5', 'Long'),
    ({'const': 1.5}, '1.5', 'Double'),
    ({'const': [1], 'type': 'array'}, '[1]', 'List<Any?>'),
    ({'$ref': '#/definitions/User'}, 'User', 'User'),
    ({'$ref': '#/definitions/'}, 'any', 'Any'),
    ({'enum': ['a', 'b']}, '"a" | "b"', 'String'),
    ({'enum': [True]}, 'true', 'Boolean'),
    ({'enum': [1, 2]}, '1 | 2', 'Long'),
    ({'enum': [1.5]}, '1.5', 'Double'),
    ({'enum': [None]}, 'null', 'Any?'),
    ({'anyOf': [{'type': 'integer'}, {'type': 'number'}, {'type': 'null'}]}, 'number | null', 'Any?'),
    ({'anyOf': [{'type': 'integer'}, {'type': 'null'}]}, 'number | null', 'Long?'),
    ({'anyOf': [{'anyOf': [{'type': 'string'}, {'type': 'null'}]}, {'type': 'null'}]}, 'string | null | null', 'String?'),
    ({'type': 'array'}, '(any)[]', 'List<Any?>'),
    ({'type': 'array', 'items': {'type': 'number'}}, '(number)[]', 'List<Double>'),
    ({'type': 'boolean'}, 'boolean', 'Boolean'),
    ({'type': 'null'}, 'null', 'Any?'),
    ({'type': 'object'}, 'Record<string, any>', 'Map<String, Any?>'),
    ({'type': 'object', 'properties': {'a-b': {'type': 'string'}}}, '{ "a-b"?: string }', 'Map<String, Any?>'),
    ({'type': 'mystery'}, 'any', 'Any?'),
])
def test_schema_types(schema, ts, kt):
    assert (TS_resolve_type(schema), KT_resolve_type(schema)) == (ts, kt)


@known_bug('a falsy constant is treated as if there were none')
@pytest.mark.parametrize('value, expected', [(0, '0'), (False, 'false'), ('', '""')])
def test_falsy_constants_keep_their_value(value, expected):
    schema = {'const': value, 'type': {int: 'integer', bool: 'boolean', str: 'string'}[type(value)]}
    assert TS_resolve_type(schema) == expected


def test_identifiers_are_sanitised_without_colliding():
    assert validate('fine_1') == 'fine_1'
    assert validate('a.b').startswith('a_b_') and validate('a.b') != validate('a-b')
    assert "'a.b' is not a valid identifier" in cli.LOG[0]


def test_kotlin_names_and_literals():
    assert kt_name('when') == '`when`'
    assert kt_name('plain') == 'plain'
    assert kt_name('1st').startswith('n1st_')
    assert kt_literal('a"b\\c$d') == '"a\\"b\\\\c\\$d"'


@pytest.mark.parametrize('annotation, expected', [
    (None, 'None'), (type(None), 'None'), (typing.Any, 'Any'), (int, 'int'), (typing.TypeVar('T'), 'T'),
    (typing.Optional[int], 'Optional[int]'), (typing.Union[int, str, None], 'int | str | None'),
    (typing.List[int], 'list[int]'), (typing.Dict[str, typing.List[int]], 'dict[str, list[int]]'), (typing.List, 'list'),
    (typing.AsyncGenerator[int, None], 'AsyncGenerator[int]'), (typing.Generator, 'Generator[]'),
])
def test_types_in_signatures(annotation, expected):
    assert format_type(annotation) == expected


def test_types_without_a_name_fall_back_to_their_repr():
    class Nameless:
        def __repr__(self): return 'typing.Odd'
    assert format_type(Nameless()) == 'Odd'


# --- From an app to a schema --------------------------------------------------------------

SHOP = '''
class Item(pydantic.BaseModel):
    name: str
    price: float = 1.0

class Line(pydantic.BaseModel):
    item: Item
    note: typing.Optional[str] = None

class Empty(pydantic.BaseModel): ...

class Size(str, enum.Enum):
    SMALL = 's'
    LARGE = 'l'

@client.expose
def order(line: Line, size: Size, times: int = 1, anything=None) -> typing.List[Item]:
    """Order something. */

    It will arrive.

    :param line: What to
        order.
    :param size:
    :returns: The items.
    """

@client.expose
async def watch(empty: Empty) -> typing.AsyncGenerator[Item, None]:
    """:returns: The prices."""
    yield

@client.expose
def bare_stream() -> typing.Generator: yield

@client.expose
def nothing(when: bool) -> None:
    """:param when: Now?"""

@client.expose(name='shop.close', response_model=bool)
def close(): ...

client.event(Line)
client.event(name='class')(Item)

@client.error
class SoldOut(ServiceError):
    code = 'SOLD_OUT'
    status_code = 409
    data: Item

@client.error
class Plain(ServiceError):
    code = 'plain.error'
    message = 'Plain.'

@client.error(code='BROKEN_HINTS')
class Broken(ServiceError):
    data: 'DoesNotExist'
'''

def test_the_schema_of_an_app():
    schema = schema_of(SHOP)

    order = schema['methods']['order']
    assert order['args']['line'] == {'$ref': '#/definitions/Line', 'description': 'What to order.'}
    assert order['args']['size']['enum'] == ['s', 'l']
    assert order['args']['anything'] == {'default': 'None'}
    assert order['required'] == ['line', 'size']
    assert order['return'] == {'type': 'array', 'items': {'$ref': '#/definitions/Item'}}
    assert (order['description'], order['return_description']) == ('Order something. */\n\nIt will arrive.', 'The items.')
    assert order['stream'] is False

    watch = schema['methods']['watch']
    assert (watch['stream'], watch['return']) == (True, {'$ref': '#/definitions/Item'})
    assert 'description' not in watch
    assert (schema['methods']['bare_stream']['stream'], schema['methods']['bare_stream']['return']) == (True, None)
    assert schema['methods']['nothing']['return'] is None
    assert schema['methods']['shop.close']['return'] == {'type': 'boolean'}

    assert set(schema['definitions']) == {'Item', 'Line', 'Empty'}
    assert schema['events'] == {'Line': {'$ref': '#/definitions/Line'}, 'class': {'$ref': '#/definitions/Item'}}
    assert schema['errors'] == {
        'SOLD_OUT': {'code': 'SOLD_OUT', 'message': 'An error occurred.', 'status_code': 409, 'data': {'$ref': '#/definitions/Item'}},
        'plain.error': {'code': 'plain.error', 'message': 'Plain.', 'status_code': 400, 'data': None},
        'BROKEN_HINTS': {'code': 'ERROR', 'message': 'An error occurred.', 'status_code': 400, 'data': None},
    }


def test_an_app_without_anything_exposed():
    assert schema_of('') == {'methods': {}, 'events': {}, 'errors': {}, 'definitions': {}}
    kotlin = generate_from('', 'kt')
    assert 'sealed class EphapticEvent' in lines_of(kotlin)
    assert 'object EphapticErrors' not in kotlin


def test_an_unparsable_docstring_is_left_out(monkeypatch):
    def broken(doc): raise ValueError('confusing')
    monkeypatch.setattr(cli.docstring_parser, 'parse', broken)
    assert 'description' not in schema_of(SHOP)['methods']['order']


def test_typescript_output():
    lines = lines_of(generate_from(SHOP, 'ts'))
    close = validate('shop.close')

    start = lines.index('export interface Line {')
    assert lines[start:start + 4] == ['export interface Line {', 'item: Item;', 'note?: string | null;', '}']
    for line in (
        'Line: Line;', 'class: Item;',
        'SOLD_OUT: Item;', '"plain.error": null;',
        'order(line: Line, size: "s" | "l", times?: number, anything?: any): Promise<(Item)[]>;',
        'watch(empty: Empty): Promise<AsyncIterableIterator<Item>>;',
        'nothing(when: boolean): Promise<void>;',
        f'{close}(): Promise<boolean>;',
        'order(line: Line, size: "s" | "l", times?: number, anything?: any): EphapticQuery<[Line, "s" | "l", number, any], (Item)[]>;',
        'nothing(when: boolean): EphapticQuery<[boolean], void>;',
    ): assert line in lines

    # a docstring cannot end the comment it is put into
    start = lines.index('* Order something. * /')
    assert lines[start - 1:start + 7] == [
        '/**', '* Order something. * /', '*', '* It will arrive.', '*', '* @param line What to order.', '* @returns The items.', '*/',
    ]
    assert lines[lines.index('* @param when Now?') - 1] == '/**'


def test_kotlin_output():
    text = generate_from(SHOP, 'kt', '-p', 'org.shop')
    lines = lines_of(text)
    close = validate('shop.close')

    assert 'package org.shop' in lines
    start = lines.index('data class Line(')
    assert lines[start - 1:start + 4] == ['@JsonClass(generateAdapter = true)', 'data class Line(', 'val item: Item,', 'val note: String? = null,', ')']
    for line in (
        'val price: Double? = null,', 'class Empty',
        'data class `class`(val data: Item) : EphapticEvent()',
        'suspend fun order(line: Line, size: String, times: Long?, anything: Any?): List<Item> {',
        'return client.request<List<Item>>("order", line, size, times, anything)',
        'fun watch(empty: Empty): kotlinx.coroutines.flow.Flow<Item> {', 'return client.stream<Item>("watch", empty)',
        'suspend fun nothing(`when`: Boolean): Any? {', 'return client.request<Any?>("nothing", `when`)',
        f'suspend fun {close}(): Boolean {{', 'return client.request<Boolean>("shop.close")',
        'const val SOLD_OUT = "SOLD_OUT"', '/** data: Item */', f'const val {validate("plain.error")} = "plain.error"',
        '* @return The items.',
    ): assert line in lines


def test_definitions_which_are_not_objects():
    source = '''
    class Size(str, enum.Enum):
        SMALL = 's'
        LARGE = 'l'

    @client.expose
    def sizes() -> typing.List[Size]: ...
    '''
    assert 'export type Size = "s" | "l";' in lines_of(generate_from(source, 'ts'))
    assert 'typealias Size = String' in lines_of(generate_from(source, 'kt'))


def test_kotlin_properties_keep_their_wire_name():
    source = '''
    class Odd(pydantic.BaseModel):
        dashed: int = pydantic.Field(alias='a-b')
        fun: int
        nothing: None

    @client.expose
    def odd() -> Odd: ...
    '''
    lines = lines_of(generate_from(source, 'kt'))
    assert f'@Json(name = "a-b") val {validate("a-b")}: Long,' in lines
    assert 'val `fun`: Long,' in lines
    assert 'val nothing: Any? = null,' in lines


@known_bug('interfaces rename properties which are not identifiers, instead of quoting them like inline objects do, so they do not match the data')
def test_typescript_properties_keep_their_wire_name():
    source = '''
    class Odd(pydantic.BaseModel):
        dashed: int = pydantic.Field(alias='a-b')

    @client.expose
    def odd() -> Odd: ...
    '''
    assert '"a-b": number;' in lines_of(generate_from(source, 'ts'))


@known_bug('TS_generate expects every definition to have a type, and every object to have properties', raises=KeyError)
@pytest.mark.parametrize('definition', [
    'class Thing(enum.Enum): NUMBER = 1; TEXT = "b"',
    'class Thing(pydantic.RootModel[typing.Union[int, str]]): ...',
    'class Thing(pydantic.RootModel[typing.Dict[str, int]]): ...',
])
def test_typescript_supports_every_kind_of_definition(definition):
    source = f'{definition}\n@client.expose\ndef things() -> typing.List[Thing]: ...'
    assert 'Thing' in generate_from(source, 'kt') # Kotlin already does
    assert 'things(): Promise<(Thing)[]>;' in lines_of(generate_from(source, 'ts'))


@known_bug('Iterator is not recognised as a stream, and pydantic has no schema for it', raises=PydanticSchemaGenerationError)
def test_an_iterator_is_a_stream():
    schema = schema_of('@client.expose\ndef numbers() -> typing.Iterator[int]: yield 1')
    assert schema['methods']['numbers']['stream'] is True


# --- Finding the app ------------------------------------------------------------------------

def test_the_variable_name_defaults_to_client():
    write_app('client.expose(name="hi")(lambda: 1)')
    result = generate('app', '-o', 'schema.json')
    assert result.exit_code == 0
    assert 'Defaulting to `client`' in result.output
    assert list(json.loads(Path('schema.json').read_text())['methods']) == ['hi']


@pytest.mark.parametrize('source, message', [
    ('missing:client', "Can't import 'missing'"),
    ('app:other', "Variable 'other' not found in module 'app'"),
    ('app:HEADER', "'HEADER' is not an Ephaptic client. It is type: <class 'str'>"),
])
def test_an_app_which_cannot_be_loaded(source, message):
    write_app('HEADER = "text"')
    result = generate(source, '-o', 'schema.json')
    assert result.exit_code == 1 and message in result.output
    assert not Path('schema.json').exists()


def test_dotenv_is_optional(monkeypatch):
    monkeypatch.setitem(sys.modules, 'dotenv', None)
    write_app('')
    assert isinstance(cli.load_ephaptic('app:client'), Ephaptic)


@known_bug('load_dotenv() searches upwards from the installed package, not from the project the CLI was started in')
def test_the_env_file_of_the_project_is_loaded():
    Path('.env').write_text('EPHAPTIC_TEST_NAME=from_env\n')
    write_app('''
    import os
    client.expose(name=os.environ.get("EPHAPTIC_TEST_NAME", "missing"))(lambda: 1)
    ''')
    # a separate process, because python-dotenv behaves differently while a debugger or coverage is tracing
    command = [sys.executable, '-m', 'ephaptic', 'generate', 'app:client', '-l', 'json', '-o', '-']
    result = subprocess.run(command, stdout=subprocess.PIPE, check=True)
    assert list(json.loads(result.stdout)['methods']) == ['from_env']


@known_bug('a package is mistaken for a schema file, because its directory exists', raises=IsADirectoryError)
def test_the_variable_name_also_defaults_for_a_package():
    Path('shop').mkdir()
    write_app('client.expose(name="hi")(lambda: 1)', 'shop/__init__.py')
    assert generate('shop', '-o', 'schema.json').exit_code == 0


# --- Output -----------------------------------------------------------------------------------

def test_a_schema_file_can_be_the_source():
    schema = {'methods': {'hi': {'args': {}, 'return': {'type': 'string'}}}}
    Path('schema.json').write_text(json.dumps(schema))
    assert cli.load_schema('schema.json') == schema
    assert generate('-o', 'out/deep/api.d.ts').exit_code == 0 # schema.json is the default source
    assert 'hi(): Promise<string>;' in lines_of(Path('out/deep/api.d.ts').read_text())


@pytest.mark.parametrize('lang, output, expected', [
    ('typescript', None, ('ts', Path('ephaptic.d.ts'))), ('kotlin', None, ('kt', Path('Ephaptic.kt'))), ('json', None, ('json', Path('schema.json'))),
    (None, Path('a/b.kt'), ('kt', Path('a/b.kt'))), (None, Path('b.d.ts'), ('ts', Path('b.d.ts'))), ('ts', Path('-'), ('ts', Path('-'))),
])
def test_the_language_and_the_output_complete_each_other(lang, output, expected):
    assert cli.calculate_language(lang, output) == expected


@pytest.mark.parametrize('output', [None, Path('-')])
def test_the_language_must_be_known(output):
    with pytest.raises(ValueError, match='specify a language or an output path'): cli.calculate_language(None, output)


def test_an_unchanged_file_is_left_alone():
    write_app('client.expose(name="hi")(lambda: 1)')
    assert 'Schema generated to `schema.json`.' in generate('app:client', '-o', 'schema.json').output
    os.utime('schema.json', (1, 1))
    assert 'Schema generated' not in generate('app:client', '-o', 'schema.json').output
    assert Path('schema.json').stat().st_mtime == 1

    Path('schema.json').write_text('{}')
    assert 'Schema generated' in generate('app:client', '-o', 'schema.json').output
    assert 'hi' in Path('schema.json').read_text()


def test_writing_to_stdout_keeps_the_log_apart():
    write_app('client.expose(name="hi")(lambda: 1)')
    result = generate('app:client', '-l', 'json', '-o', '-')
    json.loads(result.stdout)
    assert 'Attempting to import' in result.stderr


@known_bug('an unknown language prints "None" and succeeds')
def test_an_unknown_language_is_refused():
    write_app('')
    assert runner.invoke(cli.app, ['generate', 'app:client', '-l', 'cobol', '-o', '-']).exit_code != 0


# --- Watching ---------------------------------------------------------------------------------

@pytest.fixture
def watch(monkeypatch):
    """Runs `generate --watch` against the given changes. Returns the commands it ran and what it watched."""
    def run(changes, *args):
        commands, watched = [], []
        monkeypatch.setattr(sys, 'argv', ['ephaptic', 'generate', *args, '--watch'])
        monkeypatch.setattr(subprocess, 'run', commands.append)

        def fake_watch(path):
            watched.append(str(path))
            yield from [{(watchfiles.Change.modified, str(path)) for path in batch} for batch in changes]
        monkeypatch.setattr(watchfiles, 'watch', fake_watch)

        assert generate(*args, '--watch').exit_code == 0
        assert all(command == [sys.executable, 'ephaptic', 'generate', *args] for command in commands)
        return len(commands), watched
    return run


def test_watching_an_app_regenerates_when_python_files_change(watch, workdir):
    assert watch([['a.txt'], ['a.txt', 'b.py']], 'app:client', '-o', 'out.ts') == (2, [str(workdir)])


def test_watching_a_schema_file(watch, workdir):
    schema = workdir / 'schema.json'
    schema.write_text('{}')
    assert watch([[schema], [workdir / 'other.json']], str(schema), '-o', 'out.ts') == (2, [str(schema)])


@known_bug('changes are reported with absolute paths, so they never match a schema which was given as a relative path')
def test_watching_a_relative_schema_file(watch, workdir):
    Path('schema.json').write_text('{}')
    assert watch([[workdir / 'schema.json']], 'schema.json', '-o', 'out.ts')[0] == 2


# --- Entry points -------------------------------------------------------------------------------

@pytest.mark.parametrize('module', ['ephaptic', 'ephaptic.cli.__main__'])
@pytest.mark.filterwarnings('ignore:.*found in sys.modules')
def test_running_as_a_module(module, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['ephaptic', '--version'])
    with pytest.raises(SystemExit) as caught: runpy.run_module(module, run_name='__main__')
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == version('ephaptic')


def test_importing_the_entry_point_runs_nothing():
    import ephaptic.__main__ as entry
    assert entry.app is cli.app


@known_bug('without a subcommand, generate() is called with the option declarations themselves instead of their defaults')
def test_no_subcommand_means_generate():
    Path('schema.json').write_text('{}')
    bare, explicit = runner.invoke(cli.app, []), runner.invoke(cli.app, ['generate'])
    assert (type(bare.exception), str(bare.exception)) == (type(explicit.exception), str(explicit.exception))
