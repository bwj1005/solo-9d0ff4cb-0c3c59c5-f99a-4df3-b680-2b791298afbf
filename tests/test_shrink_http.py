"""在线缩容的 HTTP(Flask 栈)测试。

覆盖:
  * 成功缩容:POST /api/shrink/start 后状态、容量、状态接口与块越界;
  * 非零尾部拒绝:409 + nonzero_tail_blocks,镜像仍按原容量读写;
  * 检查期间尾部写入默认 409 忙拒绝;放行后写入纳入截断判断;
  * 保留区写入在检查期间正常;
  * 与零块整理互相 409 拒绝;
  * 参数校验与状态接口 shrink 字段。
"""

import os
import sys
import tempfile
import threading
import time
import unittest

BLOCK = 4096
TMP = tempfile.mkdtemp(prefix="reclaim-shrink-web-")
IMAGE = os.path.join(TMP, "disk.img")


def write_image(blocks=48, zero_start=30):
    """写全尺寸镜像:块 0..zero_start-1 非零,其后全零尾部。"""
    with open(IMAGE, "wb") as f:
        for b in range(blocks):
            if b >= zero_start:
                f.write(b"\x00" * BLOCK)
            else:
                f.write(bytes([(b % 200) + 1]) * BLOCK)


# 先造镜像再导入 app(app 导入时即绑定镜像路径)
write_image()

os.environ["IMAGE_PATH"] = IMAGE
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
_deps = os.environ.get("TEST_DEPS")
if _deps:
    sys.path.insert(0, _deps)

import app as webapp  # noqa: E402


def rebuild_image(blocks=48, zero_start=30):
    """重建全尺寸镜像并把内存中的容量对象复位。"""
    write_image(blocks, zero_start)
    webapp.image.size = blocks * BLOCK
    webapp.image.block_count = blocks
    webapp.coordinator.shrink.status = type(webapp.coordinator.shrink.status)()


class ShrinkHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()

    def setUp(self):
        # 每个用例独立镜像,避免上一个用例的截断/脏块串扰
        st = self.client.get("/api/status").get_json()
        if st["state"] in ("scanning", "paused", "reclaiming"):
            self.client.post("/api/reclaim/cancel")
        rebuild_image()
        self.assertEqual(
            self.client.get("/api/status").get_json()["total_blocks"], 48
        )

    def _start_shrink_async(self, query):
        """后台发起缩容请求(带闸门时路由会阻塞到闸门释放)。"""
        result = {}

        def call():
            result["resp"] = self.client.post(f"/api/shrink/start?{query}")

        t = threading.Thread(target=call, daemon=True)
        t.start()
        return t, result

    def _wait_shrink_state(self, states, timeout=5):
        deadline = time.time() + timeout
        st = None
        while time.time() < deadline:
            st = self.client.get("/api/status").get_json()["shrink"]
            if st["state"] in states:
                return st
            time.sleep(0.01)
        self.fail(f"等不到 {states},当前 {st and st['state']}")

    def test_01_status_contains_shrink_section(self):
        r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        s = r.get_json()
        self.assertIn("shrink", s)
        self.assertEqual(s["shrink"]["state"], "idle")
        self.assertEqual(s["total_blocks"], 48)

    def test_02_success_shrink_over_http(self):
        r = self.client.post("/api/shrink/start?keep_blocks=30")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["state"], "success")
        self.assertEqual(body["removed_blocks"], 18)
        self.assertEqual(body["blocks_after"], 30)

        # 页面/状态接口按新容量工作
        s = self.client.get("/api/status").get_json()
        self.assertEqual(s["total_blocks"], 30)
        self.assertEqual(s["image_size"], 30 * BLOCK)

        # 旧尾部块号读写均越界
        self.assertEqual(self.client.get("/api/blocks/30").status_code, 404)
        put = self.client.put(
            "/api/blocks/30?policy=wait", data=bytes([1]) * BLOCK
        )
        self.assertEqual(put.status_code, 404)
        # 保留区仍可读写
        self.assertEqual(
            self.client.get("/api/blocks/0?raw=1").data,
            bytes([1]) * BLOCK,
        )

    def test_03_nonzero_tail_rejected_with_block_numbers(self):
        # 先写脏一个尾部块,再请求缩到 40 块(尾部 40..47)
        self.client.put(
            "/api/blocks/44?policy=wait", data=bytes([0x7E]) * BLOCK
        )
        r = self.client.post("/api/shrink/start?keep_blocks=40")
        self.assertEqual(r.status_code, 409)
        body = r.get_json()
        self.assertIn("shrink", body)
        self.assertEqual(body["shrink"]["state"], "rejected")
        self.assertIn(44, body["shrink"]["nonzero_tail_blocks"])

        # 缩容失败后仍按原容量读写
        s = self.client.get("/api/status").get_json()
        self.assertEqual(s["total_blocks"], 48)
        self.assertEqual(s["image_size"], 48 * BLOCK)
        self.assertEqual(
            self.client.get("/api/blocks/44?raw=1").data,
            bytes([0x7E]) * BLOCK,
        )

    def test_04_tail_write_busy_and_keep_region_rw(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, result = self._start_shrink_async("keep_blocks=40")
            self._wait_shrink_state(("checking", "truncating"))

            # 默认:尾部写入 409 忙拒绝
            r = self.client.put(
                "/api/blocks/42?policy=wait", data=bytes([0x21]) * BLOCK
            )
            self.assertEqual(r.status_code, 409)
            self.assertTrue(r.get_json().get("busy"))
            # 尾部块未被写
            self.assertEqual(
                self.client.get("/api/blocks/42?raw=1").data,
                b"\x00" * BLOCK,
            )

            # 保留区写入不受影响
            r = self.client.put(
                "/api/blocks/3?policy=wait", data=bytes([0x22]) * BLOCK
            )
            self.assertTrue(r.get_json()["readback_ok"])

            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None
        self.assertEqual(result["resp"].status_code, 200)
        st = self.client.get("/api/status").get_json()
        self.assertEqual(st["total_blocks"], 40)
        self.assertGreaterEqual(st["shrink"]["busy_rejected"], 1)
        # 保留区写入缩容后仍读得回
        self.assertEqual(
            self.client.get("/api/blocks/3?raw=1").data,
            bytes([0x22]) * BLOCK,
        )

    def test_05_allowed_tail_nonzero_write_rejects(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, result = self._start_shrink_async(
                "keep_blocks=30&allow_tail_write=1"
            )
            self._wait_shrink_state(("checking", "truncating"))

            # 放行后向尾部写非零:复核应拒绝截断
            r = self.client.put(
                "/api/blocks/35?policy=wait&allow_tail_write=1",
                data=bytes([0xAB]) * BLOCK,
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["written"])

            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None
        self.assertEqual(result["resp"].status_code, 409)
        st = self.client.get("/api/status").get_json()
        self.assertEqual(st["shrink"]["state"], "rejected")
        self.assertIn(35, st["shrink"]["nonzero_tail_blocks"])
        # 容量不变,写入的数据读得回
        self.assertEqual(st["total_blocks"], 48)
        self.assertEqual(
            self.client.get("/api/blocks/35?raw=1").data,
            bytes([0xAB]) * BLOCK,
        )

    def test_06_allowed_tail_zero_write_still_succeeds(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, result = self._start_shrink_async(
                "keep_blocks=30&allow_tail_write=1"
            )
            self._wait_shrink_state(("checking", "truncating"))
            # 放行写全零:判断仍为零,继续截断
            r = self.client.put(
                "/api/blocks/33?policy=wait&allow_tail_write=1",
                data=b"\x00" * BLOCK,
            )
            self.assertEqual(r.status_code, 200)
            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None
        self.assertEqual(result["resp"].status_code, 200)
        st = self.client.get("/api/status").get_json()
        self.assertEqual(st["shrink"]["state"], "success")
        self.assertIn(33, st["shrink"]["tail_writes"])
        self.assertEqual(st["total_blocks"], 30)

    def test_07_mutual_exclusion_with_reclaim(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, _ = self._start_shrink_async("keep_blocks=32")
            self._wait_shrink_state(("checking", "truncating"))
            # 缩容中启动整理 -> 409
            r = self.client.post("/api/reclaim/start?policy=wait")
            self.assertEqual(r.status_code, 409)
            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None
        st = self.client.get("/api/status").get_json()
        self.assertEqual(st["shrink"]["state"], "success")
        self.assertEqual(st["total_blocks"], 32)

        # 反过来:整理运行中启动缩容 -> 409
        r = self.client.post("/api/reclaim/start?policy=wait")
        self.assertEqual(r.status_code, 200)
        self._wait_reclaim_state("paused")
        r = self.client.post("/api/shrink/start?keep_blocks=16")
        self.assertEqual(r.status_code, 409)
        self.client.post("/api/reclaim/cancel")

    def _wait_reclaim_state(self, state, timeout=5):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.client.get("/api/status").get_json()
            if last["state"] == state:
                return
            time.sleep(0.01)
        self.fail(f"等不到整理状态 {state},当前 {last and last['state']}")

    def test_08_invalid_params(self):
        r = self.client.post("/api/shrink/start")
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/shrink/start?keep_blocks=abc")
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/shrink/start?keep_blocks=9999")
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/shrink/start?keep_blocks=48")  # 不能等于当前块数
        self.assertEqual(r.status_code, 400)
        # 非法请求未改变容量
        self.assertEqual(
            self.client.get("/api/status").get_json()["total_blocks"], 48
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
