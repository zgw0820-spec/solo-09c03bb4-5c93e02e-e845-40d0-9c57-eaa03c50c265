# pypilab — 内网 pip 插件包源

FastAPI 实现的私有 Python 包索引，兼容 pip 的 Simple API（PEP 503 HTML / PEP 691 JSON）
和撤回语义（PEP 592）。支持上传 wheel 时提交 SHA-256 校验、按版本撤回、重启后状态保留。

## 目录

```
app/
  main.py        FastAPI 应用（工厂函数 create_app），路由 / simple 索引 / 上传 / 撤回
  store.py       持久化存储：state.json + blobs/ 不可变文件，版本级 yank tombstone
samples/
  demo-pkg/      样包源码（demo-pkg）
  dist/          两版样包 wheel：1.0.0、2.0.0（git 忽略，缺省时由 wheelgen.py 生成）
  build.sh       用 python-build 重新生成样包
  wheelgen.py    纯标准库 wheel 生成器（测试/试跑在缺 wheel 时自动调用）
scripts/e2e.sh   真实 uvicorn + 真实 pip 的端到端演示
scripts/consistency-demo.sh  写盘失败 / 写入期间下载的一致性试跑
scripts/demo_harness.py      试跑用：可控停住一次 os.fsync 的启动包装
tests/test_api.py
Dockerfile, docker-compose.yml, requirements.txt
```

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8080/simple/          # 索引
docker compose down                            # 停止；数据在 named volume pypilab-data
```

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PYPILAB_PORT` | `8080` | 宿主机端口 |
| `PYPILAB_TOKEN` | 空（关闭鉴权） | 设置后 `/api/*` 写操作需 `X-API-Token` 或 `Authorization: Bearer` |
| `PYPILAB_MAX_UPLOAD_BYTES` | `536870912` | 单包上限（512 MiB） |

