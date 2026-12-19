from __future__ import annotations

from typing import Tuple, List, Optional, Dict, Union
import cv2
import numpy as np

from mas_ods.core.structures import DetectionResult, BoundingBox, TrackedObject

CLASS_PALETTE: Dict[str, Tuple[int, int, int]] = {
    "person": (0, 255, 255),      # Yellow (Minimal)
    "palm": (0, 255, 255),        # Yellow (Minimal)
    "hand": (0, 255, 127),        # Emerald Green
    "left_hand": (0, 255, 255),   # Yellow
    "right_hand": (0, 255, 0),    # Green
    "car": (255, 140, 0),         # Deep Sky Blue
    "motorcycle": (0, 255, 255),  # Yellow
    "bus": (255, 0, 128),         # Purple/Pink
    "truck": (0, 140, 255),       # Orange
    "bicycle": (0, 255, 128),     # Spring Green
    "dog": (0, 165, 255),         # Orange-Red
    "cat": (255, 105, 180),       # Pink
    "bird": (255, 255, 0),        # Cyan
    "horse": (139, 69, 19),       # Brown / Bronze
    "sheep": (205, 235, 255),     # Soft Beige
    "cow": (50, 205, 50),         # Lime
    "elephant": (169, 169, 169),   # Slate
    "bear": (19, 69, 139),        # Saddle Brown
    "zebra": (220, 220, 220),     # White/Grey
    "giraffe": (0, 215, 255),     # Gold
}


def get_class_color(label: str, fallback_color: Tuple[int, int, int] = (0, 255, 255)) -> Tuple[int, int, int]:
    """Returns a deterministic BGR color for any class name."""
    lbl_key = label.strip().lower()
    if lbl_key in CLASS_PALETTE:
        return CLASS_PALETTE[lbl_key]
    
    # Deterministic pseudo-random hue from label string hash
    h = int(abs(hash(lbl_key)) % 180)
    # Generate BGR using OpenCV HSV conversion on 1x1 image
    hsv_mat = np.array([[[h, 220, 240]]], dtype=np.uint8)
    bgr_mat = cv2.cvtColor(hsv_mat, cv2.COLOR_HSV2BGR)
    b, g, r = bgr_mat[0, 0]
    return (int(b), int(g), int(r))


