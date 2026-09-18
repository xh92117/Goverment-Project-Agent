"""Default taxonomy for ordinary NDT materials, separate from licensed standards."""

CATEGORY_RULES = (
    ("报告模板", ("报告模板", "报告格式", "报告范本", "检测报告表")),
    ("检测方案", ("检测方案", "技术方案", "测点方案", "测区方案", "检测实施方案")),
    ("仪器与校准", ("仪器", "校准", "检定证书", "传感器", "设备手册")),
    ("现场记录", ("现场记录", "现场照片", "检测记录", "采集记录", "工况记录")),
    ("测点图", ("测点", "测区布置", "布置图", "点位图")),
    ("方法资料", ("检测方法", "冲击回波", "无损检测", "技术手册", "基本原理", "操作手册", "试验方法")),
    ("历史检测案例", ("检测报告", "检测案例", "检测实例")),
    ("政策资料", ("监管", "政策", "管理办法", "通知", "实施细则")),
)

SECTION_RULES = (
    ("inspection_scope", "检测目的与范围", ("检测目的", "检测范围", "检测对象")),
    ("inspection_method", "检测方法与测点", ("检测方案", "检测方法", "测点", "测区")),
    ("instrument_calibration", "设备与校准", ("仪器", "校准", "检定", "传感器")),
    ("inspection_quality", "现场流程与质量控制", ("现场记录", "质量控制", "复测", "采集流程")),
    ("inspection_results", "检测结果与分析", ("检测结果", "分析结果", "异常记录")),
    ("inspection_conclusion", "检测结论与限制", ("检测结论", "适用限制", "待确认")),
)

DOCUMENT_TYPES = {
    "报告模板": "ndt_report_template",
    "检测方案": "ndt_inspection_plan",
    "仪器与校准": "ndt_instrument_material",
    "现场记录": "ndt_field_record",
    "测点图": "ndt_measurement_layout",
    "方法资料": "ndt_method_material",
    "历史检测案例": "ndt_case_study",
    "政策资料": "ndt_policy_material",
}
