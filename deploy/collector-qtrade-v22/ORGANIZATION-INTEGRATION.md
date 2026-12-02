# 企点组织读取接线

安琳，当前链路复用同账号的 `adapters/qidian/org.py`，由 `AgentApp._xunjia_v22_contacts`读取，再由 `InstitutionCollectorHost.metadata_once` 调用 `SnapshotPublisher.organization` 发布到机构组织路径。接收核心不再包含目录发布分支。

组织凭据引用独立于文件通道认证，路径由 `_xunjia_org_config(uid)` 固定为采集端数据目录下的 `organization/<uid>.json`。示例仅说明格式：

```json
{
  "account_uid": "REPLACE_CURRENT_QIDIAN_UID",
  "org_password_file": "/absolute/private/current-account-org-password.bin",
  "org_password_format": "getPassword"
}
```

相对口令文件路径以该组织配置所在目录解析；非 Windows 文件须为 0600；Windows 上文件 DACL 不得向 Everyone、Anonymous、Authenticated Users、BUILTIN\Users 或 BUILTIN\Guests 授予读取（按 SID 判断，读不到 DACL 也按不安全处理），否则报 `ORG_CREDENTIALS_PERMISSIONS`。`getPassword` 使用已有 `read_password_blob` 记录格式；`raw` 表示文件字节本身是组织 SQLCipher 口令。源码、前端及报告不携带真实口令。读取范围始终绑定当前账号，缺凭据或读取错误不能冒充真实空组织。

reader 保留 `ready/empty/unreported/error` 语义与成功读取时间缓存；源文件未变时不抬高读取时间。只有成功得到完整 `departments/members` 的 `ready/empty` 才发布组织快照；真实 `empty` 才发布空组织。缺凭据、坏源、provider 异常及超出协议载荷限制时，不发布替代组织，不改变上次成功组织与发布记录时间，保留待同步请求，并记录固定错误码。好友快照走独立路径，组织失败不截断其已成功发布内容。

组织读取和发布复用完整采集端的 `ossbox/institution_snapshots.py`。采集端用固定错误码报告读取失败，成功快照的组织内容和成功时间继续保留。联验覆盖读取恢复、好友同步及并发刷新请求的先后顺序。真实加密源、账号与现场权限由对应环境验证。

本轮合并使用同目录的 `collector-current.patch`，上游基线和结果摘要见 `manifest.json`。
