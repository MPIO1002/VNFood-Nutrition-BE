from __future__ import annotations

from ..domain.models import (
    AnalysisItem,
    AnalysisResult,
)
from ..repositories.nutrition import NutritionCatalog
from .container import ContainerEstimator
from .detector import Detector
from .image_io import ImageInput, load_rgb_image
from .masks import bbox_mask, mask_quality, mask_to_polygons, normalize_mask
from .portion import PortionEstimator
from .quality import assess_image_quality
from .segmenter import Segmenter

import os
from functools import lru_cache
from pathlib import Path


from ..repositories.nutrition import NutritionDB
from ..services.detector import create_detector
from ..services.portion import PortionEstimator
from ..services.segmenter import create_segmenter

PROJECT_ROOT = Path(__file__).resolve().parents[3]

class FoodImageAnalyzer:
    def __init__(
        self,
        detector: Detector,
        segmenter: Segmenter,
        portion_estimator: PortionEstimator,
        nutrition_catalog: NutritionCatalog | None = None,
        exclude_class_ids: set[int] | None = None,
    ) -> None:
        self.detector = detector
        self.segmenter = segmenter
        self.portion_estimator = portion_estimator
        self.nutrition_catalog = nutrition_catalog
        self.exclude_class_ids = exclude_class_ids if exclude_class_ids is not None else {27}
        self.container_estimator = ContainerEstimator()

    @staticmethod
    def model_path() -> tuple[Path | None, str]:
        configured = os.getenv("CALCUCALO_MODEL")
        if configured:
            return Path(configured).expanduser(), "environment"
        candidates = (
            PROJECT_ROOT / "models" / "best.onnx",
            PROJECT_ROOT / "models" / "best.pt",
            PROJECT_ROOT / "best.onnx",
            PROJECT_ROOT / "best.pt",
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate, "auto_discovered"

        run_candidates: list[Path] = []
        for pattern in (
            "*/weights/best.onnx",
            "*/weights/best.pt",
            "runs/detect/*/weights/best.onnx",
            "runs/detect/*/weights/best.pt",
        ):
            run_candidates.extend(PROJECT_ROOT.glob(pattern))
        if run_candidates:
            latest = max(run_candidates, key=lambda path: path.stat().st_mtime_ns)
            return latest, "auto_discovered"
        return None, "missing"

    @staticmethod
    def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
        raw = os.getenv(name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be numeric") from exc
        if not minimum <= value <= maximum:
            raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
        return value

    @staticmethod
    def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
        raw = os.getenv(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be an integer") from exc
        if not minimum <= value <= maximum:
            raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
        return value

    @staticmethod
    @lru_cache(maxsize=1)
    def get_analyzer() -> FoodImageAnalyzer:
        model_path, _ = FoodImageAnalyzer.model_path()
        if model_path is None:
            raise RuntimeError(
                "Không tìm thấy model. Hãy đặt CALCUCALO_MODEL hoặc chép best.onnx/best.pt "
                "vào thư mục models hoặc thư mục gốc dự án."
            )
        if not model_path.is_file():
            raise RuntimeError(f"Model không tồn tại: {model_path}")
        device = os.getenv("CALCUCALO_DEVICE")
        segmenter_name = os.getenv("CALCUCALO_SEGMENTER", "grabcut")
        sam_model = os.getenv("CALCUCALO_SAM_MODEL", "sam2.1_t.pt")
        priors = os.getenv(
            "CALCUCALO_PORTION_PRIORS",
            str(PROJECT_ROOT / "configs" / "portion_priors.yaml"),
        )
        detector = create_detector(
            model_path,
            classes_path=PROJECT_ROOT / "configs" / "vietfood88_classes.yaml",
            confidence=FoodImageAnalyzer._env_float("CALCUCALO_CONFIDENCE", 0.38, 0.01, 1.0),
            iou=FoodImageAnalyzer._env_float("CALCUCALO_IOU", 0.60, 0.01, 1.0),
            image_size=FoodImageAnalyzer._env_int("CALCUCALO_IMAGE_SIZE", 640, 160, 2048),
            device=device,
        )
        segmenter = create_segmenter(segmenter_name, sam_model=sam_model, device=device)
        db_config_path = PROJECT_ROOT / "configs" / "db_config.yaml"
        nutrition_db = NutritionDB(db_config_path)
        return FoodImageAnalyzer(
            detector,
            segmenter,
            PortionEstimator(priors),
            nutrition_catalog=nutrition_db,
        )

    def analyze(
        self,
        source: ImageInput,
        *,
        container_type: str | None = None,
    ) -> AnalysisResult:
        image = load_rgb_image(source)
        height, width = image.shape[:2]
        image_quality = assess_image_quality(image)
        selected_container_type = (container_type or "").strip().casefold() or None
        container_mode = "none" if selected_container_type in {None, "none"} else "container"

        detections = [
            detection
            for detection in self.detector.predict(image)
            if detection.class_id not in self.exclude_class_ids
        ]

        warnings: list[str] = [
            recommendation
            for recommendation in image_quality["recommendations"]
            if image_quality["issues"] and recommendation
        ]
        container_area_px = None
        if container_mode == "container":
            container_res = self.container_estimator.detect_container_area(
                image,
                selected_container_type,
            )
            if container_res:
                container_area_px, _, _ = container_res

        if container_mode != "none" and container_area_px is None:
            warnings.append(
                "Không phát hiện được đồ đựng; sử dụng khẩu phần mặc định theo loại đồ đựng."
            )

        missing = [detection for detection in detections if detection.mask is None]
        generated_masks = iter(self.segmenter.segment(image, missing)) if missing else iter(())

        items: list[AnalysisItem] = []
        for detection in detections:
            if detection.mask is None:
                try:
                    mask = next(generated_masks)
                except StopIteration:
                    mask = bbox_mask((height, width), detection.bbox)
            else:
                mask = detection.mask
            mask = normalize_mask(mask, (height, width))
            quality = mask_quality(mask, detection.bbox)

            base_portion_g = None
            if self.nutrition_catalog is not None:
                try:
                    base_portion_g = self.nutrition_catalog.base_portion_for(detection.label)
                except (KeyError, ValueError, AttributeError, RuntimeError):
                    pass

            item_container_type = selected_container_type
            item_container_area_px = container_area_px
            if self.portion_estimator.is_containerless(detection.label):
                item_container_type = None
                item_container_area_px = None

            portion = self.portion_estimator.estimate(
                detection.label,
                mask,
                mask_confidence=quality,
                container_type=item_container_type,
                container_area_px=item_container_area_px,
                base_portion_g=base_portion_g,
            )
            items.append(
                AnalysisItem(
                    class_id=detection.class_id,
                    label=detection.label,
                    detection_confidence=detection.confidence,
                    bbox=detection.bbox,
                    polygons=mask_to_polygons(mask),
                    portion=portion,
                )
            )

        if not items:
            warnings.append("Không phát hiện món ăn nào vượt ngưỡng tin cậy.")
        elif self.nutrition_catalog is not None:
            self._attach_nutrition(items, warnings)

        return AnalysisResult(
            image_width=width,
            image_height=height,
            items=items,
            warnings=warnings,
            image_quality=image_quality,
        )

    def _attach_nutrition(
        self,
        items: list[AnalysisItem],
        warnings: list[str],
    ) -> None:
        assert self.nutrition_catalog is not None
        missing_labels: list[str] = []
        for item in items:
            item.food = self.nutrition_catalog.analyze(
                item.label,
                estimated_portion_g=item.portion.weight_g,
                portion_method=item.portion.method,
            )
            if item.food is None:
                missing_labels.append(item.label)
        if missing_labels:
            warnings.append(
                "Chưa có công thức dinh dưỡng cho: " + ", ".join(sorted(set(missing_labels)))
            )
