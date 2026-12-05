"""块级镜像整理与在线缩容的核心逻辑。

与 Web 框架解耦,便于单元测试。针对 RAW 镜像以 4 KiB 为单位:
  * 扫描全零块;
  * 通过 fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE) 在原文件
    原地释放零块占用,镜像表观长度和未改写字节保持不变;
  * 整理可在扫描完成后、释放前暂停,并支持手动继续 / 取消;
  * 写入某块时若该块正在整理,可等待(wait)或跳过(skip);
  * 在线缩容:值班员给出保留块数,仅当待裁尾部全部为全零块时才原地
    truncate 缩短镜像;发现非零块则报出块号并拒绝,镜像仍按原容量读写;
  * 缩容检查期间保留区照常读写;尾部写入默认提示忙,显式放行后写入结果
    纳入截断判断;缩容与零块整理同一时间只允许运行一项。
"""

from __future__ import annotations

import ctypes
import errno
import os
import threading
from dataclasses import dataclass, field

BLOCK_SIZE = 4096

# <linux/falloc.h>
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.fallocate.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_longlong,
    ctypes.c_longlong,
]
_libc.fallocate.restype = ctypes.c_int

# 整理状态机
IDLE = "idle"
SCANNING = "scanning"
PAUSED = "paused"
RECLAIMING = "reclaiming"
DONE = "done"
CANCELED = "canceled"

# 缩容状态机
SHRINK_IDLE = "idle"
SHRINK_CHECKING = "checking"
SHRINK_TRUNCATING = "truncating"
SHRINK_SUCCESS = "success"
SHRINK_REJECTED = "rejected"
SHRINK_ERROR = "error"


class BlockError(Exception):
    """块号或长度非法。"""


class PunchHoleError(OSError):
    """打洞释放失败。"""


class ReclaimBusyError(Exception):
    """已有整理 / 缩容任务在运行,或操作互斥锁抢不到。"""


def punch_hole(fd: int, offset: int, length: int) -> None:
    """对打开的文件描述符执行打洞,失败时抛出带 errno 的异常。"""
    rc = _libc.fallocate(
        fd,
        FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE,
        offset,
        length,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise PunchHoleError(err, os.strerror(err))


@dataclass
class DiskImage:
    """单个 RAW 镜像的块级读写与空间统计。"""

    path: str
    block_size: int = BLOCK_SIZE

    def __post_init__(self) -> None:
        if not os.path.exists(self.path):
            raise FileNotFoundError(self.path)
        self.size = os.path.getsize(self.path)
        if self.size % self.block_size != 0:
            # 仅支持整块镜像,保证块号语义清晰
            raise ValueError(
                f"镜像长度 {self.size} 不是 {self.block_size} 的整数倍"
            )
        self.block_count = self.size // self.block_size
        # 所有块 IO 与缩容截断共用一把可重入锁:缩容成功后先在锁内更新
        # 容量,此前排队拿到块锁的写入必须重新按新容量复核,绝不把文件写长。
        self._io_lock = threading.RLock()

    # ---- 基本属性 ----
    def blocks_on_disk_bytes(self) -> int:
        """实际占用磁盘字节数(st_blocks * 512)。"""
        return os.stat(self.path).st_blocks * 512

    def is_zero_block(self, fd: int, block_no: int) -> bool:
        fd.seek(block_no * self.block_size)
        data = fd.read(self.block_size)
        if len(data) != self.block_size:
            raise BlockError(f"块 {block_no} 读取长度异常: {len(data)}")
        return not any(data)

    # ---- 块读写 ----
    def read_block(self, block_no: int) -> bytes:
        with self._io_lock:
            self._check_block(block_no)
            with open(self.path, "rb") as f:
                f.seek(block_no * self.block_size)
                data = f.read(self.block_size)
            return data

    def write_block(self, block_no: int, data: bytes) -> None:
        """写入一个完整块(不足 4 KiB 视为非法)。

        在 IO 锁内按当前容量复核块号:若写入排队期间镜像已被缩容缩短,
        越界块号直接拒绝,文件不会因历史写入而被重新写长。
        """
        if len(data) != self.block_size:
            raise BlockError(
                f"写入数据长度必须为 {self.block_size} 字节,收到 {len(data)}"
            )
        with self._io_lock:
            self._check_block(block_no)
            with open(self.path, "r+b") as f:
                f.seek(block_no * self.block_size)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())

    # ---- 打洞 ----
    def punch_block(self, fd, block_no: int) -> None:
        self._check_block(block_no)
        punch_hole(fd.fileno(), block_no * self.block_size, self.block_size)

    # ---- 原地缩容 ----
    def resize_to_blocks(self, keep_blocks: int) -> int:
        """把镜像原地截断到 keep_blocks 个块,返回新的字节长度。

        仅调用 os.truncate,不复制、不重建文件;调用方负责保证待裁尾部
        已全部确认为全零块。截断与块写入共用 IO 锁,容量在锁内更新。
        """
        if not (0 <= keep_blocks <= self.block_count):
            raise BlockError(
                f"保留块数 {keep_blocks} 越界,合法范围 0..{self.block_count}"
            )
        new_size = keep_blocks * self.block_size
        with self._io_lock:
            with open(self.path, "r+b") as f:
                f.truncate(new_size)
                f.flush()
                os.fsync(f.fileno())
            self.size = new_size
            self.block_count = keep_blocks
        return new_size

    def _check_block(self, block_no: int) -> None:
        if not (0 <= block_no < self.block_count):
            raise BlockError(
                f"块号 {block_no} 越界,合法范围 0..{self.block_count - 1}"
            )


