from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Tuple, Dict, Any, Optional, Union


class DeviceType(str, Enum):
    CPU = "cpu"
    GPU = "gpu"
    CUDA = "cuda"
    DIRECTML = "directml"
    TENSORRT = "tensorrt"
    AUTO = "auto"

    @classmethod
    def from_str(cls, value: Union[str, DeviceType]) -> DeviceType:
        if isinstance(value, cls):
            return value
        val = str(value).lower().strip()
        if val.startswith("devicetype."):
            val = val.split(".", 1)[1]
        if val in ("cpu",):
            return cls.CPU
        elif val in ("gpu", "cuda"):
            return cls.CUDA
        elif val in ("directml", "dml"):
            return cls.DIRECTML
        elif val in ("tensorrt", "trt", "tensor_rt"):
            return cls.TENSORRT
        elif val in ("auto",):
            return cls.AUTO
        raise ValueError(f"Unknown device: {value}. Supported: cpu, gpu, cuda, directml, tensorrt (trt), auto")


@dataclass(slots=True)
class BoundingBox:
    x1: float
    y1: float
    x2: float
    y2: float
    score: float
    label: str = "person"
    class_id: int = 0
    track_id: Optional[int] = None

    @property
    def xywh(self) -> Tuple[float, float, float, float]:
        """Returns bounding box in (x, y, width, height) format."""
        return (self.x1, self.y1, max(0.0, self.x2 - self.x1), max(0.0, self.y2 - self.y1))

    @property
    def xyxy(self) -> Tuple[float, float, float, float]:
        """Returns bounding box in (x1, y1, x2, y2) format."""
        return (self.x1, self.y1, self.x2, self.y2)

    @property
    def area(self) -> float:
        w, h = max(0.0, self.x2 - self.x1), max(0.0, self.y2 - self.y1)
        return w * h

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "bbox": [round(float(v), 2) for v in (self.x1, self.y1, self.x2, self.y2)],
            "score": round(float(self.score), 4),
            "label": self.label,
            "class_id": self.class_id,
        }
        if self.track_id is not None:
            d["track_id"] = self.track_id
        return d


@dataclass(slots=True)
class DetectionResult:
    boxes: List[BoundingBox] = field(default_factory=list)
    inference_time_ms: float = 0.0
    preprocess_time_ms: float = 0.0
    postprocess_time_ms: float = 0.0
    total_time_ms: float = 0.0
    image_shape: Tuple[int, int] = (0, 0)  # (height, width)
    model_name: str = ""

    @property
    def count(self) -> int:
        return len(self.boxes)

    @property
    def class_counts(self) -> Dict[str, int]:
        """Returns frequency breakdown per class label."""
        counts: Dict[str, int] = {}
        for box in self.boxes:
            counts[box.label] = counts.get(box.label, 0) + 1
        return counts

    @property
    def fps(self) -> float:
        if self.total_time_ms <= 0:
            return 0.0
        return 1000.0 / self.total_time_ms

    def to_dict(self) -> Dict[str, Any]:
        return {
            "count": self.count,
            "class_counts": self.class_counts,
            "boxes": [b.to_dict() for b in self.boxes],
            "timings_ms": {
                "preprocess": round(self.preprocess_time_ms, 2),
                "inference": round(self.inference_time_ms, 2),
                "postprocess": round(self.postprocess_time_ms, 2),
                "total": round(self.total_time_ms, 2),
            },
            "fps": round(self.fps, 1),
            "image_shape": self.image_shape,
            "model_name": self.model_name,
        }


@dataclass(slots=True)
class Keypoint:
    x: float
    y: float
    score: float
    name: str = ""
    z: float = 0.0

    @property
    def xy(self) -> Tuple[float, float]:
        return (self.x, self.y)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "x": round(float(self.x), 2),
            "y": round(float(self.y), 2),
            "z": round(float(self.z), 4),
            "score": round(float(self.score), 4),
        }


# Standard 80 COCO Object Detection Classes
COCO_CLASSES: list[str] = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
]