本地不用 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
PYPILAB_DATA_DIR=./data .venv/bin/uvicorn app.main:create_app --factory --port 8080
```

## API

### 上传 wheel

`POST /api/upload`（multipart/form-data）

| 字段 | 说明 |
|---|---|
| `project` | 项目名，如 `demo-pkg` |
| `version` | 版本号，如 `1.0.0` |
| `sha256` | 文件的 SHA-256（64 位小写 hex） |
| `file` | `.whl` 文件 |

处理顺序：流式写入临时文件 → 计算 SHA-256 与提交值比对 → 校验 wheel 文件名/METADATA
中的项目名与版本 → 与现有元数据比对（同名文件必须内容一致）→ 原子重命名进 `blobs/`
→ 持久化元数据后才进入索引。任一步失败都不会留下索引项。

成功返回 201（新文件）/ 200（同内容重传），响应含 `sha256`、`size`、`version_yanked`。

```bash
SHA=$(sha256sum samples/dist/demo_pkg-1.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=1.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-1.0.0-py3-none-any.whl

# 2.0.0
SHA=$(sha256sum samples/dist/demo_pkg-2.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=2.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-2.0.0-py3-none-any.whl
```

### 按版本撤回

`POST /api/projects/{project}/{version}/yank`，body 可选 `{"reason": "..."}`。

- 索引中对应文件带 `data-yanked="<reason>"`（HTML）/ `yanked` 字段（JSON）。
- 普通安装 `pip install demo-pkg` 会跳过撤回版本；`pip install demo-pkg==2.0.0` 仍能安装。
- 文件与旧链接不删除，撤回只影响选版。
- 对尚无文件的版本撤回会写入 tombstone：之后晚到的同版上传自动带撤回标记。

```bash
curl -X POST http://127.0.0.1:8080/api/projects/demo-pkg/2.0.0/yank \
  -H 'content-type: application/json' \
  -d '{"reason": "bad build, use 1.0.0"}'
```

### 只读查询

| 路径 | 说明 |
|---|---|
| `GET /simple/` | 项目列表（HTML / PEP 691 JSON） |
| `GET /simple/{project}/` | 项目文件列表，链接带 `#sha256=` |
| `GET /packages/{project}/{filename}` | 下载，响应头含 `X-Checksum-Sha256` |
| `GET /api/projects` | 项目与版本概览 |
| `GET /api/projects/{project}` | 版本、撤回状态、文件摘要与大小 |
| `GET /healthz` | 健康检查 |

## pip 使用

```bash
pip install --index-url http://127.0.0.1:8080/simple/ demo-pkg            # 选最新未撤回版本
pip install --index-url http://127.0.0.1:8080/simple/ 'demo-pkg==2.0.0'  # 精确指定，撤回版本也可装
```

索引只包含本服务，不会回落到公网 PyPI；依赖公网包时用 `--extra-index-url`。

## 端到端演示

```bash
PYTHON=/path/to/python-with-pip bash scripts/e2e.sh
```

脚本会启动真实 uvicorn，依次：上传两版 → 普通安装（得 2.0.0）→ 撤回 2.0.0 →
普通安装（回落到 1.0.0）→ 精确安装 `==2.0.0` → 重启进程验证撤回状态与旧链接 →
先撤回再上传（晚到包带标记）→ 慢速上传途并发撤回 → 同内容重传幂等。

## 存储与一致性

- `state.json` 每次变更用临时文件 + `os.replace` 原子替换，并 fsync。内存中的项目树是
  不可变快照：变更先写副本，持久化成功后才切换引用对外可见。
- 因此写盘失败（ENOSPC/EIO/renames 失败）时，撤回不会留在内存里：接口返回 500，
  HTML/JSON 索引保持操作前的标记，内存与 `state.json` 都未变；之后的上传、重传和
  重启也看不到这次撤回。上传同样只有 `state.json` 替换成功后才登记，失败会回滚 blob。
- wheel 文件落在 `blobs/<project>/<filename>`，落盘且校验通过后才登记；已发布的 blob
  不可变，永不删除。
- 写操作之间用一把进程内写锁；索引和下载等读路径不取该锁，直接读当前快照。所以撤回
  正在 fsync 时，旧索引和已发布 wheel 的下载不被阻塞，下载字节与 `X-Checksum-Sha256`
  保持不变；写入完成后的下一次请求才看到撤回。
- yank 与 upload 在同一把写锁上：若撤回先成功提交，正在上传的 wheel 提交时会看到
  tombstone 并带 `version_yanked=true`；若上传先提交、撤回后到，撤回仍覆盖该版本。
- 进程内锁意味着单 worker 部署（Dockerfile 默认单进程 uvicorn）。多 worker 需改为
  文件锁或外部数据库，见“未完成项”。

## 测试

```bash
.venv/bin/python -m pytest -q
```

测试启动时若 `samples/dist` 为空，会用 `samples/wheelgen.py` 生成两版样包 wheel。

## 试跑（无 Docker）

`scripts/consistency-demo.sh` 用真实 uvicorn + curl 演示两个场景，数据目录是临时目录，
可直接运行：

```bash
bash scripts/consistency-demo.sh
```

- 场景 A：令 `state.json` 替换失败（预建同名目录）→ 撤回返回 500，HTML/JSON 索引无
  `data-yanked`，API 显示 `yanked=false`；磁盘恢复后上传 3.0.0 得到
  `version_yanked=false`，`state.json` 无撤回；重启后仍无撤回，旧链接字节一致。
- 场景 B：`scripts/demo_harness.py` 把服务端的 `os.fsync` 卡住 → 撤回请求停在写入中，
  期间 HTML 索引、JSON 索引和 wheel 下载立即返回（实测约 0.06s），下载字节与 SHA-256
  不变；放行后撤回可见，重启后仍在。若本机有 pip，还会验证隐式安装跳过撤回版本、
  精确 pin 仍可安装。

失败注入的单元测试见 `tests/test_api.py` 中
`test_yank_write_failure_does_not_mark_version`（参数化覆盖 fsync 失败与 `os.replace`
失败）、`test_failed_reyank_keeps_previous_marker_and_late_upload_stays_yanked`、
`test_failed_tombstone_does_not_mark_later_upload`、
`test_upload_write_failure_rolls_back_metadata_and_blob`、
`test_yank_success_still_marks_later_same_version_upload` 与
`test_downloads_while_yank_is_fsyncing`。

## 未完成项

- 进程内锁，仅支持单 worker/单实例；多副本部署需换共享锁/数据库。
- 无删除（un-yank）接口；撤回不可逆。
- 只接受 `.whl`，不支持 sdist 上传；也不解析依赖，仅按文件分发。
- 鉴权是单个静态 token；没有按用户/项目的权限模型。
- 索引响应未做 ETag/304 优化；大列表每次都全量渲染。
- 未在真实 Docker 环境跑过（当前沙箱无 Docker），Compose/Dockerfile 按官方
  `python:3.12-slim` 编写但未实际 `docker compose up` 验证；`docker compose config`
  级别的 YAML 结构已校验，`docker compose up --build`、named volume 持久化和容器内
  健康检查仍需在有 Docker 的机器上确认。
