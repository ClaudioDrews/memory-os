"""Offline tests: atomic writes overwrite existing files on Windows (issue #41).

On Windows, ``Path.rename()`` and ``os.rename()`` raise ``WinError 183``
(``ERROR_ALREADY_EXISTS``) when the destination already exists. The fabric
entry, ``.env``, and ``CREATIVE.md`` writers, plus telemetry log rotation,
must replace an existing destination with ``os.replace()``.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts'), str(ROOT / 'docker/worker')]
from icarus import state  # noqa: E402
from scripts import context_enhancer as ce  # noqa: E402


def _windows_path_rename(self, target):
    """Simulate Windows Path.rename(): refuse to overwrite an existing file."""
    dest = Path(target)
    if dest.exists():
        raise FileExistsError(
            183,
            'Cannot create a file when that file already exists',
            str(self),
            None,
            str(dest),
        )
    return Path.replace(self, dest)


_REAL_OS_RENAME = os.rename


def _windows_os_rename(src, dst, *args, **kwargs):
    """Simulate Windows os.rename(): refuse to overwrite an existing file."""
    if os.path.exists(dst):
        raise FileExistsError(
            183,
            'Cannot create a file when that file already exists',
            str(src),
            None,
            str(dst),
        )
    return _REAL_OS_RENAME(src, dst)


class StateAtomicWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.fabric = self.home / 'fabric'
        self.fabric.mkdir()
        self.registry = self.home / '.icarus-models.json'
        for attr, value in (
            ('HERMES_HOME', self.home),
            ('FABRIC_DIR', self.fabric),
            ('AGENT_NAME', 'test'),
            ('_REGISTRY_FILE', self.registry),
        ):
            patcher = patch.object(state, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_fabric_entry_overwrites_existing_destination(self):
        dest = self.fabric / 'test-note-overwrite-target-abcd.md'
        dest.write_text('stale fabric entry\n', encoding='utf-8')
        with patch.object(state.secrets, 'token_hex', side_effect=['abcd', 'deadbeef']), \
             patch.object(Path, 'rename', _windows_path_rename), \
             patch.object(state.os, 'replace', wraps=os.replace) as replace:
            written = state._write_entry_unlocked(
                'note',
                'replacement fabric body for the existing destination',
                'overwrite target',
            )
        self.assertEqual(Path(written), dest)
        self.assertIn('replacement fabric body', dest.read_text(encoding='utf-8'))
        self.assertNotIn('stale fabric entry', dest.read_text(encoding='utf-8'))
        replace.assert_called()
        self.assertFalse(dest.with_suffix('.tmp').exists())

    def test_env_write_overwrites_existing_destination(self):
        env_file = self.home / '.env'
        env_file.write_text(
            'LLM_MODEL=old-model\nTOGETHER_API_KEY=offline-test-key\nKEEP=yes\n',
            encoding='utf-8',
        )
        self.registry.write_text(json.dumps({
            'models': [{
                'output_model': 'new-model',
                'eval_scores': {'accuracy': 0.9},
                'active': False,
            }],
            'active_model': None,
        }), encoding='utf-8')
        with patch.dict(os.environ, {'TOGETHER_API_KEY': 'offline-test-key'}), \
             patch.object(Path, 'rename', _windows_path_rename), \
             patch.object(state.os, 'replace', wraps=os.replace) as replace:
            result = state.switch_model('new-model')
        self.assertEqual(result.get('status'), 'switched', result)
        text = env_file.read_text(encoding='utf-8')
        self.assertIn('LLM_MODEL=new-model', text)
        self.assertIn('KEEP=yes', text)
        self.assertNotIn('LLM_MODEL=old-model', text)
        replace.assert_called()
        self.assertFalse(env_file.with_suffix('.tmp').exists())

    def test_creative_md_overwrites_existing_destination(self):
        mem_dir = self.home / 'memories'
        mem_dir.mkdir()
        mem_path = mem_dir / 'CREATIVE.md'
        mem_path.write_text('# stale creative state\n', encoding='utf-8')
        creative = {
            'cycle': 2,
            'questions': ['Why does the second session fail on Windows?'],
            'learnings': ['os.replace overwrites CREATIVE.md'],
        }
        with patch.object(Path, 'rename', _windows_path_rename), \
             patch.object(state.os, 'replace', wraps=os.replace) as replace:
            state.write_memory_file(creative)
        text = mem_path.read_text(encoding='utf-8')
        self.assertIn('Why does the second session fail on Windows?', text)
        self.assertIn('os.replace overwrites CREATIVE.md', text)
        self.assertIn('cycles: 2', text)
        self.assertNotIn('stale creative state', text)
        replace.assert_called()
        self.assertFalse(mem_path.with_suffix('.tmp').exists())


class TelemetryRotationTests(unittest.TestCase):
    def test_rotation_overwrites_existing_dot1_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = Path(tmp.name) / 'query_telemetry.jsonl'
        rotated = Path(str(log) + '.1')
        log.write_text('{"event":"current"}\n' * 8, encoding='utf-8')
        rotated.write_text('{"event":"previous-rotation"}\n', encoding='utf-8')
        with patch.object(ce, 'TELEMETRY_LOG', str(log)), \
             patch.object(ce, 'TELEMETRY_MAX_BYTES', 16), \
             patch.object(ce.os, 'rename', side_effect=_windows_os_rename), \
             patch.object(ce.os, 'replace', wraps=os.replace) as replace:
            ce._rotate_telemetry_if_needed()
        self.assertFalse(log.exists())
        self.assertTrue(rotated.exists())
        self.assertIn('{"event":"current"}', rotated.read_text(encoding='utf-8'))
        self.assertNotIn('previous-rotation', rotated.read_text(encoding='utf-8'))
        replace.assert_called()


if __name__ == '__main__':
    unittest.main()
