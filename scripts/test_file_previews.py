"""file-previews helper: install, remove, refuse hand edits, roll back. Never touches /etc."""
import importlib.machinery, importlib.util, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader('file_previews', str(Path(__file__).with_name('file-previews')))
spec = importlib.util.spec_from_loader(loader.name, loader); h = importlib.util.module_from_spec(spec); loader.exec_module(h)


class Tests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.enterContext(patch.object(h, 'PROFILE', Path(t.name) / 'kysettings-bwrap'))
        self.parser = self.enterContext(patch.object(h, 'parser'))

    def test_enable_then_disable(self):
        h.apply(True)
        self.assertTrue(h.enabled()); self.parser.assert_called_with('-r', str(h.PROFILE))
        h.apply(False)
        self.assertFalse(h.PROFILE.exists())

    def test_enable_is_idempotent(self):
        h.apply(True); self.parser.reset_mock(); h.apply(True)
        self.parser.assert_not_called()

    def test_hand_edited_profile_is_left_alone(self):
        h.PROFILE.write_text('custom\n')
        with self.assertRaises(RuntimeError): h.apply(False)
        self.assertEqual(h.PROFILE.read_text(), 'custom\n')

    def test_failed_load_removes_the_file(self):
        self.parser.side_effect = RuntimeError('parser failed')
        with self.assertRaises(RuntimeError): h.apply(True)
        self.assertFalse(h.PROFILE.exists())

    def test_profile_only_names_bwrap(self):
        self.assertIn('profile kysettings-bwrap /usr/bin/bwrap flags=(unconfined)', h.BODY)
        self.assertIn('userns,', h.BODY)


if __name__ == '__main__':
    unittest.main()
