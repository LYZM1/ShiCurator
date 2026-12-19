from __future__ import annotations

import os
import re
import sys
import logging
import urllib.request
from typing import Dict, Any, Tuple, List, Optional

logger = logging.getLogger(__name__)

MODEL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "nanodet-plus-m_320": {
        "drive_id": "1S_BQCaw5ypnfRNwK5Iq8LggQxHVc5bWC",
        "url": "https://drive.google.com/file/d/1S_BQCaw5ypnfRNwK5Iq8LggQxHVc5bWC/view?usp=sharing",
        "filename": "nanodet-plus-m_320.onnx",
        "model_type": "nanodet",
        "input_shape": (320, 320),
        "size_mb": 4.8,
        "description": "Ultra-fast CPU anchor-free detector (320x320)",
    },
    "nanodet-plus-m_416": {
        "drive_id": "1mSVolkFnlM6qMTzLzxu4p0hxN6nHmwAI",
        "url": "https://drive.google.com/file/d/1mSVolkFnlM6qMTzLzxu4p0hxN6nHmwAI/view?usp=sharing",
        "filename": "nanodet-plus-m_416.onnx",
        "model_type": "nanodet",
        "input_shape": (416, 416),
        "size_mb": 4.8,
        "description": "High resolution CPU anchor-free detector (416x416)",
    },
    "nanodet-plus-m-1.5x_416": {
        "drive_id": "1JYlhDURwYTrr_umbLvYQ_hz6VdGo1vJh",
        "url": "https://drive.google.com/file/d/1JYlhDURwYTrr_umbLvYQ_hz6VdGo1vJh/view?usp=sharing",
        "filename": "nanodet-plus-m-1.5x_416.onnx",
        "model_type": "nanodet",
        "input_shape": (416, 416),
        "size_mb": 9.9,
        "description": "High accuracy anchor-free detector (416x416)",
    },
    "masx_nano": {
        "drive_id": "19qqo-Zm1eCpwxI--tlO6N3f8oE4AI1PS",
        "url": "https://drive.google.com/file/d/19qqo-Zm1eCpwxI--tlO6N3f8oE4AI1PS/view?usp=sharing",
        "filename": "masx_nano.onnx",
        "model_type": "masx",
        "input_shape": (416, 416),
        "size_mb": 3.7,
        "description": "Ultra-lightweight 0.91M param detector (416x416)",
    },
    "masx_tiny": {
        "drive_id": "1yIH4VE6FZ2jEK0_39XNDCwd6UdER_ttu",
        "url": "https://drive.google.com/file/d/1yIH4VE6FZ2jEK0_39XNDCwd6UdER_ttu/view?usp=sharing",
        "filename": "masx_tiny.onnx",
        "model_type": "masx",
        "input_shape": (416, 416),
        "size_mb": 20.2,
        "description": "Balanced speed and accuracy detector (~5M params, 416x416)",
    },
    "masx_s": {
        "drive_id": "1X6cQ_ZXRkap0C-oj80zCU69c-5rvW3Fu",
        "url": "https://drive.google.com/file/d/1X6cQ_ZXRkap0C-oj80zCU69c-5rvW3Fu/view?usp=sharing",
        "filename": "masx_s.onnx",
        "model_type": "masx",
        "input_shape": (640, 640),
        "size_mb": 35.9,
        "description": "Small detector (~9M params, 640x640)",
    },
    "masx_m": {
        "drive_id": "1Ln9NsM0iubuggFQwyRrUx01pWPhU3EAV",
        "url": "https://drive.google.com/file/d/1Ln9NsM0iubuggFQwyRrUx01pWPhU3EAV/view?usp=sharing",
        "filename": "masx_m.onnx",
        "model_type": "masx",
        "input_shape": (640, 640),
        "size_mb": 101.3,
        "description": "Medium detector (~25M params, 640x640)",
    },
    "masv10n": {
        "drive_id": "1pT3tuXAGbcbs6tS4ywJiWUmrAwZUwz3m",
        "url": "https://drive.google.com/file/d/1pT3tuXAGbcbs6tS4ywJiWUmrAwZUwz3m/view?usp=sharing",
        "filename": "masv10n.onnx",
        "model_type": "masv10",
        "input_shape": (640, 640),
        "size_mb": 9.4,
        "description": "masv10 Nano NMS-free real-time detector (640x640)",
    },
    "masv10s": {
        "drive_id": "1rJFNY_nVYV-bHz4iu8RDu9jp4FlapBAD",
        "url": "https://drive.google.com/file/d/1rJFNY_nVYV-bHz4iu8RDu9jp4FlapBAD/view?usp=sharing",
        "filename": "masv10s.onnx",
        "model_type": "masv10",
        "input_shape": (640, 640),
        "size_mb": 29.2,
        "description": "masv10 Small NMS-free real-time detector (640x640)",
    },
    "movenet_singlepose_lightning": {
        "drive_id": "1Oi_4k97PT6aANWOFS4T0D8hdEZINwwNu",
        "url": "https://drive.google.com/file/d/1Oi_4k97PT6aANWOFS4T0D8hdEZINwwNu/view?usp=sharing",
        "filename": "movenet_singlepose_lightning.onnx",
        "model_type": "movenet",
        "input_shape": (192, 192),
        "size_mb": 9.4,
        "description": "Ultra-fast MoveNet 17-keypoint body pose estimator (192x192)",
    },
    "movenet_singlepose_thunder": {
        "drive_id": "1YVYN6FKLGoUjPidx94_wFwTrxsgaD2Ci",
        "url": "https://drive.google.com/file/d/1YVYN6FKLGoUjPidx94_wFwTrxsgaD2Ci/view?usp=sharing",
        "filename": "movenet_singlepose_thunder.onnx",
        "model_type": "movenet",
        "input_shape": (256, 256),
        "size_mb": 25.1,
        "description": "High-accuracy MoveNet 17-keypoint body pose estimator (256x256)",
    },
    "palm_detection_mediapipe": {
        "drive_id": "1gVoWk4FLTktSMKPxC2lmxSpjRNZkjb-e",
        "url": "https://drive.google.com/file/d/1gVoWk4FLTktSMKPxC2lmxSpjRNZkjb-e/view?usp=sharing",
        "filename": "palm_detection_mediapipe.onnx",
        "model_type": "palm_detection",
        "input_shape": (192, 192),
        "size_mb": 3.9,
        "description": "MediaPipe palm & hand detector (192x192)",
    },
    "handpose_estimation_mediapipe": {
        "drive_id": "1KfitdBAxRnx0FaVzu87V6HJEfgTYRtXD",
        "url": "https://drive.google.com/file/d/1KfitdBAxRnx0FaVzu87V6HJEfgTYRtXD/view?usp=sharing",
        "filename": "handpose_estimation_mediapipe.onnx",
        "model_type": "handpose",
        "input_shape": (224, 224),
        "size_mb": 4.1,
        "description": "MediaPipe 21 3D hand landmarks & finger movement tracker (224x224)",
    },
    "movenet_multipose_lightning": {
        "drive_id": "1AnKziaR_MttbbkwxXEHY7Q5mB8iT_Yyj",
        "url": "https://drive.google.com/file/d/1AnKziaR_MttbbkwxXEHY7Q5mB8iT_Yyj/view?usp=sharing",
        "filename": "movenet-multipose-lightning.onnx",
        "model_type": "movenet_multi",
        "input_shape": (256, 256),
        "size_mb": 19.0,
        "description": "MoveNet MultiPose real-time multi-person pose estimator up to 6 people (256x256)",
    },
    "rtmpose_m": {
        "drive_id": "1iQP_bzxlKP-7b97r2_LHWwjuMPQCqMEF",
        "url": "https://drive.google.com/file/d/1iQP_bzxlKP-7b97r2_LHWwjuMPQCqMEF/view?usp=sharing",
        "filename": "rtmpose-m_simcc.onnx",
        "model_type": "rtmpose",
        "input_shape": (256, 192),
        "size_mb": 54.3,
        "description": "RTMPose-M high-precision SimCC 17-keypoint body pose estimator (256x192)",
    },
    "rtmo_tiny": {
        "drive_id": "1QbG7RxLRLHb9eZD0R1ONmOpdN98rLjdF",
        "url": "https://drive.google.com/file/d/1QbG7RxLRLHb9eZD0R1ONmOpdN98rLjdF/view?usp=sharing",
        "filename": "RTMO-tiny_xenova.onnx",
        "model_type": "rtmo",
        "input_shape": (416, 416),
        "size_mb": 27.4,
        "description": "RTMO-Tiny 1-stage real-time multi-person pose detector (416x416)",
    },
    "rtmo_small": {
        "drive_id": "1v1lNzQ-gX2Viit_Wjf51HENl9OHfFKl0",
        "url": "https://drive.google.com/file/d/1v1lNzQ-gX2Viit_Wjf51HENl9OHfFKl0/view?usp=sharing",
        "filename": "RTMO-small_xenova.onnx",
        "model_type": "rtmo",
        "input_shape": (640, 640),
        "size_mb": 39.6,
        "description": "RTMO-Small 1-stage high-accuracy multi-person pose detector (640x640)",
    },
    "hand_landmarker": {
        "url": "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/latest/hand_landmarker.task",
        "filename": "hand_landmarker.task",
        "model_type": "hand_landmarker",
        "input_shape": (224, 224),
        "size_mb": 7.5,
        "description": "Google MediaPipe 21 3D hand landmark & finger tracking task bundle",
    },
}

