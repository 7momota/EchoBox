# Security and upgrades · 安全与升级

Use the repository’s **Security → Report a vulnerability** option if available. Otherwise open an issue requesting a private contact channel, with no sensitive details. Never attach credentials, private links, database files, backups or unredacted logs. Include the affected revision, operating system and a synthetic example privately.

如需报告安全问题，请优先使用 GitHub 私密报告功能。若入口未开启，请在 Issue 中仅请求私下联系方式。请勿公开令牌、文章、访问地址、数据库、备份或原始日志。

## Access and revocation · 设备管理

- Keep the owner key private. In Settings, issue a short-lived code to a trusted device. Revoke it under **管理设备**. Newly paired devices can read and change the shared library. They cannot issue codes, change provider keys, download database backups or publish an APK.
- 旧客户端仍可使用主密钥。旧版配对设备持有同一主密钥，无法追溯区分。若需撤销，先备份，再轮换 `ACCESS_TOKEN` 并重启服务，随后逐台重新配对。轮换会使现有会话和设备密钥失效。请保留 `APP_SECRET`，否则已加密的配置可能无法恢复。
- Device activity is refreshed at most once a minute. The list only covers new pairings. An in-flight download may finish after revocation. Restoring an older database may restore older device grants. Rotate the owner key after such a restore.
- Keep the backend bound to loopback and expose it through an HTTPS reverse proxy. Limit traffic at that proxy too. Application rate limits are per process. Proxied clients may share an IP budget. Restrict browser network egress at the host level. Browser route checks alone cannot constrain every redirect or DNS lookup.

## Docker migration · 数据目录迁移

1. Stop writes. Back up the entire `data/` directory and `.env` together, off the server and out of Git. Verify that the copy is readable. Never replace the encryption secret with a newly generated value during an upgrade.
2. The image runs as UID and GID 10001 by default. On Linux the setup script uses the invoking non-root account for new bind mounts. For an existing installation set `ECHOBOX_UID` and `ECHOBOX_GID` in `.env` to a dedicated **non-root** account with read/write access to the database, WAL, media, releases and backups. For root-owned legacy data, have the administrator grant that account access to the verified application directory only. Avoid world-writable permissions.
3. 先停写并独立备份 `data/` 和 `.env`。核对实际挂载目录和权限。脚本不会递归更改旧文件归属。使用原来的方式重新运行安装脚本，验证健康检查、收藏、附件和设置。回退时应同时恢复旧版程序及配套备份。
4. Keep one backend process per SQLite database. Hot database backups alone do not contain media or the environment file. The container uses a read-only root filesystem, a temporary directory and a writable data mount. Adjust `ECHOBOX_MEMORY_LIMIT` if large documents or Chromium need more than the default 2 GiB.
