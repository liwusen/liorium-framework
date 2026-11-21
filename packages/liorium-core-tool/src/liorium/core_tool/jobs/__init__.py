"""后台 job：模型、管理器、进程、``jobs://`` 投影与工具。"""

from __future__ import annotations

from .manager import JobManager
from .models import JobRecord, JobSpec, JobState
from .tools import make_job_tool, make_wait_for_job_tool
from .vfs import mount_node

__all__ = [
    "JobManager",
    "JobRecord",
    "JobSpec",
    "JobState",
    "make_job_tool",
    "make_wait_for_job_tool",
    "mount_node",
]
