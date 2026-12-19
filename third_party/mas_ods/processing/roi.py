from __future__ import annotations

import json
import logging
from typing import List, Tuple, Optional, Union, Any
import cv2
import numpy as np

from mas_ods.core.structures import DetectionResult, BoundingBox

logger = logging.getLogger(__name__)


class PolygonROI:
    """
    Region of Interest (ROI) defined by an arbitrary 2D polygon.
    Filters bounding boxes, poses, and hand landmarks that fall outside the designated zone.
    """

    def __init__(self, points: Union[List[Tuple[int, int]], List[List[int]], np.ndarray, str]):
        self.points: List[Tuple[int, int]] = self._parse_points(points)
        if len(self.points) < 3:
            raise ValueError(f"Polygon ROI requires at least 3 vertices, got {len(self.points)}")
        self.contour: np.ndarray = np.array(self.points, dtype=np.int32).reshape((-1, 1, 2))

    @staticmethod
    def _parse_points(
        points: Union[List[Tuple[int, int]], List[List[int]], np.ndarray, str]
    ) -> List[Tuple[int, int]]:
        """Parses various coordinate formats into a list of (x, y) integer tuples."""
        if isinstance(points, np.ndarray):
            pts = points.reshape((-1, 2)).tolist()
            return [(int(p[0]), int(p[1])) for p in pts]

        if isinstance(points, list):
            return [(int(p[0]), int(p[1])) for p in points]

        if isinstance(points, str):
            s = points.strip()
            # Try JSON format: [[x1, y1], [x2, y2], ...]
            if s.startswith("[") and s.endswith("]"):
                try:
                    parsed = json.loads(s)
                    return [(int(p[0]), int(p[1])) for p in parsed]
                except Exception:
                    pass

            # Comma-separated or space-separated numbers: "x1,y1, x2,y2, x3,y3" or "x1 y1 x2 y2"
            raw_nums = [
                int(float(token.strip()))
                for token in s.replace(";", ",").replace(" ", ",").split(",")
                if token.strip()
            ]
            if len(raw_nums) % 2 != 0:
                raise ValueError(f"Invalid coordinate string: expected even number of coordinates, got {len(raw_nums)}")
            return [(raw_nums[i], raw_nums[i + 1]) for i in range(0, len(raw_nums), 2)]

        raise TypeError(f"Unsupported points type for PolygonROI: {type(points)}")

    def contains_point(self, x: float, y: float) -> bool:
        """Returns True if the 2D point (x, y) is inside or on the boundary of the polygon."""
        dist = cv2.pointPolygonTest(self.contour, (float(x), float(y)), measureDist=False)
        return dist >= 0

    def filter_boxes(self, boxes: List[BoundingBox]) -> List[BoundingBox]:
        """Filters a list of BoundingBoxes, keeping only those whose center point lies inside the polygon."""
        filtered = []
        for box in boxes:
            cx = (box.x1 + box.x2) / 2.0
            cy = (box.y1 + box.y2) / 2.0
            if self.contains_point(cx, cy):
                filtered.append(box)
        return filtered

    def filter_detection_result(self, result: DetectionResult) -> DetectionResult:
        """Filters detections in a DetectionResult to only those inside the ROI."""
        in_boxes = self.filter_boxes(result.boxes)
        # Recalculate class counts
        counts: dict[str, int] = {}
        for b in in_boxes:
            counts[b.label] = counts.get(b.label, 0) + 1

        return DetectionResult(
            boxes=in_boxes,
            inference_time_ms=result.inference_time_ms,
            preprocess_time_ms=result.preprocess_time_ms,
            postprocess_time_ms=result.postprocess_time_ms,
            total_time_ms=result.total_time_ms,
            image_shape=result.image_shape,
            model_name=result.model_name,
        )

    def filter_pose_result(self, result: Any) -> Any:
        """Filters poses in a MultiPoseResult to only those whose center lies inside the ROI."""
        from mas_ods.core.structures import MultiPoseResult
        if not isinstance(result, MultiPoseResult):
            return result

        filtered_poses = []
        for pose in result.poses:
            if pose.bbox is not None:
                cx = (pose.bbox.x1 + pose.bbox.x2) / 2.0
                cy = (pose.bbox.y1 + pose.bbox.y2) / 2.0
            elif pose.keypoints:
                valid_kps = [kp for kp in pose.keypoints if kp.score > 0.1]
                if valid_kps:
                    cx = sum(kp.x for kp in valid_kps) / len(valid_kps)
                    cy = sum(kp.y for kp in valid_kps) / len(valid_kps)
                else:
                    continue
            else:
                continue

            if self.contains_point(cx, cy):
                filtered_poses.append(pose)

        return MultiPoseResult(
            poses=filtered_poses,
            inference_time_ms=result.inference_time_ms,
            preprocess_time_ms=result.preprocess_time_ms,
            total_time_ms=result.total_time_ms,
            image_shape=result.image_shape,
            model_name=result.model_name,
        )

    def filter_hand_result(self, result: Any) -> Any:
        """Filters hands in a MultiHandResult to only those inside the ROI."""
        from mas_ods.core.structures import MultiHandResult
        if not isinstance(result, MultiHandResult):
            return result

        filtered_hands = []
        for hand in result.hands:
            if hand.bbox is not None:
                cx = (hand.bbox.x1 + hand.bbox.x2) / 2.0
                cy = (hand.bbox.y1 + hand.bbox.y2) / 2.0
            elif hand.landmarks:
                cx = sum(lm.x for lm in hand.landmarks) / len(hand.landmarks)
                cy = sum(lm.y for lm in hand.landmarks) / len(hand.landmarks)
            else:
                continue

            if self.contains_point(cx, cy):
                filtered_hands.append(hand)

        return MultiHandResult(
            hands=filtered_hands,
            inference_time_ms=result.inference_time_ms,
            preprocess_time_ms=result.preprocess_time_ms,
            postprocess_time_ms=result.postprocess_time_ms,
            total_time_ms=result.total_time_ms,
            image_shape=result.image_shape,
            model_name=result.model_name,
        )

    def filter(self, result: Any) -> Any:
        """Polymorphic filter method for any MAS-ODS result type."""
        if isinstance(result, DetectionResult):
            return self.filter_detection_result(result)

        type_name = type(result).__name__
        if "MultiPoseResult" in type_name or "PoseResult" in type_name:
            return self.filter_pose_result(result)
        if "MultiHandResult" in type_name or "HandResult" in type_name:
            return self.filter_hand_result(result)

        return result

    def draw(
        self,
        image: np.ndarray,
        color: Tuple[int, int, int] = (0, 255, 255),
        thickness: int = 1,
        fill_alpha: float = 0.04,
        label: str = "ROI Zone",
    ) -> np.ndarray:
        """
        Renders the ROI polygon with a subtle semi-transparent tinted fill,
        crisp glowing boundary lines, vertex anchors, and an optional tag.
        """
        canvas = image
        if fill_alpha > 0:
            overlay = canvas.copy()
            cv2.fillPoly(overlay, [self.contour], color)
            cv2.addWeighted(overlay, fill_alpha, canvas, 1.0 - fill_alpha, 0, canvas)

        # Draw polygon boundary
        cv2.polylines(canvas, [self.contour], isClosed=True, color=color, thickness=thickness, lineType=cv2.LINE_AA)

        # Draw smaller vertex anchor points
        for pt in self.points:
            cv2.circle(canvas, pt, 2, color, -1, lineType=cv2.LINE_AA)
            cv2.circle(canvas, pt, 3, (0, 0, 0), 1, lineType=cv2.LINE_AA)

        # Draw label tag at first vertex
        if label and self.points:
            x, y = self.points[0]
            tag_y = max(18, y - 6)
            font = cv2.FONT_HERSHEY_SIMPLEX
            (tw, th), baseline = cv2.getTextSize(label, font, 0.40, 1)
            cv2.rectangle(canvas, (x, tag_y - th - 3), (x + tw + 6, tag_y + baseline), (0, 0, 0), -1)
            cv2.rectangle(canvas, (x, tag_y - th - 3), (x + tw + 6, tag_y + baseline), color, 1)
            cv2.putText(canvas, label, (x + 3, tag_y - 1), font, 0.40, (255, 255, 255), 1, cv2.LINE_AA)

        return canvas


