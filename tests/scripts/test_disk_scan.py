import os
import runpy
from pathlib import Path

import pytest

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts' / 'disk_scan.py'))
scan = MODULE['scan']


def test_totals_links_exclusion_and_sparse_file(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    ordinary = data / 'ordinary'
    ordinary.write_bytes(b'x' * 8192)
    os.link(ordinary, data / 'hardlink')
    (data / 'loop').symlink_to(tmp_path, target_is_directory=True)
    sparse = data / 'sparse'
    with sparse.open('wb') as stream:
        stream.truncate(8 * 1024 * 1024)
    ignored = tmp_path / 'ignored'
    ignored.mkdir()
    (ignored / 'file').write_bytes(b'ignored')
    result = scan(tmp_path, excludes=['ignored'], progress=False)
    expected = ordinary.stat().st_blocks * 512 + sparse.stat().st_blocks * 512
    assert result['allocated'] == expected
    assert result['logical'] == 8192 + 8 * 1024 * 1024
    assert result['files'] == 2
    assert result['hardlinks_skipped'] == 1
    assert result['symlinks_skipped'] == 1
    assert result['excluded'] == 1
    assert result['children'][0]['allocated'] == expected


def test_top_and_html_escape(tmp_path):
    for index in range(1, 5):
        (tmp_path / f'<file{index}>').write_bytes(b'x' * (8192 * index))
    result = scan(tmp_path, top=2, progress=False)
    assert len(result['largest_files']) == 2
    assert result['largest_files'][0]['logical'] == 8192 * 4
    output = MODULE['render_html'](result)
    assert '&lt;file4&gt;' in output
    assert '<file4>' not in output


def test_permission_errors_are_reported(tmp_path, monkeypatch):
    denied = tmp_path / 'denied'
    denied.mkdir()
    original = os.scandir

    def scandir(path):
        if Path(path) == denied:
            raise PermissionError('test denied')
        return original(path)

    monkeypatch.setattr(os, 'scandir', scandir)
    result = scan(tmp_path, progress=False)
    assert result['errors'] == 1
    assert result['error_samples'][0]['path'] == str(denied)


def test_advice_and_invalid_root(tmp_path):
    cache = tmp_path / '.cache'
    cache.mkdir()
    (cache / 'data').write_bytes(b'x' * 8192)
    result = scan(tmp_path, progress=False)
    assert result['suggestions'][0]['category'] == '缓存'
    with pytest.raises(ValueError):
        scan(cache / 'data', progress=False)


def test_interrupted_scan_keeps_collected_totals(tmp_path, monkeypatch):
    nested = tmp_path / 'parent' / 'child'
    nested.mkdir(parents=True)
    (nested / 'file').write_bytes(b'x' * 8192)
    original = os.scandir

    class InterruptedEntries:
        def __enter__(self):
            self.entries = original(nested)
            return self

        def __exit__(self, *args):
            self.entries.close()

        def __iter__(self):
            yield next(self.entries)
            raise KeyboardInterrupt

    monkeypatch.setattr(os, 'scandir', lambda p: InterruptedEntries() if Path(p) == nested else original(p))
    result = scan(tmp_path, progress=False)
    assert result['interrupted']
    assert result['allocated'] == (nested / 'file').stat().st_blocks * 512
    assert result['logical'] == 8192


def test_source_modules_are_not_cleanup_candidates(tmp_path):
    advice = MODULE['advice']
    assert advice(tmp_path / 'Engine' / 'Source' / 'Logs') is None
    assert advice(tmp_path / 'lib' / 'python3.11' / 'venv') is None
    assert advice(tmp_path / '.openclaw' / 'logs')[1] == '日志'
