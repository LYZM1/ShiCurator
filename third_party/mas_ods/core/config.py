from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Tuple, List, Optional
from mas_ods.core.structures import DeviceType


def load_dotenv(dotenv_path: Optional[str] = None, override: bool = False) -> bool:
    """
    Lightweight, zero-dependency .env loader.
    Discovers and loads KEY=VALUE pairs from a .env file into os.environ.
    """
    if dotenv_path is None:
        # Search in current directory, project root, and up to 3 parent directories
        curr = os.path.abspath(os.getcwd())
        for _ in range(4):
            candidate = os.path.join(curr, ".env")
            if os.path.isfile(candidate):
                dotenv_path = candidate
                break
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent

    if not dotenv_path or not os.path.isfile(dotenv_path):
        return False

    try:
        with open(dotenv_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()

                # Strip surrounding single or double quotes
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]

                if override or key not in os.environ:
                    os.environ[key] = val
        return True
    except OSError:
        return False


# Automatically load .env on module import if present
load_dotenv()


def _get_bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_int(key: str, default: int) -> int:
    val = os.getenv(key)
    if val is None or not val.strip():
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def _get_float(key: str, default: float) -> float:
    val = os.getenv(key)
    if val is None or not val.strip():
        return default
    try:
        return float(val.strip())
    except ValueError:
        return default


def _get_optional_float(key: str) -> Optional[float]:
    val = os.getenv(key)
    if val is None or not val.strip():
        return None
    try:
        return float(val.strip())
    except ValueError:
        return None


def _get_optional_int(key: str) -> Optional[int]:
    val = os.getenv(key)
    if val is None or not val.strip():
        return None
    try:
        return int(val.strip())
    except ValueError:
        return None


@dataclass
class EnvConfig:
    """
    Centralized environment configuration management.
    Reads global defaults from .env / os.environ with fallback values.
    """
    # 1. Hardware & Engine
    device: str = field(default_factory=lambda: os.getenv("MAS_ODS_DEVICE", "auto"))
    device_id: int = field(default_factory=lambda: _get_int("MAS_ODS_DEVICE_ID", 0))
    num_threads: int = field(default_factory=lambda: _get_int("MAS_ODS_NUM_THREADS", 4))
    cache_dir: str = field(default_factory=lambda: os.getenv("MAS_ODS_CACHE_DIR", ".models"))

    # 2. Default Task Models
    detect_model: str = field(default_factory=lambda: os.getenv("MAS_ODS_DETECT_MODEL", "masx_nano"))
    pose_model: str = field(default_factory=lambda: os.getenv("MAS_ODS_POSE_MODEL", "rtmo_tiny"))
    vehicle_model: str = field(default_factory=lambda: os.getenv("MAS_ODS_VEHICLE_MODEL", "masx_tiny"))
    palm_model: str = field(default_factory=lambda: os.getenv("MAS_ODS_PALM_MODEL", "palm_detection_mediapipe"))

    # 3. Detection Thresholds & Filtering
    conf: float = field(default_factory=lambda: _get_float("MAS_ODS_CONF", 0.40))
    iou: float = field(default_factory=lambda: _get_float("MAS_ODS_IOU", 0.45))
    classes: Optional[str] = field(default_factory=lambda: os.getenv("MAS_ODS_CLASSES", "all"))
    ignore_classes: Optional[str] = field(default_factory=lambda: os.getenv("MAS_ODS_IGNORE_CLASSES") or None)
    input_shape: Optional[int] = field(default_factory=lambda: _get_optional_int("MAS_ODS_INPUT_SHAPE"))

    # 4. Video Streaming & Rate Limiting
    target_fps: Optional[float] = field(default_factory=lambda: _get_optional_float("MAS_ODS_TARGET_FPS"))

    # 5. Pose & Hand Estimation Settings
    pose_conf: float = field(default_factory=lambda: _get_float("MAS_ODS_POSE_CONF", 0.30))
    pose_tracking: bool = field(default_factory=lambda: _get_bool("MAS_ODS_POSE_TRACKING", True))
    max_hands: str = field(default_factory=lambda: os.getenv("MAS_ODS_MAX_HANDS", "auto"))
    hand_complexity: int = field(default_factory=lambda: _get_int("MAS_ODS_HAND_COMPLEXITY", 1))
    hand_conf: float = field(default_factory=lambda: _get_float("MAS_ODS_HAND_CONF", 0.50))
    hand_track_conf: float = field(default_factory=lambda: _get_float("MAS_ODS_HAND_TRACK_CONF", 0.50))

    # 6. Visualization & HUD Overlay
    box_thickness: int = field(default_factory=lambda: _get_int("MAS_ODS_BOX_THICKNESS", 1))
    font_scale: float = field(default_factory=lambda: _get_float("MAS_ODS_FONT_SCALE", 0.42))
    show_fps: bool = field(default_factory=lambda: _get_bool("MAS_ODS_SHOW_FPS", True))
    show_count: bool = field(default_factory=lambda: _get_bool("MAS_ODS_SHOW_COUNT", True))
    view: Optional[str] = field(default_factory=lambda: os.getenv("MAS_ODS_VIEW") or None)

    # 7. Benchmark Defaults
    bench_iterations: int = field(default_factory=lambda: _get_int("MAS_ODS_BENCH_ITERATIONS", 100))
    bench_warmup: int = field(default_factory=lambda: _get_int("MAS_ODS_BENCH_WARMUP", 10))

    # 8. Server & API Gateway Defaults
    server_host: str = field(default_factory=lambda: os.getenv("MAS_ODS_SERVER_HOST", "0.0.0.0"))
    server_port: int = field(default_factory=lambda: _get_int("MAS_ODS_SERVER_PORT", 8000))
    auth_enabled: bool = field(default_factory=lambda: _get_bool("MAS_ODS_AUTH_ENABLED", True))
    jwt_secret_key: str = field(default_factory=lambda: os.getenv("MAS_ODS_JWT_SECRET_KEY", "mas_secret_super_key_change_me"))
    admin_api_key: str = field(default_factory=lambda: os.getenv("MAS_ODS_ADMIN_API_KEY", "mas_sk_admin_default_key"))
    rate_limit_rpm: int = field(default_factory=lambda: _get_int("MAS_ODS_RATE_LIMIT_RPM", 600))
    max_batch_size: int = field(default_factory=lambda: _get_int("MAS_ODS_MAX_BATCH_SIZE", 8))
    batch_timeout_ms: float = field(default_factory=lambda: _get_float("MAS_ODS_BATCH_TIMEOUT_MS", 4.0))

    @classmethod
    def load(cls) -> EnvConfig:
        """Reloads .env and returns a fresh EnvConfig instance."""
        load_dotenv()
        return cls()


def get_env_config() -> EnvConfig:
    """Returns the current environment configuration instance."""
    return EnvConfig.load()


@dataclass
class DetectorConfig:
    """Configuration for PersonDetector (maintained for backward compatibility)."""
    model_path: str = ""
    device: str = "cpu"
    device_id: int = 0
    confidence_threshold: float = 0.60
    iou_threshold: float = 0.45
    input_shape: Tuple[int, int] = (320, 320)
    num_threads: int = 4
    normalize_mean: List[float] = field(default_factory=lambda: [0.485, 0.456, 0.406])
    normalize_std: List[float] = field(default_factory=lambda: [0.229, 0.224, 0.225])
    swap_rb: bool = True
    target_class_ids: List[int] = field(default_factory=lambda: [0])

    @property
    def parsed_device(self) -> DeviceType:
        return DeviceType.from_str(self.device)
