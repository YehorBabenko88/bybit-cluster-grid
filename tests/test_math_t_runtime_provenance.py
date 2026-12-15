"""Exercise the T test's admission guard with synthetic installed RECORDs, no PG."""
import base64
import hashlib
import os
import pathlib
import subprocess
import sys
import venv

import pytest

from _math_t_runtime_provenance import verify_runtime_pair


def _environment(root):
    venv.EnvBuilder(with_pip=False).create(root)
    python = root / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    site = subprocess.check_output([str(python), '-I', '-c',
                                    'import sysconfig; print(sysconfig.get_path("purelib"))'],
                                   text=True).strip()
    return str(python), pathlib.Path(site)


def _record(site, name, package, entry):
    normalized = name.replace('-', '_')
    meta = normalized + '-0.0.1.dist-info'
    data = {package + '/__init__.py': b'', package + '/' + entry: b'# synthetic test\n',
            meta + '/METADATA': ('Name: ' + name + '\nVersion: 0.0.1\n').encode()}
    rows = []
    for key, raw in data.items():
        p = site / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')
        rows.append(f'{key},sha256={digest},{len(raw)}')
    (site / meta / 'RECORD').write_text('\n'.join(rows) + '\n' + meta + '/RECORD,,\n', encoding='utf-8')


@pytest.fixture(scope='module')
def environments(tmp_path_factory):
    root = tmp_path_factory.mktemp('math-t-runtime')
    m, ms = _environment(root / 'math')
    t, ts = _environment(root / 'terminan')
    _record(ms, 'math-sdk', 'math_backtest', '__main__.py')
    _record(ms, 'unified-terminan', 'terminan', 'server.py')
    _record(ts, 'unified-terminan', 'terminan', 'server.py')
    return root, m, ms, t, ts


def test_distinct_installed_runtime_records(environments):
    root, m, _, t, _ = environments
    # An inherited checkout PYTHONPATH cannot replace the isolated origin.
    a, b = verify_runtime_pair(m, t, {**os.environ, 'PYTHONPATH': str(root)}, root)
    assert a['prefix'] != b['prefix']
    assert a['distribution'] == 'math-sdk' and b['distribution'] == 'unified-terminan'


def test_same_environment_alias_is_refused(environments):
    root, m, _, _, _ = environments
    exe = pathlib.Path(m)
    alias = str(exe.parent / '..' / exe.parent.name / exe.name)
    assert alias != m
    with pytest.raises(AssertionError, match='share one virtual environment'):
        verify_runtime_pair(m, alias, dict(os.environ), root)


def test_changed_entrypoint_record_is_refused(environments):
    root, m, _, t, ts = environments
    p = ts / 'terminan/server.py'
    original = p.read_bytes()
    try:
        p.write_bytes(b'# changed after installation\n')
        with pytest.raises(AssertionError, match='installed RECORD hash mismatch'):
            verify_runtime_pair(m, t, dict(os.environ), root)
    finally:
        p.write_bytes(original)
