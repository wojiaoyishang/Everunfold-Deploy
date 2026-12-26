# 用预构建发行包安装和更新

先到 [GitHub Releases](https://github.com/wojiaoyishang/Everunfold-Deploy/releases) 找到带 `everunfold-linux-*.json` 清单的版本。若尚未发布对应架构的包，可以按 [README](../README.md) 直接用源码安装。以下命令都在 Everunfold-Deploy 目录执行。新站先准备好 PostgreSQL、Redis 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。安装器通过 uv 运行 Python 3.12，首次运行需要联网准备安装器自身的依赖。

安装 Docker 版需要可用的 Docker Engine。发行镜像包含完整的前端、后端和内置插件。

```bash
uv run --locked --no-dev python deploy/release_cli.py --docker install
```

原生版需要 Linux、Node.js 22.15.1 至 22.x 和 systemd 用户会话。仅前台试跑时加 `--foreground`，可以省去 systemd。安装器会用预先打包好的 Python 依赖创建本机虚拟环境，前端已经编译好。

```bash
uv run --locked --no-dev python deploy/release_cli.py --native install
```

按终端给出的链接打开安装页，默认只监听本机 3080 端口。在远程服务器操作时，用自己电脑上的 SSH 客户端把本机 3080 转发到服务器 `127.0.0.1:3080`，保留终端链接里的完整路径。输入终端显示的一次性安装码，填写数据库、网站地址和管理员信息。Docker 版默认在 `everunfold-network` 网络里检查数据库，填写容器可以访问的主机名。主机上的服务可用 `host.docker.internal`，前提是服务允许从该网桥连接。

新站通过连接检查后，向导只对确认过的空库执行初始建表。接管已有实例时，沿用现有配置、密钥和数据目录。旧库需要迁移时按下面的升级流程处理。

## 升级

在原实例目录取得新候选版本。默认跟随 GitHub 最新正式版，也可用 `--version v1.2.3` 指定已发布的版本号。

```bash
uv run --locked --no-dev python deploy/release_cli.py update
```

下载并校验后，只更新 `var/built.yaml` 和对应的版本目录。检查新版本的部署要求及 `schema_revision`，备份数据库、配置、密钥与持久化目录。需要升级数据库时逐条执行 `./setup.sh migrate` 和 `./setup.sh start`。无需迁移时直接执行 `./setup.sh start`。原生前台试跑使用 `./setup.sh --native run`。

升级会沿用当前实例的运行方式。使用自定义 `CONFIG_FILE` 时，后续命令也要指向同一个文件。启动后用 `./setup.sh versions` 查看就绪记录。回退程序前先确认旧版本兼容当前数据库，详见[回退与清理](versions.md)。

## 选择版本和验证下载

每个版本的前后端、部署脚本都来自清单列出的三个 Git 提交。Linux x86_64 对应 `amd64`，aarch64 对应 `arm64`。安装器先读取当前架构的清单，再下载所选的一个包，检查文件大小、SHA-256、契约锁和数据库迁移版本。原生包还会检查清单要求的最低 glibc 版本。Docker 版检查镜像 ID 和架构。

服务器访问 GitHub 不方便时，把同一版本、同一架构的清单和一个归档复制到服务器的同一个目录。以下以 x86_64 上更新 Docker 版为例，目录内应有 `everunfold-linux-amd64.json` 和 `everunfold-docker-linux-amd64.tar.gz`。把示例版本号替换为实际版本。

```bash
uv run --locked --no-dev python deploy/release_cli.py update --source ./download --version v1.2.3
```

`install` 也接受 `--source` 与 `--version`。从可信渠道另外取得清单的 SHA-256 后，可加 `--manifest-sha256` 和 64 位小写十六进制值锁定清单。发布页的 `SHA256SUMS` 可用于检查下载是否完整，清单与归档一起被替换时，同来源的校验文件不能证明发布者身份。

## 私有插件

已有后端源码的实例可继续从源码目录读取被 Git 忽略的 `app/plugins/<插件名>/plugin.py`。没有源码时，在完成首次安装后将插件目录放入后端数据目录的 `private-plugins`，例如 `data/backend/private-plugins/my_plugin/plugin.py`。再次执行 `update` 和 `./setup.sh start`，再到后台启用。前端独立插件保存在前端数据目录的 `plugins` 下，名称需与发行包内置插件区分。私有插件需要额外依赖时，请使用包含这些依赖的自建版本。

为避免意外覆盖，私有后端插件和内置插件重名、链接指向目录外，或上次登记的私有插件缺失时，安装会停止。打包只使用 Git 已提交的前后端代码。请让私有文件始终留在公开仓库之外。

## 仅使用 Docker 镜像

如果机器上没有部署仓库或 uv，可以独立运行归档里的镜像。下例假设已校验 x86_64 归档和清单，安装了 `jq`，且 PostgreSQL 与 Redis 已接入 `everunfold-network`。两个数据卷分别保管配置和站点数据。

```bash
docker image load --input everunfold-docker-linux-amd64.tar.gz
image=$(jq -er '.packages.docker.image_id' everunfold-linux-amd64.json)
docker run -d --name everunfold --restart unless-stopped --network everunfold-network \
  -v everunfold-config:/config -v everunfold-data:/data \
  -p 127.0.0.1:3080:3080 -p 127.0.0.1:3000:3000 -p 127.0.0.1:3434:8001 "$image"
```

首次启动时，两个空卷会自动进入安装向导。打开 [本机安装页](http://127.0.0.1:3080/setup)，在本机终端执行以下命令读取一次性安装码。该文件只在安装期间使用。

```bash
docker exec everunfold cat /config/install-code
```

安装完成后容器会继续启动服务。再次启动会使用原配置。缺少任一卷、只剩配置或发现旧数据但缺少配置时，容器会停止，请检查 `docker logs everunfold` 并挂回正确的卷。已有站点无需继续映射 3080 端口。

独立镜像升级时，先备份数据库和两份卷，加载新镜像并从新清单重新读取镜像 ID。停止旧容器，保留原卷。若需要迁移，用新镜像执行以下命令。

```bash
docker run --rm --network everunfold-network \
  -v everunfold-config:/config -v everunfold-data:/data "$image" migrate
```

成功后给旧容器改名，再用新镜像和原卷启动。独立镜像使用自己的配置卷，部署仓库里的 `versions` 等命令只管理其自身实例。

## 维护者打包

在部署仓库的 Actions 选择 **Build Everunfold release**，指定版本标签和前后端完整的 40 位提交号。部署脚本来自本次运行选中的提交。工作流分别在两种 Linux 架构上构建 Docker 镜像和原生包，校验契约，再把各包安装到临时实例检查。默认只上传工作流产物。勾选 `publish` 后，两种架构全部通过才创建 GitHub Release。带 `-rc.1` 等后缀的标签作为预发布版本，需要显式指定版本号安装。

本地复现时使用全新检出的部署仓库、Docker、Git、rsync、uv 和 Node.js 22.15.1。以下命令在当前 Linux 架构上同时构建两个包，输出目录需为空。

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --locked python deploy/build_release.py \
  --version v1.2.3 --backend ../Everunfold-Backend --frontend ../Everunfold-Frontend --output ./dist
EVERUNFOLD_RELEASE_FIXTURE=./dist uv run --locked pytest -q tests/test_release_packages.py -k actual_release
```
