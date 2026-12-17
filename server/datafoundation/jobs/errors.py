"""任务执行结论的异常(08 §8.7)。处理函数用它们告诉执行器「这次算什么」。

| 抛出 | 结论 | 08 §8.7 |
|---|---|---|
| 正常返回 | `done` | 成功 |
| `JobFailed` | `failed`,不再重试 | 不可重试失败(配置错误、权限不足、模式不兼容、配额已满) |
| `JobNotNeeded` | `canceled` | 已不需要(定义已删除或停用、上游停用、文件版本已删) |
| `JobRetry` 或其他异常 | 未用尽:回 `pending`,隔 1、5、30 分钟;用尽 → `failed` | 可重试失败 |

`LeaseLost` 由执行器自己用:心跳或写回更新到 0 行 = 租约已丢(被他人重领、被取消),
任务协作中止,不写任何结果(08 §8.6)。

异常消息会写进 `df_jobs.last_error`(脱敏、截到 500 字,`queue.clean_error`),只写类别与原因,
不写连接串、口令、令牌、物理名(15 §6、08:S-35)。
"""

from __future__ import annotations


class JobOutcome(Exception):
    """处理函数主动给出结论的基类。"""


class JobFailed(JobOutcome):
    """不可重试失败 → `failed`。"""


class JobNotNeeded(JobOutcome):
    """已不需要 → `canceled`。"""


class JobRetry(JobOutcome):
    """可重试失败 → 按退避回 `pending`(用尽则 `failed`)。"""


class LeaseLost(Exception):
    """租约已丢:不再写任何结果(08 §8.6)。"""
