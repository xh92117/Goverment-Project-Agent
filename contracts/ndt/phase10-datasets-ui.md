# 阶段 10：检测数据界面（软件联调后置）

按执行计划 v2.1.1 D11，在 `/workspace/ndt` 数据分析模式消费阶段 4 的真实
Dataset 契约与阶段 6 的任务列表/取消契约。本阶段没有新增后端接口、Recipe、
结果 schema 或数据库迁移。

## 已实现流程

- 上传原始字节，使用原有 Cookie/CSRF；同一已选择文件在上传响应不确定后
  保留幂等键重试。重新选择文件视为新导入；重新打开页面后先刷新持久列表核对。
- 数据集按 50 条分页，显式选择 BIN/OAC 或逐点 CSV 格式；不按扩展名猜测。
  OAC 支持有界 UTF-8/BOM 或 GB18030 读取及完整文本编辑，由后端验证其字段。
- 校验固定 expected_version，保留现有 parameters 声明；每次成功校验新增版本。
  相同版本、相同格式/OAC 的失败请求重试使用相同幂等键；冲突后由用户读取最新版本核对。
  历史快照只读，切换历史版本不会修改当前 head。
- 展示 filename、原件 ID/hash/字节数、validator、波形 metadata、参数来源与校验问题。
- 预览查询固定 dataset/version/record/channel，limit=1024。SVG 仅映射后端返回的
  电压和时间到坐标，不计算 FFT、频谱、厚度或新采样点。原始预览与正式软件结果分开。
  预览说明记录起点和均匀抽样限制；错误时不保留旧曲线伪装成功。
- 原件与版本 CSV 下载通过已认证的 Dataset 路由，由服务端重新授权与核验原件。
  使用浏览器原生下载，避免将全量交换 CSV 存入应用状态。原生下载错误由浏览器展示，
  页面不合成“下载成功”；没有猜造 ArtifactRef 或正式分析成果 URL。
- owner/project 查询键；切换项目/账号卸载请求与私有界面。切换记录/通道不沿用旧图。
  刷新页面重新选择项目/数据集后读取持久状态；本地不缓存业务数值或模拟任务。

## 保留门槛

当前 capabilities.analysis_available=false、recipes=[]，Dataset.analysis_ready=false。
Recipe 参数 schema、软件输入映射、提交成功响应、AnalysisResult/ArtifactRef 与安全重试
契约尚未建立，因此不能实现可运行的参数确认→软件任务→正式图表→结果绑定报告闭环。
不得猜造波速、校准或未来 schema；本轮不引入 ECharts 或浏览器算法依赖。
候选报告继续使用阶段 9 的成果中心，原始预览不冒充正式结果写入报告。

U01/U02/U03b/U04 阻塞上述真实软件链及阶段 10 全量验收；U06 阻塞正式模板验收，
U07 阻塞容量性能承诺，相关上游阶段仍需独立关闭其门槛。

## 回滚

`NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED=false` 重新构建后隐藏新上传入口，已有数据、
历史版本、预览与下载可继续使用。服务端 `NDT_DATASET_IMPORT_ENABLED=false` 才是关闭
导入 API 的权威开关。整体 UI 可沿用 `NEXT_PUBLIC_NDT_ENABLED=false` 关闭。
回退本轮前端提交不删除原件、版本、任务或成果；无需数据库降级。