# Aliases for convenience (e.g. converting dashes to underscores or variations)
_MODEL_ALIASES: Dict[str, str] = {
    "nanodet_plus_m_320": "nanodet-plus-m_320",
    "nanodet_320": "nanodet-plus-m_320",
    "nanodet-320": "nanodet-plus-m_320",
    "nanodet_plus_m_416": "nanodet-plus-m_416",
    "nanodet_416": "nanodet-plus-m_416",
    "nanodet-416": "nanodet-plus-m_416",
    "nanodet_plus_m_1.5x_416": "nanodet-plus-m-1.5x_416",
    "nanodet-plus-m-1.5x": "nanodet-plus-m-1.5x_416",
    "nanodet_plus_m_1.5x": "nanodet-plus-m-1.5x_416",
    "masx-nano": "masx_nano",
    "mas_nano": "masx_nano",
    "mas-nano": "masx_nano",
    "masnano": "masx_nano",
    "masx-tiny": "masx_tiny",
    "mas_tiny": "masx_tiny",
    "mas-tiny": "masx_tiny",
    "masx-s": "masx_s",
    "mas_s": "masx_s",
    "mas-s": "masx_s",
    "masx-m": "masx_m",
    "mas_m": "masx_m",
    "mas-m": "masx_m",
    "masv10-nano": "masv10n",
    "masv10_nano": "masv10n",
    "mas10n": "masv10n",
    "masv10-s": "masv10s",
    "masv10_small": "masv10s",
    "mas10s": "masv10s",
    "movenet_lightning": "movenet_singlepose_lightning",
    "movenet-lightning": "movenet_singlepose_lightning",
    "movenet": "movenet_singlepose_lightning",
    "pose": "movenet_singlepose_lightning",
    "pose_lightning": "movenet_singlepose_lightning",
    "movenet_thunder": "movenet_singlepose_thunder",
    "movenet-thunder": "movenet_singlepose_thunder",
    "pose_thunder": "movenet_singlepose_thunder",
    "palm_detector": "palm_detection_mediapipe",
    "palm_detection": "palm_detection_mediapipe",
    "palm": "palm_detection_mediapipe",
    "handpose": "handpose_estimation_mediapipe",
    "hand_landmark": "handpose_estimation_mediapipe",
    "hand": "handpose_estimation_mediapipe",
    "movenet_multipose": "movenet_multipose_lightning",
    "movenet-multipose": "movenet_multipose_lightning",
    "movenet-multipose-lightning": "movenet_multipose_lightning",
    "multipose": "movenet_multipose_lightning",
    "rtmpose": "rtmpose_m",
    "rtmpose-m": "rtmpose_m",
    "rtmpose_m_simcc": "rtmpose_m",
    "rtmpose-m_simcc": "rtmpose_m",
    "rtmo": "rtmo_tiny",
    "rtmo_tiny_xenova": "rtmo_tiny",
    "rtmo-tiny": "rtmo_tiny",
    "rtmo_small_xenova": "rtmo_small",
    "rtmo-small": "rtmo_small",
}