@dataclass
class ReclaimStatus:
    state: str = IDLE
    total_blocks: int = 0
    zero_blocks: list[int] = field(default_factory=list)
    pending: list[int] = field(default_factory=list)
    reclaimed: list[int] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    policy: str = "wait"
    message: str = ""


class LockRegistry:
    """块号 -> 锁的共享注册表,整理与缩容共用同一把块锁。"""

    def __init__(self) -> None:
        self._block_locks: dict[int, threading.Lock] = {}
        self._guard = threading.Lock()

    def lock_for(self, block_no: int) -> threading.Lock:
        with self._guard:
            lk = self._block_locks.get(block_no)
            if lk is None:
                lk = threading.Lock()
                self._block_locks[block_no] = lk
            return lk


class ReclaimManager:
    """后台整理线程 + 每块锁 + 状态机。"""

    def __init__(
        self,
        image: DiskImage,
        locks: LockRegistry | None = None,
        op_lock: threading.Lock | None = None,
    ):
        self.image = image
        self.locks = locks or LockRegistry()
        # 与缩容共享的操作互斥锁:同一时间只允许一项后台任务
        self._op_lock = op_lock or threading.Lock()
        self.status = ReclaimStatus(total_blocks=image.block_count)
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()      # 暂停 -> 继续的通知
        self._cancel = threading.Event()
        self._pause_requested = threading.Event()

    # ---- 每块锁:整理与写入互斥 ----
    def _lock_for(self, block_no: int) -> threading.Lock:
        return self.locks.lock_for(block_no)

    # ---- 生命周期 ----
    def is_running(self) -> bool:
        return self.status.state in (SCANNING, PAUSED, RECLAIMING)

    def start(self, policy: str = "wait") -> None:
        if policy not in ("wait", "skip"):
            raise BlockError("policy 只能是 wait 或 skip")
        if self.is_running():
            raise ReclaimBusyError("整理任务已在运行")
        # 非阻塞抢操作锁:缩容进行中则直接拒绝,不排队
        if not self._op_lock.acquire(blocking=False):
            raise ReclaimBusyError("缩容任务正在运行,暂不能启动零块整理")
        self.status = ReclaimStatus(
            total_blocks=self.image.block_count, policy=policy
        )
        self._wake.clear()
        self._cancel.clear()
        self._pause_requested.clear()
        self._thread = threading.Thread(
            target=self._run, name="reclaim", daemon=True
        )
        self._thread.start()

    def pause(self) -> None:
        """在扫描完成后、释放前暂停(若正在扫描则等扫描结束再停)。

        释放阶段发出请求后,线程在当前块处理完的块边界停住,
        保证暂停期间其他块仍可正常读写。
        """
        if self.status.state not in (SCANNING, RECLAIMING):
            raise BlockError("当前状态不可暂停")
        self._pause_requested.set()
        self._wake.clear()

    def resume(self) -> None:
        if self.status.state != PAUSED:
            raise BlockError("仅暂停状态可继续")
        self._pause_requested.clear()
        self.status.state = RECLAIMING
        self._wake.set()

    def cancel(self) -> None:
        if not self.is_running():
            raise BlockError("没有运行中的整理任务")
        self._cancel.set()
        self._wake.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    # ---- 后台线程主体 ----
    def _run(self) -> None:
        st = self.status
        try:
            st.state = SCANNING
            st.message = "正在扫描全零块"
            zeros: list[int] = []
            with open(self.image.path, "rb+") as fd:
                for b in range(self.image.block_count):
                    if self._cancel.is_set():
                        st.state = CANCELED
                        st.message = "已取消(扫描阶段)"
                        return
                    if self.image.is_zero_block(fd, b):
                        zeros.append(b)
            st.zero_blocks = zeros
            st.pending = list(zeros)

            # 要求的暂停点:扫描出零块后、释放前
            st.state = PAUSED
            st.message = f"扫描完成,发现 {len(zeros)} 个全零块,等待手动继续"
            self._wake.wait()
            if self._cancel.is_set():
                st.state = CANCELED
                st.message = "已取消(释放前)"
                return

            st.state = RECLAIMING
            st.message = "正在释放零块占用"
            with open(self.image.path, "r+b") as fd:
                while st.pending:
                    if self._cancel.is_set():
                        st.state = CANCELED
                        st.message = "已取消(释放阶段)"
                        return
                    if self._pause_requested.is_set():
                        # 块边界暂停,其他块仍可正常读写
                        st.state = PAUSED
                        st.message = "已暂停,可手动继续"
                        self._wake.wait()
                        if self._cancel.is_set():
                            st.state = CANCELED
                            st.message = "已取消(暂停后)"
                            return
                        st.state = RECLAIMING
                        st.message = "正在释放零块占用"

                    b = st.pending[0]
                    lock = self._lock_for(b)
                    with lock:
                        # 拿到锁后复核:可能在等待期间被写入而不再是零块,
                        # 或已被 skip 策略的写入标记跳过。
                        if b in st.skipped:
                            st.pending.pop(0)
                            continue
                        try:
                            if not self.image.is_zero_block(fd, b):
                                # 块已被改写,不再释放,也不算失败
                                if b not in st.skipped:
                                    st.skipped.append(b)
                                st.pending.pop(0)
                                continue
                            self.image.punch_block(fd, b)
                            fd.flush()
                            os.fsync(fd.fileno())
                            st.reclaimed.append(b)
                            st.pending.pop(0)
                        except OSError as exc:
                            st.failed.append(
                                {
                                    "block": b,
                                    "error": f"[{errno.errorcode.get(exc.errno, exc.errno)}] {exc.strerror or exc}",
                                }
                            )
                            st.pending.pop(0)
            if self._cancel.is_set():
                st.state = CANCELED
                st.message = "已取消"
            else:
                # 每个零块在出队时已明确归入:已释放 / 失败 / 跳过,
                # 失败块不得混入跳过列表。
                st.state = DONE
                st.message = (
                    f"完成:释放 {len(st.reclaimed)} 块,"
                    f"跳过 {len(st.skipped)} 块,失败 {len(st.failed)} 块"
                )
        except Exception as exc:  # 线程内兜底,状态仍可读
            st.state = "error"
            st.message = f"整理线程异常: {exc!r}"
        finally:
            # 任何退出路径都必须放行缩容/整理互斥锁
            self._op_lock.release()

    # ---- 写入冲突处理 ----
    def write_block(self, block_no: int, data: bytes, policy: str) -> dict:
        """写块;返回 {'written': bool, 'block': n, 'skipped': bool}。

        wait: 若该块正在整理,阻塞等整理完再写。
        skip: 若该块正在整理且拿不到块锁,本次跳过写入并登记跳过块号。
        """
        self.image._check_block(block_no)
        if len(data) != self.image.block_size:
            raise BlockError(
                f"写入数据长度必须为 {self.image.block_size} 字节"
            )
        lock = self._lock_for(block_no)
        st = self.status

        if policy == "skip":
            acquired = lock.acquire(blocking=False)
            if not acquired:
                if block_no not in st.skipped:
                    st.skipped.append(block_no)
                return {"block": block_no, "written": False, "skipped": True}
            try:
                self.image.write_block(block_no, data)
                # 若该块本在待释放队列,改写后整理线程复核时会自行跳过
                if block_no in st.zero_blocks and block_no not in st.skipped:
                    st.skipped.append(block_no)
                return {"block": block_no, "written": True, "skipped": False}
            finally:
                lock.release()

        # wait:与整理互斥,写完再放行
        with lock:
            self.image.write_block(block_no, data)
            if block_no in st.zero_blocks and block_no not in st.skipped:
                st.skipped.append(block_no)
        return {"block": block_no, "written": True, "skipped": False}

    def snapshot(self) -> dict:
        st = self.status
        return {
            "state": st.state,
            "message": st.message,
            "policy": st.policy,
            "total_blocks": st.total_blocks,
            "zero_block_count": len(st.zero_blocks),
            "zero_blocks": list(st.zero_blocks),
            "pending_count": len(st.pending),
            "reclaimed_count": len(st.reclaimed),
            "reclaimed_blocks": list(st.reclaimed),
            "failed": list(st.failed),
            "skipped_blocks": list(st.skipped),
            "skipped_count": len(st.skipped),
        }


