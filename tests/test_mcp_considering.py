"""Exercise the stdio tool and HTTP endpoint on a synthetic workspace."""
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


class ConsideringTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        original = server.DATA
        server.DATA = Path(temp.name)
        self.addCleanup(setattr, server, 'DATA', original)
        (server.DATA / server.updater.UNDO_STORAGE_MARKER).touch()
        state = fixture_state()
        self.deck_id = state['active']
        other = copy.deepcopy(state['decks'][0])
        other.update(id='other-deck', name='Other deck')
        state['decks'].append(other)
        state['active'] = other['id']
        state['collection'] = [core.make_entry('Greater Good', 1)]
        server.write_state(state)
        fixture_card = core.make_entry('Runadi, Behemoth Caller', 1)
        lookup_patch = patch.object(server, 'lookup', return_value=fixture_card)
        self.lookup = lookup_patch.start()
        self.addCleanup(lookup_patch.stop)
        http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.port = http.server_port
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.args = {'deck_id': self.deck_id, 'card_name': 'Runadi, Behemoth Caller'}

    def rpc(self, method, **params):
        msg = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        proc = subprocess.run([sys.executable, 'mcp_bridge.py'],
                              input=json.dumps(msg)+'\n', text=True, capture_output=True,
                              env={**os.environ, 'FORAGE_PORT': str(self.port)}, check=True, timeout=10)
        return json.loads(proc.stdout)

    def call(self, name, **args):
        return self.rpc('tools/call', name=name, arguments=args)

    @staticmethod
    def body(result):
        return json.loads(result['result']['content'][0]['text'])

    def approved(self):
        preview = self.body(self.call('preview_considering_add', **self.args))
        self.assertFalse(preview['saved'])
        return {**self.args, 'confirm': True, 'expected_preview_token': preview['preview_token']}

    def test_discover_add_verify_and_retry(self):
        tools = {t['name']: t for t in self.rpc('tools/list')['result']['tools']}
        self.assertTrue(tools['preview_considering_add']['annotations']['readOnlyHint'])
        self.assertFalse(tools['apply_considering_add']['annotations']['readOnlyHint'])
        before = server.read_state()
        main = self.body(self.call('get_deck', deck_id=self.deck_id, board='mainboard'))
        approved = self.approved()
        self.assertEqual(server.read_state(), before)
        self.assertFalse((server.DATA / 'mcp-backups').exists())
        result = self.body(self.call('apply_considering_add', **approved))
        self.assertTrue(result['verified'])
        considering = self.body(self.call('get_deck', deck_id=self.deck_id, board='considering'))
        self.assertEqual([(c['name'], c['qty']) for c in considering['cards']], [('Runadi, Behemoth Caller', 1)])
        self.assertEqual(self.body(self.call('get_deck', deck_id=self.deck_id, board='mainboard')), main)
        after = server.read_state()
        self.assertEqual(after['collection'], before['collection'])
        self.assertEqual(after['decks'][1], before['decks'][1])
        self.assertEqual(after['active'], before['active'])
        self.assertEqual(after['decks'][0]['history'][-1]['before'], before['decks'][0]['cards'])
        backup, = (server.DATA / 'mcp-backups').glob('before-considering-add-*.sqlite3')
        with sqlite3.connect(backup) as db:
            old = json.loads(db.execute('SELECT payload FROM workspace').fetchone()[0])
        self.assertEqual(old['decks'][0]['cards'], before['decks'][0]['cards'])
        retry = self.body(self.call('apply_considering_add', **approved))
        self.assertEqual(retry['status'], 'already_considering')
        self.assertFalse(retry['saved'])
        self.assertEqual(server.read_state(), after)
        self.assertEqual(list((server.DATA / 'mcp-backups').glob('*.sqlite3')), [backup])

    def test_reject_substitution_stale_preview_and_missing_approval(self):
        approved = self.approved()
        before = server.read_state()
        for overrides in ({'confirm': False}, {'deck_id': 'other-deck'},
                          {'card_name': 'Different card'}, {'expected_preview_token': 'a'*64}):
            self.assertIn('error', self.call('apply_considering_add', **{**approved, **overrides}))
        self.assertEqual(server.read_state(), before)
        changed = server.read_state(include_undo=False)
        changed['decks'][0]['cards'].append(core.make_entry('Concurrent edit', 1))
        server.write_state(changed)
        self.assertIn('error', self.call('apply_considering_add', **approved))
        self.assertFalse((server.DATA / 'mcp-backups').exists())

    def test_route_requires_private_mcp_token(self):
        req = Request(f'http://127.0.0.1:{self.port}/api/mcp-considering-add',
                      data=json.dumps({'action': 'preview', **self.args}).encode(),
                      headers={'Content-Type': 'application/json', 'X-Forage-Token': server.TOKEN})
        with self.assertRaises(HTTPError) as exc:
            urlopen(req, timeout=5)
        self.assertEqual(exc.exception.code, 403)
        self.lookup.assert_not_called()
