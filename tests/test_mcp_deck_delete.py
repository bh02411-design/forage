"""Run the real stdio bridge against an isolated HTTP workspace."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fixtures import fixture_state
import core
import server


class MCPDeckDeleteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        previous = server.DATA
        server.DATA = Path(temp.name)
        self.addCleanup(setattr, server, 'DATA', previous)
        http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.port = http.server_port
        # Exercise the compact undo store used by upgraded Pi installations.
        (server.DATA / server.updater.UNDO_STORAGE_MARKER).touch()
        self.state = fixture_state()
        self.target = self.state['decks'][0]
        self.target['history'] = [{'before': copy.deepcopy(self.target['cards']), 'summary': 'Earlier edit'}]
        self.target['chat'] = [{'role': 'user', 'text': 'Keep this'}]
        other = copy.deepcopy(self.target)
        other.update(id='other-deck', name=self.target['name'], cards=[], history=[])
        self.state['decks'].append(other)
        self.state['active'] = other['id']
        self.state['collection'] = [core.make_entry('Greater Good', 1)]
        server.write_state(self.state)
        self.version = server.save_deck_version(self.target, 'Prior deck version')

    def rpc(self, method, params=None):
        msg = {'jsonrpc': '2.0', 'id': 1, 'method': method}
        if params is not None:
            msg['params'] = params
        run = subprocess.run([sys.executable, 'mcp_bridge.py'], input=json.dumps(msg)+'\n',
                             text=True, capture_output=True, timeout=10,
                             env={**os.environ, 'FORAGE_PORT': str(self.port)}, check=True)
        return json.loads(run.stdout)

    def call_tool(self, name, arguments):
        return self.rpc('tools/call', {'name': name, 'arguments': arguments})

    def preview(self):
        result = self.call_tool('preview_deck_delete', {'deck_id': self.target['id']})
        return json.loads(result['result']['content'][0]['text'])

    def args(self, preview, **overrides):
        return {**{'deck_id': preview['deck_id'], 'confirmed_name': preview['deck_name'],
                   'expected_preview_token': preview['preview_token'], 'confirm': True}, **overrides}

    def post(self, route, body, token, mcp=False):
        headers = {'Content-Type': 'application/json'}
        if mcp:
            headers.update({'X-Forage-MCP': '1', 'X-Forage-MCP-Token': token})
        else:
            headers['X-Forage-Token'] = token
        req = Request('http://127.0.0.1:%d/api/%s' % (self.port, route),
                      data=json.dumps(body).encode(), headers=headers)
        with urlopen(req, timeout=5) as r:
            return json.load(r)

    def test_discovery_and_end_to_end_recovery(self):
        tools = {t['name']: t for t in self.rpc('tools/list')['result']['tools']}
        self.assertTrue(tools['preview_deck_delete']['annotations']['readOnlyHint'])
        self.assertFalse(tools['apply_deck_delete']['annotations']['readOnlyHint'])
        self.assertTrue(tools['apply_deck_delete']['annotations']['destructiveHint'])
        before = server.read_state()
        p = self.preview()
        self.assertFalse(p['saved'])
        self.assertEqual(server.read_state(), before)
        self.assertFalse((server.DATA / 'mcp-backups').exists())
        result = self.call_tool('apply_deck_delete', self.args(p))
        out = json.loads(result['result']['content'][0]['text'])
        self.assertTrue(out['verified'])
        after = server.read_state()
        self.assertEqual(after['decks'], [before['decks'][1]])
        self.assertEqual(after['active'], before['active'])
        self.assertEqual(after['deleted_decks'][0]['deck'], before['decks'][0])
        self.assertEqual(after['collection'], before['collection'])
        self.assertEqual(server.list_deck_versions(self.target['id'])[0]['id'], self.version['id'])
        backup, = list((server.DATA / 'mcp-backups').glob('before-deck-delete-*.sqlite3'))
        with sqlite3.connect(backup) as db:
            snapshot = json.loads(db.execute('SELECT payload FROM workspace').fetchone()[0])
        self.assertEqual([d['id'] for d in snapshot['decks']], [self.target['id'], 'other-deck'])
        self.post('restore-deck', {'id': self.target['id']}, server.TOKEN)
        self.assertEqual(server.read_state()['decks'], before['decks'])
        self.assertIn('error', self.call_tool('apply_deck_delete', self.args(p)))

    def test_rejects_missing_approval_wrong_id_wrong_name_and_stale_preview(self):
        p = self.preview()
        before = server.read_state()
        self.assertIn('error', self.call_tool('preview_deck_delete', {}))
        for bad in ({'confirm': False}, {'confirmed_name': 'Wrong name'},
                    {'deck_id': 'other-deck'}, {'expected_preview_token': 'a' * 64}):
            self.assertIn('error', self.call_tool('apply_deck_delete', self.args(p, **bad)))
        self.assertEqual(server.read_state(), before)
        changed = server.read_state(include_undo=False)
        changed['decks'][0]['categories'] = ['Edited after preview']
        server.write_state(changed)
        self.assertIn('error', self.call_tool('apply_deck_delete', self.args(p)))
        self.assertFalse((server.DATA / 'mcp-backups').exists())

    def test_backup_failure_cannot_delete_deck(self):
        p = self.preview()
        before = server.read_state()
        real_connect = sqlite3.connect

        def fail_backup(path, *args, **kwargs):
            if Path(path).parent.name == 'mcp-backups':
                raise OSError('fixture backup failed')
            return real_connect(path, *args, **kwargs)

        with patch.object(server.sqlite3, 'connect', side_effect=fail_backup):
            self.assertIn('error', self.call_tool('apply_deck_delete', self.args(p)))
        self.assertEqual(server.read_state(), before)

    def test_last_deck_preview_warns_about_empty_replacement(self):
        state = server.read_state(include_undo=False)
        state['decks'].pop()
        state['active'] = self.target['id']
        server.write_state(state)
        p = self.preview()
        self.assertTrue(p['creates_empty_deck'])
        result = self.call_tool('apply_deck_delete', self.args(p))
        self.assertIn('result', result)
        saved = server.read_state()
        self.assertEqual(len(saved['decks']), 1)
        self.assertEqual(saved['decks'][0]['cards'], [])
        self.assertNotEqual(saved['active'], self.target['id'])

    def test_http_authorization_and_confirmation_are_enforced_on_server(self):
        payload = {'action': 'preview', 'deck_id': self.target['id']}
        for token, mcp in [(server.TOKEN, False), ('test-invalid', True)]:
            with self.subTest(mcp=mcp), self.assertRaises(HTTPError) as err:
                self.post('mcp-deck-delete', payload, token, mcp)
            self.assertEqual(err.exception.code, 403)
        p = self.post('mcp-deck-delete', payload, server.MCP_TOKEN, True)
        with self.assertRaises(HTTPError) as err:
            self.post('mcp-deck-delete', {'action': 'apply', **self.args(p, confirm='true')},
                      server.MCP_TOKEN, True)
        self.assertEqual(err.exception.code, 400)
        self.assertFalse((server.DATA / 'mcp-backups').exists())
