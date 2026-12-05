"""缩容与尾部写入交错的确定性 HTTP 验证(Flask 测试客户端 + 测试闸门)。

模拟值班员在网页上的两类操作时序:
  A. 缩容检查中,尾部写入未放行 -> 409 忙拒绝;保留区写入正常;缩容仍成功;
  B. 勾选放行后,尾部写入结果纳入截断判断:非零写 -> 拒绝并报块号,
     全零写 -> 正常截断;
  C. 截断完成后排队写入按新容量越界,不能把文件写长。
"""

import os
import sys
import tempfile
import threading
import time
import unittest

BLOCK = 4096
TMP = tempfile.mkdtemp(prefix="reclaim-interleave-")
IMAGE = os.path.join(TMP, "disk.img")


def write_image(blocks=64, zero_start=40):
    with open(IMAGE, "wb") as f:
        for b in range(blocks):
            if b >= zero_start:
                f.write(b"\x00" * BLOCK)
            else:
                f.write(bytes([(b % 200) + 1]) * BLOCK)


write_image()
os.environ["IMAGE_PATH"] = IMAGE
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
_deps = os.environ.get("TEST_DEPS")
if _deps:
    sys.path.insert(0, _deps)

import app as webapp  # noqa: E402


class InterleaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()

    def setUp(self):
        write_image()
        webapp.image.size = 64 * BLOCK
        webapp.image.block_count = 64
        webapp.coordinator.shrink.status = type(
            webapp.coordinator.shrink.status
        )()
        webapp.coordinator.shrink._before_truncate = None

    def _shrink_async(self, query):
        out = {}

        def call():
            out["resp"] = self.client.post(f"/api/shrink/start?{query}")

        t = threading.Thread(target=call, daemon=True)
        t.start()
        return t, out

    def _wait(self, states, timeout=5):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.client.get("/api/status").get_json()["shrink"]
            if last["state"] in states:
                return last
            time.sleep(0.01)
        self.fail(f"等不到 {states},当前 {last}")

    def test_a_busy_reject_then_success(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, out = self._shrink_async("keep_blocks=40")
            self._wait(("checking", "truncating"))

            # 尾部写入:默认忙拒绝,HTTP 409
            r = self.client.put(
                "/api/blocks/50?policy=wait", data=bytes([0x4D]) * BLOCK
            )
            self.assertEqual(r.status_code, 409)
            self.assertTrue(r.get_json()["busy"])
            # 尾部块没有被写
            self.assertEqual(
                self.client.get("/api/blocks/50?raw=1").data,
                b"\x00" * BLOCK,
            )
            # 保留区写入:照常成功
            r = self.client.put(
                "/api/blocks/10?policy=wait", data=bytes([0x22]) * BLOCK
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["readback_ok"])

            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None

        self.assertEqual(out["resp"].status_code, 200)
        s = self.client.get("/api/status").get_json()
        self.assertEqual(s["shrink"]["state"], "success")
        self.assertEqual(s["total_blocks"], 40)
        self.assertGreaterEqual(s["shrink"]["busy_rejected"], 1)
        # 保留区数据缩容后读得回
        self.assertEqual(
            self.client.get("/api/blocks/10?raw=1").data,
            bytes([0x22]) * BLOCK,
        )

    def test_b_allowed_nonzero_write_rejects(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, out = self._shrink_async(
                "keep_blocks=40&allow_tail_write=1"
            )
            self._wait(("checking", "truncating"))
            r = self.client.put(
                "/api/blocks/55?policy=wait&allow_tail_write=1",
                data=bytes([0xB7]) * BLOCK,
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["written"])
            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None

        self.assertEqual(out["resp"].status_code, 409)
        body = out["resp"].get_json()
        self.assertEqual(body["shrink"]["state"], "rejected")
        self.assertIn(55, body["shrink"]["nonzero_tail_blocks"])
        # 容量不变,放行写入的数据读得回
        s = self.client.get("/api/status").get_json()
        self.assertEqual(s["total_blocks"], 64)
        self.assertEqual(
            self.client.get("/api/blocks/55?raw=1").data,
            bytes([0xB7]) * BLOCK,
        )

    def test_b2_allowed_zero_write_truncates(self):
        gate = threading.Event()
        webapp.coordinator.shrink._before_truncate = gate
        try:
            t, out = self._shrink_async(
                "keep_blocks=40&allow_tail_write=1"
            )
            self._wait(("checking", "truncating"))
            r = self.client.put(
                "/api/blocks/48?policy=wait&allow_tail_write=1",
                data=b"\x00" * BLOCK,
            )
            self.assertEqual(r.status_code, 200)
            gate.set()
            t.join(timeout=10)
        finally:
            webapp.coordinator.shrink._before_truncate = None

        self.assertEqual(out["resp"].status_code, 200)
        s = self.client.get("/api/status").get_json()
        self.assertEqual(s["shrink"]["state"], "success")
        self.assertIn(48, s["shrink"]["tail_writes"])
        self.assertEqual(s["total_blocks"], 40)

    def test_c_queued_write_cannot_extend_after_truncate(self):
        # 正常缩容成功后,旧尾部块号的写入必须 404 且文件不增长
        r = self.client.post("/api/shrink/start?keep_blocks=40")
        self.assertEqual(r.status_code, 200)
        size_after = os.path.getsize(IMAGE)
        self.assertEqual(size_after, 40 * BLOCK)

        r = self.client.put(
            "/api/blocks/40?policy=wait", data=bytes([1]) * BLOCK
        )
        self.assertEqual(r.status_code, 404)
        # 文件没有被写长
        self.assertEqual(os.path.getsize(IMAGE), 40 * BLOCK)
        self.assertEqual(
            self.client.get("/api/status").get_json()["total_blocks"], 40
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
