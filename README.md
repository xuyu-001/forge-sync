# forge-sync（GitHub与自建Git双向同步）

在自己的 Linux 服务器上定时同步两个个人账号的仓库和讨论。两边都可以提交代码、编辑 Issue、PR 正文和评论；程序按持久化的对象映射回写修改，同一字段同时修改时保留两边内容并报告冲突。

这是从实际服务器运行脚本整理的 **0.2.0 版本**。使用 Python 3.11+、Git、Git LFS、curl 和 systemd；只需要一个同步进程，不需要数据库或 webhook 公网入口。MIT 许可。

## 同步范围

| 内容 | 行为 |
| --- | --- |
| 仓库 | 可自动发现两边个人账号拥有的仓库，保持创建时的公开/私有属性，以仓库 ID 配对 |
| 分支、标签、Git notes | 双向补齐和快进；分叉、同名异值标签保留原值并报告，不强推 |
| Git LFS | 推送引用前迁移相关历史中的 LFS 对象 |
| 已发布的 Release | 按标签配对，同步标题、正文和预发布标志；双边修改冲突保留 |
| 发行附件 | 缺失时复制，下载后校验大小和 SHA-256；同名不同内容报告冲突 |
| 旧仓库 Release 合并 | 通过清单导入历史版本、说明和附件；校验原代码对应标签，附件冲突保留两份，支持中断后重跑 |
| Issue | 创建、标题、正文、关闭和重开；两边都能编辑 |
| PR | 同仓库分支的创建、标题、正文、状态和目标分支；先同步代码再同步 PR |
| 评论 | 普通讨论和能定位到当前单行的评审评论，正文支持双向编辑 |

副本由配置的账号创建，原作者身份和原创建时间不会被伪造。原始内容留在原站。隐藏标记用于 POST 响应丢失后的恢复；首次配对后使用持久化 ID，用户修改正文时删除标记也能继续同步。

## 边界与冲突

- **不是删除镜像**：删除某端分支、标签、Release 或附件，另一端可能补回。删除 Issue/评论会报告对象缺失，不级联删除。删除一个已配对仓库会报告缺失，不删除另一端。
- **不是全站迁移器**：wiki、附件以外的用户上传文件、Actions、部署密钥、Secrets、权限、星标、关注、标签、指派、里程碑、审批及合并记录不迁移。名称、描述、可见性和默认分支的后续变更不自动回写。
- 跨 fork PR、第一次同步时已合并的 PR、草稿状态迁移、多行/文件级/过期评审批注不完整支持。行内回复的线程结构不保证保留。
- 两边已配对 PR 中一边合并后，代码随分支同步，另一边关闭；不会伪造其原生合并记录。
- 不自动猜测同名仓库就是同一项目。未配对的重名仓库会采用 `github-` 或 `gitea-` 前缀。已有同一项目请填写 `explicit_pairs`。
- 多方写入期间，Git 非快进推送会被拒绝；讨论修改前再读取一次，Gitea 提供版本号时使用它。GitHub API 不支持本工具所需的原子字段比较，读取与写入间仍存在很小的并发窗口。
- 公私可见性不同时阻止同步；不可在第二台机器用不同状态目录同时同步同一对仓库。

冲突不会按“最后修改时间”覆盖。先查看报告，在两站手动统一冲突字段或合并分叉分支，再重新运行。不要删除 `pairs.json` 或讨论映射来解决冲突。

## 安装

以下以 Debian/Ubuntu 为例。使用两个**个人账号**，不支持组织账号自动建仓。

```bash
sudo apt-get update
sudo apt-get install python3 python3-requests git git-lfs curl
sudo sh install.sh
sudoedit /etc/forge-sync/config.json
sudoedit /etc/forge-sync/github-token
sudoedit /etc/forge-sync/gitea-token
sudo chmod 600 /etc/forge-sync/config.json /etc/forge-sync/github-token /etc/forge-sync/gitea-token
```

两个 token 文件各放一行真实 token。不要把 token 写入配置 JSON、Git URL、命令行参数或仓库。systemd 通过 `LoadCredential` 注入它们；配置中没有密码。先配置 `github_user`、`gitea_user` 和 `gitea_url`。Gitea 可以使用本机 `http://127.0.0.1:3000` 或有有效证书的 HTTPS 地址。

GitHub token 需要覆盖选中仓库，具备仓库内容、Issue、PR 的读写权限。自动建仓还需要能创建个人仓库的权限；包含工作流文件时还需对应工作流写权限。细粒度 token 只选择现有仓库时，后续新建仓库可能不可见，需要调整授权或使用明确配对。Gitea token 需要仓库和 Issue 读写、读取当前用户及创建个人仓库的权限。程序不需要删除仓库权限。

