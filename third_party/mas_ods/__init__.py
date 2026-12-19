"""mas-ods（裁剪版）：只保留单人检测需要的部分。

原包 __init__ 会把 api( fastapi )、hand/pose( mediapipe )、tracking 全部导进来，
在只做「有没有人」的场景里，那些依赖既用不上又装不动。这里只导出检测器。
其余代码原样保留（Apache-2.0），升级时用 tools/更新mas_ods.py 重新覆盖。
"""
from mas_ods.version import __version__, __author__  # noqa: F401
from mas_ods.core.structures import BoundingBox, DetectionResult, DeviceType
from mas_ods.core.config import DetectorConfig
from mas_ods.engine.hardware import get_available_providers, is_gpu_available
from mas_ods.models.hub import MODEL_REGISTRY, resolve_model, list_models, get_model_info
from mas_ods.pipeline.detector import PersonDetector

__all__ = [
    "__version__", "__author__",
    "BoundingBox", "DetectionResult", "DeviceType", "DetectorConfig",
    "get_available_providers", "is_gpu_available",
    "MODEL_REGISTRY", "resolve_model", "list_models", "get_model_info",
    "PersonDetector",
]