def draw_top_banner(
    image: np.ndarray,
    left_items: Union[str, List[str]],
    brand_text: str = "XNow",
    banner_height: Optional[int] = None,
    right_text: Optional[str] = None,
) -> np.ndarray:
    """
    Renders a sleek top black strip HUD across the full width of the frame
    without modifying the frame dimensions/resolution.

    - Left side: Diagnostic stats, detections breakdown, FPS.
    - Exact center: High-visibility 'XNow' branding text.
    - Right side: Camera view / angle label (e.g. 'Right camera').
    """
    canvas = image
    h, w = canvas.shape[:2]

    # Responsive banner height proportional to frame height (e.g. 34px-64px)
    bar_h = banner_height if banner_height is not None else max(32, min(70, int(round(h * 0.045))))

    # 1. Solid black banner across top
    cv2.rectangle(canvas, (0, 0), (w, bar_h), (0, 0, 0), -1)

    # 2. Subtle bottom border
    cv2.line(canvas, (0, bar_h), (w, bar_h), (45, 45, 45), 1, cv2.LINE_AA)

    # 3. Center Branding 'XNow'
    if brand_text:
        brand_font = cv2.FONT_HERSHEY_DUPLEX
        brand_scale = max(0.50, min(1.2, bar_h / 60.0))
        (bw, bh), _ = cv2.getTextSize(brand_text, brand_font, brand_scale, 1)
        bx = max(0, (w - bw) // 2)
        by = max(bh, (bar_h + bh) // 2 - 1)
        cv2.putText(canvas, brand_text, (bx, by), brand_font, brand_scale, (255, 255, 255), 1, cv2.LINE_AA)

    # 4. Left Telemetry & Diagnostics
    if left_items:
        if isinstance(left_items, list):
            left_str = " | ".join([str(item) for item in left_items if item])
        else:
            left_str = str(left_items)

        if left_str:
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = max(0.38, min(0.9, bar_h / 82.0))
            (lw, lh), _ = cv2.getTextSize(left_str, font, font_scale, 1)
            lx = 14
            ly = max(lh, (bar_h + lh) // 2 - 1)
            cv2.putText(canvas, left_str, (lx, ly), font, font_scale, (220, 220, 220), 1, cv2.LINE_AA)

    # 5. Right-aligned View / Camera Name (e.g. "Right camera")
    if right_text:
        r_font = cv2.FONT_HERSHEY_SIMPLEX
        r_scale = max(0.38, min(0.9, bar_h / 82.0))
        (rw, rh), _ = cv2.getTextSize(str(right_text), r_font, r_scale, 1)
        rx = max(0, w - rw - 14)
        ry = max(rh, (bar_h + rh) // 2 - 1)
        cv2.putText(canvas, str(right_text), (rx, ry), r_font, r_scale, (220, 220, 220), 1, cv2.LINE_AA)

    return canvas


class Visualizer:
    """
    Renders detection results, bounding boxes, tracked object trajectories,
    labels, and performance HUD overlays.
    """

    def __init__(
        self,
        box_color: Tuple[int, int, int] = (0, 255, 255),
        text_color: Tuple[int, int, int] = (0, 0, 0),
        bg_color: Tuple[int, int, int] = (0, 255, 255),
        thickness: Optional[int] = None,
        font_scale: Optional[float] = None,
        view_name: Optional[str] = None,
    ):
        from mas_ods.core.config import get_env_config
        env = get_env_config()
        self.box_color = box_color
        self.text_color = text_color
        self.bg_color = bg_color
        self.thickness = thickness if thickness is not None else env.box_thickness
        self.font_scale = font_scale if font_scale is not None else env.font_scale
        self.view_name = view_name if view_name is not None else env.view

    def draw_box(
        self,
        image: np.ndarray,
        box: BoundingBox,
        show_score: bool = True,
        show_label: bool = True,
        custom_color: Optional[Tuple[int, int, int]] = None,
    ) -> np.ndarray:
        """Draws a single bounding box on the image."""
        x1, y1, x2, y2 = int(box.x1), int(box.y1), int(box.x2), int(box.y2)

        # Select color based on label if in CLASS_PALETTE or dynamically generated
        color = custom_color or get_class_color(box.label, self.box_color)

        # Draw rectangle (Minimal 1px)
        cv2.rectangle(image, (x1, y1), (x2, y2), color, self.thickness, lineType=cv2.LINE_AA)

        # Build label text
        parts = []
        if show_label:
            parts.append(box.label)
        if show_score:
            parts.append(f"{box.score:.2f}")
        label_text = " ".join(parts)

        if label_text:
            font = cv2.FONT_HERSHEY_SIMPLEX
            (text_w, text_h), baseline = cv2.getTextSize(label_text, font, self.font_scale, 1)

            # Draw background badge for text
            label_y = max(y1, text_h + 4)
            cv2.rectangle(
                image,
                (x1, label_y - text_h - 3),
                (x1 + text_w + 4, label_y + baseline - 1),
                color,
                -1,
            )
            cv2.putText(
                image,
                label_text,
                (x1 + 2, label_y - 1),
                font,
                self.font_scale,
                self.text_color,
                1,
                cv2.LINE_AA,
            )

        return image

    def draw(
        self,
        image: np.ndarray,
        result: DetectionResult,
        show_fps: bool = True,
        show_count: bool = True,
        custom_color: Optional[Tuple[int, int, int]] = None,
        brand_text: str = "XNow",
        view_name: Optional[str] = None,
    ) -> np.ndarray:
        """Draws all bounding boxes and top diagnostic HUD banner with center branding on a copy of the image."""
        canvas = image.copy()

        for box in result.boxes:
            self.draw_box(canvas, box, custom_color=custom_color)

        # Top Diagnostic HUD items (Left side)
        hud_items: List[str] = []
        if show_count:
            if result.class_counts and len(result.class_counts) > 1:
                breakdown = " | ".join([f"{k.capitalize()}: {v}" for k, v in result.class_counts.items()])
                hud_items.append(breakdown)
            else:
                lbl = result.boxes[0].label.capitalize() if result.boxes else "Objects"
                hud_items.append(f"{lbl}s: {result.count}")

        if show_fps and result.fps > 0:
            hud_items.append(f"FPS: {result.fps:.1f} ({result.total_time_ms:.1f}ms)")

        eff_view = view_name if view_name is not None else self.view_name
        draw_top_banner(canvas, hud_items, brand_text=brand_text, right_text=eff_view)
        return canvas

    def draw_detections(
        self,
        image: np.ndarray,
        result: DetectionResult,
        color: Optional[Tuple[int, int, int]] = None,
        show_labels: bool = True,
        show_fps: bool = True,
        view_name: Optional[str] = None,
    ) -> np.ndarray:
        return self.draw(image, result, show_fps=show_fps, show_count=show_labels, custom_color=color, view_name=view_name)

    def draw_tracks(
        self,
        image: np.ndarray,
        tracks: List[TrackedObject],
        draw_trails: bool = True,
    ) -> np.ndarray:
        """Visualizes tracked objects with track IDs and historical movement trails."""
        canvas = image.copy()

        for track in tracks:
            box = track.bbox
            color = CLASS_PALETTE.get(track.label.lower(), (0, 255, 255))
            x1, y1, x2, y2 = int(box.x1), int(box.y1), int(box.x2), int(box.y2)

            cv2.rectangle(canvas, (x1, y1), (x2, y2), color, self.thickness, lineType=cv2.LINE_AA)

            label_text = f"ID #{track.track_id} {track.label}"
            font = cv2.FONT_HERSHEY_SIMPLEX
            (text_w, text_h), baseline = cv2.getTextSize(label_text, font, self.font_scale, 1)
            label_y = max(y1, text_h + 4)
            cv2.rectangle(
                canvas,
                (x1, label_y - text_h - 3),
                (x1 + text_w + 4, label_y + baseline - 1),
                color,
                -1,
            )
            cv2.putText(
                canvas,
                label_text,
                (x1 + 2, label_y - 1),
                font,
                self.font_scale,
                self.text_color,
                1,
                cv2.LINE_AA,
            )

            # Draw motion trail
            if draw_trails and len(track.history) > 1:
                pts = np.array([[int(p[0]), int(p[1])] for p in track.history], np.int32).reshape((-1, 1, 2))
                cv2.polylines(canvas, [pts], isClosed=False, color=color, thickness=1, lineType=cv2.LINE_AA)

        return canvas
