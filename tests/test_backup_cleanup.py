"""Unit tests for old-backup cleanup in scripts/backup_to_baidu.py.

Regression: cleanup_old_backups() sorted by a "mtime" field that the Baidu
list API never returns (real fields are server_mtime / local_mtime), so the
sort key was constant, the sort was a no-op and the list stayed in API order
(oldest first). backup_files[keep_count:] then selected the NEWEST backups
and deleted them -- including the file that had just been uploaded. Result:
every weekly backup since 2026-10-11 was uploaded and immediately deleted.

All network calls are mocked.
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backup_to_baidu
from backup_to_baidu import cleanup_old_backups

BACKUP_DIR = "/apps/bypy/证券数据备份"

# Field shape copied from a real xpan/file?method=list response: no "mtime".
def _entry(name, server_mtime):
    return {
        "fs_id": server_mtime,
        "path": f"{BACKUP_DIR}/{name}",
        "server_filename": name,
        "server_mtime": server_mtime,
        "local_mtime": server_mtime - 1,
        "size": 6_000_000_000,
        "isdir": 0,
    }


# Ascending by time, exactly as the API returns them (order=time).
REMOTE_LIST = [
    _entry("baostock_backup_20260812_150837.tar.gz", 1786544323),
    _entry("baostock_backup_20260816_140001.tar.gz", 1786885754),
    _entry("baostock_backup_20260823_140001.tar.gz", 1787490667),
    _entry("baostock_backup_20260830_140001.tar.gz", 1788095394),
    _entry("baostock_backup_20260906_140002.tar.gz", 1788700287),
    _entry("baostock_backup_20261002_173258.tar.gz", 1790960866),
    _entry("baostock_backup_20261004_140001.tar.gz", 1791120147),
    _entry("baostock_backup_20261122_140001.tar.gz", 1795068001),  # just uploaded
]


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _run_cleanup(post_response, keep_count=7):
    with patch.object(backup_to_baidu.requests, "get",
                      return_value=FakeResp({"errno": 0, "list": REMOTE_LIST})), \
         patch.object(backup_to_baidu.requests, "post",
                      return_value=FakeResp(post_response)) as post:
        deleted = cleanup_old_backups("token", BACKUP_DIR, keep_count)
    deleted_names = [json.loads(call.kwargs["data"]["filelist"])[0].split("/")[-1]
                     for call in post.call_args_list]
    return deleted, deleted_names


def test_cleanup_deletes_oldest_not_the_just_uploaded_file():
    """With 8 backups and keep=7, the single file deleted must be the OLDEST
    one. The just-uploaded newest file must survive."""
    deleted, deleted_names = _run_cleanup({"errno": 0})

    assert deleted == 1
    assert deleted_names == ["baostock_backup_20260812_150837.tar.gz"]
    assert "baostock_backup_20261122_140001.tar.gz" not in deleted_names


def test_cleanup_keeps_the_n_newest_backups():
    """With 5 backups and keep=3, the 2 oldest are deleted and the 3 newest kept."""
    entries = [
        _entry(f"baostock_backup_202611{i:02d}_140001.tar.gz", 1790000000 + i)
        for i in (1, 8, 15, 22, 29)
    ]
    with patch.object(backup_to_baidu.requests, "get",
                      return_value=FakeResp({"errno": 0, "list": entries})), \
         patch.object(backup_to_baidu.requests, "post",
                      return_value=FakeResp({"errno": 0})) as post:
        deleted = cleanup_old_backups("token", BACKUP_DIR, keep_count=3)
    deleted_names = [json.loads(call.kwargs["data"]["filelist"])[0].split("/")[-1]
                     for call in post.call_args_list]

    assert deleted == 2
    # Which files get deleted is the behavior; the order of the delete calls is not.
    assert sorted(deleted_names) == [
        "baostock_backup_20261101_140001.tar.gz",
        "baostock_backup_20261108_140001.tar.gz",
    ]


def test_cleanup_does_not_count_failed_delete():
    """A delete that the API rejects (errno != 0) must not be counted as done."""
    deleted, deleted_names = _run_cleanup({"errno": -6, "request_id": 1})

    assert len(deleted_names) == 1  # it still attempted once
    assert deleted == 0