def select_roi_interactively(
    frame: np.ndarray,
    cap: Optional[cv2.VideoCapture] = None,
    window_name: str = "MAS-ODS ROI Selector (Click Points | 'c': Confirm | 'n': Next Frame | 'r': Reset | 'q': Cancel)",
) -> Optional[PolygonROI]:
    """
    Opens an interactive OpenCV GUI allowing the user to click points on a visible frame
    to construct a custom polygon Region of Interest (ROI).

    Features:
    - Auto-skips initial black fade-in frames.
    - Sets a large, responsive window size.
    - Allows 'n' key to advance frames to find the best angle.
    """
    # 1. Auto-probe for first non-black frame if initial frame is pitch black
    display_frame = frame
    if float(np.mean(display_frame)) < 5.0 and cap is not None:
        for _ in range(90):
            ret_probe, probe_frame = cap.read()
            if not ret_probe:
                break
            if float(np.mean(probe_frame)) >= 5.0:
                display_frame = probe_frame
                break

    orig_h, orig_w = display_frame.shape[:2]
    # Set a large, crisp window proportional to screen resolution
    win_w = min(1280, max(960, orig_w))
    win_h = max(540, int(round(win_w * orig_h / orig_w)))

    points: List[Tuple[int, int]] = []
    current_mouse: Optional[Tuple[int, int]] = None
    confirmed: bool = False

    def mouse_callback(event: int, x: int, y: int, flags: int, param: Any) -> None:
        nonlocal current_mouse
        _ = flags, param
        current_mouse = (x, y)
        if event == cv2.EVENT_LBUTTONDOWN:
            points.append((x, y))

    display_canvas = display_frame.copy()
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(window_name, win_w, win_h)
    cv2.setMouseCallback(window_name, mouse_callback)

    while True:
        vis = display_canvas.copy()

        # Draw existing points and connecting lines
        if points:
            for i, pt in enumerate(points):
                cv2.circle(vis, pt, 3, (0, 255, 255), -1, lineType=cv2.LINE_AA)
                cv2.circle(vis, pt, 4, (0, 0, 0), 1, lineType=cv2.LINE_AA)
                if i > 0:
                    cv2.line(vis, points[i - 1], pt, (0, 255, 255), 1, lineType=cv2.LINE_AA)

            # Draw preview line from last point to cursor
            if current_mouse is not None:
                cv2.line(vis, points[-1], current_mouse, (100, 220, 255), 1, lineType=cv2.LINE_AA)

        # Instructions banner at bottom
        h, w = vis.shape[:2]
        banner_h = max(34, int(h * 0.045))
        inst_text = f"Points: {len(points)}  |  [Click] Add Vertex  |  ['c'/Space] Confirm  |  ['n'] Next Frame  |  ['r'] Reset  |  ['q'/Esc] Cancel"
        cv2.rectangle(vis, (0, h - banner_h), (w, h), (0, 0, 0), -1)
        font_scale = max(0.40, banner_h / 75.0)
        cv2.putText(vis, inst_text, (16, h - (banner_h // 3)), cv2.FONT_HERSHEY_SIMPLEX, font_scale, (240, 240, 240), 1, cv2.LINE_AA)

        cv2.imshow(window_name, vis)
        key = cv2.waitKey(20) & 0xFF

        # 'c', 'Enter', 'Space' to confirm
        if key in (ord("c"), ord("C"), 13, 32):
            if len(points) >= 3:
                confirmed = True
                break
            else:
                logger.warning("At least 3 points required to define a polygon ROI.")

        # 'n' or 'N' to advance to next frame
        elif key in (ord("n"), ord("N")):
            if cap is not None:
                ret_next, next_frame = cap.read()
                if ret_next:
                    display_canvas = next_frame.copy()

        # 'r' or Backspace to reset
        elif key in (ord("r"), ord("R"), 8):
            points.clear()

        # 'q' or 'Esc' to cancel
        elif key in (ord("q"), ord("Q"), 27):
            break

    cv2.destroyWindow(window_name)

    # Rewind video capture back to start if non-live video was probed
    if cap is not None:
        try:
            _ = cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        except Exception:
            pass

    if confirmed and len(points) >= 3:
        logger.info(f"Interactive ROI selected with {len(points)} vertices: {points}")
        return PolygonROI(points)

    logger.info("ROI selection was cancelled or skipped; proceeding with full frame.")
    return None