@dataclass
class ShrinkStatus:
    state: str = SHRINK_IDLE
    keep_blocks: int = 0
    blocks_before: int = 0
    blocks_after: int = 0
    removed_blocks: int = 0
    size_before: int = 0
    size_after: int = 0
    # 待裁尾部中发现的非零块号(首个或全部),任一存在即拒绝截断
    nonzero_tail_blocks: list[int] = field(default_factory=list)
    # 检查期间被放行写入过的尾部块号(写入结果已纳入截断判断)
    tail_writes: list[int] = field(default_factory=list)
    # 被忙拒绝的尾部写入次数
    busy_rejected: int = 0
    allow_tail_write: bool = False
    message: str = ""


class ShrinkManager:
    """在线缩容:检查待裁尾部全零后,原地 truncate 缩短 RAW 镜像。

    语义:
      * 仅当 [keep_blocks, block_count) 全部为全零块才截断,否则报块号拒绝,
        镜像仍按原容量读写;
      * 检查期间保留区 [0, keep_blocks) 照常读写,不被拦截;
      * 尾部写入默认忙拒绝(enter_tail_write 返回 False 并计数);显式
        allow_tail_write=True 放行后,写入结果登记并在截断前统一复核;
      * 与 ReclaimManager 共享 op_lock,同一时间只运行一项。
    """

    def __init__(
        self,
        image: DiskImage,
        locks: LockRegistry,
        op_lock: threading.Lock,
    ):
        self.image = image
        self.locks = locks
        self._op_lock = op_lock
        self.status = ShrinkStatus()
        self._thread: threading.Thread | None = None
        # 尾部门控锁:状态切换与放行写入互斥,保证截断前无在途尾部写
        self._tail_guard = threading.Lock()
        # 测试用闸门:截断前阻塞,便于交错写入
        self._before_truncate = None

    def is_running(self) -> bool:
        return self.status.state in (SHRINK_CHECKING, SHRINK_TRUNCATING)

    def start(self, keep_blocks: int, allow_tail_write: bool = False) -> None:
        if not isinstance(keep_blocks, int):
            raise BlockError("保留块数必须为整数")
        if not (0 <= keep_blocks < self.image.block_count):
            raise BlockError(
                f"保留块数 {keep_blocks} 非法:须在 0..{self.image.block_count - 1} 之间"
            )
        if self.is_running():
            raise ReclaimBusyError("缩容任务已在运行")
        if not self._op_lock.acquire(blocking=False):
            raise ReclaimBusyError("零块整理任务正在运行,暂不能缩容")
        self.status = ShrinkStatus(
            state=SHRINK_CHECKING,
            keep_blocks=keep_blocks,
            blocks_before=self.image.block_count,
            size_before=self.image.size,
            allow_tail_write=allow_tail_write,
            message=(
                f"正在检查尾部块 {keep_blocks}..{self.image.block_count - 1} 是否全零"
            ),
        )
        self._thread = threading.Thread(
            target=self._run, name="shrink", daemon=True
        )
        self._thread.start()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    # ---- 尾部写入门控 ----
    def enter_tail_write(self, block_no: int) -> bool:
        """尾部写入前调用。

        返回 True 表示放行(尾锁由本方法保持持有,写完必须调
        leave_tail_write 释放);返回 False 表示忙拒绝并计数,调用方
        不得写入。保留区块号直接放行且不持尾锁。
        """
        if block_no < self.status.keep_blocks:
            return True  # 保留区:照常读写,不拦截
        self._tail_guard.acquire()
        if self.status.state != SHRINK_CHECKING or not self.status.allow_tail_write:
            # 复核/截断阶段,或未放行:忙拒绝,登记后立刻放锁
            self.status.busy_rejected += 1
            self._tail_guard.release()
            return False
        # 放行:尾锁保持持有,直到 leave_tail_write
        return True

    def leave_tail_write(self, block_no: int, data: bytes | None = None) -> None:
        """放行的尾部写完成后登记并释放尾锁。"""
        if block_no < self.status.keep_blocks:
            return
        try:
            if block_no not in self.status.tail_writes:
                self.status.tail_writes.append(block_no)
        finally:
            self._tail_guard.release()

    # ---- 后台线程主体 ----
    def _run(self) -> None:
        st = self.status
        try:
            keep = st.keep_blocks
            total = self.image.block_count
            nonzero: list[int] = []
            # 第一遍扫描整个待裁尾部
            with open(self.image.path, "rb") as fd:
                for b in range(keep, total):
                    if not self.image.is_zero_block(fd, b):
                        nonzero.append(b)

            # 进入复核/截断阶段:拿尾锁等所有在途放行写完成,
            # 此后新的尾部写入一律忙拒绝。
            with self._tail_guard:
                # 第二遍:复核被放行写过的块(以及第一遍发现的非零块,
                # 保持其判定),把写入结果纳入截断判断。
                if not nonzero:
                    with open(self.image.path, "rb") as fd:
                        for b in sorted(set(st.tail_writes)):
                            if keep <= b < total and not self.image.is_zero_block(fd, b):
                                nonzero.append(b)
                    nonzero.sort()

                if nonzero:
                    st.state = SHRINK_REJECTED
                    st.nonzero_tail_blocks = nonzero
                    st.blocks_after = total
                    st.size_after = st.size_before
                    st.message = (
                        f"缩容失败:待裁尾部存在 {len(nonzero)} 个非零块"
                        f"(首个块号 {nonzero[0]}),镜像保持原容量"
                    )
                    return

                # 全零确认,进入截断
                st.state = SHRINK_TRUNCATING
                st.message = f"尾部全零,正在原地截断到 {keep} 块"

            if self._before_truncate is not None:
                self._before_truncate.wait(timeout=30)

            # 截断与普通块写入共用 image 的 IO 锁,容量在锁内更新
            new_size = self.image.resize_to_blocks(keep)

            with self._tail_guard:
                st.state = SHRINK_SUCCESS
                st.blocks_after = keep
                st.removed_blocks = total - keep
                st.size_after = new_size
                st.message = (
                    f"缩容成功:{total} 块 -> {keep} 块,"
                    f"裁掉 {total - keep} 块,镜像长度 {st.size_before} -> {new_size} 字节"
                )
        except Exception as exc:  # 线程内兜底
            st.state = SHRINK_ERROR
            st.message = f"缩容线程异常: {exc!r}"
            st.blocks_after = self.image.block_count
            st.size_after = self.image.size
        finally:
            self._op_lock.release()

    def snapshot(self) -> dict:
        st = self.status
        return {
            "state": st.state,
            "message": st.message,
            "keep_blocks": st.keep_blocks,
            "blocks_before": st.blocks_before,
            "blocks_after": st.blocks_after,
            "removed_blocks": st.removed_blocks,
            "size_before": st.size_before,
            "size_after": st.size_after,
            "nonzero_tail_blocks": list(st.nonzero_tail_blocks),
            "tail_writes": list(st.tail_writes),
            "tail_write_count": len(st.tail_writes),
            "busy_rejected": st.busy_rejected,
            "allow_tail_write": st.allow_tail_write,
        }


