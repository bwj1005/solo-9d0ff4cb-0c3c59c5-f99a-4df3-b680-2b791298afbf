"""RAW 镜像在线整理 / 在线缩容 Web 服务(Flask)。

提供:
  GET  /                  整理 + 缩容控制台页面
  GET  /api/status        镜像、整理与缩容状态(含实际占用字节、跳过块)
  GET  /api/blocks/<n>    读一个 4 KiB 块
  PUT  /api/blocks/<n>    写一个 4 KiB 块
                          (?policy=wait|skip[&allow_tail_write=1])
  POST /api/reclaim/start ?policy=wait|skip   扫描并在释放前暂停
  POST /api/reclaim/pause                    块边界暂停
  POST /api/reclaim/resume                   手动继续
  POST /api/reclaim/cancel                   取消
  POST /api/shrink/start  ?keep_blocks=<n>[&allow_tail_write=1]
                          原地缩容:尾部全零才截断,否则报非零块号拒绝
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from core import (
    BLOCK_SIZE,
    BlockError,
    DiskCoordinator,
    DiskImage,
    ReclaimBusyError,
)

IMAGE_PATH = os.environ.get("IMAGE_PATH", "/data/disk.img")

app = Flask(__name__)
image = DiskImage(IMAGE_PATH)
coordinator = DiskCoordinator(image)
# 向后兼容:历史测试直接引用 manager 与 image 名
manager = coordinator.reclaim


def _error(exc: Exception, status: int = 400, extra: dict | None = None):
    payload = {"error": str(exc)}
    if extra:
        payload.update(extra)
    return jsonify(payload), status


@app.get("/")
def index():
    return render_template(
        "index.html",
        image_path=image.path,
        block_size=BLOCK_SIZE,
    )


@app.get("/api/status")
def status():
    st = manager.snapshot()
    # 容量以镜像实时值为准(缩容成功后 total_blocks 立即变小)
    st["total_blocks"] = image.block_count
    st.update(
        {
            "image_path": image.path,
            "image_size": image.size,
            "allocated_bytes": image.blocks_on_disk_bytes(),
            "block_size": BLOCK_SIZE,
            "shrink": coordinator.shrink.snapshot(),
        }
    )
    return jsonify(st)


@app.get("/api/blocks/<int:block_no>")
def read_block(block_no: int):
    try:
        data = image.read_block(block_no)
    except BlockError as exc:
        return _error(exc, 404)
    # 返回十六进制预览 + 全零标记,完整二进制可用 ?raw=1 取
    if request.args.get("raw") == "1":
        return data, 200, {"Content-Type": "application/octet-stream"}
    preview = data[:32].hex()
    return jsonify(
        {
            "block": block_no,
            "size": len(data),
            "all_zero": not any(data),
            "hex_preview": preview,
            "hex_full": data.hex(),
        }
    )


@app.put("/api/blocks/<int:block_no>")
def write_block(block_no: int):
    policy = request.args.get("policy", "wait")
    if policy not in ("wait", "skip"):
        return _error(BlockError("policy 只能是 wait 或 skip"))
    allow_tail = request.args.get("allow_tail_write", "0") in ("1", "true", "yes")
    data = request.get_data()
    if len(data) != BLOCK_SIZE:
        return _error(
            BlockError(
                f"请求体必须恰好为 {BLOCK_SIZE} 字节,收到 {len(data)} 字节"
            )
        )
    try:
        result = coordinator.write_block(
            block_no, data, policy, allow_tail_write=allow_tail
        )
    except BlockError as exc:
        return _error(exc, 404)
    # 缩容检查中,尾部写入未放行:提示忙,本次不写入
    if result.get("busy"):
        return _error(
            BlockError(
                f"块 {block_no} 位于待裁尾部,缩容检查中写入被忙拒绝;"
                "确认要写请勾选放行(allow_tail_write=1),写入结果将纳入截断判断"
            ),
            409,
            extra={"busy": True, "block": block_no},
        )
    # 写入成功的数据须读得回来:立刻回读校验
    if result["written"]:
        back = image.read_block(block_no)
        result["readback_ok"] = back == data
        if not result["readback_ok"]:
            return jsonify(result), 500
    return jsonify(result)


@app.post("/api/reclaim/start")
def reclaim_start():
    policy = request.args.get("policy", "wait")
    try:
        manager.start(policy=policy)
    except (BlockError, ReclaimBusyError) as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/pause")
def reclaim_pause():
    try:
        manager.pause()
    except BlockError as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/resume")
def reclaim_resume():
    try:
        manager.resume()
    except BlockError as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/cancel")
def reclaim_cancel():
    try:
        manager.cancel()
    except BlockError as exc:
        return _error(exc, 409)
    manager.join(timeout=5)
    return jsonify(manager.snapshot())


@app.post("/api/shrink/start")
def shrink_start():
    """原地缩容:同步等待检查与截断结束(尾部检查很快)。

    成功 -> 200,状态 success;尾部发现非零块 -> 409,状态 rejected 并
    带 nonzero_tail_blocks;与整理互斥冲突 -> 409。
    """
    raw = request.args.get("keep_blocks", request.form.get("keep_blocks"))
    try:
        keep_blocks = int(raw)
    except (TypeError, ValueError):
        return _error(BlockError("keep_blocks 必须是整数块号"))
    allow_tail = request.args.get("allow_tail_write", "0") in ("1", "true", "yes")
    try:
        coordinator.shrink.start(keep_blocks, allow_tail_write=allow_tail)
    except BlockError as exc:
        return _error(exc, 400)
    except ReclaimBusyError as exc:
        return _error(exc, 409)
    coordinator.shrink.join(timeout=30)
    snap = coordinator.shrink.snapshot()
    if snap["state"] == "rejected":
        return _error(
            BlockError(snap["message"]),
            409,
            extra={"shrink": snap},
        )
    if snap["state"] == "error":
        return _error(BlockError(snap["message"]), 500, extra={"shrink": snap})
    return jsonify(snap)


if __name__ == "__main__":
    # 本机直接运行时的开发服务器;容器内用 waitress
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
