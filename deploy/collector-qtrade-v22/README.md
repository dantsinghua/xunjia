# Windows IM 采集端合并说明

请在完整 Windows 采集端的独立工作树合并 `collector-current.patch`，与共享运行包 `xunjia-collector-runtime` 2.2.32 一起验证。补丁基线为 `747d8949f72eb79762aef70f77d096033774a253`。文件清单、补丁 SHA256 和各文件的预期结果均在同目录的 `manifest.json`。

## 合并范围

- `src/qtrade_agent/ossbox/institution.py` 管理宿主的启动、停止和本轮续期挑战。停止开始即关闭新的收发与续期入口。停止超时后状态仍为停止中，已有任务完成、最终离线发布结束后才释放租约。
- `src/qtrade_agent/ossbox/institution_sync.py` 在账号协调和异步探测恢复时重新核对持租宿主，防止旧任务为已经退出的账号重建宿主或确认续期。
- `src/qtrade_agent/ossbox/retention.py` 与 `src/qtrade_agent/ossbox/wechat_transport.py` 各更新一处共享运行包符号的引用，分别用于留存身份与微信消息发布的互斥控制。
- `src/qtrade_agent/ossbox/xunjia_events.py` 在临时读写故障后检查持久事件、账号身份与回放进度。三者吻合并追平后才允许继续执行；结果待核对的原生发送仍保留。
- `src/qtrade_agent/ossbox/xunjia_media.py` 逐条处理待补附件。一个附件临时无法读取时保留其重试记录，同一批中的其他附件仍可发布。失去账号授权或账本出现完整性错误时停止该批。
- 企点引用随首次上报和回放保留。同号换登录位置后由当前采集端筛选活动槽位。微信授权、媒体补传、原生回执和既有收发账本继续由完整 Windows 项目管理。

## 操作与验收

1. 在采集端工作树根目录运行 `git apply --check <补丁路径>`。检查成功后使用 `git apply <补丁路径>`。若目标文件已经演进，按补丁逐段合并并保留现有业务改动。
2. 在隔离测试环境安装随包 wheel。用采集端现有的引用上报与回放、活动槽位、原生收发和媒体测试，以及补丁中的生命周期测试进行复验。
3. 核对停止时旧任务尚未结束的场景。超时应继续持锁，新宿主须等待旧宿主排空。切换后旧宿主收到过期续期回调不得确认，当前宿主收到本次有效挑战应正常确认。
4. 由 Windows 完整项目重建桌面程序。现场联验记录桌面版本、服务端版本及授权测试账号的双向原生消息编号。

询价仓库内的 `source/` 用于审阅候选。发行和交接使用补丁。现场账号配置、密钥以及 `receiver.sqlite3`、`publication.sqlite3` 保留在原有位置。
