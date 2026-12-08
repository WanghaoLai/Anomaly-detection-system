# 工业视觉异常检测管理系统机器迁移手册

适用范围为本仓库的 Vue + FastAPI + MySQL 单机部署。正式环境使用仓库已有的 Linux、systemd 和 Nginx 模板。文末提供 macOS 和 Windows 本地启动方式。示例域名、账号和路径需要与实际环境对应。

```text
浏览器 → Nginx（HTTPS、Vue 静态文件、/api）→ FastAPI（本机 9090）
                                               ├─ MySQL、上传文件
                                               ├─ SSH/SFTP → GPU 主机（监控、PBAS、远程实验文件）
                                               └─ DashScope、向量库（启用知识库时）
```

应用机可以没有 GPU。GPU 主机上的 runner 用已登记的 Conda Python 执行 PBAS，FastAPI 通过 SFTP 下发配置并轮询日志和运行清单。

## 1. 确定迁移范围并准备文件

| 情形 | 需要准备 |
| --- | --- |
| 全新部署 | 同一发布版本的应用源码、SQL 基线和迁移目录、生产配置模板、前端构建产物。首个管理员和算法、数据集记录按需创建。 |
| 更换应用机 | 同一发布版本，加上 MySQL 备份（含迁移记录）、上传文件、知识库状态和按需配置的凭据。记录现有 GPU 主机的稳定 ID、SSH 地址、端口和远程目录。 |
| 同时更换 GPU 主机 | 再准备 PBAS 源码及本地补丁、Conda 环境导出、数据集及划分文件、预训练权重、两个 runner、历史控制目录及运行产物。 |