def _extract_drive_id(url_or_id: str) -> str:
    """Extracts the Google Drive file ID from a share URL or raw ID."""
    match = re.search(r"/d/([a-zA-Z0-9_-]+)", url_or_id)
    if match:
        return match.group(1)
    match_id = re.search(r"id=([a-zA-Z0-9_-]+)", url_or_id)
    if match_id:
        return match_id.group(1)
    return url_or_id.strip()


def download_from_google_drive(
    drive_id: str,
    destination: str,
    chunk_size: int = 1024 * 1024,
) -> str:
    """
    Downloads a file from Google Drive using direct chunked streaming.
    Handles large-file confirmation tokens automatically and validates file integrity.
    """
    drive_id = _extract_drive_id(drive_id)
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    temp_destination = destination + ".tmp"

    base_url = "https://drive.google.com/uc?export=download"
    url = f"{base_url}&id={drive_id}"

    # Setup session with cookie handling
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )

    print(f"Downloading model to '{destination}'...")
    try:
        response = opener.open(req)
        content = response.read()

        # Check for virus scan confirmation token for large files
        decoded_html = content.decode("utf-8", errors="ignore")
        confirm_match = re.search(r"confirm=([0-9a-zA-Z_-]+)", decoded_html)
        if "Google Drive - Virus scan warning" in decoded_html or confirm_match:
            confirm_token = confirm_match.group(1) if confirm_match else "t"
            confirm_url = f"{base_url}&confirm={confirm_token}&id={drive_id}"
            req = urllib.request.Request(
                confirm_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            response = opener.open(req)

            with open(temp_destination, "wb") as f:
                downloaded = 0
                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    _ = f.write(chunk)
                    downloaded += len(chunk)
                    _ = sys.stdout.write(f"\r  Downloaded: {downloaded / (1024 * 1024):.2f} MB")
                    sys.stdout.flush()
        else:
            # Direct small file stream
            with open(temp_destination, "wb") as f:
                _ = f.write(content)

        # Validate downloaded file is not an HTML error or empty
        if not os.path.exists(temp_destination) or os.path.getsize(temp_destination) < 1024:
            raise RuntimeError(f"Download failed: file '{temp_destination}' is empty or too small.")

        with open(temp_destination, "rb") as f:
            header = f.read(100).decode("utf-8", errors="ignore").lower()
            if "<html" in header or "<!doctype html" in header:
                raise RuntimeError(
                    f"Download failed: received HTML page instead of model binary from Google Drive (ID: {drive_id}). "
                    + "The file may have exceeded its Google Drive download quota or permissions."
                )

        # Atomic rename into final location
        if os.path.exists(destination):
            os.remove(destination)
        os.rename(temp_destination, destination)
        print(f"\nSuccessfully downloaded and saved model to '{destination}'")
        return os.path.abspath(destination)

    except Exception as e:
        if os.path.exists(temp_destination):
            try:
                os.remove(temp_destination)
            except OSError:
                pass
        raise RuntimeError(f"Failed to download model from Google Drive (ID: {drive_id}): {str(e)}") from e


def resolve_model(
    model_name_or_path: str,
    cache_dir: str = ".models",
) -> Tuple[str, Optional[Tuple[int, int]], str]:
    """
    Resolves a model input to a concrete local file path, default input shape, and model architecture type.

    Resolution Strategy:
    1. If `model_name_or_path` points to an existing file, resolve directly.
    2. Check if name exists in `MODEL_REGISTRY` (or alias); download from Google Drive or URL if not cached.
    3. Raise `ValueError` with list of available models if not found.

    Args:
        model_name_or_path: Registered model name (e.g. 'masx_nano', 'masv8n', 'rtmo_nano', 'palm_detection')
                            or direct path to a .onnx file.
        cache_dir: Directory where downloaded models will be cached (default: '.models').

    Returns:
        Tuple of (absolute_model_path, default_input_shape, model_type).
    """
    # 1. Direct file path
    if os.path.isfile(model_name_or_path):
        key = os.path.splitext(os.path.basename(model_name_or_path))[0].lower()
        if key in MODEL_REGISTRY:
            meta = MODEL_REGISTRY[key]
            return os.path.abspath(model_name_or_path), meta.get("input_shape"), meta.get("model_type", "masx")
        # Infer model type from filename heuristics
        fname = os.path.basename(model_name_or_path).lower()
        if "palm" in fname:
            inferred_type = "palm"
            default_shape = (192, 192)
        elif "masv8_pose" in fname or "masv8n-pose" in fname or "masv8s-pose" in fname:
            inferred_type = "masv8_pose"
            default_shape = (640, 640)
        elif "rtmo" in fname:
            inferred_type = "rtmo"
            default_shape = (640, 640)
        elif "mas" in fname and ("pose" in fname or "kpt" in fname):
            inferred_type = "masv8_pose"
            default_shape = (640, 640)
        elif "masv8" in fname or "masv9" in fname or "masv10" in fname or "masv11" in fname:
            inferred_type = "masv8"
            default_shape = (640, 640)
        else:
            inferred_type = "masx"
            default_shape = (416, 416)
        return os.path.abspath(model_name_or_path), default_shape, inferred_type

    # 2. Lookup in registry (or aliases)
    key = model_name_or_path.strip().lower()
    canonical_key = _MODEL_ALIASES.get(key, key)

    if canonical_key in MODEL_REGISTRY:
        meta = MODEL_REGISTRY[canonical_key]
        filename = meta["filename"]
        target_path = os.path.join(cache_dir, filename)

        # Check if already cached in .models/
        if not (os.path.exists(target_path) and os.path.getsize(target_path) > 1024):
            drive_id = meta.get("drive_id")
            if drive_id:
                _ = download_from_google_drive(drive_id, target_path)
            elif meta.get("url"):
                os.makedirs(cache_dir, exist_ok=True)
                print(f"Downloading model to '{target_path}'...")
                _ = urllib.request.urlretrieve(meta["url"], target_path)
                print("Download complete!")

        return os.path.abspath(target_path), meta.get("input_shape"), meta.get("model_type", "masx")

    # 3. Model not found
    available = list(MODEL_REGISTRY.keys())
    raise ValueError(
        f"Model '{model_name_or_path}' not found as a local file or in MODEL_REGISTRY.\n"
        + f"Available registered models: {available}\n"
        + "Or provide a valid local file path to your custom .onnx model."
    )


def list_models() -> List[str]:
    """Returns a list of all model names in the registry."""
    return list(MODEL_REGISTRY.keys())


def get_model_info(name: str) -> Dict[str, Any]:
    """Returns the metadata dictionary for a registered model."""
    canonical_key = _MODEL_ALIASES.get(name, name)
    if canonical_key not in MODEL_REGISTRY:
        raise KeyError(f"Model '{name}' not found. Available: {list_models()}")
    return MODEL_REGISTRY[canonical_key]
