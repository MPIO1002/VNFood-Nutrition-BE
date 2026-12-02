from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Annotated, Any, Literal

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, model_validator
from PIL import UnidentifiedImageError

from ..domain.models import NutritionFood
from ..services.analyzer import FoodImageAnalyzer
from ..services.cloudinary_upload import cloudinary_is_configured, upload_image as _cld_upload
from ..services.visualize import render_overlay

PROJECT_ROOT = Path(__file__).resolve().parents[3]
router = APIRouter(prefix="/api/v1/food/analyze", tags=["analyze"])
_logger = logging.getLogger(__name__)

class _AnalyzeResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

class AnalyzeImageResponse(_AnalyzeResponseModel):
    width: int
    height: int

class ImageQualitySignalsResponse(_AnalyzeResponseModel):
    width_px: int
    height_px: int
    brightness_mean: float
    dark_pixel_ratio: float
    bright_pixel_ratio: float
    blur_variance: float


class ImageQualityResponse(_AnalyzeResponseModel):
    status: Literal["good", "review"]
    score: float
    signals: ImageQualitySignalsResponse
    issues: list[str]
    recommendations: list[str]
    limitations: list[str]


class AnalyzePortionResponse(_AnalyzeResponseModel):
    weight_g: float
    range_g: list[float]
    method: str
    confidence: float
    area_px: int
    assumptions: list[str]
    area_cm2: float | None = None
    volume_cm3: float | None = None
    calculation: dict[str, Any] | None = None


class AnalyzeItemResponse(_AnalyzeResponseModel):
    class_id: int
    label: str
    detection_confidence: float
    bbox_xyxy: list[float]
    mask_polygons: list[list[list[int]]]
    portion: AnalyzePortionResponse
    food: NutritionFood | None = None


class AnalyzeCalculationTraceResponse(_AnalyzeResponseModel):
    schema_version: str
    measurement_status: str
    depth_measurement_available: bool
    notes: list[str]


class AnalyzeNutritionComponentResponse(_AnalyzeResponseModel):
    name: str
    default_g: float
    cal_per_100g: float
    protein: float
    fat: float
    carb: float


class AnalyzeFoodResponse(_AnalyzeResponseModel):
    image: AnalyzeImageResponse | None = None
    image_quality: ImageQualityResponse | None = None
    calculation_trace: AnalyzeCalculationTraceResponse | None = None
    items: list[AnalyzeItemResponse] | None = None
    foods: list[dict[str, Any]] | None = None
    warnings: list[str] | None = None
    food_id: str | None = None
    name: str | None = None
    base_portion_g: float | None = None
    components: list[AnalyzeNutritionComponentResponse] | None = None

    @model_validator(mode="after")
    def validate_response_shape(self) -> AnalyzeFoodResponse:
        is_full_response = all(
            value is not None
            for value in (
                self.image,
                self.image_quality,
                self.calculation_trace,
                self.items,
                self.foods,
                self.warnings,
            )
        )
        is_nutrition_list = (
            self.foods is not None
            and self.warnings is not None
            and all(
                value is None
                for value in (
                    self.image,
                    self.image_quality,
                    self.calculation_trace,
                    self.items,
                    self.food_id,
                    self.name,
                    self.base_portion_g,
                    self.components,
                )
            )
        )
        is_nutrition_single = all(
            value is not None
            for value in (
                self.food_id,
                self.name,
                self.base_portion_g,
                self.components,
            )
        ) and all(
            value is None
            for value in (
                self.image,
                self.image_quality,
                self.calculation_trace,
                self.items,
                self.foods,
                self.warnings,
            )
        )
        if sum((is_full_response, is_nutrition_list, is_nutrition_single)) != 1:
            raise ValueError("Response fields do not match a supported analyze response format")
        return self


@router.post(
    "",
    response_model=AnalyzeFoodResponse,
    response_model_exclude_unset=True,
    summary="Analyze food image",
    description=(
        "Upload a food image (max 15 MB). Returns detected dishes, nutrition estimates "
        "and an optional visualization overlay. "
        "When Cloudinary is configured the original image is automatically uploaded and "
        "``image_url`` is included in the response. "
        "Pass ``image_url`` directly to ``POST /api/v1/meals`` so meal logs keep a "
        "photo reference for history and progress statistics."
    ),
)
async def analyze_food(
    image: Annotated[UploadFile, File()],
    container_type: Annotated[str | None, Form()] = None,
    response_format: Annotated[str, Form()] = "full",
) -> AnalyzeFoodResponse:
    if response_format not in {"full", "nutrition"}:
        raise HTTPException(status_code=422, detail="response_format must be full or nutrition")
    payload = await image.read()
    if not payload:
        raise HTTPException(status_code=422, detail="Empty image")
    if len(payload) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image exceeds 15 MB")
    try:
        analyzer = FoodImageAnalyzer.get_analyzer()
        result = analyzer.analyze(
            payload,
            container_type=container_type,
        )
    except (UnidentifiedImageError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    # Generate visualization overlay
    nparr = np.frombuffer(payload, np.uint8)
    image_rgb = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    if image_rgb is None:
        raise HTTPException(status_code=400, detail="Invalid image file")

    if response_format == "nutrition":
        out = result.to_nutrition_dict(compact=True, unwrap_single=True)
    else:
        out = result.to_dict()

    # ------------------------------------------------------------------
    # Auto-upload original image to Cloudinary (best-effort).
    #
    # When Cloudinary is configured, the original food photo is uploaded
    # and image_url is returned alongside the analysis result.
    # The frontend should pass this URL to POST /api/v1/meals so that
    # each meal log has a photo — enabling image display in statistics,
    # daily/weekly history and progress tracking views.
    #
    # Upload failure NEVER blocks the analysis response; image_url is
    # simply null in that case.
    # ------------------------------------------------------------------
    # image_url: str | None = None
    # if cloudinary_is_configured():
    #     try:
    #         filename = image.filename or "food.jpg"
    #         image_url = _cld_upload(payload, filename=filename)
    #     except Exception:
    #         _logger.warning(
    #             "Cloudinary upload failed inside food/analyze; continuing without image_url",
    #             exc_info=True,
    #         )

    # out["image_url"] = image_url  # Cloudinary URL or null

    return AnalyzeFoodResponse.model_validate(out)