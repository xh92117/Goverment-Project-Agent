# Exa 搜索适配

来源：https://github.com/Panniantong/Agent-Reach/blob/main/agent_reach/skill/references/search.md

上游通过 mcporter 调用 Exa 的 web_search_exa；NDT 使用已安装的 Python MCP SDK 访问 https://mcp.exa.ai/mcp，仅调用这个公开只读搜索工具，无需配置全局 MCP 或授予专家 Shell。服务端提供 objective 并把返回结果转换为 title/url/content 列表。

NDT 调用示例：`web_search(query="查找 DL/T 741-2019 的官方标准目录及发布实施日期", max_results=5)`。

不要传入旧多引擎的 engines 参数。访问受阻、超时、远端工具错误、未知返回格式会报告 failed；没有结果与服务失败分别报告。公共服务仍可能限流或不可达，应以部署服务器实际测试为准。
