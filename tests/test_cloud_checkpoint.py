import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import cloud_checkpoint as checkpoint


class CrossTaskCheckpointTests(unittest.TestCase):
    def test_fresh_checkout_restores_and_cannot_overwrite_another_history(self):
        # A private local bare repository exercises real git object and push semantics.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / 'bare'
            subprocess.run(['git', 'init', '--quiet', '--bare', str(remote)], check=True)
            repo = root / 'first'
            subprocess.run(['git', 'clone', '--quiet', str(remote), str(repo)], check=True)
            original_engine = checkpoint.engine
            project = checkpoint.ROOT

            def engine(db, *args):
                with patch.object(checkpoint, 'ROOT', project):
                    original_engine(db, *args)

            db = root / 'account.sqlite'
            with patch.object(checkpoint, 'private_origin'), patch.object(checkpoint, 'engine', engine):
                with patch.object(checkpoint, 'ROOT', repo):
                    example = root / 'demo.sqlite'
                    engine(example, 'init', '--mode', 'demo')
                    for op in ('start', 'save'):
                        with self.assertRaisesRegex(ValueError, 'live-mode'):
                            checkpoint.run(op, example)
                    self.assertIn('Initialized', checkpoint.run('start', db))
                    self.assertIn('Resumed', checkpoint.run('start', db))
                    first = checkpoint.run('save', db)
                    self.assertEqual(first, checkpoint.run('save', db))
                fresh = root / 'second'
                subprocess.run(['git', 'clone', '--quiet', str(remote), str(fresh)], check=True)
                with patch.object(checkpoint, 'ROOT', fresh):
                    recovered = root / 'restored.sqlite'
                    self.assertEqual(first, checkpoint.run('start', recovered))
                    self.assertIn('Resumed', checkpoint.run('start', recovered))
                    self.assertEqual(first, checkpoint.run('save', recovered))
                    other = root / 'unrelated.sqlite'
                    engine(other, 'init', '--mode', 'live')
                    with self.assertRaisesRegex(ValueError, 'diverged'):
                        checkpoint.run('save', other)
