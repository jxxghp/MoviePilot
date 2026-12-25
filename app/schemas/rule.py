"""
资源过滤规则、规则组及调整请求的数据结构。
"""

from typing import Optional

from pydantic import BaseModel
from pydantic import Field as _Field


class CustomRule(BaseModel):
    """
    自定义规则项。
    """

    id: Optional[str] = _Field(default=None, description="规则ID")
    name: Optional[str] = _Field(default=None, description="名称")
    include: Optional[str] = _Field(default=None, description="包含正则；超过 4096 个字符时静态分析返回未知")
    exclude: Optional[str] = _Field(default=None, description="排除正则；超过 4096 个字符时静态分析返回未知")
    size_range: Optional[str] = _Field(default=None, description="单集平均文件大小范围，单位为 MiB；a-b、>a、<a 均包含边界，空值不限制")
    seeders: Optional[str] = _Field(default=None, description="最少做种人数")
    publish_time: Optional[str] = _Field(default=None, description="距离发布经过的分钟数；单值为最小等待时间，区间表示允许的时间范围")
    conflict_groups: list[str] = _Field(
        default_factory=list,
        max_length=32,
        exclude_if=lambda value: not value,
        description="可选互斥组；同一正向 AND 块不能选择同组的多个规则，最多 32 组，空列表按未设置处理",
    )


class FilterRuleGroup(BaseModel):
    """
    过滤规则组。
    """

    name: Optional[str] = _Field(default=None, description="名称")
    rule_string: Optional[str] = _Field(default=None, description="规则串")
    media_type: Optional[str] = _Field(default=None, description="适用媒体类型 None-全部 电影/电视剧/音乐")
    category: Optional[str] = _Field(default=None, description="适用媒体类别 None-全部 对应二级分类")


class CustomFilterRuleCreateRequest(BaseModel):
    """
    新增自定义过滤规则请求。
    """

    rule_id: str = _Field(max_length=64, description="新建过滤规则的唯一标识")
    name: str = _Field(max_length=256, description="显示名称")
    include: Optional[str] = _Field(default=None, description="包含正则；超过 4096 个字符时静态分析返回未知")
    exclude: Optional[str] = _Field(default=None, description="排除正则；超过 4096 个字符时静态分析返回未知")
    conflict_groups: list[str] = _Field(
        default_factory=list,
        max_length=32,
        exclude_if=lambda value: not value,
        description="声明规则所属的互斥组，与内置规则共用名称空间，最多 32 组；空列表表示未设置",
    )
    size_range: Optional[str] = _Field(default=None, description="单集平均文件大小范围，单位为 MiB；a-b、>a、<a 均包含边界，空值不限制")
    seeders: Optional[str] = _Field(default=None, description="允许的最少做种人数")
    publish_time: Optional[str] = _Field(default=None, description="距离发布经过的分钟数；单值为最小等待时间，区间表示允许的时间范围")


class CustomFilterRuleUpdateRequest(BaseModel):
    """
    更新自定义过滤规则请求。
    """

    new_rule_id: Optional[str] = _Field(default=None, max_length=64, description="修改后的规则标识")
    name: Optional[str] = _Field(default=None, max_length=256, description="显示名称")
    include: Optional[str] = _Field(default=None, description="包含正则；超过 4096 个字符时静态分析返回未知")
    exclude: Optional[str] = _Field(default=None, description="排除正则；超过 4096 个字符时静态分析返回未知")
    size_range: Optional[str] = _Field(default=None, description="单集平均文件大小范围，单位为 MiB；a-b、>a、<a 均包含边界，空值不限制")
    seeders: Optional[str] = _Field(default=None, description="允许的最少做种人数")
    publish_time: Optional[str] = _Field(default=None, description="距离发布经过的分钟数；单值为最小等待时间，区间表示允许的时间范围")
    conflict_groups: Optional[list[str]] = _Field(default=None, max_length=32, description="替换互斥组成员关系；空列表清除，省略则保留，最多 32 组")


class CustomFilterRuleReorderRequest(BaseModel):
    """
    调整自定义过滤规则顺序请求。
    """

    rule_ids: list[str] = _Field(description="调整后的规则标识顺序")
    expected_rule_ids: Optional[list[str]] = _Field(default=None, description="调整前预期的规则标识顺序")


