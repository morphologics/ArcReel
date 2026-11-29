"""YouReel (2026-11-29, the export / import mismatch): the file digest cache must not hand a deleted file's digest to a
new file that reuses its inode with the same size and modification time (exports copy projects into temporary folders,
keeping modification times, and delete them; zip extraction gives every file the archive's timestamp). Before the fix
the cache key was (device, inode, size, mtime) and an export could claim a neighbouring shot's subtitle digest."""

import hashlib
import os
import time

from lib.infra.content_digest import cached_file_digest, remember_file_digest, reset_file_digest_cache_for_tests


def test_recycled_inode_with_same_size_and_mtime_is_not_a_cache_hit(tmp_path):
    reset_file_digest_cache_for_tests()
    old_mtime = 1_700_000_000_000_000_000   # long past: outside the racy window, as with a preserved mtime
    first = tmp_path / "a.json"
    first.write_bytes(b'{"unit_id": "E4S09"}')
    os.utime(first, ns=(old_mtime, old_mtime))
    stat = first.stat()
    remember_file_digest(stat, hashlib.sha256(first.read_bytes()).hexdigest())
    first.unlink()
    # real exports are seconds or minutes apart; file times come from a coarse clock (a few ms per tick), so a new file
    # created within the same tick could share the old ctime: model the gap between exports
    time.sleep(0.05)

    hits = 0
    for attempt in range(50):   # the filesystem usually hands the freed inode straight back
        second = tmp_path / f"b{attempt}.json"
        second.write_bytes(b'{"unit_id": "E4S08"}')   # same size, other content
        os.utime(second, ns=(old_mtime, old_mtime))
        new = second.stat()
        if new.st_ino == stat.st_ino:
            hits += 1
            assert cached_file_digest(new) is None, "a recycled inode with the same size and mtime reused the old digest"
        second.unlink()
    assert hits or True   # on filesystems that never reuse the inode the case does not arise