COCO_PRESETS: dict[str, list[str]] = {
    "all": COCO_CLASSES,
    "person": ["person"],
    "people": ["person"],
    "animal": ["bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe"],
    "animals": ["bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe"],
    "vehicle": ["bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat"],
    "vehicles": ["bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat"],
    "outdoor": ["traffic light", "fire hydrant", "stop sign", "parking meter", "bench"],
    "accessories": ["backpack", "umbrella", "handbag", "tie", "suitcase"],
    "sports": ["frisbee", "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket"],
    "kitchen": ["bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl"],
    "food": ["banana", "apple", "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake"],
    "furniture": ["chair", "couch", "potted plant", "bed", "dining table", "toilet"],
    "electronics": ["tv", "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator"],
    "indoor": ["book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush"],
}


def resolve_target_classes(
    classes: str | list[str | int] | tuple[str | int, ...] | set[str | int] | dict[int, str] | None = None,
    ignore_classes: str | list[str | int] | tuple[str | int, ...] | set[str | int] | None = None,
) -> dict[int, str]:
    """
    Resolves category presets, class names, or integer IDs into a dictionary of {class_id: class_name}.
    Supports positive selection and negative filtering (ignore_classes).
    """
    class_to_id: dict[str, int] = {name.lower(): idx for idx, name in enumerate(COCO_CLASSES)}

    # 1. Determine base target classes
    if classes is None or classes == "" or classes == "all":
        target_dict = {i: name for i, name in enumerate(COCO_CLASSES)}
    elif isinstance(classes, dict):
        target_dict = dict(classes)
    elif isinstance(classes, str):
        c_str = classes.strip().lower()
        if c_str in COCO_PRESETS:
            names = COCO_PRESETS[c_str]
            target_dict = {class_to_id[n]: n for n in names if n in class_to_id}
        else:
            parts = [p.strip() for p in c_str.split(",") if p.strip()]
            target_dict = {}
            for p in parts:
                if p.isdigit():
                    cid = int(p)
                    if 0 <= cid < len(COCO_CLASSES):
                        target_dict[cid] = COCO_CLASSES[cid]
                    else:
                        raise ValueError(f"Class ID {cid} is out of COCO range (0-79).")
                elif p in COCO_PRESETS:
                    for n in COCO_PRESETS[p]:
                        if n in class_to_id:
                            target_dict[class_to_id[n]] = n
                elif p in class_to_id:
                    target_dict[class_to_id[p]] = p
                else:
                    raise ValueError(f"Unrecognized class or preset: '{p}'. Available presets: {list(COCO_PRESETS.keys())}")
    elif isinstance(classes, (list, tuple, set)):
        target_dict = {}
        for item in classes:
            if isinstance(item, int):
                if 0 <= item < len(COCO_CLASSES):
                    target_dict[item] = COCO_CLASSES[item]
                else:
                    raise ValueError(f"Class ID {item} is out of COCO range (0-79).")
            elif isinstance(item, str):
                p = item.strip().lower()
                if p in COCO_PRESETS:
                    for n in COCO_PRESETS[p]:
                        if n in class_to_id:
                            target_dict[class_to_id[n]] = n
                elif p in class_to_id:
                    target_dict[class_to_id[p]] = p
                elif p.isdigit():
                    cid = int(p)
                    if 0 <= cid < len(COCO_CLASSES):
                        target_dict[cid] = COCO_CLASSES[cid]
                    else:
                        raise ValueError(f"Class ID {cid} is out of COCO range (0-79).")
                else:
                    raise ValueError(f"Unrecognized class or preset: '{p}'. Available presets: {list(COCO_PRESETS.keys())}")
    else:
        target_dict = {i: name for i, name in enumerate(COCO_CLASSES)}

    # 2. Apply negative filtering (ignore_classes)
    if ignore_classes:
        ignore_set: set[int] = set()
        ignore_parts: list[str] = []
        if isinstance(ignore_classes, str):
            ignore_parts = [p.strip().lower() for p in ignore_classes.split(",") if p.strip()]
        elif isinstance(ignore_classes, (list, tuple, set)):
            ignore_parts = [str(p).strip().lower() for p in ignore_classes]

        for ig in ignore_parts:
            if ig.isdigit():
                ignore_set.add(int(ig))
            elif ig in COCO_PRESETS:
                for n in COCO_PRESETS[ig]:
                    if n in class_to_id:
                        ignore_set.add(class_to_id[n])
            elif ig in class_to_id:
                ignore_set.add(class_to_id[ig])

        target_dict = {
            cid: name for cid, name in target_dict.items()
            if cid not in ignore_set and name.lower() not in ignore_parts
        }

    return target_dict

