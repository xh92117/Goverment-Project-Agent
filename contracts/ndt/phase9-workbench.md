# 阶段 9 前端消费约定

沿用执行计划 v2.1.1、ndt-tools-v1、阶段 1/6/8 已实现契约，不新增后端接口。
页面 `/workspace/ndt` 在现有 AuthGate 和 WorkspaceShell 内，身份由 Cookie 认证。

- qa/plan/analysis/report 均显式选择当前 NDT Project。前端查询键包含 owner/project，
  切换项目卸载内容并取消查询、请求和轮询；退出和会话被替换移除当前 NDT 子树与缓存。
- 每个项目、模式的对话通过既有 `/api/threads/search` metadata 精确匹配，最多最近 80 条。
  新对话 `assistant_id=ndt`；运行 `context.project_id`、`ndt_mode`。不能改绑既有线程。
  项目切换断开浏览器订阅，Gateway `on_disconnect=continue`；重新选择对话读取消息和
  持久运行状态。取消运行用既有 cancel API，不以断流冒充停止成功。
- action trace 来自实际 SSE 工具事件及持久消息；NDT 不在 EOF 合成工具成功。
  waiting_parameters/blocked/failed/interrupted 均显示原状态。未知工具结果保留待确认。
- 候选生成仅传 kind；编辑传 expected_version；复核传 head revision、正文 version_id、
  content_hash、findings。revision 与正文版本号不混用；改正文后重新复核。
- 下载使用带 Cookie 的版本 export API；只有成功响应才生成浏览器 Blob URL，随后释放。
  草稿下载不是正式 Export 登记，不伪造永久下载 URL 或审批状态。
- Analysis 按 50 条分页；queued/running/cancel_requested 轮询真实状态。取消发送当前 revision，
  运行中的 cancel_requested 不冒充 cancelled。Recipe 为空时明确显示不可提交/重试。
- 当前后端没有可验收的结果/图表/正式导出契约；页面显示缺口，不填模拟数值或假链接。
- NEXT_PUBLIC_NDT_ENABLED=false 重新构建后停用 NDT 页面及导航。数据、历史草稿不删除。

不迁移 AntD/Vite/Zustand，不在浏览器计算权威 FFT/厚度，不新增宽屏/窄屏专项测试。
