from __future__ import annotations

import os
import logging
from typing import Any
import numpy as np
import onnxruntime as ort

from mas_ods.core.structures import DeviceType
from mas_ods.engine.hardware import (
    is_cuda_available,
    is_directml_available,
    is_tensorrt_available,
    setup_cuda_dll_paths,
)

logger = logging.getLogger(__name__)


class ONNXEngine:
    """
    High-performance ONNX Runtime Session wrapper with hardware acceleration toggle
    and automatic CPU fallback.
    """

    def __init__(
        self,
        model_path: str,
        device: str = "auto",
        device_id: int = 0,
        num_threads: int = 4,
        intra_op_num_threads: int = 0,
    ):
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"Model file not found: {model_path}")

        self.model_path: str = model_path
        self.device_type: DeviceType = DeviceType.from_str(device)
        self.device_id: int = device_id
        self.num_threads: int = intra_op_num_threads if intra_op_num_threads > 0 else num_threads

        self.session: ort.InferenceSession
        self.active_provider: str
        self.session, self.active_provider = self._create_session()
        self.input_names: list[str] = [str(inp.name) for inp in self.session.get_inputs()]
        self.input_shapes: list[list[Any]] = [list(inp.shape) for inp in self.session.get_inputs()]
        self.output_names: list[str] = [str(out.name) for out in self.session.get_outputs()]
        self.output_shapes: list[list[Any]] = [list(out.shape) for out in self.session.get_outputs()]

    @property
    def detected_input_shape(self) -> tuple[int, int] | None:
        """Returns (H, W) if the ONNX graph defines fixed static input spatial dimensions."""
        if not self.input_shapes:
            return None
        shape = self.input_shapes[0]
        if len(shape) == 4 and isinstance(shape[2], int) and isinstance(shape[3], int):
            if shape[2] > 0 and shape[3] > 0:
                return (int(shape[2]), int(shape[3]))
        return None

    def _get_providers_and_options(self) -> tuple[list[str], list[dict[str, Any]]]:
        providers: list[str] = []
        provider_options: list[dict[str, Any]] = []

        if self.device_type == DeviceType.TENSORRT:
            trt_cache_dir = os.path.join(".models", "trt_cache")
            try:
                os.makedirs(trt_cache_dir, exist_ok=True)
            except OSError:
                pass

            if is_tensorrt_available():
                providers.append("TensorrtExecutionProvider")
                provider_options.append({
                    "device_id": self.device_id,
                    "trt_fp16_enable": True,
                    "trt_engine_cache_enable": True,
                    "trt_engine_cache_path": trt_cache_dir,
                    "trt_max_workspace_size": 2147483648,
                })
            else:
                logger.warning("TensorRT requested but TensorrtExecutionProvider not found. Falling back to CUDA / CPU.")

            # Append CUDA as secondary GPU fallback for TensorRT
            if is_cuda_available():
                providers.append("CUDAExecutionProvider")
                provider_options.append({
                    "device_id": self.device_id,
                    "arena_extend_strategy": "kNextPowerOfTwo",
                    "cudnn_conv_algo_search": "EXHAUSTIVE",
                    "do_copy_in_default_stream": True,
                })

        elif self.device_type in (DeviceType.CUDA, DeviceType.GPU, DeviceType.AUTO):
            if is_cuda_available():
                providers.append("CUDAExecutionProvider")
                provider_options.append({
                    "device_id": self.device_id,
                    "arena_extend_strategy": "kNextPowerOfTwo",
                    "cudnn_conv_algo_search": "EXHAUSTIVE",
                    "do_copy_in_default_stream": True,
                })
            elif is_directml_available():
                providers.append("DmlExecutionProvider")
                provider_options.append({"device_id": self.device_id})
            elif self.device_type != DeviceType.AUTO:
                logger.warning("GPU device requested but no GPU provider found. Falling back to CPU.")

        elif self.device_type == DeviceType.DIRECTML:
            if is_directml_available():
                providers.append("DmlExecutionProvider")
                provider_options.append({"device_id": self.device_id})
            else:
                logger.warning("DirectML requested but not available. Falling back to CPU.")

        # Always include CPUExecutionProvider as final fallback / default
        providers.append("CPUExecutionProvider")
        provider_options.append({
            "arena_extend_strategy": "kNextPowerOfTwo",
        })

        return providers, provider_options

    def _create_session(self) -> tuple[ort.InferenceSession, str]:
        setup_cuda_dll_paths()
        sess_options = ort.SessionOptions()
        sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess_options.intra_op_num_threads = self.num_threads
        sess_options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        sess_options.log_severity_level = 3  # 0:Verbose, 1:Info, 2:Warning, 3:Error, 4:Fatal

        providers, provider_options = self._get_providers_and_options()

        try:
            session = ort.InferenceSession(
                self.model_path,
                sess_options=sess_options,
                providers=providers,
                provider_options=provider_options,
            )
            active_provider = session.get_providers()[0]
            logger.info(f"Loaded ONNX model '{os.path.basename(self.model_path)}' using provider: {active_provider}")
            return session, active_provider
        except Exception as e:
            logger.warning(f"Failed to initialize with providers {providers} ({e}). Falling back to pure CPU.")
            session = ort.InferenceSession(
                self.model_path,
                sess_options=sess_options,
                providers=["CPUExecutionProvider"],
            )
            return session, "CPUExecutionProvider"

    def run(self, input_data: dict[str, np.ndarray] | np.ndarray) -> list[np.ndarray]:
        """Runs inference on input tensor(s)."""
        if isinstance(input_data, np.ndarray):
            feed_dict = {self.input_names[0]: input_data}
        else:
            feed_dict = input_data
        raw_outputs = self.session.run(None, feed_dict)
        return [np.asarray(out) for out in raw_outputs]

    def warmup(self, iterations: int = 3) -> None:
        """Warms up the execution engine to avoid cold-start latency."""
        feed_dict = {}
        for inp in self.session.get_inputs():
            s = [1 if (x is None or isinstance(x, str) or x < 0) else x for x in inp.shape]
            dtype = np.float32 if "float" in inp.type else (np.int64 if "int64" in inp.type else np.int32)
            feed_dict[inp.name] = np.zeros(s, dtype=dtype)

        for _ in range(iterations):
            _ = self.session.run(self.output_names, feed_dict)


EngineSession = ONNXEngine
