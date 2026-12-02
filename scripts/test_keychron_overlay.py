"""The Keychron remap and GNOME's overview key must move together, reversibly.
Uses a fake settings store; never touches the live desktop."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ky_desktop as kd


class OverlayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = {'overlay-key': None}  # None = GNOME default (Super_L)
        value = lambda: self.store['overlay-key'] or 'Super_L'
        self.enterContext(patch.object(kd, 'OVERLAY_SAVE', Path(tmp.name) / 'save.json'))
        self.enterContext(patch.object(kd, 'CONFIG', Path(tmp.name)))
        self.enterContext(patch.object(kd, 'get', lambda schema, key, path=None: value()))
        self.enterContext(patch.object(kd, 'put', lambda s, k, v, path=None: self.store.update({k: v})))
        self.enterContext(patch.object(kd, 'capture_key',
                                       lambda s, k, path=None: None if self.store[k] is None else repr(self.store[k])))
        self.enterContext(patch.object(kd, 'restore_key',
                                       lambda s, k, v, path=None: self.store.update({k: None if v is None else v.strip("'")})))

    def test_enable_points_overview_at_super_r_and_disable_restores_default(self):
        kd.keychron_overlay(True)
        self.assertEqual(self.store['overlay-key'], 'Super_R')
        kd.keychron_overlay(False)
        self.assertIsNone(self.store['overlay-key'])
        self.assertFalse(kd.OVERLAY_SAVE.exists())

    def test_enable_twice_keeps_the_original_value(self):
        self.store['overlay-key'] = 'Super_L'
        kd.keychron_overlay(True)
        kd.keychron_overlay(True)
        kd.keychron_overlay(False)
        self.assertEqual(self.store['overlay-key'], 'Super_L')

    def test_disable_leaves_a_value_the_user_changed(self):
        kd.keychron_overlay(True)
        self.store['overlay-key'] = 'Hyper_L'
        kd.keychron_overlay(False)
        self.assertEqual(self.store['overlay-key'], 'Hyper_L')

    def test_disable_without_a_saved_value_changes_nothing(self):
        self.store['overlay-key'] = 'Super_R'  # set by hand before this existed
        kd.keychron_overlay(False)
        self.assertEqual(self.store['overlay-key'], 'Super_R')

    def test_preset_feature_needs_both_halves(self):
        with patch.object(kd, 'run', return_value='enabled'):
            feature = kd.keychron_feature()
            self.assertFalse(feature.matches())  # remap on, overview key still Super_L
            kd.keychron_overlay(True)
            self.assertTrue(feature.matches())

    def test_old_snapshot_format_still_restores(self):
        calls = []
        with patch.object(kd, 'run', side_effect=lambda *a, **k: calls.append(a) or 'enabled'):
            kd.keychron_feature().restore(False)
        self.assertTrue(any('disable' in c for c in calls))


if __name__ == '__main__':
    unittest.main()