先只读检查账号和可见仓库：

```bash
sudo env FORGE_SYNC_CONFIG=/etc/forge-sync/config.json \
  CREDENTIALS_DIRECTORY=/etc/forge-sync \
  python3 /usr/local/lib/forge-sync/run.py inventory
```

配置示例中的 `auto_discover` 默认 `false`。首次使用，建议用 `include_names` 限定一个测试仓库；空数组表示不按名称限制。新项目需要自动创建另一端时设为 `true`。两边都已有同一个项目时，从 inventory 取 ID：

```json
"explicit_pairs": [{"gh": 123456789, "gt": 42}]
```

不能把已配对的任一 ID 改配给其他仓库。配置和状态中出现缺失仓库时，先核对 token 的可见范围。`exclude_names` 和 `exclude_ids` 可以排除备份元数据仓库、测试仓库或其他不需同步的项目；排除项不会删除已有配对或内容。

首次运行并检查报告，再启用每日任务：

```bash
sudo systemctl start forge-sync.service
sudo journalctl -u forge-sync.service -n 100 --no-pager
sudo cat /var/lib/forge-sync/bidirectional-result.json
sudo cat /var/lib/forge-sync/collaboration/result.json
sudo systemctl enable --now forge-sync.timer
systemctl list-timers forge-sync.timer
```

定时器每天北京时间 03:20 开始，另有最多两分钟随机延迟。失败时每 20 分钟有限次重试。默认 systemd 单元使用 `/var/lib/forge-sync`；更改 `state_dir` 时，需同步修改单元的 `StateDirectory` 和可写目录设置。手动与定时任务共用目录锁，重叠执行会拒绝启动。

## 国内服务器连接 GitHub

程序优先直连 HTTPS，保留 Git 对象缓存，读取失败退避重试，并使用 HTTP/1.1。可选的 `github-route.py` 仅探测 DNS 最近解析出的 GitHub 公网 IPv4，使用无凭据的 Git 请求选择可用地址，缓存不超过 24 小时。它保留域名、SNI 和证书校验，不修改 `/etc/hosts`，不把 token 交给公共镜像。

这个探测仅帮助 GitHub 的 Git HTTPS 流量；API、Release 下载域名和 Git LFS 有独立连接，不能保证线路一定可用。探测失败回到正常 DNS。

如果已有**自己控制或信任的代理**，可在 `/etc/forge-sync/network.env` 设置 `HTTPS_PROXY`、`HTTP_PROXY` 和 `NO_PROXY=127.0.0.1,localhost`，权限设为 600。检测到代理后不固定 GitHub IP。普通 HTTPS CONNECT 隧道保持端到端 TLS；不要关闭证书验证，也不要采用让第三方代持 token 的下载镜像。

## 备份与恢复

仓库去重后要迁移旧发行版，请使用 [Release 合并说明](docs/RELEASE-MERGE.md) 中的 `merge-releases` 命令。它默认预览，使用 `--apply` 执行；导入后的 Release 继续参与正常的两站双向同步。

停止定时器及服务后，备份整个状态目录、配置和两个 token 文件，单独保护这些私有备份。尤其要保存 `pairs.json`、`collaboration/*.json` 以及 Git/LFS 缓存。恢复时先还原状态，再运行 inventory 确认账号和仓库 ID，最后恢复定时器。

发行附件只在临时目录中传输，至少预留附件双份空间和 1 GiB 余量。仓库同步至少要求 2 GiB 可用空间。超过 GitHub 普通 Git blob 限制的历史会被阻止推送，必须自行评估并进行 LFS 迁移；程序不会自动改写历史。

## 开发与验证

```bash
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
bash -n install.sh
```

离线测试使用临时账号、临时状态和本地 bare Git 仓库，不需要真实 token，也不触及线上数据。覆盖双向快进、标签冲突、分叉保护、双向讨论编辑、字段冲突、丢失 POST 响应后的恢复、重复运行和凭据域名限制。LFS 和不同服务的 API 行为仍需在私有测试仓库中验证。详见 [验证记录](docs/VALIDATION.md)。

发布包由 `scripts/package.py` 从已提交的 Git 文件构建，包含源码、文档、测试和 systemd 单元，生成 ZIP 与 SHA256 校验文件。开发工作主要由 AI 协助完成，欢迎通过 Issue 提交可复现的问题。