class FilterRuleGroupCreateRequest(BaseModel):
    """
    新增过滤规则组请求。
    """

    name: str = _Field(max_length=256, description="显示名称")
    rule_string: str = _Field(max_length=65536, description="规则串，最多 65536 个字符")
    media_type: Optional[str] = _Field(default=None, description="适用媒体类型")
    category: Optional[str] = _Field(default=None, description="媒体分类")


class FilterRuleGroupUpdateRequest(BaseModel):
    """
    更新过滤规则组请求。
    """

    new_name: Optional[str] = _Field(default=None, description="修改后的名称")
    rule_string: Optional[str] = _Field(default=None, max_length=65536, description="规则串，最多 65536 个字符")
    media_type: Optional[str] = _Field(default=None, description="适用媒体类型")
    category: Optional[str] = _Field(default=None, description="媒体分类")


class FilterRuleGroupReorderRequest(BaseModel):
    """
    调整过滤规则组顺序请求。
    """

    group_names: list[str] = _Field(description="调整后的规则组顺序")
    expected_group_names: Optional[list[str]] = _Field(default=None, description="调整前预期的规则组顺序，用于检测并发修改")


class CustomRuleDraft(CustomRule):
    """
    联合编辑的一条自定义规则，通过原标识表达改名意图。
    """

    original_id: Optional[str] = _Field(default=None, description="读取时的原规则标识；新增规则省略")
    id: Optional[str] = _Field(default=None, description="最终规则标识，仅含大小写英文字母和数字")
    name: Optional[str] = _Field(default=None, description="规则显示名称")


class FilterRuleGroupDraft(FilterRuleGroup):
    """
    联合编辑的一条规则组，表达式引用最终规则标识。
    """

    original_name: Optional[str] = _Field(default=None, description="读取时的原组名；新增规则组省略")
    name: Optional[str] = _Field(default=None, description="最终规则组名称")
    rule_string: Optional[str] = _Field(default=None, description="完整规则串；既有值可原样保留，新增或修改时最多 65536 个字符")


class RuleDraftRequest(BaseModel):
    """
    手动检查完整规则草稿；版本用于拒绝并发覆盖。
    """

    revision: str = _Field(description="读取完整双配置时取得的内容版本", min_length=1)
    custom_rules: list[CustomRuleDraft] = _Field(description="最终自定义规则及顺序", max_length=1000)
    rule_groups: list[FilterRuleGroupDraft] = _Field(description="最终规则组及顺序", max_length=1000)


class RuleConflictDiagnostic(BaseModel):
    """
    可定位到规则组和优先级的确定冲突或未能判断说明。
    """

    code: str = _Field(description="稳定的诊断代码")
    message: str = _Field(description="可展示的中文说明")
    group_name: str = _Field(default="", description="涉及的规则组名称")
    priority: int = _Field(default=0, description="涉及的优先级，从一开始")
    rule_ids: list[str] = _Field(default_factory=list, description="涉及的规则标识")
    evidence: str = _Field(default="", description="不依赖展示文案的静态证据")
    legacy: bool = _Field(default=False, description="是否为本次写入前已存在的冲突")


class RuleDraftAnalysis(BaseModel):
    """
    完整草稿的保守分析结果，未知不表示兼容。
    """

    revision: str = _Field(description="分析时读取的服务端双配置版本")
    fingerprint: str = _Field(description="候选实际内容和分析语义的缓存指纹")
    conflicts: list[RuleConflictDiagnostic] = _Field(default_factory=list, description="确定冲突；旧冲突单独标记")
    unknowns: list[RuleConflictDiagnostic] = _Field(default_factory=list, description="证据不足或预算耗尽的说明")
    complete: bool = _Field(description="是否完成支持范围内的分析，不能据此声称表达式可满足")


class RuleDraftState(BaseModel):
    """
    同一次读取获得的完整规则双配置。
    """

    revision: str = _Field(description="防止并发覆盖的双配置内容版本")
    custom_rules: list[CustomRule] = _Field(description="自定义规则及排序")
    rule_groups: list[FilterRuleGroup] = _Field(description="规则组及排序")


class RuleDraftFailure(BaseModel):
    """
    区分草稿校验失败和并发版本冲突的结构化失败数据。
    """

    code: str = _Field(description="revision_conflict 或 invalid_draft")
    expected_revision: Optional[str] = _Field(default=None, description="客户端提交的原版本")
    actual_revision: Optional[str] = _Field(default=None, description="服务端检测到的当前版本")
