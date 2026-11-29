# 不用 Docker 的部署教程

入口仍是仓库根目录 `./setup.sh --native`。统一配置和 Docker 使用同一种结构。

## 准备运行环境

需要 Linux、Git、curl、rsync、Node.js 22（>=22.15.1）、npm 10（>=10.9.2）。
Node 版本要求来自前端锁定项目，勿直接切换其他大版本。
[uv 官方安装方法](https://docs.astral.sh/uv/getting-started/installation/)也可手动使用；没有 uv 时 setup 可按提示安装到本仓库。
Python 3.12 和各版本的虚拟环境由 uv 创建，不修改系统 Python。

PostgreSQL 和 Redis 先由用户准备好。向导负责验证凭据、检查迁移，并按选项初始化空库。

```bash
./setup.sh --native
```

设置两端源码和持久目录、数据库、Redis、公开 URL。原生模式忽略 Docker 网络、UID/GID 和宿主端口映射。
默认进程绑定 `127.0.0.1`，请将两端发布 URL 配置为各自实际的 HTTPS 域名，再由反代连接监听端口。

## 后台运行

“构建并启动”需要 `systemctl --user` 可用。向导会生成：

```text
~/.config/systemd/user/everunfold-<实例标识>.service
```

实例标识由统一配置绝对路径确定。日志统一写入 journal，Worker 默认 WARNING，避免常规任务刷屏。
用户服务要在注销后和开机时持续运行，可由系统管理员执行：

```bash
sudo loginctl enable-linger 部署用户名
```

之后以该部署用户重新登录，再运行向导。没有用户会话时，setup 会提示改用前台 `run`，不会宣称服务已经启动。

```bash
./setup.sh --native build
./setup.sh --native start
./setup.sh --native sync
./setup.sh logs
./setup.sh stop
```

## 前台运行

```bash
./setup.sh --native build
./setup.sh --native run
```

`run` 检查依赖、配对并同步后端插件清单后，启动 API、Worker、Scheduler 和 Node。Ctrl+C / SIGTERM 统一停止。
可在另一终端运行 `./setup.sh --native sync` 触发同步，后端会用当前运行配置为已配对节点重新排队。
任一进程意外退出时，其余进程也停止，避免只剩前端或重复 Scheduler 的半运行状态。
不使用 nohup 隐藏启动错误；需要后台常驻时使用上面的 systemd 用户服务。

## 配置、数据与更新

后端运行代码在 `var/releases/<版本>/backend`，依赖环境为其 `.venv`。
前端已编译产物在同版本 `frontend`，不会在每次启动时重新执行 npm。
前后端各自 `CONFIG_FILE` 指向 `var/runtime/<组件>/config.yaml`，媒体、快照和插件指向向导中各自的数据目录。

更新使用 `./setup.sh --native deploy`；有迁移时先 `build`，备份数据库，再 `migrate` 和 `start`。
自动拉取关闭时使用工作树现状；开启时仅允许干净仓库快进更新。
更改配置后运行 `start` 即可重新启动，无需重新编译。若改了依赖、代码或部署方式，先 `build`。

已有前端运行布局时，向导也可以单独「编译前端插件」和「热更新前端」。命令是 `./setup.sh --native build-plugins` 和 `./setup.sh --native hot-update-frontend`。源码放在前端源码目录的 `src/plugins/<目录名>/`。受信任的预编译包直接解压到前端数据目录的 `plugin-inbox/<目录名>/`，其中包含 `manifest.json`，即可热更新。所选前端源码仓库需要包含新版发布工具。

`API_WORKERS`、`WORKER_POOL`、`WORKER_CONCURRENCY` 和日志等级可以在向导中编辑，保存到 `backend.environment`。
Celery 的执行池与并发策略通过 ↑/↓ 和 Enter 选择。选 `prefork` 和「按任务量自动伸缩」后填写并发下限、上限，例如 1 到 4。对应 `backend.environment.WORKER_AUTOSCALE: "4,1"`（最大、最小）；留空保留固定并发。修改后执行 `./setup.sh --native start`。
「前端 Node.js 运行 worker 数」保存到 `frontend.environment.FRONTEND_WORKERS`，默认 `"1"`，范围 1–32，与编译 worker 数分开。使用支持此选项的已编译前端时，保存后执行 `./setup.sh --native start` 即可应用。
前台 `run` 也读取进程环境覆盖。systemd 服务请通过向导或该用户服务的 Environment 覆盖设置，不依赖交互 shell 导出的变量。

## 代码检查

```bash
uv sync --locked
uv run --locked ruff check deploy tests
uv run --locked pytest -q
```

真实运行验收为可选的 `tests/test_live_runtime.py`：使用临时 PostgreSQL、Redis 和已构建的前端产物，验证空库初始化、自动配对、两端 ready、旧插件指纹恢复和幂等初始化。
仅测试显式提供的临时实例，不连接用户生产服务。所需环境变量见该文件和 [交接状态](../docs/handoff/STATUS.md)。

## 多前端后台切换

后台「设置 → 节点状态与维护」和后端 `/_nodes` 共用在线配置。可选用部署默认值、自定义模板或停用。部署助手「节点控制台」提供默认值，例如 `https://{node}.workspace.example.com`。将 `*.workspace.example.com` 的 DNS 和证书配置在反代上，HTTP 与 WebSocket 都转发至后端映射端口，保留 Host（含非默认端口）、路径和 Upgrade 头。前端与后端升级后，从任一前端后台的右上角选取目标节点。后端使用配对时登记的内部接收 URL 联系该节点。单前端部署可留空。
