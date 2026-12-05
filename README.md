# RAW 镜像在线整理台

针对样例 RAW 测试盘里**占着磁盘的全零块**,提供 Flask 网页:按 4 KiB 块读写镜像,
并通过 `fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE)` 在**原文件**上把全零块
打成稀疏洞,回收实际占用;镜像表观长度与未改写的字节保持原样。

同时支持**在线缩容(试跑小容量盘)**:值班员在页面填写要保留的 4 KiB 块数,仅当
待裁尾部全部为全零块时才原地 `truncate` 缩短镜像;发现非零块则报块号并拒绝,
镜像仍按原容量读写。

## 功能对照(需求 → 实现)

| 需求 | 实现 |
| --- | --- |
| 按 4 KiB 块读写镜像 | `GET/PUT /api/blocks/<块号>`,写入必须恰好 4096 字节 |
| 原文件释放全零块占用 | ctypes 调 libc `fallocate` 打洞,不复制、不重建文件 |
| 镜像长度和未改写字节不变 | `KEEP_SIZE` 保证长度;洞位置读回仍为零;有测试断言非零块字节不变 |
| 扫描后、释放前可暂停,手动继续 | 状态机 `scanning → paused(强制暂停点)→ reclaiming → done`,网页按钮继续 |
| 暂停时其他块照常读写 | 暂停只在块边界生效,不持任何块锁;普通块读写不受影响 |
| 写入遇上同块整理:等待或跳过 | `?policy=wait`(块锁阻塞到整理完)/ `?policy=skip`(拿不到锁立即跳过并登记块号) |
| 写入成功的数据须读得回 | 每次成功写入后服务端立即回读比对,返回 `readback_ok` |
| 显示实际占用字节数与跳过块 | 页面展示 `st_blocks*512` 实际占用、跳过块号清单;`/api/status` 同字段 |
| 释放失败标出块号,镜像仍可读写 | 失败逐块捕获,页面红色表格列出块号与 errno;线程继续其余块,镜像读写不受影响 |
| 填保留块数,原地缩短 RAW 镜像 | `POST /api/shrink/start?keep_blocks=<n>`,`os.truncate` 原地截断,不复制文件 |
| 仅尾部全零才截断,非零即报块号拒绝 | 逐块扫描待裁尾部,任一非零即 `rejected` 并返回 `nonzero_tail_blocks`,容量不变 |
| 缩容失败后仍按原容量读写 | 拒绝路径不触碰文件;块号校验、读写全部继续按原 `block_count` 工作 |
| 检查尾部时保留区照常读写 | 尾部门控只拦截 `块号 >= keep_blocks`;保留区写入不持尾锁、直接放行 |
| 尾部写入提示忙,放行则纳入截断判断 | 默认返回 409 `busy`;`allow_tail_write=1` 放行并登记 `tail_writes`,截断前持尾锁统一复核 |
| 缩容与零块整理同一时间只一项 | 共享操作互斥锁,任一任务运行时另一个 `start` 直接 409,不排队 |
| 缩容成功后按新容量工作,排队写不能写长 | 截断在 image IO 锁内更新容量;`write_block` 锁内按新容量复核,旧块号一律 404/拒绝 |
| Docker Compose 启动 | `docker compose up --build`,卷 `disk_data` 持久化镜像 |

## 目录结构

```
app/
  core.py                 # 核心:DiskImage(块IO/打洞/截断)、ReclaimManager、ShrinkManager、DiskCoordinator
  app.py                  # Flask 路由与回读校验
  run_server.py           # waitress 启动器
  make_sample_image.py    # 样例盘生成器(零块是真实写入、占盘的)
  templates/index.html    # 控制台页面(1 秒轮询状态,含缩容卡片)
  requirements.txt
  Dockerfile
tests/
  test_core.py            # 整理核心逻辑 8 项
  test_shrink_core.py     # 缩容核心逻辑 10 项
  test_web.py             # Flask 层 5 项
  test_shrink_http.py     # 缩容 HTTP 层 8 项
  test_shrink_interleave.py # 缩容/尾部写入交错确定性用例 4 项
  test_conflict_http.py   # HTTP 下 wait/skip 冲突、失败标记 3 项
  e2e_http_check.py       # 对运行中服务的端到端核对(含缩容)
docker-compose.yml
```

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 首次启动自动在卷 `disk_data` 内生成 1 MiB 样例盘(256 块,块 10..127 为占盘零块);
  容器重启**不会**覆盖已有镜像。
