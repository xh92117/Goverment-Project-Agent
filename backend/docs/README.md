# NDT 使用的共享运行框架说明

当前应用配置与入口见 `docs/ndt/README.md`、`docs/ndt/configuration.md` 和 `backend/README.md`。本目录保留仍使用的认证、流式、MCP、文件、隔离、摘要和沙箱机制说明；它们描述框架，不是另一套产品默认配置。

- [认证](AUTH_DESIGN.md)
- [流式运行](STREAMING.md)
- [文件上传](FILE_UPLOAD.md)
- [MCP](MCP_SERVER.md)
- [保护机制](GUARDRAILS.md)
- [摘要](summarization.md)

旧 Memory 演示、维护记录、标题生成阶段记录和 TODO 已迁至根 `archive/harness/docs`。旧 `AGENT_BASE_CLEANUP_MANIFEST.md` / `AGENT_BASE_PUBLIC_API.md` 引用不再有效；当前公共依赖边界见 `backend/CLAUDE.md`。8001/3000 指框架容器端口；Windows 启动入口是 10086/9527。
