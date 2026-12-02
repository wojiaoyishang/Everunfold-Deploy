# Everunfold Deploy

[指标与日志接入](monitoring/README.md)。

一个配置向导，部署 Everunfold 前端、API、Celery Worker 和 Scheduler。
Docker 模式只保留 **一个常驻应用容器**，PostgreSQL 和 Redis 使用外部服务。
前后端源码仓库仍分别维护，本仓库负责配置、拉取、构建、配对和启动。
「日志 → 结构化日志」默认开启，应用按行输出 JSON，供外部日志系统采集。

在仓库根目录运行：

```bash
./setup.sh
```

首先显示所有配置，可按 `1` 顺序编辑、`2` 修改选中项、`3` 退出。
密钥自动生成但可查看、复制和修改；已有应用主密钥必须沿用。
“仅保存”会显示成功和配置绝对路径，继续留在页面。
“构建并启动”执行完成后按回车返回向导。

## 一、Docker 从零构建

Linux 主机准备 Git、curl 和可正常运行的 [Docker Engine](https://docs.docker.com/engine/install/)。
无需宿主机安装 Node.js；向导所用的 Python 3.12 由 uv 管理。
没有 uv 时，`setup.sh` 会询问是否从官方源安装到本仓库 `var/tools`，不修改系统 Python。

```bash
git clone https://github.com/wojiaoyishang/Everunfold-Deploy.git
cd Everunfold-Deploy
./setup.sh --docker
```

在统一向导中设置：

1. 自动拉取源码是否开启、前后端仓库 URL、各自的源码保存目录。
2. 后端与前端各自的持久数据目录。
3. PostgreSQL、Redis；Broker 和结果 Redis 留空时沿用 Redis 主机的 DB 1、DB 2。
4. 两端发布 URL、监听端口、节点控制台密码、容器网络，以及各自的宿主映射绑定 IP 和端口。

点击“检测连接”会在所选 Docker 网络内验证 PostgreSQL 认证/查询、迁移版本和 Redis PING。
首次会构建一个小型检测镜像。检测本身不初始化数据库。

新站点选择“初始化数据库并构建启动”；已有站点选择“构建并启动”。
普通启动默认也会初始化**确认没有用户对象的空库**；可关闭此选项。
已有数据库需要迁移时会停止并提示，使用“升级迁移”显式处理。

```bash
./setup.sh --docker update-backend    # 只更新兼容的后端代码和插件，不重编前端
./setup.sh --docker rebuild-frontend  # 复用已有镜像，只编译前端和前端插件
./setup.sh --docker start             # 应用最后一次成功构建
./setup.sh --docker restart           # 重启已创建的容器
./setup.sh --docker build             # 完整构建，暂不切换运行版本
./setup.sh --docker deploy            # 完整构建后启动
./setup.sh sync                 # 触发已配对节点的同步
./setup.sh logs                 # 查看合并后的前后端日志
```

插件的公开文件由所属应用在自己的域名下提供 `/plugin-assets/<插件ID>/<路径>`。完整发布和前端插件热更新会替换前端发布包内的 `assets/`，并保留旧的已编译资源供打开中的页面使用。后端直接读取自身发布目录里的公开文件。反向代理按两个域名各自转发并遵循原站的缓存头即可。

日常前端更新在向导选择「重新编译前端」，成功后选择「启动已构建版本」。后者复用镜像并挂载新产物。只想重启当前服务时，选择「重启容器」，容器会继续使用当前挂载的版本。

如果只修改了后端代码或插件，且依赖、数据库版本与前端契约都兼容，选择「仅更新后端」。它从后端 Git 提交准备只读代码目录，沿用现有镜像、前端产物和数据目录，也可带上 Git 忽略的本地后端插件。切换时重新登记插件，新插件仍需要在后台启用。已有库需要迁移时，先自行备份数据库，再执行 `build`、`migrate`、`start`。

详细的端口、挂载、1Panel 网络和升级步骤见 [Docker 教程](docker/README.md)。
其他服务器上的前端也能连接此后端，详见[接入外部前端](docker/README.md#接入外部前端)。

Docker 构建可配置 [容器软件源](docker/README.md#容器软件源)，包括 APT、PyPI、npm 和基础镜像引用。

## 二、不用 Docker

Linux 主机安装 Git、curl、rsync、Node.js **22.15.1 或更新的 22.x**、npm **10.9.2 或更新的 10.x**。
uv/Python 3.12 由 `setup.sh` 同样管理。后台部署需要可用的 systemd 用户会话。

```bash
git clone https://github.com/wojiaoyishang/Everunfold-Deploy.git
cd Everunfold-Deploy
./setup.sh --native
```

填写相同的数据库、发布 URL 和数据目录。源码在独立目录保存，编译和依赖安装在版本目录中执行。
点击“构建并启动”会安装并启用 `everunfold-<实例标识>.service` 用户服务，SSH 断开后仍由 systemd 管理。

没有 systemd 用户会话，或者只想在前台查看启动过程：

```bash
./setup.sh --native build
./setup.sh --native run
```

`run` 在前台启动全部进程，Ctrl+C 统一停止。`start` 使用后台用户服务，不会重新编译。
开机常驻与日志说明见 [直接部署教程](deploy/README.md)。

## 手动触发同步

在向导选择“触发同步”，或执行 `./setup.sh sync`。操作使用运行配置和后端数据库凭据，登记当前后端插件清单，并让 Worker 向已配对节点重发公开内容、站点设置和缓存策略。重试次数已用完的当前投递也会重新排队。
Docker 模式在本部署的运行容器内执行。原生前台模式可在另一个终端触发。表单中尚未保存的修改会保留在向导中。“已排队”表示后端已接受请求，实际投递结果可在节点状态或部署日志查看。

## 查看通讯密钥和接入其他前端

向导中的「查看双向密钥」可查看并复制当前表单里的本机「前端 → 后端」和「后端 → 前端」令牌。配置总览保持掩码。

1. 在运行中的部署打开「导出外部前端配对」，输入新前端的独立节点 ID 和后端 Worker 可达的接收器根地址。使用 HTTPS，可信私网 HTTP 需要显式勾选。首次使用此功能前，请更新后端并构建启动一次。
2. 导出后选择「启动已构建版本」应用新的后端令牌，再到后端 `/_nodes` 登记并启用该节点。已配对节点可只填节点 ID 重新导出同一对令牌。
3. 在目标前端按其部署方式运行 `./setup.sh --docker --connection-base64` 或 `./setup.sh --native --connection-base64`，再在不回显的提示处粘贴编码，不把令牌放进命令行。填写前端可达的后端内部地址，并在两端分别放行实际直连来源 IP/CIDR。

已配对并启用的前端可直接从后台右上角切换。入口前端复用已有的后端连接，后端通过目标节点的内部接收地址转发；浏览器无需访问该地址，也不需要配置工作区域名。旧版本升级见[多前端后台切换](deploy/README.md#多前端后台切换)。

命令行可导出配对，生成权限为 `0600` 的新 JSON 文件。

```bash
./setup.sh export-node --node web-remote \
  --receiver https://receiver.example.com --output /安全目录/web-remote.json
```

在目标前端运行 `./setup.sh --docker --connection-file /安全目录/web-remote.json` 或 `./setup.sh --native --connection-file /安全目录/web-remote.json` 导入。省略 `--output` 时，导出命令向标准输出写入 Base64。两种格式都含该节点的双向令牌、后端发布 URL 和数据库来源 UUID，请通过私密渠道传输。

## 节点连接配置保存位置

统一部署的根 `config.yaml` 或 `CONFIG_FILE` 指定文件保存两端的部署配置。初始双向令牌分属 `backend.environment` 和 `frontend.environment`，外部前端的初始后端配对也保存在 `backend` 分区。启动时生成 `var/runtime/backend/config.yaml` 和 `var/runtime/frontend/config.yaml`。

后端 `/_nodes` 的在线改动保存在 PostgreSQL 的 `frontend_node_registry`。逐节点来源规则和加密后的令牌位于 `bindings`。统一部署再次启动时保留在线连接规则，并把本机节点的在线令牌同步到前端运行配置。向导的“查看双向密钥”显示部署配置值。

独立部署的前端、后端各自使用仓库根 `config.yaml` 或各自的 `CONFIG_FILE`。远程前端的令牌从自己的 setup 或 `/admin/_nodes` 更新。前端允许后端 Worker 访问的 IP/CIDR 仍由该前端配置。

## 沿用已经配置好的前后端

新部署首次打开时，会读取默认源码目录中已有的 `config.yaml`，保留应用主密钥、数据库连接和节点凭据。
源码不在默认的同级目录时，先在向导修改源码路径，点“导入原配置”，重新检查总览。
此操作沿用原密钥和设置，不要求先填写新的数据库配置。也可以先执行一次性命令导入：

```bash
./setup.sh import \
  --backend-source /opt/everunfold/Everunfold-Backend \
  --frontend-source /opt/everunfold/Everunfold-Frontend
./setup.sh
```

至少一个所选源码目录须含有可用的 `config.yaml`。导入只读取原配置。
在向导中将两端数据路径指向原有的数据目录。统一配置已经存在时，`import` 拒绝覆盖。
新实例启用前，停掉原来的两个应用容器/进程，避免重复的 Scheduler、Worker 或端口占用。

## 配置和更新规则

- 默认统一配置为**本仓库根目录 `config.yaml`**；可用 `CONFIG_FILE=/绝对路径/config.yaml ./setup.sh` 指定。
- 每个部署实例使用独立目录；同目录的 `var/` 和默认数据目录属于一个实例。根配置丢失时须恢复备份，不会根据旧运行目录重新生成密钥。
- 配置按 `deployment`、`backend`、`frontend` 分区。两端运行文件生成到 `var/runtime/backend/config.yaml`、`var/runtime/frontend/config.yaml`，各进程的 `CONFIG_FILE` 分别明确指向它们。
- 日常改配置仍保留自动 `.bak`。部署配置格式迁移和显式 `migrate` 直接写入新配置，不另建 `.bak`；成功后移除原有的自动配置备份。不会删除导入来源、持久数据和另存的文件，也不会自动备份数据库。
- 浏览器节点页修改运行配置后，下一次打开/保存向导会合并回来。同一字段同时被修改时显示冲突，拒绝静默覆盖。
- 发布 URL 用于浏览器入口与资源链接；同机内部调用自动使用 `127.0.0.1` 加实际监听端口。同机双向令牌和来源 UUID 自动配对。
- 后端不添加“前端公开地址”字段，前端自行上报发布 URL；部署会登记并启用向导里选定的前端节点。
- 自动拉取开启时，空目录执行 `git clone`，已有仓库执行 **`git pull --ff-only`**（Git 2.31 或更新）。不冲突的本地改动和未跟踪文件会保留；如果快进会覆盖本地文件（也包括被 Git 忽略的文件），或遇到仓库不匹配、分叉等 Git 错误，则停止并交由用户处理。不自动 stash、reset 或 push。
- 完整构建使用源码工作区，可能纳入未提交的本地改动，并记录工作区是否有改动；关闭自动拉取时直接使用当前工作区。「仅更新后端」则发布 Git 提交和符合要求的本地插件，不发布其他未提交的源码或未跟踪文件。
- 每次成功构建生成独立版本，构建失败保留当前运行版本。启动前准备失败会保持停止状态并输出原因，旧产物仍保留。
- 由向导或 `setup.sh start` 启动时，检查数据库和节点配对后同步后端插件清单。已有库无需为插件清单单独执行迁移；普通的容器或 systemd 重启不执行这一步。
- 重启不拉取、不安装依赖、不编译。npm 下载缓存持久保存；完整构建仍用 `npm ci` 核验锁文件并输出详细日志。

配置、备份和 `var/runtime` 含私有密钥，文件使用 `0600`，已被 Git 忽略。
请一起备份统一配置、`var/runtime`、两端数据目录和外部数据库；不要更换已有站点的应用/TOTP 主密钥。

开发与交接见 [docs/README.md](docs/README.md)。
