from __future__ import annotations

from typing import Tuple, List, Union, Optional
import cv2
import numpy as np
from PIL import Image


class Preprocessor:
    """
    High-performance image pre-processing with aspect-ratio preserving letterboxing
    and model-specific normalization (masX BGR float32, NanoDet, ImageNet).
    """

    def __init__(
        self,
        target_shape: Tuple[int, int] = (416, 416),  # (H, W)
        model_type: str = "masx",                   # "masx", "nanodet", "generic"
        mean: Optional[List[float]] = None,
        std: Optional[List[float]] = None,
        swap_rb: bool = False,
    ):
        self.target_shape = target_shape
        self.model_type = model_type.lower()
        self.swap_rb = swap_rb

        if self.model_type == "nanodet":
            # NanoDet official BGR normalization
            default_mean = [103.53, 116.28, 123.675]
            default_std = [57.375, 57.12, 58.395]
        else:
            default_mean = [0.485, 0.456, 0.406]
            default_std = [0.229, 0.224, 0.225]

        m = mean if mean is not None else default_mean
        s = std if std is not None else default_std
        self.mean = np.array(m, dtype=np.float32).reshape(1, 1, 3)
        self.std = np.array(s, dtype=np.float32).reshape(1, 1, 3)

    @staticmethod
    def load_image(image_input: Union[str, np.ndarray, Image.Image]) -> np.ndarray:
        """Loads and standardizes input to BGR numpy array (H, W, 3)."""
        if isinstance(image_input, str):
            img = cv2.imread(image_input)
            if img is None:
                try:
                    pil_img = Image.open(image_input).convert("RGB")
                    rgb = np.array(pil_img)
                    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                except Exception:
                    raise ValueError(f"Could not read image from path: {image_input}")
            return img
        elif isinstance(image_input, Image.Image):
            rgb = np.array(image_input)
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        elif isinstance(image_input, np.ndarray):
            if image_input.ndim == 2:
                return cv2.cvtColor(image_input, cv2.COLOR_GRAY2BGR)
            elif image_input.shape[2] == 4:
                return cv2.cvtColor(image_input, cv2.COLOR_BGRA2BGR)
            return image_input.copy()
        else:
            raise TypeError(f"Unsupported image input type: {type(image_input)}")

    def letterbox(
        self,
        img: np.ndarray,
        color: Tuple[int, int, int] = (114, 114, 114),
    ) -> Tuple[np.ndarray, float, Tuple[float, float]]:
        """
        Resizes image with aspect ratio preservation and padding.
        Returns: (padded_image, scale_factor, (pad_left, pad_top))
        """
        h_orig, w_orig = img.shape[:2]
        target_h, target_w = self.target_shape

        scale = min(target_w / w_orig, target_h / h_orig)
        new_w = int(round(w_orig * scale))
        new_h = int(round(h_orig * scale))

        if (new_w, new_h) != (w_orig, h_orig):
            resized = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        else:
            resized = img

        pad_w = target_w - new_w
        pad_h = target_h - new_h

        pad_left = pad_w // 2
        pad_right = pad_w - pad_left
        pad_top = pad_h // 2
        pad_bottom = pad_h - pad_top

        padded = cv2.copyMakeBorder(
            resized,
            pad_top,
            pad_bottom,
            pad_left,
            pad_right,
            cv2.BORDER_CONSTANT,
            value=color,
        )

        return padded, scale, (float(pad_left), float(pad_top))

    def process(
        self,
        image_input: Union[str, np.ndarray, Image.Image],
    ) -> Tuple[np.ndarray, np.ndarray, float, Tuple[float, float], Tuple[int, int]]:
        """
        Full model-aware pre-processing pipeline.
        Returns:
            - tensor: np.ndarray shape (1, 3, target_h, target_w), float32
            - original_bgr: original BGR frame
            - scale: scale ratio
            - (pad_x, pad_y): padding offsets
            - (orig_h, orig_w): original image dimensions
        """
        orig_bgr = self.load_image(image_input)
        orig_h, orig_w = orig_bgr.shape[:2]

        padded, scale, (pad_x, pad_y) = self.letterbox(orig_bgr)

        # 1. masX: Raw BGR float32 in range [0, 255]
        if "masx" in self.model_type:
            processed = padded.astype(np.float32)

        # 2. masv10 / masv8: RGB float32 in range [0, 1] without mean/std subtraction
        elif "masv10" in self.model_type or "mas10" in self.model_type or "masv8" in self.model_type:
            rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
            processed = rgb.astype(np.float32) / 255.0

        # 3. NanoDet: BGR with NanoDet mean/std
        elif "nanodet" in self.model_type:
            processed = (padded.astype(np.float32) - self.mean) / self.std

        # 4. Generic ImageNet RGB [0, 1] normalized
        else:
            if self.swap_rb:
                rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
            else:
                rgb = padded
            processed = (rgb.astype(np.float32) / 255.0 - self.mean) / self.std

        # Transpose from (H, W, C) to (C, H, W) and add batch dim -> (1, C, H, W)
        tensor = np.transpose(processed, (2, 0, 1))
        tensor = np.expand_dims(tensor, axis=0).astype(np.float32)

        return np.ascontiguousarray(tensor), orig_bgr, scale, (pad_x, pad_y), (orig_h, orig_w)
