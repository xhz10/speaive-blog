# GitHub Actions 部署与回退

[工作流](../.github/workflows/ci.yml)默认只验证代码。无须填写任何密钥就能在 GitHub 上跑 CI，也能在本地进行[离线演练](#离线演练)。上线前先完成主机核对、分支保护和环境隔离，最后再打开仓库开关。

| 触发 | 检查 | 生产行为 |
| --- | --- | --- |
| 任意分支 push、PR | 前端、后端、部署演练 | 仅受保护的 `main` 正常 push 有资格发布。删除分支和强推不发布 |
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

以下步骤由管理员在获准的维护窗口执行。需要 Linux、Python 3.9+、Git、OpenSSH、sudo 和支持 `up --wait --wait-timeout` 的 Docker Compose v2。完整的独立检出使用上述固定 HTTPS origin，不需要 GitHub 凭据。

- `blog-app` 是无远程登录权限的部署用户，家目录 `/var/lib/blog-app`。它拥有检出和发布记录，能以现有项目身份运行 Docker 和 `scripts/docker-up.sh`。确认原挂载和运行 UID/GID 兼容。常规 Docker socket 权限等同宿主机高权限，优先沿用已验证的隔离引擎，不要在已有实例上直接换引擎或卷。若使用 rootless Docker，需在安装版固定环境中配置该用户的 socket 并复验。
- `blog-ci` 是单独的 SSH 身份，锁定密码，有可执行的 `/bin/sh`，无 Docker、仓库、状态目录及配置读写权，无通用 sudo 权限。家目录、SSH 登录配置、授权文件、入口程序及其上级目录由 root 管理，禁止该用户修改。仅安装此次专用的 Ed25519 公钥，禁用其他认证路径。
- 以下安装命令从审阅过的发布文件目录执行。后续普通发布不会更新主机入口。变更工作流名称、作业集合、协议或路径时关闭开关，按同一流程同步审阅安装。

```bash
sudo install -d -o root -g root -m 0755 /usr/local/libexec
sudo install -o root -g root -m 0755 deploy/actions/ssh-entry.sh /usr/local/libexec/speaive-ssh
sudo install -o root -g root -m 0755 deploy/actions/release.py /usr/local/libexec/speaive-deploy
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

由运维将 `CURRENT` 设为已经核实在线健康的 40 位完整 SHA，先初始化一次。在无参数 SSH 路径下不能执行初始化。程序校验当前提交属于远端 `main` 历史，检查服务健康后才写记录，已有记录会拒绝覆盖。

```bash
sudo -u blog-app /usr/local/libexec/speaive-deploy init "$CURRENT"
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
```

## GitHub 设置与首次发布

1. 先合入工作流并跑无密钥检查，保持仓库变量 `PRODUCTION_DEPLOY_ENABLED` 未设置或为 `false`。保护 `main`，要求通过 `Frontend`、`Backend`、`Deployment rehearsal` 及受信审查，禁止绕过、强推与删除。对工作流、部署入口、Compose、Dockerfile、脚本和迁移要求维护者审阅。`github.ref_protected` 只能表明有保护或规则，具体强度需单独核实。
2. **先**创建 [production 环境](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)，只允许 Selected branches 中精确的 `main` 分支，禁止 tag 和 PR ref。配置首次发布审批人，按需要保留每次人工审批并禁止自行批准与管理员绕过。确认策略生效后才存入下表四个环境 Secrets，禁止放到仓库或组织共享 Secrets。生产作业不 checkout、不接收产物、无 GitHub token 权限。
3. 通过可信管理通道核对主机 Ed25519 指纹和公钥。禁止在工作流中用网络扫描结果建立首次信任。设置**仓库**变量 `PRODUCTION_DEPLOY_ENABLED=true`，选 `main` 手动运行并勾选 `deploy`。确认门禁、审批、回执和服务正常。之后 `main` 正常 push 通过全部检查即可自动申请部署，是否等待人工审批取决于环境设置。
4. 暂停时将变量改为 `false`。已进入环境或正在执行的任务不会因修改变量自动停止，需检查队列并拒绝待审批的任务。紧急撤权时还要撤销专用登录公钥并轮换相关凭据。

| production 环境 Secret | 内容 |
| --- | --- |
| `BLOG_SSH_HOST` | 现有 DNS 主机名或 IPv4，单独填写，不带用户和端口 |
| `BLOG_SSH_PORT` | 已核准的 SSH 端口数字 |
| `BLOG_HOST_ED25519` | 从可信通道取得的主机公钥中间 Base64 字段，68 个字符，不含算法名、注释或指纹 |
| `BLOG_DEPLOY_KEY` | 专用非交互 Ed25519 私钥全文，保留换行，不复用运维登录密钥 |

Actions 对 `main` 最新 SHA 做一次无凭据预检。生产 SSH 只传 `deploy <sha> <run_id> <attempt>`。主机持有独占锁，独立查询该次 GitHub 运行和作业，核对仓库 ID、事件、工作流、SHA、分支、全部检查通过且部署作业正在运行。随后仅 fetch 正式仓库的 `refs/heads/main`，要求 tip 与请求完全相同且继承历史最高发布版本。仅重新运行失败作业会缺少本次完整检查，应使用 **Re-run all jobs** 或在最新 `main` 新建手动运行。

同一[并发组](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)不会取消运行中的部署，后来的任务可能替换等待中的任务。主机对并发请求直接拒绝。工作树不干净、状态与 HEAD 不符、来源错误、旧版本和回退后的原失败版本均拒绝。已部署的相同 SHA 仅复验健康。新版本保护忽略文件，切换后先记 `pending`，再运行 `scripts/docker-up.sh --wait-timeout 240`。构建、Compose 等待及回环 `/api/health` 任一失败都返回非零。健康探测不走代理、不跟随重定向，最多六次。确认健康后才记录 `healthy` 并返回对应 SHA。

## 反馈与回退

在 Actions 的运行页查看各作业状态、Summary 和 `Deploy production` 日志。`approved=false` 或部署 skipped 表示本次未发布。生产只接受精确的 `healthy <sha>` 回执。日志只提供固定错误提示，不转发 SSH、构建或配置原文。在 GitHub 个人 Settings → Notifications → Actions 开启 Web 或 Email，按需要选择仅失败通知。审批人也需关注环境待审批列表。

**数据库迁移单独处理。** 后端启动可能自动运行 Flyway，构建或健康失败时数据库也可能已经升级。上线前按两个 SHA 检查基础设施模块的 `db/migration`、数据格式和密钥兼容性。涉及不向后兼容的变更时先关闭自动发布，安排备份、维护窗口及前向修复方案。回退应用不会反向迁移数据库，旧版也可能因 Flyway 校验而无法启动。未经评估不要执行回退、删卷、重置历史、覆盖媒体或导入旧库。参见[独立恢复演练](recovery.md)。

1. 关闭开关并核对主机状态。若 SSH 断线、运行超时或挂起，不要假定服务器已停止。确认锁已释放并核对 Git HEAD、Compose 服务、备份和应用兼容性。若记录缺失、HEAD 不符或没有上一个健康版本，停止自动操作，按事故流程核实，禁止删除状态文件来跳过保护。
2. 仅授权运维可在主机本地执行下列命令。`LATEST` 取记录中的 `latest`，`PREVIOUS` 取上次健康的 `previous`，均用完整 SHA。允许回退 `pending` 失败发布或刚通过健康检查的发布。程序只接受这一对版本，并重新构建及检查健康。若回退中断且已记 `rolling-back`，保留原参数重试，此时目标为记录中的 `head`。
3. 确认回执为 `healthy <PREVIOUS>`、`head` 已回到目标、`phase` 为 `healthy`，并再次核验首页、`api/health` 和容器状态。`latest` 保留原版本以拒绝旧任务重放。用新的 `main` 后继提交修复，再启用发布。

```bash
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
sudo -u blog-app /usr/local/libexec/speaive-deploy rollback "$LATEST" "$PREVIOUS"
sudo -u blog-app cat /var/lib/speaive-deploy/release.json
```

## 离线演练

本地需要 Python 3.9+、Git、Ruby 标准库、Bash、ShellCheck 和 actionlint。测试通过临时 Git 仓库、假 SSH、模拟 GitHub/Compose 与回环 HTTP 服务运行，无需 Docker、主机连接或生产 Secrets。后端完整校验另需隔离 Docker。

```bash
actionlint .github/workflows/ci.yml
sh -n deploy/actions/ssh-entry.sh
shellcheck deploy/actions/ssh-entry.sh
python3 -B deploy/actions/test_release.py -v
git diff --check
```
