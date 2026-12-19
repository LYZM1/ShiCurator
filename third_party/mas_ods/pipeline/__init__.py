"""只导出 PersonDetector：裁剪掉 VideoPipeline（它要 tracking/service，本场景用不到）。"""
from mas_ods.pipeline.detector import PersonDetector

__all__ = ["PersonDetector"]