- 要整理自己的镜像,把 compose 的卷映射改成宿主文件,例如:
  `volumes: ["/srv/vm/disk.raw:/data/disk.img"]`(宿主文件系统需支持打洞,ext4/xfs 均可)。
- 注意:网络/overlay 文件系统(如某些挂载)可能不支持 `fallocate` 打洞,此时页面会
  在失败表格中标出块号与 errno,镜像仍可正常读写。

## 本机直接运行(无 Docker 时)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r app/requirements.txt
python app/make_sample_image.py --path /tmp/disk.img
IMAGE_PATH=/tmp/disk.img python -m waitress --listen=127.0.0.1:8000 app:app   # 在 app/ 目录下
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 状态、实际占用 `allocated_bytes`、跳过块、`shrink` 缩容子状态 |
| GET | `/api/blocks/<n>` | 读块 JSON(含 `all_zero`、完整 `hex_full`);`?raw=1` 取二进制 |
| PUT | `/api/blocks/<n>?policy=wait\|skip[&allow_tail_write=1]` | 写 4096 字节,返回 `written/skipped/busy/readback_ok` |
| POST | `/api/reclaim/start?policy=wait\|skip` | 扫描并在释放前暂停 |
| POST | `/api/reclaim/pause` `/resume` `/cancel` | 暂停(块边界)/继续/取消 |
| POST | `/api/shrink/start?keep_blocks=<n>[&allow_tail_write=1]` | 原地缩容;成功 200,非零尾部/互斥冲突 409(带块号) |

### 缩容语义说明

- `keep_blocks` 必须满足 `0 <= keep_blocks < 当前块数`,否则 400;
- 待裁尾部 `[keep_blocks, block_count)` 逐块检查,**全部全零**才 `truncate`,
  任一非零即 409 拒绝,响应体 `shrink.nonzero_tail_blocks` 给出全部非零块号;
- 检查期间保留区 `[0, keep_blocks)` 读写完全不受影响;
- 尾部块写入默认 409 `busy`(不写入、计数 `busy_rejected`);带
  `allow_tail_write=1` 时放行,写入块登记到 `tail_writes`,截断前在尾锁内
  统一复核——写零仍截断,写非零则拒绝;
- 与 `/api/reclaim/*` 共用一把操作互斥锁:一项运行时另一项启动直接 409;
- 截断成功后 `image_size`、`total_blocks` 立即按新容量返回,旧块号读 404、
  写 404;image 层 IO 锁内的容量复核保证历史排队写入无法把文件重新写长。

## 测试

```bash
python -I tests/test_core.py
python -I tests/test_shrink_core.py
python -I tests/test_web.py            # 需 Flask,可用 TEST_DEPS 指定依赖目录
python -I tests/test_shrink_http.py
python -I tests/test_shrink_interleave.py
python -I tests/test_conflict_http.py
BASE=http://127.0.0.1:8000 python -I tests/e2e_http_check.py
```

## 已知限制(余项)

- 仅服务单个镜像(`IMAGE_PATH`),多镜像需多实例;镜像长度须为 4096 的整数倍。
- 打洞要求底层文件系统支持 `fallocate`;不支持时按失败块处理,不做自动回退复制。
  缩容走 `truncate(2)`,POSIX 常规文件系统均支持,不依赖打洞能力。
- 缩容为同步接口(尾部检查通常很快),路由内 `join` 最长等待 30 秒;未提供单独的
  缩容取消按钮(零块整理仍可暂停/取消)。需要中途放弃可等其结束后再扩回
  (本服务不含扩容接口)。
- 页面块编辑器使用整块十六进制文本(8192 字符),面向值班核对场景,未做二进制上传表单。
- 无鉴权,默认绑定部署在内网;对外暴露需自行加认证。
