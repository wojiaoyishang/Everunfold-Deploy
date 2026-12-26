# 从空服务器准备 PostgreSQL 和 Redis

这一步做完，你会得到一座空的 PostgreSQL 数据库、一个能在里面建表的普通账号，以及一个带密码的 Redis 服务。建表和创建博客管理员留给部署助手。

**先看服务器上有没有这些服务。** 已有面板或云服务的用户可以直接看[填写对照表](#填写对照表)。如果是在恢复旧站，请找回原数据库、持久化数据和密钥，别用空库覆盖原来的连接信息。

下面两条路线任选一条。示例使用专用服务，沿用现有服务时不要重设其他应用的密码。命令分段执行，看到报错就先停下来。

## 路线一 · 在 Docker 网络内运行

下面以 PostgreSQL 16 和 Redis 7 为例。两者都只接入内部通信使用的 Docker 网络，不向宿主机发布数据库端口。应用容器稍后也加入这个网络。

### 1. 核对名字，创建网络

```bash
docker info
docker network ls
docker ps -a
docker volume ls
```

如果已有 `everunfold-network`，跳过创建网络这一步。如果 `postgresql`、`redis` 两个容器名或 `everunfold-pg`、`everunfold-redis` 两个卷名已被占用，先核对用途。要另建一套就换一组名字，并在后面的命令和向导中同步替换。

```bash
docker network create everunfold-network
```

### 2. 启动 PostgreSQL

用密码管理器准备三个不同的随机密码，分别给 PostgreSQL 管理员、应用数据库账号和 Redis。建议用至少 24 位的随机字母和数字，这样填连接地址时无需处理特殊符号。

第一条命令等待你输入**数据库管理员**密码。输入时不会显示字符，输完按回车。只在新数据卷首次初始化时设置，日后改环境变量不会重置库内密码。能管理 Docker 的人可以查看容器环境。

```bash
read -r -s -p 'PostgreSQL 管理员密码 ' POSTGRES_PASSWORD
export POSTGRES_PASSWORD
docker run -d --name postgresql --restart unless-stopped \
  --network everunfold-network \
  --mount type=volume,src=everunfold-pg,dst=/var/lib/postgresql/data \
  --env POSTGRES_PASSWORD postgres:16
unset POSTGRES_PASSWORD
docker exec postgresql pg_isready -h 127.0.0.1 -U postgres
```

等到最后一条显示 `accepting connections` 再继续。还没就绪只需重试最后一条。若容器退出，用 `docker logs --tail 50 postgresql` 看原因。

### 3. 创建博客专用账号和库

第一条命令要输入两次**应用数据库账号**的密码。第二条把新库的所有权交给这个账号。第三条用同一密码实际登录一次。

```bash
docker exec -it postgresql createuser -U postgres --pwprompt everunfold
docker exec -it postgresql createdb -U postgres --owner=everunfold everunfold
docker run --rm -it --network everunfold-network postgres:16 psql -h postgresql -U everunfold -d everunfold -W \
  -c 'SELECT current_user, current_database();'
```

看到用户名和库名都是 `everunfold` 就可以了。应用向导里用这个账号。请保留 `postgres` 账号供数据库管理使用。

### 4. 启动 Redis

在个人目录下新建一个只有自己能进入的目录。本例用 nano 编辑文件，也可以用你熟悉的编辑器。

```bash
mkdir -m 700 "$HOME/everunfold-secrets"
nano "$HOME/everunfold-secrets/redis.conf"
```

写入以下三行，**把第三行的中文占位文字换成 Redis 密码**。在 nano 里按 Ctrl+O 和回车保存，再按 Ctrl+X 退出。

```text
dir /data
appendonly yes
requirepass 替换为你的随机密码
```

保持外层目录权限为 `700`。只把这一个配置文件只读挂入容器，允许容器里的 Redis 用户读取它。

```bash
chmod 700 "$HOME/everunfold-secrets"
chmod 644 "$HOME/everunfold-secrets/redis.conf"
docker run -d --name redis --restart unless-stopped \
  --network everunfold-network \
  --mount type=volume,src=everunfold-redis,dst=/data \
  --mount "type=bind,src=$HOME/everunfold-secrets/redis.conf,dst=/usr/local/etc/redis/redis.conf,readonly" \
  redis:7-alpine redis-server /usr/local/etc/redis/redis.conf
docker run --rm -it --network everunfold-network redis:7-alpine redis-cli -h redis --askpass PING
```

按提示输入 Redis 密码，返回 `PONG` 就可以看[填写对照表](#填写对照表)。如果提示认证失败，核对保存的文件和口令，检查容器日志。这里的两个卷保存实际数据，更新应用时请保留。

## 路线二 · 在 Debian 或 Ubuntu 本机运行

适用于应用也直接运行在同一台系统上的情况。以下步骤以全新安装、使用 systemd 的机器为例。

```bash
sudo apt update
sudo apt install postgresql postgresql-client redis-server redis-tools
sudo systemctl enable --now postgresql redis-server
pg_isready -h 127.0.0.1
```

看到 `accepting connections` 后创建账号和库。第一条命令让你为应用账号设置密码，第三条用刚设的密码验证。系统要求输入 sudo 密码时，请输入当前 Linux 账号的密码。

```bash
sudo -u postgres createuser --pwprompt everunfold
sudo -u postgres createdb --owner=everunfold everunfold
psql -h 127.0.0.1 -U everunfold -d everunfold -W \
  -c 'SELECT current_user, current_database();'
```

确认结果中两列都是 `everunfold`。接着编辑新装的 Redis 配置。

```bash
sudoedit /etc/redis/redis.conf
```

让 `bind` 保留本机回环地址，保持 `protected-mode yes`。找到 `# requirepass ...` 示例行，去掉开头的 `#`，把后面的示例换成自己的 Redis 密码，建议至少 24 位随机字母和数字。确认只有一条生效的 `requirepass`。保存退出后执行以下命令。

```bash
sudo systemctl restart redis-server
redis-cli -h 127.0.0.1 --askpass PING
```

输入刚设置的 Redis 密码，返回 `PONG` 即可。若重启报错，用 `sudo systemctl status redis-server` 检查配置所在的行。

## 填写对照表

| 向导字段 | 同一 Docker 网络 | 同一台机器直接运行 |
| --- | --- | --- |
| PostgreSQL 主机 | `postgresql` | `127.0.0.1` |
| PostgreSQL 端口 | `5432` | `5432` |
| 用户名和数据库名 | 两项都填 `everunfold` | 两项都填 `everunfold` |
| PostgreSQL 密码 | 应用账号的密码 | 应用账号的密码 |
| 运行 Redis URL | `redis://:口令@redis:6379/0` | `redis://:口令@127.0.0.1:6379/0` |

把 `口令` 换成实际值。上表按两个专用服务编写。使用托管服务时，以服务商提供的主机、TLS 选项和账号为准，确认允许应用所在机器访问。默认还需要 Redis 的 1、2 号库供任务队列和结果使用。

数据库本机能连通之后，还要从应用一侧再测一次。回到[下载并打开助手](../README.md#下载并打开助手)，按教程填写连接信息，再选「检测连接」。
