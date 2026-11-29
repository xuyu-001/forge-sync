# 合并旧仓库的 Release

普通定时同步负责一对 GitHub / Gitea 仓库的 Release 和附件。仓库去重时，
使用 `merge-releases` 把不同来源的历史发行版并入保留仓库；完成后仍由普通双向同步维护。

## 准备

1. 保存来源仓库的 Git 历史、Release 正文、原发布时间、附件及 SHA-256。
2. 检查将公开的历史和附件。工具不代替秘密检查，也不删除来源仓库。
3. 将对应的 Git 标签推到目标仓库。建议使用 `archive/旧仓库/v1.0.0`，避免与当前版本冲突。
   标签必须在每个目标上解析到清单指定的同一个 commit。工具不会把历史版本自动指向当前 main。
4. 将附件和清单放在一个私有目录里。清单不含 token，附件路径必须位于清单目录内。
   Git LFS 对象需先迁移；完整下载包必须包含真实权重，不能只包含 LFS 指针。

清单格式（示意值需替换）：

```json
{
  "version": 1,
  "targets": {
    "gh": {"id": 123, "full_name": "alice/project"},
    "gt": {"id": 45, "full_name": "alice/project"}
  },
  "releases": [{
    "source": {
      "key": "old-project:release:v1.0.0",
      "repository": "alice/old-project",
      "private": false,
      "tag": "v1.0.0",
      "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "published_at": "2026-01-01T00:00:00Z"
    },
    "tag_name": "archive/old-project/v1.0.0",
    "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "name": "old-project（历史版本）v1.0.0",
    "body": "原始发行说明",
    "prerelease": false,
    "assets": [{
      "name": "old-project-v1.0.0.zip",
      "file": "assets/old-project-v1.0.0.zip",
      "size": 1234,
      "sha256": "用实际文件的64位SHA256替换"
    }]
  }]
}
```

`source.key` 是稳定的来源身份，两站对同一个旧版本使用同一 key。
清单中可有多个发行版，每个来源 key 只能出现一次。重复执行时清单的源内容应保持不变；
若要导入另一个修订版，使用新的 key 和明确的目标标签。

## 预览与执行

```bash
sudo env FORGE_SYNC_CONFIG=/etc/forge-sync/config.json \
  CREDENTIALS_DIRECTORY=/etc/forge-sync \
  python3 /usr/local/lib/forge-sync/run.py merge-releases \
  --manifest /var/backups/releases/manifest.json

# 核对预览后执行：在同一命令末尾加 --apply。
```

预览会验证本地附件、目标身份、公私属性、标签指向和已存在附件，
输出将创建/追加/上传的操作，不修改线上数据或导入映射。
正式执行与定时同步共用 `run.lock`。

## 合并规则

- 没有对应标签的 Release：创建并保留原说明、来源、原发布时间和原 commit。
- 对应 Release 已存在：保留目标标题与正文，追加来源说明。不会覆盖用户的说明。
- 同名同 SHA-256 的附件：复用；同名不同内容：保留两份，新文件名加入完整 SHA-256。
- 每份上传附件再次下载并校验 SHA-256。中断后可重跑，已完成部分会验证并跳过。
- POST 响应丢失时，通过目标标签和正文来源标记恢复；完成后记录目标 ID。
- 已导入后人为编辑的标题/正文会保留；清单导入不负责回写旧仓库，后续两站修改由正常同步负责。
- 已记录的目标 Release 被删除或替换时停止，不擅自重建。
- 公私属性不同、标签指向不同、附件校验失败、草稿或来源内容发生变化时停止并报错。
- 多个 API 操作不构成事务。失败可能留下已创建的 Release 或部分附件，可使用同一清单续传。

将 `release-imports.json` 连同普通同步状态一起备份。
历史附件内的旧网址保持原样；可在发行说明中补充迁移后的使用方法。
