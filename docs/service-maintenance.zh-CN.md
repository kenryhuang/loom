# 服务数据定期清理

在仓库目录运行（也支持 `LOOM_DATA_DIR`）：

```bash
# 只预览，默认保留 7 天 token 流明细
scripts/loom-service.sh cleanup
# 执行同一策略；可在服务运行时使用
scripts/loom-service.sh cleanup --apply
```

清理范围：

- 已完成或失败、没有运行/排队任务及待清理进程的 session：删除 7 天前的 `llm.content.delta` 和 `llm.reasoning.delta` 事件。完整消息、事件序号和事件游标保留；旧的逐 token 回放将不再完整。`--event-days N` 修改保留天数。
- `artifacts/`：删除超过 24 小时且在 session、agent、evaluation 三种所有权表中均无引用的内容寻址文件。删除前持有 SQLite 写锁再次核对引用；保留最近文件、上传临时文件和未知文件。`--orphan-days N` 修改宽限期。
- 备份默认全部保留。只有显式指定的 `before-*.sqlite` 或 `service.before-*.sqlite` 且超过 7 天才会删除；发现 WAL/SHM/journal 文件则拒绝处理。保留窗口由 `--backup-days N` 控制。

例如，先预览本地旧备份的释放量：

```bash
scripts/loom-service.sh cleanup --backup before-plan-v2-97a11f4b1a98a5dd.sqlite
# 确认不再需要该回滚点后，在同一命令追加 --apply
```

命令输出 JSON：`orphan_bytes`、`backup_bytes` 是文件空间；`stream_body_bytes` 是删除事件正文的逻辑大小，不代表实际释放磁盘。默认仅清理无用文件和 token 流；有引用的轨迹分析、评估、工具证据、checkpoint、消息、知识库及 recovery workspace 均保留，因此它们仍可能持续增长。不要把整个 artifacts 目录按 mtime 删除。

## 每日运行

通过 `crontab -e` 添加以下任务，将仓库路径替换成实际绝对路径（含空格时加引号）。每天系统本地时间 04:15 执行，保留最近 7 天；预览成功后再启用。脚本是单次执行工具，不会自行安装系统任务。

```cron
15 4 * * * cd /absolute/path/to/loom_py && /bin/bash scripts/loom-service.sh cleanup --apply --event-days 7 > runs/service/maintenance-last.json 2> runs/service/maintenance-last.err
```

标准输出与错误文件每次覆盖，避免维护日志无限增长。机器关机或休眠时 cron 可能跳过该次运行。命令失败返回非零；已完成的批次会保留，重跑可继续清理。

## 回收 SQLite 文件空间

删除行后空页可以供后续写入复用，但 SQLite 文件通常不会缩小。报告中的 `database_free_bytes_after` 可辅助判断是否值得压缩。`VACUUM` 需要额外磁盘空间，且会耗时；只在维护窗口停服后手动运行，不放入每日任务：

```bash
scripts/loom-service.sh stop
scripts/loom-service.sh cleanup --apply --vacuum
scripts/loom-service.sh start
```

工具持有 supervisor 锁执行压缩；若服务仍在运行会拒绝压缩（此前清理批次可能已经完成）。不会删除数据库 WAL/SHM 文件，不会自动停止或重启服务。
