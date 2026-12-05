"""在线缩容核心逻辑测试。

覆盖:
  * 尾部全零 -> 原地截断成功,容量/表观长度/实际占用变化,旧块号越界;
  * 尾部含非零块 -> 拒绝并报块号,镜像仍按原容量读写;
  * 检查期间保留区照常读写,不受任何门控;
  * 尾部写入默认忙拒绝;放行后写入结果纳入截断判断(零写仍截断、非零写拒绝);
  * 缩容与零块整理同一时间只运行一项;
  * 缩容成功后,此前排队的写入不能把文件写长(IO 锁内容量复核);
  * keep_blocks 参数校验。
"""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from core import (  # noqa: E402
    BLOCK_SIZE,
    BlockError,
    DiskCoordinator,
    DiskImage,
    ReclaimBusyError,
    SHRINK_CHECKING,
    SHRINK_REJECTED,
    SHRINK_SUCCESS,
    SHRINK_TRUNCATING,
)


def make_image(path, blocks, zero_range):
    with open(path, "wb") as f:
        for b in range(blocks):
            if zero_range[0] <= b < zero_range[1]:
                f.write(b"\x00" * BLOCK_SIZE)
            else:
                f.write(bytes([0xA5]) * BLOCK_SIZE)


class ShrinkCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "disk.img")
        # 32 块,块 20..31 为全零尾部
        make_image(self.path, 32, (20, 32))
        self.img = DiskImage(self.path)
        self.coord = DiskCoordinator(self.img)
        self.shrink = self.coord.shrink

    def tearDown(self):
        self.shrink.join(timeout=5)
        self.tmp.cleanup()

    def _wait_state(self, state, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.shrink.status.state == state:
                return
            time.sleep(0.01)
        self.fail(f"等不到状态 {state},当前 {self.shrink.status.state}")

    def test_01_success_truncates_in_place(self):
        before_size = os.path.getsize(self.path)
        before_alloc = self.img.blocks_on_disk_bytes()
        self.shrink.start(keep_blocks=20)
        self.shrink.join(timeout=10)

        snap = self.shrink.snapshot()
        self.assertEqual(snap["state"], SHRINK_SUCCESS)
        self.assertEqual(snap["blocks_before"], 32)
        self.assertEqual(snap["blocks_after"], 20)
        self.assertEqual(snap["removed_blocks"], 12)

        # 文件原地缩短:表观长度、实时容量、块数都按新容量工作
        self.assertEqual(os.path.getsize(self.path), 20 * BLOCK_SIZE)
        self.assertEqual(self.img.size, 20 * BLOCK_SIZE)
        self.assertEqual(self.img.block_count, 20)
        self.assertEqual(before_size - os.path.getsize(self.path), 12 * BLOCK_SIZE)
        # 实际占用随截断下降
        self.assertLessEqual(self.img.blocks_on_disk_bytes(), before_alloc)

        # 保留区数据不变,读得回
        self.assertEqual(self.img.read_block(0), bytes([0xA5]) * BLOCK_SIZE)
        self.assertEqual(self.img.read_block(19), bytes([0xA5]) * BLOCK_SIZE)
        # 旧尾部块号现在越界,页面/块读写均按新容量
        with self.assertRaises(BlockError):
            self.img.read_block(20)
        with self.assertRaises(BlockError):
            self.img.read_block(31)

    def test_02_nonzero_tail_rejected_reports_block_and_keeps_capacity(self):
        # 在尾部块 25 写入非零数据
        self.img.write_block(25, bytes([0x7E]) * BLOCK_SIZE)
        size_before = os.path.getsize(self.path)

        self.shrink.start(keep_blocks=20)
        self.shrink.join(timeout=10)
        snap = self.shrink.snapshot()

        self.assertEqual(snap["state"], SHRINK_REJECTED)
        self.assertIn(25, snap["nonzero_tail_blocks"])
        # 失败后仍按原容量读写
        self.assertEqual(os.path.getsize(self.path), size_before)
        self.assertEqual(self.img.block_count, 32)
        self.assertEqual(
            self.img.read_block(25), bytes([0x7E]) * BLOCK_SIZE
        )
        self.img.write_block(26, bytes([0x11]) * BLOCK_SIZE)
        self.assertEqual(self.img.read_block(26), bytes([0x11]) * BLOCK_SIZE)

    def test_03_keep_region_rw_during_check(self):
        # 用测试闸门把缩容停在截断前
        gate = threading.Event()
        self.shrink._before_truncate = gate
        self.shrink.start(keep_blocks=20)
        self._wait_state(SHRINK_TRUNCATING)

        # 检查期间保留区(块 < 20)照常读写,不被门控拦截
        payload = bytes([0x33]) * BLOCK_SIZE
        r = self.coord.write_block(5, payload, "wait")
        self.assertTrue(r["written"])
        self.assertEqual(self.img.read_block(5), payload)
        gate.set()
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)
        # 保留区写入在缩容后依然读得回
        self.assertEqual(self.img.read_block(5), payload)

    def test_04_tail_write_busy_rejected_by_default(self):
        gate = threading.Event()
        self.shrink._before_truncate = gate
        self.shrink.start(keep_blocks=20)
        self._wait_state(SHRINK_CHECKING)

        # 默认不放行:尾部写入忙拒绝,不写入
        r = self.coord.write_block(22, bytes([0x99]) * BLOCK_SIZE, "wait")
        self.assertTrue(r["busy"])
        self.assertFalse(r["written"])
        self.assertGreaterEqual(self.shrink.status.busy_rejected, 1)
        # 块 22 仍是零块,没有被写
        self.assertEqual(self.img.read_block(22), b"\x00" * BLOCK_SIZE)

        gate.set()
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)
        # 缩容后块 22 已不存在
        with self.assertRaises(BlockError):
            self.img.read_block(22)

    def test_05_allowed_tail_zero_write_still_truncates(self):
        gate = threading.Event()
        self.shrink._before_truncate = gate
        # 放行尾部写入
        self.shrink.start(keep_blocks=20, allow_tail_write=True)
        self._wait_state(SHRINK_CHECKING)

        # 放行后向尾部写全零:纳入判断,仍是零块,应继续截断
        r = self.coord.write_block(21, b"\x00" * BLOCK_SIZE, "wait")
        self.assertTrue(r["written"])
        self.assertIn(21, self.shrink.status.tail_writes)
        gate.set()
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)
        self.assertEqual(self.img.block_count, 20)

    def test_06_allowed_tail_nonzero_write_rejects_truncation(self):
        gate = threading.Event()
        self.shrink._before_truncate = gate
        self.shrink.start(keep_blocks=20, allow_tail_write=True)
        self._wait_state(SHRINK_CHECKING)

        # 放行后向尾部写非零:截断前复核必须发现并拒绝
        r = self.coord.write_block(24, bytes([0xC7]) * BLOCK_SIZE, "wait")
        self.assertTrue(r["written"])
        gate.set()
        self.shrink.join(timeout=10)

        snap = self.shrink.snapshot()
        self.assertEqual(snap["state"], SHRINK_REJECTED)
        self.assertIn(24, snap["nonzero_tail_blocks"])
        # 镜像保持原容量,写入的数据读得回
        self.assertEqual(self.img.block_count, 32)
        self.assertEqual(
            self.img.read_block(24), bytes([0xC7]) * BLOCK_SIZE
        )

    def test_07_shrink_and_reclaim_mutual_exclusion(self):
        gate = threading.Event()
        self.shrink._before_truncate = gate
        self.shrink.start(keep_blocks=20)
        self._wait_state(SHRINK_TRUNCATING)

        # 缩容运行中,零块整理不得启动
        with self.assertRaises(ReclaimBusyError):
            self.coord.reclaim.start()
        gate.set()
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)

        # 缩容结束后整理可以启动(扫描后会暂停)
        self.coord.reclaim.start()
        deadline = time.time() + 5
        while self.coord.reclaim.status.state != "paused" and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.coord.reclaim.status.state, "paused")
        # 整理运行中,缩容不得启动
        with self.assertRaises(ReclaimBusyError):
            self.shrink.start(keep_blocks=10)
        self.coord.reclaim.cancel()
        self.coord.reclaim.join(timeout=5)

    def test_08_queued_write_cannot_extend_file_after_shrink(self):
        """此前排队的写入不能把文件写长。

        构造:一个写块 25 的请求先拿到块锁,再启动缩容;缩容截断时在
        image IO 锁处排队。等缩容完成后写线程恢复,必须因新容量复核
        失败而拒绝,文件长度保持 20 块,不会被 seek+write 重新写长。
        """
        block_lock = self.coord.locks.lock_for(25)
        acquired = threading.Event()
        release = threading.Event()

        def hold_then_write():
            with block_lock:
                acquired.set()
                release.wait(timeout=10)
            # 锁释放后再走协调器写(此时缩容应已完成)
            try:
                self.coord.write_block(25, bytes([0x55]) * BLOCK_SIZE, "wait")
            except BlockError:
                pass

        t = threading.Thread(target=hold_then_write)
        t.start()
        self.assertTrue(acquired.wait(timeout=5))

        # 缩容正常截断(不依赖块锁);写线程在 release 后才恢复,
        # 此时容量已更新,协调器/image 的容量复核必须拒绝该写
        self.shrink.start(keep_blocks=20)
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)

        release.set()
        t.join(timeout=10)

        # 文件没有被排队写长
        self.assertEqual(os.path.getsize(self.path), 20 * BLOCK_SIZE)
        self.assertEqual(self.img.block_count, 20)
        with self.assertRaises(BlockError):
            self.img.read_block(25)

    def test_09_image_io_lock_recheck_rejects_stale_offset_directly(self):
        """直接验证 image 层:截断后旧块号写入在 IO 锁内被拒,文件不增长。"""
        self.shrink.start(keep_blocks=20)
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)

        with self.assertRaises(BlockError):
            self.img.write_block(20, bytes([0x01]) * BLOCK_SIZE)
        self.assertEqual(os.path.getsize(self.path), 20 * BLOCK_SIZE)

    def test_10_invalid_keep_blocks(self):
        with self.assertRaises(BlockError):
            self.shrink.start(32)          # 必须小于当前块数
        with self.assertRaises(BlockError):
            self.shrink.start(-1)
        with self.assertRaises(BlockError):
            self.shrink.start(99)
        # 被拒绝后没有残留运行态,操作锁已释放,可再次启动
        self.shrink.start(keep_blocks=20)
        self.shrink.join(timeout=10)
        self.assertEqual(self.shrink.status.state, SHRINK_SUCCESS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
