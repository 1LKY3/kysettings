#!/usr/bin/env python3
"""Monitor Brightness: ddcutil output parsing (extension.js, run under node) and the helper's status."""

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
EXT = ROOT / 'extensions/ky-brightness@ky.local/extension.js'

DETECT = """Display 1
   I2C bus:          /dev/i2c-4
   Monitor:          GSM:LG FHD:0x0001
Display 2
   I2C bus:          /dev/i2c-7
   Monitor:          AOC:24G2W1G4:ABC123

Invalid display
   I2C bus:          /dev/i2c-9
   Monitor:          ACR:K242HL:

Display 3
   I2C bus:          /dev/i2c-11
   Monitor:          ::
"""


def check_js():
    if not shutil.which('node'):
        print('skip: node not installed')
        return
    src = EXT.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        full = Path(tmp) / 'extension.mjs'
        full.write_text(src)
        subprocess.run(['node', '--check', str(full)], check=True)
        body = src[src.index('export function parseDetect'):src.index('class Monitor')]
        test = Path(tmp) / 'parse.mjs'
        test.write_text(body + f"""
console.log(JSON.stringify({{
    detect: parseDetect({json.dumps(DETECT)}),
    vcp: parseVcp('VCP 10 C 37 100\\n'),
    bad: parseVcp('VCP 10 ERR\\n'),
}}));
""")
        out = json.loads(subprocess.run(['node', str(test)], check=True, capture_output=True,
                                        text=True).stdout)
    assert out['detect'] == [{'bus': '4', 'name': 'LG FHD'}, {'bus': '7', 'name': '24G2W1G4'},
                             {'bus': '11', 'name': ''}], out['detect']
    assert out['vcp'] == {'current': 37, 'max': 100}, out['vcp']
    assert out['bad'] is None


def load_helper():
    path = ROOT / 'scripts/monitor-brightness'
    loader = importlib.machinery.SourceFileLoader('monitor_brightness', str(path))
    spec = importlib.util.spec_from_loader('monitor_brightness', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def check_status():
    h = load_helper()
    def which(have):
        return lambda name: f'/usr/bin/{name}' if name in have else None
    with mock.patch.object(h.shutil, 'which', which({'ddcutil', 'apt-get'})), \
            mock.patch.object(h, 'bus_reachable', lambda: True):
        assert h.status() == 'ready'
    with mock.patch.object(h.shutil, 'which', which({'ddcutil', 'apt-get'})), \
            mock.patch.object(h, 'bus_reachable', lambda: False):
        assert h.status() == 'needs-setup'
    with mock.patch.object(h.shutil, 'which', which({'apt-get'})), \
            mock.patch.object(h, 'bus_reachable', lambda: True):
        assert h.status() == 'needs-setup'
    with mock.patch.object(h.shutil, 'which', which(set())):
        assert h.status() == 'unsupported'
    # Boot loading: an existing modules-load entry (fwupd ships one on Ubuntu) counts.
    with tempfile.TemporaryDirectory() as tmp:
        conf = Path(tmp) / 'x.conf'
        conf.write_text('# comment\ni2c_dev\n')
        with mock.patch.object(h, 'i2c_dev_builtin', lambda: False), \
                mock.patch.object(h.glob, 'glob', lambda pattern: [str(conf)] if pattern.endswith('*.conf') else []):
            assert h.i2c_dev_loads_at_boot()
        conf.write_text('i2c_piix4\n')
        with mock.patch.object(h, 'i2c_dev_builtin', lambda: False), \
                mock.patch.object(h.glob, 'glob', lambda pattern: [str(conf)] if pattern.endswith('*.conf') else []):
            assert not h.i2c_dev_loads_at_boot()


if __name__ == '__main__':
    check_js()
    check_status()
    print('ok')
