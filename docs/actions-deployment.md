# GitHub Actions 部署与回退

[工作流](../.github/workflows/ci.yml)默认只验证代码。无须填写任何密钥就能在 GitHub 上跑 CI，也能在本地进行[离线演练](#离线演练)。上线前先完成主机核对、分支保护和环境隔离，最后再打开仓库开关。

| 触发 | 检查 | 生产行为 |
| --- | --- | --- |
| 任意分支 push、PR | 前端、后端、部署演练 | 仅受保护的 `main` 正常 push 有资格发布。创建、删除分支和强推不发布 |
| Run workflow | 同样的完整检查 | 默认演练。选 `main` 并勾选 `deploy` 才申请发布 |
| tag、其他 ref、旧版本重跑 | tag push 不触发，手动运行仍需检查 | 禁止发布。无 SHA、主机、命令或回退输入 |

三个检查分别使用 GitHub 托管的 Ubuntu 24.04。前端跟随 Dockerfile 的 Node 24 和 `package.json` 的 pnpm 11.9.0，冻结锁文件后执行 `check`、`test`、`build:frontend`。后端使用 Temurin 25、仓库的 Maven 3.9.9 Wrapper 和完整 `clean verify`，包括真实 PostgreSQL/pgvector Testcontainers 和打包启动测试。检查作业只有内容读取权限，checkout 不保存凭据。官方 Actions 固定到完整提交，升级时对照[上游版本和提交](https://docs.github.com/en/actions/reference/security/secure-use)重新核验，同时更新注释。actionlint 的 Linux 发行包单独校验 SHA-256。

## 启用前核对

1. 在火山主机上由运维核实下面的示例路径、Git 用户、干净的 `main`、正在服务的准确提交、Compose 项目及数据卷、后端 UID/GID、前端回环端口。安装前还要确认没有未跟踪的本地业务文件、其他自动拉取任务、稀疏检出或标记为忽略修改的已跟踪文件。若当前分支、部署方式或运行用户不同，先单独安排迁移。不要用强制切换、清理或递归改属主消除差异。
2. 确认有一致的数据库与媒体备份、独立保存的内容密钥及可用的恢复演练。核对 [Docker 启动及 UID/GID 约定](deployment.md)。保留原来的宿主机配置、媒体目录、密钥挂载和数据库卷。若现有部署用其他路径，管理员只在安装的固定程序中调整 `APP` 并复核，禁止从 SSH 请求指定路径。
3. 确认主机现有 SSH 入口对获准使用的 GitHub 托管 runner 可达，防火墙策略允许该来源。不可达时保持关闭，可选能使用固定出口的托管 runner。不要为此新增公网监听、放宽全网 SSH 或在生产机安装 runner。主机需要能通过 HTTPS 访问 GitHub、GitHub API 和构建依赖源。使用匿名公共 API，限流、网络故障和结果不完整均拒绝部署。

由现有运维身份在已确认的目录核对，只查看必要的元数据。`git status` 有输出就停止自动接入。`docker ps` 应列出健康的 postgres、backend、frontend，前端只绑定 `127.0.0.1`。用实际映射替换 `PORT`，要求 HTTP 200 和 `{"status":"ok"}`。该路由通过 Astro 查询后端 `/actuator/health`。

```bash
cd /srv/speaive-blog/app
git symbolic-ref --short HEAD
git rev-parse HEAD
GIT_OPTIONAL_LOCKS=0 git status --porcelain --untracked-files=normal
test "$(git remote get-url origin)" = https://github.com/xhz10/speaive-blog.git
git --version
python3 --version
docker compose version
docker ps --filter label=com.docker.compose.project=speaive-blog \
  --format '{{.Label "com.docker.compose.service"}} {{.Status}} {{.Ports}}'
curl -q --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$PORT/api/health"
```

## 安装主机入口

以下步骤由管理员在获准的维护窗口执行。需要 Linux、Python 3.9+、Git 2.29+、OpenSSH、sudo 和支持 `up --wait --wait-timeout`、`bind.create_host_path` 的 Docker Compose 插件。完整的独立检出使用上述固定 HTTPS origin，不需要 GitHub 凭据。

- `blog-app` 是无远程登录权限的部署用户，家目录 `/var/lib/blog-app`。它拥有检出和发布记录，能以现有项目身份运行 Docker 和 `scripts/docker-up.sh`。确认原挂载和运行 UID/GID 兼容。常规 Docker socket 权限等同宿主机高权限，优先沿用已验证的隔离引擎，不要在已有实例上直接换引擎或卷。若使用 rootless Docker，需在安装版固定环境中配置该用户的 socket 并复验。
- `blog-ci` 是单独的 SSH 身份，锁定密码，有可执行的 `/bin/sh`，无 Docker、仓库、状态目录及配置读写权，无通用 sudo 权限。家目录、SSH 登录配置、授权文件、入口程序及其上级目录由 root 管理，禁止该用户修改。仅安装此次专用的 Ed25519 公钥，禁用其他认证路径。
- 以下安装命令从审阅过的发布文件目录执行。后续普通发布不会更新主机入口。变更工作流名称、作业集合、协议或路径时关闭开关，按同一流程同步审阅安装。

```bash
sudo install -d -o root -g root -m 0755 /usr/local/libexec
sudo install -o root -g root -m 0755 deploy/actions/ssh-entry.sh /usr/local/libexec/speaive-ssh
sudo install -o root -g root -m 0755 deploy/actions/release.py /usr/local/libexec/speaive-deploy
sudo install -o root -g root -m 0755 scripts/docker-up.sh /usr/local/libexec/speaive-up
sudo install -d -o blog-app -g blog-app -m 0700 /var/lib/speaive-deploy
```

使用 `visudo -f /etc/sudoers.d/speaive-release` 配置唯一授权，再执行 `visudo -cf /etc/sudoers.d/speaive-release`。末尾 `""` 要保留，表示只允许无参数调用。命令通过标准输入接收固定格式，SSH 原始字符串不会交给 shell 解释。

```sudoers
blog-ci ALL=(blog-app) NOPASSWD: /usr/local/libexec/speaive-deploy ""
```

管理员在 `blog-ci` 的授权文件中只留这一类条目。用实际专用**公钥**替换占位符。参考 [OpenSSH 的 restrict 和 command](https://man.openbsd.org/sshd.8#restrict)。

```text
restrict,command="/usr/local/libexec/speaive-ssh" ssh-ed25519 <专用公钥的Base64部分>
```

建议额外配置以下账号限制。确保该身份没有其他授权源，不接受客户端设置 `PATH`、`ENV`、`BASH_ENV` 等执行环境。先用 `sshd -t` 和 `sshd -T -C` 核实有效策略并保留独立管理通道，再按主机变更流程生效。

```text
Match User blog-ci
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    DisableForwarding yes
    PermitTTY no
    PermitUserRC no
    ForceCommand /usr/local/libexec/speaive-ssh
Match all
```

安装的 `speaive-up` 使用 `scripts/docker-up.sh` 的独立发布模式。宿主配置只由 Compose 通过绝对 `--env-file` 路径解析，不会复制进构建目录或由 shell 执行。确认文件语法与 Compose 兼容，特别检查引号、美元符号和插值。发布模式不会初始化数据目录或改变其权限，不创建缺失的绑定目录。提前核实以下条件，任一不符就暂停接入。

- 现有 Compose 项目必须是 `speaive-blog`，只有一组 `frontend`、`backend`、`postgres`。数据库容器已健康，挂载原卷 `speaive-blog_postgres_data`。该卷按 external 引用。入口只构建和启动前后端，用 `--no-deps` 保留原数据库容器。
- 记录实际容器的后端 UID:GID、媒体与内容密钥目录的绝对路径、读写属性和前端回环端口。两个目录应独立、持久、无符号链接且与发布状态目录隔离。程序检查挂载元数据，不检查目录内容。禁止共享部署账号或让其他进程写入私有发布目录。
- 入口固定两份 Compose 文件的 Git blob ID。变更服务、卷、构建上下文或覆盖文件时必须离线验证、重新审查和安装入口，且保留对上一个健康版本的回退能力。若部署前的版本使用了其他 Compose 定义，应另行准备兼容基线。
- 初始化前人工核对当前容器确实来自指定 SHA。初始化无法从健康接口证明现有镜像的来源。先在同版本 Compose 的隔离主机做一次完整构建、启动、回退，核验反向代理与应用功能，再安排生产窗口。

由运维将 `CURRENT` 设为已经核实在线健康的 40 位完整 SHA，先初始化一次。在无参数 SSH 路径下不能执行初始化。程序校验当前提交属于远端 `main` 历史，检查服务健康后才写记录，已有记录会拒绝覆盖。

```bash
sudo -u blog-app /usr/local/libexec/speaive-deploy init "$CURRENT"
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
```

## GitHub 设置与首次发布

1. 先合入工作流并跑无密钥检查，提前将仓库变量 `PRODUCTION_DEPLOY_ENABLED` 显式设为 `false`，防止继承同名组织变量。保护 `main`，要求通过 `Frontend`、`Backend`、`Deployment rehearsal` 及受信审查，禁止绕过、强推与删除。对工作流、部署入口、Compose、Dockerfile、脚本和迁移要求维护者审阅。`github.ref_protected` 只能表明有保护或规则，具体强度需单独核实。
2. **先**创建 [production 环境](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)，只允许 Selected branches 中精确的 `main` 分支，禁止 tag 和 PR ref。配置必需审批人，每次发布均由独立维护者批准，禁止自行批准与管理员绕过。确认策略生效后才存入下表四个环境 Secrets，禁止放到仓库或组织共享 Secrets。生产作业不 checkout、不接收产物、无 GitHub token 权限。
3. 通过可信管理通道核对主机 Ed25519 指纹和公钥。禁止在工作流中用网络扫描结果建立首次信任。在开关关闭时先验收 `main` 的无密钥运行、手动演练和完整重跑。设置**仓库**变量 `PRODUCTION_DEPLOY_ENABLED=true` 后，任何符合条件的新 push 都能申请部署。保留环境审批，在首发窗口选 `main` 手动运行并勾选 `deploy`，仅批准预期的运行。核对审批、回执和服务。
4. 暂停时将变量改为 `false`。已进入环境或正在执行的任务不会因修改变量自动停止，需检查队列并拒绝待审批的任务。紧急撤权时还要撤销专用登录公钥并轮换相关凭据。

| production 环境 Secret | 内容 |
| --- | --- |
| `BLOG_SSH_HOST` | 现有 DNS 主机名或 IPv4，单独填写，不带用户和端口 |
| `BLOG_SSH_PORT` | 已核准的 SSH 端口数字 |
| `BLOG_HOST_ED25519` | 从可信通道取得的主机公钥中间 Base64 字段，68 个字符，不含算法名、注释或指纹 |
| `BLOG_DEPLOY_KEY` | 专用非交互 Ed25519 私钥全文，保留换行，不复用运维登录密钥 |

## 入口校验与切换时点

Actions 预检最新 `main`，生产 SSH 只传 `deploy <sha> <run_id> <attempt>`。服务器在独占锁内使用公开 [运行尝试](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt)与[该次作业](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)接口，固定 API 版本 `2022-11-28`、源仓库和目标仓库 ID、工作流 ID 和路径。要求 push 或手动事件、完整 SHA、main、同一尝试、四项前置检查成功及唯一运行中的部署作业。已完成的门禁作业名含事件和完整 ref，补足 `head_branch` 无法区分同名 tag 的问题。字段缺失、格式不符或作业不全均拒绝，使用 **Re-run all jobs** 重新验证。授权前须复核目标主机访问 API 的能力及首次 main、手动和重跑响应，不能用分支或 PR 的成功代替。

1. 正式仓库的 `refs/heads/main` 只获取到私有 Git 引用，须等于目标且继承历史最高发布版本。程序不切换、不清理原工作树。状态文件的 `checkout` 始终对应初始化时的本地 HEAD，`head` 表示当前尝试或已发布的版本。原目录有修改、隐藏索引标记、分支或基线不符时停止。
2. 每次发布和回退从提交树直接写出普通 Git blob 到新建的私有目录。拒绝符号链接和子模块。配置覆盖文件放在构建上下文外，显式指定两份受审 Compose 文件和项目名。镜像按 SHA 标记，构建上限 30 分钟。构建失败时尚未改动运行服务或健康记录。
3. **启动前最后核验**运行、作业、远端 main tip、挂载以及宿主工作树。此时若版本过期，放弃启动。通过后写入 `pending`，使用 `--no-build --pull never` 启动已构建镜像，核验两个运行镜像 ID、容器健康、绑定及回环 `/api/health`，最多探测六次，不跟随重定向。启动命令上限 6 分钟，其中健康等待 240 秒。成功后记录 `healthy`。失败时保留待恢复状态，阻止后续普通发布。相同 SHA 只复验。
4. 最后一次远端检查与 Docker 切换无法原子执行。在检查之后到达的新提交允许本次完成。运维需核对最新 SHA 对应的后继运行和发布记录。[并发组](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)不会取消运行中的部署，但可能替换等待任务。服务器拒绝并发请求、落后版本和回退后的原失败版本。

## 反馈与回退

在 Actions 的运行页查看各作业状态、Summary 和 `Deploy production` 日志。`approved=false` 或部署 skipped 表示本次未发布。生产只接受精确的 `healthy <sha>` 回执。日志只提供固定错误提示，不转发 SSH、构建或配置原文。先关注该仓库的 Actions 通知，在 GitHub 个人 Settings → Notifications → Actions 开启 Web 或 Email，按需要选择仅失败通知。值班运维负责失败、超时与后继版本核查，审批人负责待批列表。首次启用前验证实际通知送达。

**数据库迁移单独处理。** 后端启动可能自动运行 Flyway，即使启动或健康检查失败，数据库也可能已经升级。每次批准前按上一个健康 SHA 到目标 SHA 的完整范围，核对基础设施模块的 `src/main/java/db/migration` 和 `src/main/resources/db/migration`、数据格式及内容密钥兼容性。要求有一致的数据库和媒体备份、独立密钥备份及在隔离环境中恢复并验证的记录。程序不自动判断迁移兼容性，禁止在没有等效强制检查时取消审批。存在不兼容或未确定项时先关闭自动发布，安排备份、维护窗口及前向修复方案。回退应用不会反向迁移数据库，旧版也可能因 Flyway 校验而无法启动。未经评估不要执行回退、删卷、重置历史、覆盖媒体或导入旧库。参见[独立恢复演练](recovery.md)。

1. 关闭开关并核对主机状态。若 SSH 断线、运行超时或挂起，不要假定服务器已停止。超时会终止本次 Compose 进程组，Docker 守护进程可能仍有任务。确认锁已释放并核对 Git 基线、镜像、服务、备份和应用兼容性。若记录缺失、本地 HEAD 与 checkout 不符或没有上一个健康版本，停止自动操作，按事故流程核实，禁止删除状态文件来跳过保护。
2. 仅授权运维可在主机本地执行下列命令。`LATEST` 取记录中的 `latest`，`PREVIOUS` 取上次健康的 `previous`，均用完整 SHA。允许回退 `pending` 失败发布或刚通过健康检查的发布。程序只接受这一对版本，并重新构建及检查健康。若回退中断且已记 `rolling-back`，保留原参数重试，此时目标为记录中的 `head`。
3. 确认回执为 `healthy <PREVIOUS>`、`head` 已回到目标、`phase` 为 `healthy`，并再次核验首页、`api/health` 和容器状态。`latest` 保留原版本以拒绝旧任务重放。用新的 `main` 后继提交修复，再启用发布。

```bash
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
sudo -u blog-app /usr/local/libexec/speaive-deploy rollback "$LATEST" "$PREVIOUS"
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
```

## 离线演练

本地需要 Python 3.9+、Git、Ruby 标准库、Bash、ShellCheck 和 actionlint。测试通过临时 Git 仓库、假 SSH、模拟 GitHub/Compose 与回环 HTTP 服务运行，无需 Docker、主机连接或生产 Secrets。另可在前端依赖已缓存时运行 `python3 -B deploy/actions/test_snapshot.py -v`。它在临时检出中加入被忽略的路由和静态标记，验证 Astro 实际产物，并用虚构配置执行 `docker compose config`，需要 Compose 插件但不启动服务。后端完整校验另需隔离 Docker。

```bash
actionlint .github/workflows/ci.yml
sh -n deploy/actions/ssh-entry.sh
sh -n scripts/docker-up.sh
shellcheck -x deploy/actions/ssh-entry.sh scripts/docker-up.sh
python3 -B deploy/actions/test_release.py -v
git diff --check
```