class DiskCoordinator:
    """镜像门面:统一块读写入口,持有共享锁并协调整理/缩容互斥。"""

    def __init__(self, image: DiskImage):
        self.image = image
        self.locks = LockRegistry()
        self._op_lock = threading.Lock()
        self.reclaim = ReclaimManager(image, self.locks, self._op_lock)
        self.shrink = ShrinkManager(image, self.locks, self._op_lock)

    def read_block(self, block_no: int) -> bytes:
        return self.image.read_block(block_no)

    def write_block(
        self,
        block_no: int,
        data: bytes,
        policy: str = "wait",
        allow_tail_write: bool = False,
    ) -> dict:
        """写块,集中处理整理冲突与缩容尾部门控。

        * 缩容检查中且块号落在待裁尾部:默认忙拒绝(返回 busy),
          allow_tail_write=True 时放行,写入结果纳入截断判断;
        * 整理任务的 wait/skip 冲突策略仍由 ReclaimManager 负责;
        * 即使块锁排队到缩容截断之后,image 写入时也会按新容量复核,
          越界即拒,文件不会被历史排队写长。
        """
        self.image._check_block(block_no)
        if len(data) != self.image.block_size:
            raise BlockError(
                f"写入数据长度必须为 {self.image.block_size} 字节"
            )

        if self.shrink.is_running():
            admitted = self.shrink.enter_tail_write(block_no)
            if not admitted:
                return {
                    "block": block_no,
                    "written": False,
                    "skipped": False,
                    "busy": True,
                }
            held_tail = block_no >= self.shrink.status.keep_blocks
        else:
            held_tail = False

        try:
            result = self.reclaim.write_block(block_no, data, policy)
        finally:
            if held_tail:
                self.shrink.leave_tail_write(block_no, data)
        result.setdefault("busy", False)
        return result
