"""What any MCP client, not only Claude or Codex, needs from this server."""
import re

import pytest

from thu_assistant import gateway_client, models
from thu_assistant.gateway_client import CampusError
from thu_assistant.mcp_stdio import PROTOCOL_VERSIONS, TOOLS, McpServer

UNSUPPORTED = ('oneOf', 'anyOf', 'allOf', 'not', '$ref', 'if', 'then', 'else')


def handle(method, params=None):
    return McpServer(assistant=object()).handle({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})


def test_ping_is_answered():
    assert handle('ping') == {'jsonrpc': '2.0', 'id': 1, 'result': {}}


@pytest.mark.parametrize('wanted,answer', [('2024-11-05', '2024-11-05'), ('2025-06-18', '2025-06-18'),
                                           ('2099-01-01', PROTOCOL_VERSIONS[0]), (None, PROTOCOL_VERSIONS[0])])
def test_the_protocol_version_follows_the_client_when_supported(wanted, answer):
    assert handle('initialize', {'protocolVersion': wanted})['result']['protocolVersion'] == answer


def test_instructions_tell_an_agent_without_a_skill_how_to_start():
    text = handle('initialize')['result']['instructions']
    for needed in ('login', 'get_login_status', 'query_service', 'cnki', 'TWO_FACTOR_REQUIRED', 'prepare_'):
        assert needed in text


def walk(schema, path):
    yield path, schema
    for name, value in (schema.get('properties') or {}).items():
        yield from walk(value, f'{path}.{name}')
    if isinstance(schema.get('items'), dict):
        yield from walk(schema['items'], path + '[]')


@pytest.mark.parametrize('tool', TOOLS, ids=lambda t: t['name'])
def test_tool_schemas_fit_function_calling_apis(tool):
    assert re.fullmatch(r'[A-Za-z0-9_-]{1,64}', tool['name'])
    assert tool['inputSchema']['type'] == 'object'
    for path, schema in walk(tool['inputSchema'], tool['name']):
        assert not set(schema) & set(UNSUPPORTED), path
        assert 'type' in schema or 'enum' in schema, path
        if schema.get('type') == 'array':
            assert 'items' in schema, path


def test_prompt_and_messages_stay_exclusive_without_the_schema_saying_so():
    with pytest.raises(CampusError, match='PROMPT_MESSAGES_EXCLUSIVE'):
        models.prepare({'prompt': 'a', 'messages': [{'role': 'user', 'content': 'b'}]})
    with pytest.raises(CampusError, match='PROMPT_MESSAGES_EXCLUSIVE'):
        models.prepare({})


def test_node_is_found_outside_path_for_desktop_agents(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_client.os, 'name', 'nt')
    monkeypatch.setattr(gateway_client.shutil, 'which', lambda name, path=None: None)
    installed = tmp_path / 'nodejs' / 'node.exe'
    # Only the test folder counts as installed, whatever this machine has.
    monkeypatch.setattr(gateway_client.os.path, 'isfile', lambda path: str(path) == str(installed))
    assert gateway_client.find_node({'ProgramFiles': str(tmp_path)}) == str(installed)
    assert gateway_client.find_node({}) == 'node'