从 [项目 Git 仓库](https://github.com/WanghaoLai/Anomaly-detection-system) 获取发布版本。可以下载指定版本的源码归档，也可以在准备发布的机器上执行：

```bash
git clone https://github.com/WanghaoLai/Anomaly-detection-system.git
cd Anomaly-detection-system
git fetch --tags
git switch --detach '替换为已确认的标签或完整提交号'
git rev-parse HEAD
git status --short
```

本次编写时，工作区的 `ad_system.sql`、README 和 GPU 状态修复包含本地未提交改动。若要交付这份工作区，应先把所需改动纳入同一发布提交，或从经过核对的文件制作受控发布包。远端分支的版本和本地运行版本需要分别核对，尤其要确认 SQL 基线包含本发布版本的结构。

发布包至少包含 `fastapi-app/`（含 `migrations/`）、`requirements.txt`、`ad_system.sql`、`deploy/`、`.env.production.example`、`scripts/phase0_pbas_runner.py`、`scripts/phase0_pbas_inference_runner.py` 和 `vue/dist/`。如要重建前端，同时带上 `vue/` 源码和 `package-lock.json`。可从干净发布提交生成源码归档，并将同版本构建出的 `vue/dist/` 单独打包。记录提交号和归档的 SHA-256，传到目标机后核对。业务备份与凭据通过受控渠道单独传输。虚拟环境和 `node_modules` 在目标平台重建。

没有现成发布包时，可从项目根目录在构建机生成以下两份归档。先按第 2 节完成前端构建。

```bash
git archive --format=tar.gz --output=../ad-source.tar.gz HEAD
tar -czf ../ad-frontend.tar.gz vue/dist
(cd .. && shasum -a 256 ad-source.tar.gz ad-frontend.tar.gz > ad-release.SHA256SUMS)
```

在目标机用 `sha256sum -c ad-release.SHA256SUMS` 核对两份归档，创建一个空的解包目录，再分别用 `tar -xzf` 解到该目录。也可以从 Git 克隆指定版本，再把前端归档解到克隆目录。

迁移前记录旧实例的应用版本、MySQL 版本和表排序规则、数据库名、上传和知识库路径、向量库类型及当前 release、GPU 地址与任务目录、启用的功能。环境变量盘点只记录键名和路径等必要信息，实际密码、令牌和私钥存放于现有密钥管理渠道。

## 2. 安装应用机依赖和发布文件

以下步骤按采用 systemd 的 Linux 主机编写。使用目标发行版的软件源安装 Git（需要克隆时）、Python 3.12 或经验证的更高版本及其 venv 支持、Nginx、MySQL 客户端、OpenSSH 客户端、curl、rsync 和 nc。MySQL 可部署于本机或由现有数据库服务提供。当前 SQL 基线含有 `utf8mb4_0900_ai_ci`，目标应使用支持该排序规则的 MySQL，例如 MySQL 8.0/8.4，并在目标版本试导入。已有数据库迁移应先在与源库兼容的版本演练，确认版本升级路径。 [MySQL 排序规则文档](https://dev.mysql.com/doc/refman/8.0/en/charset-mysql.html)

例如，在软件源提供 Python 3.12 的 Ubuntu 环境可执行以下命令。使用远程 MySQL 时安装客户端即可。本机数据库由目标软件源提供时，安装 `mysql-server` 后启动 `mysql` 服务，并先核对实际版本和排序规则。

```bash
sudo apt-get update
sudo apt-get install -y git python3.12 python3.12-venv nginx mysql-client \
  openssh-client curl rsync netcat-openbsd
```

前端构建机使用经项目验证的 Node.js LTS。当前锁定的 `marked` 要求 Node.js 至少 20，构建使用 `npm ci`。已有同版本 `vue/dist/` 的正式应用机可以跳过 Node.js 安装。后端的 `requirements.txt` 固定了直接依赖，建议记录实际构建和部署时的解释器及依赖版本。 [前端锁文件](../vue/package-lock.json) · [npm ci 文档](https://docs.npmjs.com/cli/commands/npm-ci/)

```bash
# 构建机，项目根目录
node --version
npm --version
npm --prefix vue ci
npm --prefix vue run build
test -f vue/dist/index.html
test -f vue/dist/runtime-config.js
```

在目标应用机创建独立系统账号和目录。以下是首次部署示例，应用发布目录由部署管理员维护，业务数据目录由运行账号写入。

```bash
getent passwd anomaly-detection >/dev/null ||
  sudo useradd --system --user-group --shell /usr/sbin/nologin anomaly-detection
sudo install -d -m 0755 /srv/anomaly-detection-system
sudo install -d -m 0750 -o root -g anomaly-detection /etc/anomaly-detection-system
sudo install -d -m 0750 -o anomaly-detection -g anomaly-detection \
  /var/lib/anomaly-detection-system \
  /var/lib/anomaly-detection-system/uploads \
  /var/lib/anomaly-detection-system/knowledge
```

从已经解包且经过检查的发布目录复制文件。下例假设前端构建产物已放在发布目录的 `vue/dist/`。

```bash
sudo rsync -a --chown=root:root \
  --exclude='.git/' --exclude='.env' --exclude='node_modules/' \
  --exclude='.venv/' --exclude='fastapi-app/files/' \
  --exclude='fastapi-app/chroma_db/' --exclude='fastapi-app/qdrant_db/' \
  ./ /srv/anomaly-detection-system/
cd /srv/anomaly-detection-system
python3.12 --version
sudo python3.12 -m venv .venv
sudo .venv/bin/python -m pip install -r requirements.txt
sudo .venv/bin/python -m pip check
```

检查 Nginx 运行账号可以读取 `vue/dist/` 及其中的资源。目标架构上若缺少 Python 依赖的二进制包，根据实际报错补装系统编译依赖，再验证 `pip check` 和应用启动。

## 3. 配置应用与服务账号

首次安装复制 [生产环境模板](../.env.production.example) 为 `/etc/anomaly-detection-system/app.env`。迁移已有实例时，使用新模板承接需要的旧配置和凭据，将本机路径改为新机器路径。生产进程从 systemd 的 `EnvironmentFile` 读取配置。代码还会读取仓库根目录和后端目录的 `.env`，因此正式发布包中应排除开发机的这两份文件。 [配置加载实现](../fastapi-app/settings.py) · [systemd 环境文件语法](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

```bash
cd /srv/anomaly-detection-system
if ! sudo test -e /etc/anomaly-detection-system/app.env; then
  sudo install -m 0600 -o root -g root .env.production.example \
    /etc/anomaly-detection-system/app.env
fi
sudoedit /etc/anomaly-detection-system/app.env
```

| 配置 | 操作 |
| --- | --- |
| `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD` | 填入新实例所用的数据库连接。远程数据库应仅允许授权应用机访问。 |
| `JWT_SECRET_KEY` | 新安装可用 `python3.12 -c 'import secrets; print(secrets.token_urlsafe(64))'` 生成，写入受保护的配置文件。迁移时需要保留现有会话才沿用旧密钥，并同时考虑域名和会话数据。更换密钥后用户须重新登录。 |
| `CORS_ALLOWED_ORIGINS`、`JWT_COOKIE_SECURE` | 填正式浏览器访问地址，例如 `https://system.example.com`。HTTPS 生产环境保持安全 Cookie。 |
| `FILE_UPLOAD_DIR`、`AI_RAG_ARTIFACT_PATH` | 使用前面创建的持久化目录。若启用嵌入缓存或指定 OCR 语言包，相关路径也要在新机器上重新核对。 |
| `DB_SCHEMA_CHECK_ENABLED` | 保持 `true`，确保后端启动时校验迁移历史。 |
| `TRAINING_EXECUTOR_ENABLED` | 新环境先设为 `false`。SSH、SFTP、runner 和 GPU 验证通过后，再按需开启。 |

下列 Bash 函数让迁移命令使用与正式应用相同的账号和环境文件。定义后在当前终端复用。它通过临时 systemd 单元执行命令，并等待退出。

```bash
app_run() {
  sudo systemd-run --quiet --wait --pipe --collect \
    --uid=anomaly-detection --gid=anomaly-detection \
    --property=EnvironmentFile=/etc/anomaly-detection-system/app.env \
    --working-directory=/srv/anomaly-detection-system/fastapi-app \
    /srv/anomaly-detection-system/.venv/bin/python "$@"
}
```

## 4. 初始化数据库或恢复旧实例

### 4.1 全新数据库

连接目标 MySQL，以数据库管理员创建空库和应用账号。以下 `127.0.0.1` 示例对应同机 TCP 连接。数据库在另一台机器时，账号的来源地址应对应实际应用机或其出口。

```sql
CREATE DATABASE ad_system CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'ad_system'@'127.0.0.1' IDENTIFIED BY '替换为实际数据库密码';
GRANT SELECT, INSERT, UPDATE, DELETE ON ad_system.* TO 'ad_system'@'127.0.0.1';
SHOW COLLATION LIKE 'utf8mb4_0900_ai_ci';
SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'ad_system';
```

确认选中的库为空，且 `ad_system.sql` 已核对与发布迁移版本一致。此基线含 `DROP TABLE IF EXISTS`。基线导入与首次创建迁移表需要 DDL 权限。示例中数据库管理员导入 SQL，临时为应用账号授予创建迁移表所需的权限，待登记完成后收回。

```bash
cd /srv/anomaly-detection-system
mysql -u root -p --default-character-set=utf8mb4 ad_system < ad_system.sql
```

此处及后文的 `mysql -u root -p` 使用本机管理员账号。若管理员通过 Unix socket 认证，按本机配置使用 `sudo mysql`。若使用远程数据库，给客户端指定 `-h`、`-P` 和有权限的账号。

```sql
GRANT CREATE ON ad_system.* TO 'ad_system'@'127.0.0.1';
```

```bash
app_run manage_migrations.py baseline --version latest
app_run manage_migrations.py status
app_run manage_migrations.py check
```

```sql
REVOKE CREATE ON ad_system.* FROM 'ad_system'@'127.0.0.1';
```

`baseline` 只登记迁移历史及校验和。结构核对须在执行前完成。若基线只对应已知旧版本，应登记实际版本，再用 `apply` 应用剩余迁移。版本无法确定时，先在临时库核验。 [迁移实现](../fastapi-app/common/migrations.py)

首次管理员密码可用系统的 bcrypt 实现生成。以下命令通过交互提示读取明文，命令本身不包含密码：

```bash
cd /srv/anomaly-detection-system/fastapi-app
../.venv/bin/python -c 'from getpass import getpass; from bcrypt import hashpw, gensalt; p = getpass("初始管理员密码：").encode(); assert 12 <= len(p) <= 72, "请输入 12–72 字节的密码"; print(hashpw(p, gensalt()).decode())'
```

在受控 MySQL 会话中填写生成的哈希。管理员账号存于 `admin` 表，登录时选择“管理员”。

```sql
INSERT INTO admin (username, password, name, role)
VALUES ('admin', '替换为生成的 bcrypt 哈希', '系统管理员', '管理员');
```

### 4.2 恢复已有实例

先用备份在隔离环境演练。正式切换前停止新提交和知识库发布，等待训练、推理任务结束，或在旧页面停止任务并确认已退出。至少核对 `QUEUED`、`STARTING`、`RUNNING`、`STOPPING`。停止旧后端后再做最终备份，避免文件、数据库与知识库指针取自不同时间。关闭旧应用机上的 FastAPI 不会终止 GPU 上由 `nohup` 启动的进程。

在旧应用环境使用实际路径。上传与知识库文件分别归档，方便目标机更换目录名。MySQL 示例适用于以 InnoDB 为主的库。执行前替换地址、端口、备份账号和库名。 [MySQL 逻辑备份文档](https://dev.mysql.com/doc/refman/8.0/en/mysqldump.html)

```bash
umask 077
backup_dir="$PWD/ad-migration-backup"
mkdir -p "$backup_dir"
old_upload_dir='/替换为旧机实际上传目录'
old_knowledge_dir='/替换为旧机实际知识库目录'

mysqldump -h '旧数据库地址' -P 3306 -u '备份账号' -p \
  --single-transaction --quick --no-tablespaces --set-gtid-purged=OFF \
  --default-character-set=utf8mb4 ad_system > "$backup_dir/ad_system.backup.sql"
tar -C "$old_upload_dir" -czf "$backup_dir/uploads.tar.gz" .
tar -C "$old_knowledge_dir" -czf "$backup_dir/knowledge.tar.gz" .
(
  cd "$backup_dir" &&
  shasum -a 256 ad_system.backup.sql uploads.tar.gz knowledge.tar.gz > SHA256SUMS
)
```

确认每条备份命令退出码为零。没有知识库目录的基础实例可以跳过对应归档，并同步调整校验清单。源机器没有 `shasum` 时可用 `sha256sum` 生成同格式清单。知识库索引如需换服务，随 [第 6 节](#6-恢复或配置知识库按需)准备。上传文件按数据库记录中的相对路径恢复。MySQL 备份应包含 `schema_migrations`、账号、会话、任务、产物索引等完整表。

在目标机停着应用服务，确认目标库和持久化目录是本次恢复专用的空目标。创建库和应用账号可参考上一节，跳过其中的基线导入与管理员创建。若计划继续使用原远程 MySQL，完成备份后为新应用机开通该库访问权限，恢复文件目录，跳过数据库导入，并确保旧实例已停、同一时刻只有新实例使用生产库。以下命令从备份包所在目录执行：

```bash
sha256sum -c SHA256SUMS
mysql -u root -p --default-character-set=utf8mb4 ad_system < ad_system.backup.sql
sudo tar -xzf uploads.tar.gz -C /var/lib/anomaly-detection-system/uploads
sudo tar -xzf knowledge.tar.gz -C /var/lib/anomaly-detection-system/knowledge
sudo chown -R anomaly-detection:anomaly-detection \
  /var/lib/anomaly-detection-system/uploads /var/lib/anomaly-detection-system/knowledge
app_run manage_migrations.py status
```

如果有待应用的迁移，先读对应 SQL 的预检说明。为正式应用账号临时授予本次迁移所需的权限后，执行 `app_run manage_migrations.py apply` 并收回临时权限。也可以为临时 systemd 单元准备独立的受保护环境文件，使用指向同一目标库的迁移账号。结束后用正式应用账号执行 `app_run manage_migrations.py check`。旧库没有迁移历史、存在校验和冲突或迁移失败时，先核对实际表结构和来源版本，再继续升级。恢复后若启动检查发现旧账号明文密码，按仓库的 `migrate_passwords.py --apply` 工具完成哈希迁移。 [密码迁移工具](../fastapi-app/migrate_passwords.py)

## 5. 连接 GPU 并配置远程执行

### 5.1 开通网络、账号及指纹

- 从新 **应用机** 检查到每台 GPU 的实际地址和端口。若 GPU 在内网，先配置组织已授权的 VPN、ZeroTier 或私网路由。此前 A100 的 `22` 端口在握手前超时，本机 ZeroTier 网络无该地址的路由。新应用机也应对 A100 做同样的预检。
- GPU 主机应运行 SSH 服务并支持 SFTP。使用低权限监控账号（例如 `gpu_observer`）和独立执行账号（例如 `adtrainer`）。将对应公钥加入各自的 `authorized_keys`。执行账号可读源码、环境、数据集和所需训练产物，并可写自己的控制及输出目录。
- 从 GPU 管理员或已受信任的控制台核对 SSH 主机密钥指纹，再写入应用机 `known_hosts`。非默认端口的条目主机部分使用 `[主机]:端口`。GPU 地址或端口变更时按新地址重新核对。已有远程环境可以继续使用原账号，也可以将新应用机的专用公钥加入授权后切换。
- 在应用机上创建 `/etc/anomaly-detection-system/ssh/`（建议 `root:anomaly-detection`、`0750`）。私钥由应用服务账号读取（例如属主 `anomaly-detection`、权限 `0600`），`known_hosts` 由部署管理员维护并允许服务账号读取。

使用新密钥时，以下命令以新应用机生成独立监控密钥为例。执行账号和 A100 监控账号按实际用途分别生成，或通过既有密钥管理流程部署凭据。当前服务从文件读取密钥，使用无交互方式连接。

```bash
sudo install -d -m 0750 -o root -g anomaly-detection \
  /etc/anomaly-detection-system/ssh
sudo ssh-keygen -t ed25519 -N '' \
  -f /etc/anomaly-detection-system/ssh/gpu_observer_key
sudo chown anomaly-detection:anomaly-detection \
  /etc/anomaly-detection-system/ssh/gpu_observer_key
sudo chmod 0600 /etc/anomaly-detection-system/ssh/gpu_observer_key
```

在 GPU 主机的受信任控制台核对主机指纹，例如查看 `sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 的结果。应用机可用 `ssh-keyscan -p 端口 -t ed25519 主机` 采集候选公钥，并用 `ssh-keygen -lf 候选文件` 比对。核对一致后再将条目写入 `known_hosts`，并设为 `root:anomaly-detection`、`0640`。如果服务器使用其他密钥类型，按实际配置调整两端命令。

在新应用机执行。主服务器和 A100 分别测试，`gpu_host` 和 `gpu_port` 替换为对应配置：

```bash
gpu_host='替换为GPU主机地址'
gpu_port=22
getent ahostsv4 "$gpu_host"
gpu_ip=$(getent ahostsv4 "$gpu_host" | awk 'NR == 1 {print $1}')
ip route get "$gpu_ip"
nc -vz -w 5 "$gpu_host" "$gpu_port"  # 需要 nc
sudo -u anomaly-detection ssh -o BatchMode=yes -o ConnectTimeout=5 \
  -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=/etc/anomaly-detection-system/ssh/known_hosts \
  -i /etc/anomaly-detection-system/ssh/gpu_observer_key \
  -p "$gpu_port" "gpu_observer@$gpu_host" \
  'nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader'
```

同样用训练账号和独立密钥测试 SSH。应用端直接连接配置中的目标，应在正式应用进程使用的网络环境中验证。以下命令以训练服务器已配置的地址和端口为例，进入 SFTP 后执行 `ls` 和 `quit`，按下一节核对目录权限。

```bash
sudo -u anomaly-detection sftp -o BatchMode=yes -o ConnectTimeout=5 \
  -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=/etc/anomaly-detection-system/ssh/known_hosts \
  -i /etc/anomaly-detection-system/ssh/adtrainer_key \
  -P "$gpu_port" "adtrainer@$gpu_host"
```

### 5.2 准备 GPU 主机上的文件

**只换应用机**时保留已有 GPU 主机的文件、任务路径和服务器 ID，只核对新应用机凭据及下面各项。**同时换 GPU** 时，在目标 GPU 主机完成：

1. 安装并验证 NVIDIA 驱动、SSH 服务、Conda 及 PBAS 所需环境。优先从旧 GPU 导出已验证环境。例如在旧 GPU 执行 `conda env export -p /实际路径/pbas > pbas-environment.yml`，检查并去掉导出文件中的旧 `prefix` 后，在新 GPU 运行 `conda env create -p /opt/conda/envs/pbas -f pbas-environment.yml`。核对 pip 部分、私有源和架构差异。历史 PBAS 验收使用 Python 3.9.15、PyTorch 2.1.2+cu121，按新 GPU 驱动和旧源码验证可用组合。 [历史训练验收](training-phase-0.md) · [Conda 环境导出](https://docs.conda.io/projects/conda/en/stable/commands/export.html) · [PyTorch 平台安装](https://docs.pytorch.org/get-started/additional-platforms/)
2. 从旧 GPU 同步已验证的 PBAS 源码和预训练权重，记录其 Git 提交和本地补丁。新安装可从官方仓库获取源码，再切换到与本系统 runner 验证过的修订并应用现有补丁。下方提供获取与依赖安装示例。PBAS 入口应为 `main.py`。如依赖运行时自动下载权重，按实际项目的缓存位置预置，并用执行账号验证读取。 [PBAS 官方仓库与数据下载入口](https://github.com/cqylunlun/PBAS)
3. 同步已有数据集，或按数据集发布方许可下载并解压。MVTec AD、MPDD、BTAD 的类别目录应包含 `train/` 和 `test/`，需要像素评估时同时保留缺陷标注。VisA 还需要 `split_csv/1cls.csv`。建议先用 MVTec AD 的 `screw` 类别做完整训练推理验证。 [MVTec AD 下载与许可](https://www.mvtec.com/research-teaching/datasets/mvtec-ad) · [仓库数据集映射](training-dataset-isolation.md)
4. 将发布包的两个 runner 传到 GPU 主机的临时目录。例如在发布目录执行 `scp -P "$gpu_port" scripts/phase0_pbas_runner.py scripts/phase0_pbas_inference_runner.py "部署账号@$gpu_host:~/gpu-staging/"`，目标临时目录须已创建。然后由 GPU 管理员执行以下安装命令。
5. 如需保留历史实验和推理能力，恢复旧训练、推理的控制目录与运行目录，包括 `command.json`、`config.json`、`manifest.json`、日志、checkpoint、`center.pth` 和评估输出。数据库与配置快照包含远程绝对路径，推理会校验快照与运行路径。优先保留原绝对路径和稳定 ID。若两者必须改变，先在隔离环境验证历史下载与推理，并为旧实验保留可访问的历史路径。旧 GPU 上的运行中进程不能随文件复制到新 GPU，应提前收尾后再在新 GPU 重提。

全新 GPU 环境且没有可用的旧环境导出时，可按以下方式准备 PBAS。在有权限写入示例目录的 GPU 管理账号下执行，并先取得已验收的 PBAS 修订。是否支持某个数据集，应以所部署源码和 runner 的联合测试为准。

```bash
git clone https://github.com/cqylunlun/PBAS.git /srv/gpu/PBAS
git -C /srv/gpu/PBAS switch --detach '替换为已验收的PBAS提交号'
conda create -p /opt/conda/envs/pbas python=3.9.15
/opt/conda/envs/pbas/bin/python -m pip install -r /srv/gpu/PBAS/requirements.txt
/opt/conda/envs/pbas/bin/python -m pip check
```

```bash
# GPU 主机，GPU 管理员，已创建 adtrainer 账号及同名组
sudo install -d -m 0755 -o root -g root /home/adtrainer/bin
sudo install -m 0644 -o root -g root \
  ~/gpu-staging/phase0_pbas_runner.py \
  /home/adtrainer/bin/phase0_pbas_runner_dataset_v2.py
sudo install -m 0644 -o root -g root \
  ~/gpu-staging/phase0_pbas_inference_runner.py \
  /home/adtrainer/bin/phase0_pbas_inference_runner.py
sudo install -d -m 0750 -o adtrainer -g adtrainer \
  /home/adtrainer/training-control /home/adtrainer/training-runs \
  /home/adtrainer/inference-control /home/adtrainer/inference-runs

nvidia-smi
sudo -u adtrainer /opt/conda/envs/pbas/bin/python -c \
  'import torch; print(torch.__version__, torch.version.cuda); assert torch.cuda.is_available(); print(torch.cuda.device_count())'
sudo -u adtrainer test -r /srv/gpu/PBAS/main.py
sudo -u adtrainer test -r /srv/gpu/datasets/mvtec_ad/screw/train
sudo -u adtrainer test -w /home/adtrainer/training-runs
sudo -u adtrainer /opt/conda/envs/pbas/bin/python \
  /home/adtrainer/bin/phase0_pbas_runner_dataset_v2.py --help
```

在同一账号下核对控制目录和推理输出目录权限，以及 `/usr/bin/nohup`、`/usr/bin/setsid`、`/usr/bin/env` 的可执行性。runner 是由配置中的 Conda Python 启动的。若有本版本生成的测试配置，可以用 `--config 测试文件 --check` 核对训练输入路径，完整执行仍以系统页面的短任务验收为准。

### 5.3 回填应用机配置及算法、数据集记录

| 配置 | 要点 |
| --- | --- |
| `GPU_SERVER_*` | 主监控服务器，稳定 ID 为 `primary`。配置显示名、主机、SSH 端口、监控账号、密钥、`known_hosts` 与实际 GPU 数量。若开放文件列表，核对账号映射和允许目录。 |
| `GPU_ADDITIONAL_SERVERS_JSON` | 追加监控服务器，如 `a100-server`。每台单独提供主机、端口、账号、凭据和指纹文件。历史记录依赖已有 ID。 |
| `TRAINING_SERVER_*`、`TRAINING_EXECUTOR_ENABLED` | 设置主 GPU 上的执行账号连接，验证后设为 `true`。显式配置执行账号的密钥和主机指纹路径。推理复用这一连接。 |
| `TRAINING_REMOTE_*`、`INFERENCE_REMOTE_*` | 设置两个 runner 的绝对路径及各自的控制、输出根目录，跟 GPU 主机实际文件一一对应。 |
| `TRAINING_GPU_ALLOWLIST` | 用逗号分隔实际允许调度的物理索引，以 `nvidia-smi` 显示为准。 |

以下示例展示主机与追加监控的配置关系。替换地址、文件、端口和 GPU 索引，写入 `app.env`。训练及推理目录沿用生产模板，并与上节安装路径核对。

```dotenv
GPU_SERVER_NAME='主 GPU 服务器'
GPU_SERVER_HOST=gpu-primary.internal.example
GPU_SERVER_PORT=22
GPU_SERVER_SSH_USER=gpu_observer
GPU_SERVER_PRIVATE_KEY_PATH=/etc/anomaly-detection-system/ssh/gpu_observer_key
GPU_SERVER_KNOWN_HOSTS_PATH=/etc/anomaly-detection-system/ssh/known_hosts
GPU_ADDITIONAL_SERVERS_JSON='[{"id":"a100-server","name":"A100 GPU 服务器","host":"a100.internal.example","port":22,"ssh_user":"gpu_observer","private_key_path":"/etc/anomaly-detection-system/ssh/a100_observer_key","known_hosts_path":"/etc/anomaly-detection-system/ssh/known_hosts","expected_gpu_count":4}]'
TRAINING_SERVER_HOST=gpu-primary.internal.example
TRAINING_SERVER_PORT=22
TRAINING_SERVER_SSH_USER=adtrainer
TRAINING_SERVER_PRIVATE_KEY_PATH=/etc/anomaly-detection-system/ssh/adtrainer_key
TRAINING_SERVER_KNOWN_HOSTS_PATH=/etc/anomaly-detection-system/ssh/known_hosts
TRAINING_GPU_ALLOWLIST=0,1,2,3
TRAINING_EXECUTOR_ENABLED=true
```

当前代码仅对 `primary` 实现训练、推理调度，追加 A100 后可以监控。若要把现有主执行目标迁到 A100，需一并处理主服务器配置、数据库中算法/数据集的归属及既有任务的路径，先在恢复环境验证历史记录，避免旧任务被指向错误的主机。 [GPU 配置实现](../fastapi-app/settings.py) · [训练执行器](../fastapi-app/services/training_executor_service.py)

首次登录管理员后，在算法管理登记 `PBAS`，关联 `primary`，设置源码目录（如 `/srv/gpu/PBAS`）、Conda 环境根目录（如 `/opt/conda/envs/pbas`）和入口 `main.py`。在数据集管理登记 `MVTec AD`，关联同一个 `primary` 并填写根目录（如 `/srv/gpu/datasets/mvtec_ad`）。已有实例从数据库恢复这些记录，逐项核对可读性及路径。当前执行器从已登记的算法和数据集记录构建运行白名单。 [算法适配器](algorithm-adapters.md)

## 6. 恢复或配置知识库（按需）

现有实例应先恢复 `AI_RAG_ARTIFACT_PATH` 下的原文、DocStore、release 清单与 `active_release.json`，并保证指针可找到对应向量索引。应用机换机时可继续使用原 Qdrant 服务，配置相同的 `AI_VECTOR_STORE_PROVIDER`、`AI_QDRANT_MODE`、`AI_QDRANT_URL`、密钥和 embedding 模型。变更集群时，按供应方支持的方式恢复索引，或按仓库手册从 DocStore 重建、校验并发布候选 release。Chroma 的现有数据在 `fastapi-app/chroma_db/`，当前实现从该位置读取，应单独备份和恢复并赋予服务账号所需权限。Qdrant 本地模式使用 `AI_QDRANT_PATH`。 [Qdrant 迁移手册](qdrant-migration-runbook.md) · [知识库路径实现](../fastapi-app/services/knowledge_service.py)

启用入库和问答前核对 DashScope 密钥、LLM/embedding 模型、向量维度与网络出口。生产模板开启 ClamAV 扫描及 OCR。按模板核对 `clamscan` 及病毒库位置、更新状态，检查 Tesseract、Poppler 的 `pdftoppm` 和 `pdfinfo`，以及 `AI_RAG_OCR_TESSDATA_PATH` 下是否有 `chi_sim`、`eng` 对应语言文件。旧实例用到本地精排时还需安装相应依赖与模型，核对 `AI_RAG_RERANKER_MODEL`。基础部署可暂缓配置知识库，在正式对用户开放前逐项完成入库、检索和权限验证。

## 7. 启动服务并验收

将仓库模板安装到 Linux。Nginx 配置目录以采用 `/etc/nginx/conf.d/*.conf` 的发行版为例。先配置实际域名与 TLS 证书，并将模板中的 `system.example.com`、证书路径和必要的目录路径改成真实值。

```bash
cd /srv/anomaly-detection-system
sudo install -m 0644 deploy/anomaly-detection-system.service /etc/systemd/system/
sudo install -m 0644 deploy/nginx.conf /etc/nginx/conf.d/anomaly-detection-system.conf
sudoedit /etc/nginx/conf.d/anomaly-detection-system.conf
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable --now anomaly-detection-system
sudo systemctl enable --now nginx
sudo systemctl reload nginx

curl -fsS http://127.0.0.1:9090/api/health/live
curl -fsS http://127.0.0.1:9090/api/health/ready
curl -fsS https://system.example.com/api/health/ready
sudo journalctl -u anomaly-detection-system -n 100 --no-pager
```

前端沿用同源 `/api`。Nginx 处理 Vue 深链接的回退，代理保留 `/api` 前缀，并关闭代理缓冲以支持 SSE。保持后端仅监听 `127.0.0.1:9090`，生产模板使用单 worker。改动 `app.env` 后通过 `sudo systemctl restart anomaly-detection-system` 加载。若只改环境变量，不需要重新构建 Vue。 [Nginx 模板](../deploy/nginx.conf) · [systemd 模板](../deploy/anomaly-detection-system.service)

| 验收项 | 通过条件 |
| --- | --- |
| 基础服务 | 内外两条就绪请求均为 HTTP 200，响应 `data.ready=true`。数据库、schema、可写目录和启用的监视器状态正常。 |
| 浏览器 | 用管理员和普通用户分别登录，刷新页面后会话可用。验证算法与数据集列表、一次上传和下载。恢复实例时抽查旧账号、附件与历史记录。 |
| GPU 监控 | “服务器信息”可切换主服务器与 A100，并显示各自真实 GPU 状态。使用普通用户切换时走普通查询，管理员验证强制刷新。若异常，查 `/api/server/summary`、管理员的 `/api/server/configuration-health` 和后端日志。 |
| 训练和推理 | 在已确认空闲的 GPU 上选 PBAS + MVTec AD + `screw` 跑 1 epoch。检查状态从排队到 `SUCCEEDED`，日志、`manifest.json`、指标和 checkpoint 可读；使用该成功任务发起推理，确认评估结果可读。 |
| 知识库 | 恢复实例先查已有文档和引用。验证一次受控文档入库、检索和流式回答，并用普通用户抽查文档访问范围。 |

就绪接口覆盖数据库、迁移状态、持久化目录和后台监视器。GPU 的 SSH、实际调度、知识库检索需要上表中的独立验收。 [就绪接口实现](../fastapi-app/main.py)

## 8. 正式切换与回退

1. **演练。** 用隔离恢复库和数据目录验证全新安装或恢复流程。在演练实例保留训练执行器关闭，或者使用独立的测试 GPU、控制目录和输出目录。只换应用机时，用原 GPU 地址和新应用机的网络做只读预检。
2. **切换。** 关闭旧实例的新写入，收尾活动任务和知识库发布，停旧后端。完成最终 MySQL 备份和文件同步，恢复目标库和数据，执行迁移检查，启动新实例并验收，再切换域名或入口。正式调度由一个实例接管。
3. **回退。** 保留旧发布包、配置、数据库及文件恢复点。若新实例尚未接受写入，先停止新实例，再按原配置启动旧实例并恢复入口。若已有新写入或新 GPU 任务，先停止新写入、核对远程任务并保存新增数据，确定如何同步或恢复，再把入口切回。若升级已改变数据库结构，旧代码需要和其兼容的数据恢复点一起恢复。

## 附录　本机验证与常见故障

macOS/Linux 本地启动可使用 `异常检测系统.command`。在项目根目录按 [.env.example](../.env.example) 配置本地数据库和 JWT，使用第 4 节对应的新库或恢复步骤。数据库迁移时直接在 `fastapi-app/` 下用虚拟环境解释器运行 `manage_migrations.py`，本地环境不需要 `app_run`。前端仍通过 Vite 的同源 `/api` 代理访问后端。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm --prefix vue ci
bash ./异常检测系统.command
```

Windows 在项目根目录可运行以下 PowerShell 命令，配置同样的本地 `.env` 与数据库后启动。两个脚本默认从后端 9090、前端 5173 起查找空闲端口。以脚本输出的网址为准，日志位于 `logs/`。本地 HTTP 应使用本地模板的 `JWT_COOKIE_SECURE=false`。 [本地启动说明](../README.md)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd --prefix vue ci
.\异常检测系统.bat
```

| 现象 | 先查 |
| --- | --- |
| 导入 SQL 报未知排序规则 | 目标 MySQL 版本，是否支持 `utf8mb4_0900_ai_ci`。 |
| 启动时报迁移缺失或校验不符 | `app_run manage_migrations.py status`、备份中的迁移记录及发布版本。 |
| Nginx 返回 502，或页面请求不到 API | 后端是否监听 9090，检查 systemd 日志、Nginx 代理地址及浏览器的 `/api` 请求。 |
| 登录成功后刷新即失效 | 页面是否从配置的 HTTPS 域名访问，浏览器 Cookie、转发协议头和 JWT 密钥是否正确。 |
| GPU 显示离线或 SSH 超时 | 先看部署机器的路由和端口，再看 SSH 主机指纹、执行账号和密钥权限。 |
| 训练一直排队、报入口或路径错误 | 执行器开关、GPU 白名单与空闲显存、算法/数据集所属 ID、Conda Python、runner 及远程目录权限。 |
| 任务记录在但历史产物打不开 | 记录中的远程运行目录、SFTP 权限和文件是否恢复到原路径。 |
| 知识库为空或检索失败 | 活动 release 指针、目标索引、embedding 配置、出站网络以及后端启动日志。 |
