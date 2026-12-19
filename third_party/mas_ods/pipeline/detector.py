from __future__ import annotations

import os
import time
from typing import Union, List, Tuple, Optional
import numpy as np
from PIL import Image

from mas_ods.core.structures import DetectionResult
from mas_ods.core.config import DetectorConfig
from mas_ods.engine.session import ONNXEngine
from mas_ods.processing.preprocessor import Preprocessor
from mas_ods.processing.postprocessor import Postprocessor
from mas_ods.processing.visualizer import Visualizer
from mas_ods.models.hub import resolve_model


class PersonDetector:
    """
    High-level, ultra-lightweight single-class Person Detection pipeline.
    Runs exclusively on ONNX with CPU/GPU acceleration and auto-download from Model Registry.
    """

    def __init__(
        self,
        model: str = "masx_nano",
        model_path: Optional[str] = None,
        device: str = "auto",
        device_id: int = 0,
        confidence_threshold: float = 0.40,
        iou_threshold: float = 0.45,
        input_shape: Optional[Tuple[int, int]] = None,
        cache_dir: str = ".models",
        num_threads: int = 4,
        mean: Optional[List[float]] = None,
        std: Optional[List[float]] = None,
        target_class_id: int = 0,
        label: str = "person",
    ):
        # Support both model="masx_nano" and model_path="masx_nano"
        target_model = model_path or model
        resolved_path, default_shape, model_type = resolve_model(target_model, cache_dir=cache_dir)

        self.engine = ONNXEngine(
            model_path=resolved_path,
            device=device,
            device_id=device_id,
            num_threads=num_threads,
        )

        # Use default shape from registry, or detect directly from ONNX graph, or fallback to (416, 416)
        resolved_shape = input_shape or default_shape or self.engine.detected_input_shape or (416, 416)

        self.config = DetectorConfig(
            model_path=resolved_path,
            device=device,
            device_id=device_id,
            confidence_threshold=confidence_threshold,
            iou_threshold=iou_threshold,
            input_shape=resolved_shape,
            num_threads=num_threads,
            normalize_mean=list(mean) if mean is not None else [0.485, 0.456, 0.406],
            normalize_std=list(std) if std is not None else [0.229, 0.224, 0.225],
            target_class_ids=[target_class_id],
        )

        self.preprocessor = Preprocessor(
            target_shape=resolved_shape,
            model_type=model_type,
            mean=mean,
            std=std,
            swap_rb=False,
        )

        self.postprocessor = Postprocessor(
            confidence_threshold=confidence_threshold,
            iou_threshold=iou_threshold,
            target_class_id=target_class_id,
            label=label,
            model_type=model_type,
        )

        self.visualizer = Visualizer()
        self.model_name = os.path.basename(resolved_path)
        self.model_type = model_type

        # Warmup session
        self.engine.warmup(iterations=2)

    @property
    def active_provider(self) -> str:
        """Returns the active ONNX execution provider (e.g. CPUExecutionProvider, CUDAExecutionProvider)."""
        return self.engine.active_provider

    def predict(
        self,
        image_input: Union[str, np.ndarray, Image.Image],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> DetectionResult:
        """
        Runs full detection pipeline on a single image.
        
        Args:
            image_input: Path to image file, BGR numpy array, or PIL Image.
            confidence_threshold: Optional override for confidence threshold.
            iou_threshold: Optional override for NMS IoU threshold.
            
        Returns:
            DetectionResult: Detected bounding boxes and performance timings.
        """
        t0 = time.perf_counter()

        # 1. Pre-process
        tensor, _, scale, (pad_x, pad_y), orig_shape = self.preprocessor.process(image_input)
        t1 = time.perf_counter()

        # 2. Inference
        raw_outputs = self.engine.run(tensor)
        t2 = time.perf_counter()

        # 3. Post-process (Model-Aware Grid Decode + Single-Class NMS)
        boxes = self.postprocessor.process(
            raw_outputs=raw_outputs,
            scale=scale,
            pad=(pad_x, pad_y),
            orig_shape=orig_shape,
            input_shape=self.config.input_shape,
            confidence_threshold=confidence_threshold,
            iou_threshold=iou_threshold,
        )
        t3 = time.perf_counter()

        preprocess_ms = (t1 - t0) * 1000.0
        inference_ms = (t2 - t1) * 1000.0
        postprocess_ms = (t3 - t2) * 1000.0
        total_ms = (t3 - t0) * 1000.0

        return DetectionResult(
            boxes=boxes,
            inference_time_ms=inference_ms,
            preprocess_time_ms=preprocess_ms,
            postprocess_time_ms=postprocess_ms,
            total_time_ms=total_ms,
            image_shape=orig_shape,
            model_name=self.model_name,
        )

    def predict_batch(
        self,
        image_inputs: List[Union[str, np.ndarray, Image.Image]],
    ) -> List[DetectionResult]:
        """Runs inference sequentially across a list of images."""
        return [self.predict(img) for img in image_inputs]

    def render(
        self,
        image: Union[str, np.ndarray, Image.Image],
        result: DetectionResult,
        show_fps: bool = True,
        show_count: bool = True,
        view_name: Optional[str] = None,
    ) -> np.ndarray:
        """Renders bounding boxes and HUD on the image."""
        img_bgr = self.preprocessor.load_image(image)
        return self.visualizer.draw(img_bgr, result, show_fps=show_fps, show_count=show_count, view_name=view_name)
