from __future__ import annotations

import os
import sys
import logging
from typing import List, Dict, Any
import onnxruntime as ort

logger = logging.getLogger(__name__)


def setup_cuda_dll_paths() -> None:
    """
    Automatically discovers and registers all NVIDIA CUDA and TensorRT pip package
    DLL directories into the Windows DLL search path and PATH environment variable.
    """
    if sys.platform != "win32":
        return

    import site
    site_dirs = list(site.getsitepackages())
    if hasattr(site, "getusersitepackages"):
        user_site = site.getusersitepackages()
        if isinstance(user_site, str):
            site_dirs.append(user_site)

    candidate_roots = set(site_dirs + sys.path)
    for root in candidate_roots:
        if not root or not os.path.isdir(root):
            continue

        # 1. Discover nvidia/* packages (cudnn, cublas, etc.)
        nvidia_base = os.path.join(root, "nvidia")
        if os.path.isdir(nvidia_base):
            try:
                for sub in os.listdir(nvidia_base):
                    sub_path = os.path.join(nvidia_base, sub)
                    if os.path.isdir(sub_path):
                        for folder in ["bin", "lib", ""]:
                            target = os.path.join(sub_path, folder) if folder else sub_path
                            if os.path.isdir(target):
                                try:
                                    _ = os.add_dll_directory(target)
                                except (AttributeError, OSError):
                                    pass
                                current_path = os.environ.get("PATH", "")
                                if target not in current_path:
                                    os.environ["PATH"] = target + os.pathsep + current_path
            except OSError:
                pass

        # 2. Discover tensorrt / tensorrt_libs / tensorrt_cu12_libs packages
        try:
            for item in os.listdir(root):
                if item.startswith("tensorrt"):
                    trt_pkg_path = os.path.join(root, item)
                    if os.path.isdir(trt_pkg_path):
                        for folder in ["", "lib", "bin"]:
                            target = os.path.join(trt_pkg_path, folder) if folder else trt_pkg_path
                            if os.path.isdir(target):
                                try:
                                    _ = os.add_dll_directory(target)
                                except (AttributeError, OSError):
                                    pass
                                current_path = os.environ.get("PATH", "")
                                if target not in current_path:
                                    os.environ["PATH"] = target + os.pathsep + current_path
        except OSError:
            pass


# Execute DLL setup upon module load for Windows
setup_cuda_dll_paths()


def get_available_providers() -> List[str]:
    """Returns list of all execution providers registered in ONNX Runtime."""
    return ort.get_available_providers()


def is_cuda_available() -> bool:
    """Checks if CUDAExecutionProvider is available."""
    return "CUDAExecutionProvider" in ort.get_available_providers()


def is_directml_available() -> bool:
    """Checks if DmlExecutionProvider is available (Windows DirectML)."""
    return "DmlExecutionProvider" in ort.get_available_providers()


def is_tensorrt_available() -> bool:
    """Checks if TensorrtExecutionProvider is available."""
    return "TensorrtExecutionProvider" in ort.get_available_providers()


def is_gpu_available() -> bool:
    """Checks if any GPU acceleration provider is available."""
    return is_cuda_available() or is_directml_available() or is_tensorrt_available()


def get_hardware_info() -> Dict[str, Any]:
    """Returns diagnostic dictionary about system inference capabilities."""
    return {
        "onnxruntime_version": ort.__version__,
        "available_providers": get_available_providers(),
        "gpu_available": is_gpu_available(),
        "cuda_available": is_cuda_available(),
        "directml_available": is_directml_available(),
        "tensorrt_available": is_tensorrt_available(),
    }