# Standard 17 COCO Keypoint names and skeleton links
COCO_KEYPOINTS = [
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle"
]

COCO_SKELETON_EDGES: List[Tuple[int, int]] = [
    (0, 1), (0, 2), (1, 3), (2, 4),        # Head
    (5, 6), (5, 7), (7, 9), (6, 8), (8, 10), # Upper body / Arms / Hands
    (5, 11), (6, 12), (11, 12),             # Torso
    (11, 13), (13, 15), (12, 14), (14, 16)  # Legs
]


@dataclass(slots=True)
class PoseResult:
    keypoints: List[Keypoint] = field(default_factory=list)
    bbox: Optional[BoundingBox] = None
    track_id: Optional[int] = None
    label: str = "person"
    score: float = 0.0
    total_time_ms: float = 0.0
    image_shape: Tuple[int, int] = (0, 0)
    model_name: str = ""

    @property
    def fps(self) -> float:
        if self.total_time_ms <= 0:
            return 0.0
        return 1000.0 / self.total_time_ms

    @property
    def left_wrist(self) -> Optional[Keypoint]:
        return self.keypoints[9] if len(self.keypoints) > 9 else None

    @property
    def right_wrist(self) -> Optional[Keypoint]:
        return self.keypoints[10] if len(self.keypoints) > 10 else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "keypoints": [kp.to_dict() for kp in self.keypoints],
            "bbox": self.bbox.to_dict() if self.bbox else None,
            "track_id": self.track_id,
            "label": self.label,
            "score": round(float(self.score), 4),
            "total_time_ms": round(float(self.total_time_ms), 2),
            "fps": round(self.fps, 1),
            "image_shape": self.image_shape,
            "model_name": self.model_name,
        }


@dataclass(slots=True)
class MultiPoseResult:
    poses: List[PoseResult] = field(default_factory=list)
    preprocess_time_ms: float = 0.0
    inference_time_ms: float = 0.0
    postprocess_time_ms: float = 0.0
    total_time_ms: float = 0.0
    image_shape: Tuple[int, int] = (0, 0)
    model_name: str = ""

    @property
    def count(self) -> int:
        return len(self.poses)

    @property
    def fps(self) -> float:
        if self.total_time_ms <= 0:
            return 0.0
        return 1000.0 / self.total_time_ms

    @property
    def keypoints(self) -> List[Keypoint]:
        # Return keypoints of the primary pose for single-pose backward compatibility
        return self.poses[0].keypoints if self.poses else []

    @property
    def bbox(self) -> Optional[BoundingBox]:
        return self.poses[0].bbox if self.poses else None

    @property
    def score(self) -> float:
        return self.poses[0].score if self.poses else 0.0

    @property
    def left_wrist(self) -> Optional[Keypoint]:
        return self.poses[0].left_wrist if self.poses else None

    @property
    def right_wrist(self) -> Optional[Keypoint]:
        return self.poses[0].right_wrist if self.poses else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "count": self.count,
            "poses": [p.to_dict() for p in self.poses],
            "timings_ms": {
                "preprocess": round(self.preprocess_time_ms, 2),
                "inference": round(self.inference_time_ms, 2),
                "postprocess": round(self.postprocess_time_ms, 2),
                "total": round(self.total_time_ms, 2),
            },
            "fps": round(self.fps, 1),
            "image_shape": self.image_shape,
            "model_name": self.model_name,
        }


# 21 Hand landmark names
HAND_LANDMARK_NAMES: List[str] = [
    "wrist",
    "thumb_cmc", "thumb_mcp", "thumb_ip", "thumb_tip",
    "index_finger_mcp", "index_finger_pip", "index_finger_dip", "index_finger_tip",
    "middle_finger_mcp", "middle_finger_pip", "middle_finger_dip", "middle_finger_tip",
    "ring_finger_mcp", "ring_finger_pip", "ring_finger_dip", "ring_finger_tip",
    "pinky_mcp", "pinky_pip", "pinky_dip", "pinky_tip",
]

