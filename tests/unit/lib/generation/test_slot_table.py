"""Pure in-memory unit tests for the SlotTable occupancy ledger.

Capacity-agnostic, passive data structure: register / promote / release / has_room / drain_finished /
occupied_providers / active_task_ids / all_active_tasks. Uses ``loop.create_future()`` to make dummy executors.
"""

import asyncio

from lib.generation.generation_worker import SlotTable


def _pending_future() -> asyncio.Future:
    """An unfinished future (simulating a running task)."""
    return asyncio.get_running_loop().create_future()


def _done_future() -> asyncio.Future:
    """A finished future (simulating a done task)."""
    f = asyncio.get_running_loop().create_future()
    f.set_result(None)
    return f


class TestSlotTable:
    async def test_register_counts_toward_occupied_and_has_room(self):
        """① Capacity bookkeeping: register → occupied / has_room (capacity passed in by the caller)."""
        st = SlotTable()
        st.register("p", "image", "t1", _pending_future())
        assert st.occupied("p", "image") == 1
        assert st.has_room("p", "image", 2) is True
        assert st.has_room("p", "image", 1) is False
        assert st.has_room("p", "image", 0) is False

    async def test_pending_counts_toward_capacity(self):
        """② pending counts toward capacity: pending=1, cap=1 → has_room False."""
        st = SlotTable()
        st.register("p", "video", "t1", _pending_future(), pending=True)
        assert st.occupied("p", "video") == 1
        assert st.has_room("p", "video", 1) is False

    async def test_register_release_idempotent(self):
        """③ Register/release are idempotent: repeated register overwrites, releasing a nonexistent one is a no-op, releasing twice is idempotent."""
        st = SlotTable()
        f1 = _pending_future()
        f2 = _pending_future()
        st.register("p", "image", "t1", f1)
        st.register("p", "image", "t1", f2)
        assert st.occupied("p", "image") == 1
        assert st.all_active_tasks() == [f2]
        st.release("p", "image", "ghost")
        assert st.occupied("p", "image") == 1
        st.release("p", "image", "t1")
        st.release("p", "image", "t1")
        assert st.occupied("p", "image") == 0
        f1.cancel()

    async def test_capacity_change_does_not_disturb_occupancy_grow(self):
        """④ Changing config does not disturb occupancy, 3→5: the occupancy container is unchanged and extra room appears."""
        st = SlotTable()
        for i in range(3):
            st.register("p", "video", f"t{i}", _pending_future())
        assert st.has_room("p", "video", 3) is False
        assert st.has_room("p", "video", 5) is True
        assert st.occupied("p", "video") == 3

    async def test_capacity_shrink_tolerates_overflow_no_eviction(self):
        """⑤ Changing config does not disturb occupancy, 3→1 overflow tolerated: no room, but the 3 running are never evicted."""
        st = SlotTable()
        for i in range(3):
            st.register("p", "video", f"t{i}", _pending_future())
        assert st.has_room("p", "video", 1) is False
        assert st.occupied("p", "video") == 3
        assert len(st.all_active_tasks()) == 3

    async def test_promote_flips_phase_without_changing_count(self):
        """⑥ promote pending→inflight: occupancy count unchanged; a pending that is done before promote is not drained, only after."""
        st = SlotTable()
        done = _done_future()
        st.register("p", "video", "t1", done, pending=True)
        assert st.drain_finished() == []
        assert st.occupied("p", "video") == 1
        st.promote("p", "video", "t1")
        assert st.occupied("p", "video") == 1
        drained = st.drain_finished()
        assert [tid for tid, _ in drained] == ["t1"]
        assert st.occupied("p", "video") == 0
        st.promote("p", "video", "ghost")

    async def test_drain_finished_only_done_inflight(self):
        """⑦ drain_finished only returns done INFLIGHT; pending and unfinished ones are kept."""
        st = SlotTable()
        done_inflight = _done_future()
        running_inflight = _pending_future()
        done_pending = _done_future()
        st.register("p", "image", "done", done_inflight)
        st.register("p", "image", "running", running_inflight)
        st.register("p", "video", "queued", done_pending, pending=True)

        drained = dict(st.drain_finished())
        assert set(drained) == {"done"}
        assert st.active_task_ids() == {"running", "queued"}
        assert set(st.all_active_tasks()) == {running_inflight, done_pending}
        running_inflight.cancel()

    async def test_active_views_and_clear(self):
        """⑧ active_task_ids / all_active_tasks（pending+inflight）/ clear。"""
        st = SlotTable()
        a = _pending_future()
        b = _pending_future()
        st.register("p", "image", "a", a)
        st.register("p", "video", "b", b, pending=True)
        assert st.active_task_ids() == {"a", "b"}
        assert set(st.all_active_tasks()) == {a, b}
        st.clear()
        assert st.active_task_ids() == set()
        assert st.all_active_tasks() == []
        a.cancel()
        b.cancel()

    async def test_occupied_providers_by_media_and_empty_bucket_pruned(self):
        """⑨ [key] occupied_providers: separated by media; nothing remains after releasing/draining the last occupancy.

        This is the pivot of the pool-full blocklist decision: empty buckets must be pruned, otherwise providers already emptied would
        appear in the blocklist source forever.
        """
        st = SlotTable()
        st.register("p-img", "image", "i1", _pending_future())
        st.register("p-vid", "video", "v1", _pending_future())
        st.register("p-both", "image", "i2", _pending_future())
        st.register("p-both", "video", "v2", _pending_future())

        assert st.occupied_providers("image") == {"p-img", "p-both"}
        assert st.occupied_providers("video") == {"p-vid", "p-both"}

        # Release p-vid's last video occupancy → that provider no longer appears (empty bucket pruned)
        st.release("p-vid", "video", "v1")
        assert st.occupied_providers("video") == {"p-both"}

        # The drain path likewise prunes empty buckets: replace p-both's video with a done INFLIGHT occupancy
        st.release("p-both", "video", "v2")
        st.register("p-both", "video", "v3", _done_future())
        st.drain_finished()
        assert "p-both" not in st.occupied_providers("video")
        assert st.occupied_providers("image") == {"p-img", "p-both"}
