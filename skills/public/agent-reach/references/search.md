# 公开搜索适配

来源：https://github.com/Panniantong/Agent-Reach/blob/main/agent_reach/skill/references/search.md

上游通过 mcporter 调用 Exa 的 web_search_exa；NDT 使用已安装的 Python MCP SDK 访问 https://mcp.exa.ai/mcp，仅调用这个公开只读搜索工具，无需配置全局 MCP 或授予专家 Shell。服务端提供 objective 并把返回结果转换为 title/url/content 列表。

NDT 调用示例：`web_search(query="查找 DL/T 741-2019 的官方标准目录及发布实施日期", max_results=5)`。

单次搜索可指定 `engine="baidu"`、`engine="exa"` 或 `engine="bing_cn"`。默认 auto 使用首个**已配置且可用**的供应商：默认顺序为百度、Exa、Bing CN；百度仅在服务端设置 `BAIDU_SEARCH_API_KEY` 后列入 `available_providers`。可用 `providers` 调整顺序或限制供应商；每次响应附可用列表，不传入旧的 engines 参数。百度搜索使用其[官方网页搜索 API](https://ai.baidu.com/ai-doc/AppBuilder/pmaxd1hvy) 的网页引用结果，返回标题、URL 和短片段；需要独立 AppBuilder 密钥，可能产生服务费用。没有密钥时 auto 选择 Exa，不尝试抓取百度公开结果页。

Bing CN 使用公开搜索页面和已有结果解析器，不读取任意页面导航链接。验证码、不可识别页面、访问受阻或超时报告 failed，不冒充 no_results。每次只请求一个供应商，失败也计入实际消耗；专家根据反馈决定下一次是否换引擎。项目 2026-09-29 本机试跑中 Bing CN 多次返回不可识别响应，因此不把它作为国内首选；真实可用性和相关性仍取决于部署网络与查询内容。