# 21 Hand landmark connections
HAND_LANDMARK_EDGES: List[Tuple[int, int]] = [
    (0, 1), (1, 2), (2, 3), (3, 4),        # Thumb
    (0, 5), (5, 6), (6, 7), (7, 8),        # Index
    (5, 9), (9, 10), (10, 11), (11, 12),   # Middle
    (9, 13), (13, 14), (14, 15), (15, 16), # Ring
    (13, 17), (17, 18), (18, 19), (19, 20),# Pinky
    (0, 17),                               # Wrist to Pinky base
]


@dataclass(slots=True)
class HandResult:
    landmarks: List[Keypoint] = field(default_factory=list)
    bbox: Optional[BoundingBox] = None
    handedness: str = "Unknown"  # "Left" or "Right"
    score: float = 0.0
    total_time_ms: float = 0.0
    image_shape: Tuple[int, int] = (0, 0)
    track_id: Optional[int] = None

    @property
    def fps(self) -> float:
        if self.total_time_ms <= 0:
            return 0.0
        return 1000.0 / self.total_time_ms

    @property
    def wrist(self) -> Optional[Keypoint]:
        return self.landmarks[0] if len(self.landmarks) > 0 else None

    @property
    def index_finger_tip(self) -> Optional[Keypoint]:
        return self.landmarks[8] if len(self.landmarks) > 8 else None

    @property
    def thumb_tip(self) -> Optional[Keypoint]:
        return self.landmarks[4] if len(self.landmarks) > 4 else None

    @property
    def middle_finger_tip(self) -> Optional[Keypoint]:
        return self.landmarks[12] if len(self.landmarks) > 12 else None

    @property
    def ring_finger_tip(self) -> Optional[Keypoint]:
        return self.landmarks[16] if len(self.landmarks) > 16 else None

    @property
    def pinky_tip(self) -> Optional[Keypoint]:
        return self.landmarks[20] if len(self.landmarks) > 20 else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "landmarks": [lm.to_dict() for lm in self.landmarks],
            "bbox": self.bbox.to_dict() if self.bbox else None,
            "handedness": self.handedness,
            "score": round(float(self.score), 4),
            "track_id": self.track_id,
            "total_time_ms": round(float(self.total_time_ms), 2),
            "fps": round(self.fps, 1),
            "image_shape": self.image_shape,
        }


@dataclass(slots=True)
class MultiHandResult:
    hands: List[HandResult] = field(default_factory=list)
    inference_time_ms: float = 0.0
    preprocess_time_ms: float = 0.0
    postprocess_time_ms: float = 0.0
    total_time_ms: float = 0.0
    image_shape: Tuple[int, int] = (0, 0)
    model_name: str = "MediaPipe_Hands"

    @property
    def count(self) -> int:
        return len(self.hands)

    @property
    def boxes(self) -> List[BoundingBox]:
        return [h.bbox for h in self.hands if h.bbox is not None]

    @property
    def fps(self) -> float:
        if self.total_time_ms <= 0:
            return 0.0
        return 1000.0 / self.total_time_ms

    def to_dict(self) -> Dict[str, Any]:
        return {
            "count": self.count,
            "hands": [h.to_dict() for h in self.hands],
            "boxes": [b.to_dict() for b in self.boxes],
            "timings_ms": {
                "preprocess": round(self.preprocess_time_ms, 2),
                "inference": round(self.inference_time_ms, 2),
                "postprocess": round(self.postprocess_time_ms, 2),
                "total": round(self.total_time_ms, 2),
            },
            "fps": round(self.fps, 1),
            "image_shape": self.image_shape,
            "model_name": self.model_name,
        }


@dataclass
class TrackedObject:
    track_id: int
    bbox: BoundingBox
    history: List[Tuple[float, float]] = field(default_factory=list)
    class_id: int = 0
    label: str = "person"
    time_since_update: int = 0
    state: str = "active"  # "active", "lost", "removed"

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.bbox.x1 + self.bbox.x2) / 2.0, (self.bbox.y1 + self.bbox.y2) / 2.0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "track_id": self.track_id,
            "bbox": self.bbox.to_dict(),
            "center": [round(v, 2) for v in self.center],
            "label": self.label,
            "class_id": self.class_id,
            "history_length": len(self.history),
        }
