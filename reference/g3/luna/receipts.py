"""实验性回执投影。只标明已执行分组对应的维度，不预填下一步操作。"""

from .adapter import LunaRelay


def identify_groups(context):
    """按执行次序标识 SQL 回执。当前步骤可能只带总体和刚结束的分组。"""
    observations = context["observations"]
    groups = [i for i, row in enumerate(observations) if row["template_id"] == "cohort_by_dimension"]
    if not groups:
        return context
    dimensions = context["scope"]["dimensions"]
    done = context["completed_dimensions"]
    if done != dimensions[: len(done)]:
        raise ValueError("已完成维度与执行次序不符")
    # 刚返回分组时，最后一次分组尚未做贡献分析，其他回执属于已完成的维度。
    end = len(done) + int(groups[-1] == len(observations) - 1)
    if not len(groups) <= end <= len(dimensions):
        raise ValueError("分组回执无法对应调查维度")
    rows = observations.copy()
    for index, dimension in zip(groups, dimensions[end - len(groups) : end], strict=True):
        rows[index] = dict(rows[index], dimension=dimension)
    return dict(context, observations=rows)


class DimensionRelay(LunaRelay):
    def prepare_request(self, context, output_cap):
        # 在估算请求及生成哈希前完成，不能在中转时另行更改已计量内容。
        return super().prepare_request(identify_groups(context), output_cap)
