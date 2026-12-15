# Changelog · 更新记录

## Unreleased · 基于 4.4.1 的源码更新

- Serialized URL deduplication, note appends and receipt tracking in SQLite. Existing duplicate records and deliberate duplicates remain available.
- Persisted bounded retry schedules across restarts. Reuse saved parse results after transient summary failures. Defer stale attachment cleanup until the replacement is committed.
- Added individually revocable device credentials, recent activity and owner controls. Existing master-key clients can still sign in. See [upgrade notes](SECURITY.md).
- Added request throttling, connection-time address checks for public fetches, browser request filtering and safer redirect handling.
- Locked Python dependencies, pinned the base image, added container limits and expanded CI. Linux operators should check write access to existing bind mounts before upgrading.
- 修复并发收藏重复、批注覆盖及重解析失败时旧附件被提前清理的问题。新增配对设备管理、可恢复重试、网络请求约束与升级前权限检查。
- APK and desktop downloads remain on the [published release](https://github.com/7momota/EchoBox/releases/latest). A checkout of the main branch can contain newer backend changes.
