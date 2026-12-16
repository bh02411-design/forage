import hashlib
import json
import pathlib
import shutil
import tempfile
import unittest
from unittest.mock import patch

import build_release
import server
import updater

ROOT = pathlib.Path(__file__).resolve().parents[1]


class HistoryReleaseTests(unittest.TestCase):
    def test_marker_requires_declared_undo_support(self):
        with tempfile.TemporaryDirectory() as temp:
            data = pathlib.Path(temp)
            stock = {'version':'0.2.50', 'workspace_versions':[1]}
            supported = {**stock, 'workspace_features':[updater.UNDO_STORAGE_FEATURE]}
            updater.check_compatibility(stock, data)
            (data / updater.UNDO_STORAGE_MARKER).touch()
            with self.assertRaisesRegex(ValueError, 'separate Undo history'):
                updater.check_compatibility(stock, data)
            updater.check_compatibility(supported, data)
            with self.assertRaisesRegex(ValueError, 'current workspace'):
                updater.check_compatibility({**supported,'workspace_versions':[2]}, data)

    def test_compatible_update_and_rollback_preserve_actual_undo(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            app, candidate, data = (root/'app', root/'candidate', root/'data')
            folder = data/'updates'
            folder.mkdir(parents=True)
            for target in (app, candidate):
                for name in updater.PROGRAM_FILES:
                    out=target/name
                    out.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(ROOT/name,out)
            (data / updater.UNDO_STORAGE_MARKER).touch()
            with patch.object(server,'DATA',data):
                state=server.read_state()
                deck=state['decks'][0]
                history={'id':'example','type':'card','summary':'Previous card',
                         'before':[{'name':'Forest','qty':1,'zone':'main'}]}
                deck['history'].append(history)
                server.write_state(state)
                before=server.workspace_backup(server.read_state(include_undo=False))
                self.assertNotIn('before',server.read_state(include_undo=False)['decks'][0]['history'][0])
                metadata=json.loads((candidate/'version.json').read_text())
                metadata['version']='0.2.99'
                archive=folder/'pending.zip'
                def package(meta):
                    updater.write_json(candidate/'version.json',meta)
                    build_release.build(candidate,archive)
                    updater.write_json(folder/'pending.json',{'version':'0.2.99',
                                      'sha256':hashlib.sha256(archive.read_bytes()).hexdigest()})
                package({k:v for k,v in metadata.items() if k!='workspace_features'})
                with self.assertRaisesRegex(ValueError,'separate Undo history'):
                    updater.preflight_pending(data)
                with self.assertRaisesRegex(ValueError,'separate Undo history'):
                    updater.install_pending(app,data)
                self.assertEqual(updater.current_version(app),updater.current_version(ROOT))
                self.assertEqual(server.workspace_backup(server.read_state(include_undo=False)),before)
                package(metadata)
                updater.preflight_pending(data)
                self.assertEqual(updater.install_pending(app,data)['version'],'0.2.99')
                self.assertEqual(server.workspace_backup(server.read_state(include_undo=False)),before)
                updater.preflight_rollback(data)
                self.assertEqual(updater.rollback(app,data)['version'],updater.current_version(ROOT))
                self.assertEqual(server.workspace_backup(server.read_state(include_undo=False)),before)
                with server.db() as con:
                    self.assertEqual(con.execute('PRAGMA quick_check').fetchall(),[('ok',)])

    def test_preflight_rejects_a_changed_verified_package(self):
        with tempfile.TemporaryDirectory() as temp:
            data=pathlib.Path(temp)
            folder=data/'updates'
            folder.mkdir()
            (data/updater.UNDO_STORAGE_MARKER).touch()
            archive=folder/'pending.zip'
            build_release.build(ROOT,archive)
            updater.write_json(folder/'pending.json',{'version':updater.current_version(ROOT),
                              'sha256':hashlib.sha256(archive.read_bytes()).hexdigest()})
            updater.preflight_pending(data)
            with archive.open('ab') as f:
                f.write(b'changed')
            with self.assertRaisesRegex(ValueError,'changed since verification'):
                updater.preflight_pending(data)
