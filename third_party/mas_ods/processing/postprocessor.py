from __future__ import annotations

from typing import List, Tuple, Dict, Optional
import numpy as np

from mas_ods.core.structures import BoundingBox


def nms_numpy(
    boxes: np.ndarray,
    scores: np.ndarray,
    iou_threshold: float = 0.45,
) -> np.ndarray:
    """
    Vectorized Non-Maximum Suppression (NMS) using pure NumPy.
    Args:
        boxes: np.ndarray of shape (N, 4) in (x1, y1, x2, y2) format
        scores: np.ndarray of shape (N,)
        iou_threshold: IoU overlap threshold
    Returns:
        keep_indices: np.ndarray of kept box indices
    """
    if len(boxes) == 0:
        return np.empty((0,), dtype=np.int64)

    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]

    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(i)

        if order.size == 1:
            break

        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])

        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h

        union = areas[i] + areas[order[1:]] - inter
        iou = np.zeros_like(inter)
        valid = union > 0
        iou[valid] = inter[valid] / union[valid]

        inds = np.where(iou <= iou_threshold)[0]
        order = order[inds + 1]

    return np.array(keep, dtype=np.int64)


class Postprocessor:
    """
    High-speed Postprocessor with vectorized multi-stride grid decoders
    for masX, NanoDet, masv10, and generic single/multi-class object detection.
    """

    def __init__(
        self,
        confidence_threshold: float = 0.40,
        iou_threshold: float = 0.45,
        target_class_id: int = 0,
        label: str = "person",
        model_type: str = "masx",
        target_classes: Optional[Dict[int, str]] = None,
    ):
        self.confidence_threshold = confidence_threshold
        self.iou_threshold = iou_threshold
        self.target_class_id = target_class_id
        self.label = label
        self.model_type = model_type.lower()
        if target_classes is not None:
            self.target_classes = dict(target_classes)
        else:
            self.target_classes = {target_class_id: label}
        self._grid_cache: Dict[Tuple[int, int, str], Tuple[np.ndarray, np.ndarray]] = {}

    def _get_masx_grids(self, h: int, w: int, strides: Tuple[int, ...] = (8, 16, 32)) -> Tuple[np.ndarray, np.ndarray]:
        cache_key = (h, w, "masx")
        if cache_key in self._grid_cache:
            return self._grid_cache[cache_key]

        grids = []
        expanded_strides = []
        for s in strides:
            gh, gw = h // s, w // s
            y, x = np.meshgrid(np.arange(gh), np.arange(gw), indexing='ij')
            grid = np.stack((x, y), 2).reshape(-1, 2)
            grids.append(grid)
            expanded_strides.append(np.full((grid.shape[0], 1), s))

        all_grids = np.concatenate(grids, axis=0).astype(np.float32)
        all_strides = np.concatenate(expanded_strides, axis=0).astype(np.float32)
        self._grid_cache[cache_key] = (all_grids, all_strides)
        return all_grids, all_strides

    def _get_nanodet_grids(self, h: int, w: int, strides: Tuple[int, ...] = (8, 16, 32, 64)) -> Tuple[np.ndarray, np.ndarray]:
        cache_key = (h, w, "nanodet")
        if cache_key in self._grid_cache:
            return self._grid_cache[cache_key]

        grids = []
        strides_list = []
        for s in strides:
            gh = int(np.ceil(h / s))
            gw = int(np.ceil(w / s))
            y, x = np.meshgrid(np.arange(gh), np.arange(gw), indexing='ij')
            center_x = (x.flatten() + 0.5) * s
            center_y = (y.flatten() + 0.5) * s
            grid = np.stack((center_x, center_y), axis=1)
            grids.append(grid)
            strides_list.append(np.full((grid.shape[0], 1), s))

        all_grids = np.concatenate(grids, axis=0).astype(np.float32)
        all_strides = np.concatenate(strides_list, axis=0).astype(np.float32)
        self._grid_cache[cache_key] = (all_grids, all_strides)
        return all_grids, all_strides

    def scale_coords(
        self,
        boxes: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
    ) -> np.ndarray:
        """Projects boxes from letterboxed coordinate space back to original image space."""
        if len(boxes) == 0:
            return boxes

        pad_x, pad_y = pad
        orig_h, orig_w = orig_shape

        boxes[:, [0, 2]] = (boxes[:, [0, 2]] - pad_x) / scale
        boxes[:, [1, 3]] = (boxes[:, [1, 3]] - pad_y) / scale

        # Clip to image boundaries
        boxes[:, [0, 2]] = np.clip(boxes[:, [0, 2]], 0, orig_w)
        boxes[:, [1, 3]] = np.clip(boxes[:, [1, 3]], 0, orig_h)

        return boxes

    def process(
        self,
        raw_outputs: List[np.ndarray],
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        input_shape: Tuple[int, int] = (416, 416),
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        """
        Main post-processing entry point.
        """
        if not raw_outputs:
            return []

        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
        iou_thresh = iou_threshold if iou_threshold is not None else self.iou_threshold

        first_out = raw_outputs[0]
        if first_out.ndim == 3:
            first_out = first_out[0]

        # 1. Direct model_type routing
        if "masv10" in self.model_type or "mas10" in self.model_type:
            return self._decode_masv10(first_out, scale, pad, orig_shape, conf_thresh, iou_thresh)

        if "nanodet" in self.model_type:
            return self._decode_nanodet(first_out, scale, pad, orig_shape, input_shape, conf_thresh, iou_thresh)

        if "masx" in self.model_type:
            return self._decode_masx(first_out, scale, pad, orig_shape, input_shape, conf_thresh, iou_thresh)

        # 2. Output tensor shape fallback routing for custom/unknown models
        if first_out.ndim == 2 and first_out.shape[1] == 6:
            if np.all(first_out[:, 1] <= 1.0) and np.max(first_out[:, 0]) <= 80 and np.max(first_out[:, 2:]) > 1.0:
                return self._process_nms_tensor(first_out, scale, pad, orig_shape, conf_thresh, iou_thresh)
            elif np.max(first_out[:, 0]) > 1.0:
                return self._decode_masv10(first_out, scale, pad, orig_shape, conf_thresh, iou_thresh)
            else:
                return self._process_generic_matrix(first_out, scale, pad, orig_shape, conf_thresh, iou_thresh)

        if first_out.ndim == 2 and first_out.shape[1] == 85:
            return self._decode_masx(first_out, scale, pad, orig_shape, input_shape, conf_thresh, iou_thresh)

        if first_out.ndim == 2 and first_out.shape[1] == 112:
            return self._decode_nanodet(first_out, scale, pad, orig_shape, input_shape, conf_thresh, iou_thresh)

        if first_out.ndim == 2 and first_out.shape[1] >= 5:
            return self._process_generic_matrix(first_out, scale, pad, orig_shape, conf_thresh, iou_thresh)

        return []

    def _decode_masv10(
        self,
        dets: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
        iou_thresh = iou_threshold if iou_threshold is not None else self.iou_threshold

        # dets: [N, 6] -> [x1, y1, x2, y2, score, class_id]
        if dets.shape[0] == 0:
            return []

        scores = dets[:, 4]
        class_ids = dets[:, 5].astype(int)

        target_ids = list(self.target_classes.keys())
        mask = (scores >= conf_thresh) & np.isin(class_ids, target_ids)
        if not np.any(mask):
            return []

        filtered_dets = dets[mask]
        boxes = filtered_dets[:, :4].copy()
        filtered_scores = filtered_dets[:, 4]
        filtered_classes = filtered_dets[:, 5].astype(int)

        boxes = self.scale_coords(boxes, scale, pad, orig_shape)

        # Apply NMS per class to eliminate duplicate overlapping boxes
        keep_indices = []
        for cid in np.unique(filtered_classes):
            cls_mask = filtered_classes == cid
            cls_boxes = boxes[cls_mask]
            cls_scores = filtered_scores[cls_mask]
            cls_indices = np.where(cls_mask)[0]
            kept = nms_numpy(cls_boxes, cls_scores, iou_thresh)
            keep_indices.extend(cls_indices[kept])

        results = []
        for idx in keep_indices:
            cid = int(filtered_classes[idx])
            lbl = self.target_classes.get(cid, self.label)
            results.append(
                BoundingBox(
                    x1=float(boxes[idx, 0]),
                    y1=float(boxes[idx, 1]),
                    x2=float(boxes[idx, 2]),
                    y2=float(boxes[idx, 3]),
                    score=float(filtered_scores[idx]),
                    label=lbl,
                    class_id=cid,
                )
            )
        return results

    def _decode_masx(
        self,
        dets: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        input_shape: Tuple[int, int],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
        iou_thresh = iou_threshold if iou_threshold is not None else self.iou_threshold

        # dets: (num_anchors, 85) -> [dx, dy, dw, dh, obj_conf, cls0, cls1, ...]
        if dets.shape[0] == 0:
            return []

        obj_conf = dets[:, 4]
        cls_probs = dets[:, 5:]

        grids, strides = self._get_masx_grids(input_shape[0], input_shape[1])
        has_grids = len(grids) == len(dets)

        results: List[BoundingBox] = []
        for cid, clabel in self.target_classes.items():
            if cid >= cls_probs.shape[1]:
                continue
            scores = obj_conf * cls_probs[:, cid]
            mask = scores >= conf_thresh
            if not np.any(mask):
                continue

            filtered_dets = dets[mask]
            filtered_scores = scores[mask]

            if has_grids:
                matched_grids = grids[mask]
                matched_strides = strides[mask]
                raw_boxes = filtered_dets[:, :4]
                cx = (raw_boxes[:, 0:1] + matched_grids[:, 0:1]) * matched_strides
                cy = (raw_boxes[:, 1:2] + matched_grids[:, 1:2]) * matched_strides
                w = np.exp(raw_boxes[:, 2:3]) * matched_strides
                h = np.exp(raw_boxes[:, 3:4]) * matched_strides
            else:
                cx = filtered_dets[:, 0:1]
                cy = filtered_dets[:, 1:2]
                w = filtered_dets[:, 2:3]
                h = filtered_dets[:, 3:4]

            x1 = cx - w / 2.0
            y1 = cy - h / 2.0
            x2 = cx + w / 2.0
            y2 = cy + h / 2.0
            boxes = np.hstack([x1, y1, x2, y2])

            keep = nms_numpy(boxes, filtered_scores, iou_thresh)
            if len(keep) == 0:
                continue

            boxes = boxes[keep]
            filtered_scores = filtered_scores[keep]
            boxes = self.scale_coords(boxes, scale, pad, orig_shape)

            for i in range(len(boxes)):
                results.append(
                    BoundingBox(
                        x1=float(boxes[i, 0]),
                        y1=float(boxes[i, 1]),
                        x2=float(boxes[i, 2]),
                        y2=float(boxes[i, 3]),
                        score=float(filtered_scores[i]),
                        label=clabel,
                        class_id=cid,
                    )
                )
        return results

    def _decode_nanodet(
        self,
        dets: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        input_shape: Tuple[int, int],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
        iou_thresh = iou_threshold if iou_threshold is not None else self.iou_threshold

        # dets: (num_anchors, 112) -> 80 class scores + 32 DFL regression
        if dets.shape[0] == 0:
            return []

        grids, strides = self._get_nanodet_grids(input_shape[0], input_shape[1])
        has_grids = len(grids) == len(dets)

        results: List[BoundingBox] = []
        for cid, clabel in self.target_classes.items():
            if cid >= 80:
                continue
            scores = dets[:, cid]
            mask = scores >= conf_thresh
            if not np.any(mask):
                continue

            filtered_dets = dets[mask]
            filtered_scores = scores[mask]

            if has_grids:
                all_grids = grids[mask]
                all_strides = strides[mask]
            else:
                all_grids = grids[:len(filtered_dets)]
                all_strides = strides[:len(filtered_dets)]

            # DFL decode regression: 32 values -> 4 edges (left, top, right, bottom) * 8 bins
            dfl_raw = filtered_dets[:, 80:112].reshape(-1, 4, 8)
            dfl_exp = np.exp(dfl_raw - np.max(dfl_raw, axis=2, keepdims=True))
            dfl_softmax = dfl_exp / np.sum(dfl_exp, axis=2, keepdims=True)
            proj = np.arange(8, dtype=np.float32).reshape(1, 1, 8)
            dfl_val = np.sum(dfl_softmax * proj, axis=2) * all_strides

            x1 = all_grids[:, 0] - dfl_val[:, 0]
            y1 = all_grids[:, 1] - dfl_val[:, 1]
            x2 = all_grids[:, 0] + dfl_val[:, 2]
            y2 = all_grids[:, 1] + dfl_val[:, 3]
            boxes = np.stack([x1, y1, x2, y2], axis=1)

            keep = nms_numpy(boxes, filtered_scores, iou_thresh)
            if len(keep) == 0:
                continue

            boxes = boxes[keep]
            filtered_scores = filtered_scores[keep]
            boxes = self.scale_coords(boxes, scale, pad, orig_shape)

            for i in range(len(boxes)):
                results.append(
                    BoundingBox(
                        x1=float(boxes[i, 0]),
                        y1=float(boxes[i, 1]),
                        x2=float(boxes[i, 2]),
                        y2=float(boxes[i, 3]),
                        score=float(filtered_scores[i]),
                        label=clabel,
                        class_id=cid,
                    )
                )
        return results

    def _process_nms_tensor(
        self,
        dets: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold

        class_mask = (dets[:, 0] == self.target_class_id) & (dets[:, 1] >= conf_thresh)
        filtered = dets[class_mask]

        if len(filtered) == 0:
            return []

        scores = filtered[:, 1]
        boxes = filtered[:, 2:6].copy()
        boxes = self.scale_coords(boxes, scale, pad, orig_shape)

        results = []
        for i in range(len(filtered)):
            results.append(
                BoundingBox(
                    x1=float(boxes[i, 0]),
                    y1=float(boxes[i, 1]),
                    x2=float(boxes[i, 2]),
                    y2=float(boxes[i, 3]),
                    score=float(scores[i]),
                    label=self.label,
                    class_id=int(filtered[i, 0]),
                )
            )
        return results

    def _process_generic_matrix(
        self,
        dets: np.ndarray,
        scale: float,
        pad: Tuple[float, float],
        orig_shape: Tuple[int, int],
        confidence_threshold: Optional[float] = None,
        iou_threshold: Optional[float] = None,
    ) -> List[BoundingBox]:
        conf_thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
        iou_thresh = iou_threshold if iou_threshold is not None else self.iou_threshold

        scores = dets[:, 4]
        mask = scores >= conf_thresh
        filtered_dets = dets[mask]
        if len(filtered_dets) == 0:
            return []

        boxes = filtered_dets[:, :4].copy()
        scores = filtered_dets[:, 4]

        keep = nms_numpy(boxes, scores, iou_thresh)
        if len(keep) == 0:
            return []

        boxes = boxes[keep]
        scores = scores[keep]
        boxes = self.scale_coords(boxes, scale, pad, orig_shape)

        results = []
        for i in range(len(boxes)):
            results.append(
                BoundingBox(
                    x1=float(boxes[i, 0]),
                    y1=float(boxes[i, 1]),
                    x2=float(boxes[i, 2]),
                    y2=float(boxes[i, 3]),
                    score=float(scores[i]),
                    label=self.label,
                    class_id=self.target_class_id,
                )
            )
        return results
