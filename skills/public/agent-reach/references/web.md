# Jina 网页读取适配

来源：https://github.com/Panniantong/Agent-Reach/blob/main/agent_reach/skill/references/web.md

调用 `web_fetch(url="本轮搜索返回或用户提供的完整公开地址")`。国家标准全文公开系统的 `newGbInfo` 目录页及全国标准信息公共服务平台的 `gbDetailed` 详情页优先直接读取，失败或不可读时再访问 Jina Reader。其他页面先访问 Jina；不可读或失败时，只对已允许的官方域名尝试直接抓取并清除脚本、样式和导航噪声。直接抓取不会执行 JavaScript，不能保证读取所有动态网页。

结果包含 status、provider、content 和 diagnostics。失败时查看各阶段错误；成功后仍检查内容是否包含目标事实，并区分网页可读与事实已核验。不可访问内网、带凭据或敏感参数的 URL，不获取浏览器 Cookie。
