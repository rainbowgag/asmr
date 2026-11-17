"""Job stages, holds and outcomes."""
from __future__ import annotations

from dataclasses import dataclass, field

# pipeline stages, in order
WAITING_MATERIAL = "WAITING_MATERIAL"
PLANNED = "PLANNED"
RENDERING = "RENDERING"
QC = "QC"
GENERATING = "GENERATING"
UPLOADING = "UPLOADING"
PROCESSING = "PROCESSING"
SCHEDULED = "SCHEDULED"
PUBLISHED = "PUBLISHED"
READY_PRIVATE = "READY_PRIVATE"

STAGES = [WAITING_MATERIAL, PLANNED, RENDERING, QC, GENERATING, UPLOADING, PROCESSING, SCHEDULED,
          PUBLISHED, READY_PRIVATE]
TERMINAL_STAGES = {PUBLISHED, READY_PRIVATE}

# holds (side states)
RETRY_WAIT = "RETRY_WAIT"
BLOCKED = "BLOCKED"
FAILED = "FAILED"
CANCELED = "CANCELED"
UNKNOWN_REMOTE_RESULT = "UNKNOWN_REMOTE_RESULT"
FINAL_HOLDS = {FAILED, CANCELED}

STAGE_LABEL = {
    WAITING_MATERIAL: "等待素材", PLANNED: "已规划", RENDERING: "合成中", QC: "质检中",
    GENERATING: "生成标题封面", UPLOADING: "上传中", PROCESSING: "平台处理中", SCHEDULED: "已定时",
    PUBLISHED: "已公开", READY_PRIVATE: "已上传(私享)",
    RETRY_WAIT: "等待重试", BLOCKED: "已阻断", FAILED: "失败", CANCELED: "已取消",
    UNKNOWN_REMOTE_RESULT: "远端结果待核对",
}

def is_manual(job) -> bool:
    """Created by a click in the panel ("发布所选" in the library, "立即创建任务" on a source)
    rather than by the scheduler.  Manual jobs are not counted in the automatic daily
    limits, and automatic jobs are not counted against a manual batch's own "per day"."""
    return bool((job.config_snapshot or {}).get("manual"))


# which service handles which stage
ROLE_STAGES = {
    "planner": [WAITING_MATERIAL, PLANNED],
    "render": [RENDERING, QC],
    "publish": [GENERATING, UPLOADING, PROCESSING, SCHEDULED],
}


class StageError(Exception):
    """Base class for handler errors."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Retryable(StageError):
    def __init__(self, code: str, message: str, delay_s: float | None = None):
        super().__init__(code, message)
        self.delay_s = delay_s


class Blocked(StageError):
    """Needs a human (or an external fix) before it can continue."""

    def __init__(self, code: str, message: str, alert_kind: str | None = None):
        super().__init__(code, message)
        self.alert_kind = alert_kind


class Fatal(StageError):
    pass


@dataclass
class Outcome:
    """Result of one handler invocation."""
    next_stage: str | None = None          # advance to this stage
    wait_s: float | None = None            # re-run the same stage later (no attempt counted)
    hold: str | None = None                # set a hold (e.g. UNKNOWN_REMOTE_RESULT)
    output: dict = field(default_factory=dict)   # merged into job.output
    note: str = ""
    progress: float | None = None

    @classmethod
    def advance(cls, stage: str, note: str = "", **output) -> "Outcome":
        return cls(next_stage=stage, output=output, note=note)

    @classmethod
    def wait(cls, seconds: float, note: str = "", **output) -> "Outcome":
        return cls(wait_s=seconds, output=output, note=note)
