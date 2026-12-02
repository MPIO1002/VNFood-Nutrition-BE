from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Annotated

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from ..services.analyzer import FoodImageAnalyzer
from PIL import UnidentifiedImageError

from ..services.cloudinary_upload import cloudinary_is_configured, upload_image as _cld_upload
from ..services.visualize import render_overlay

PROJECT_ROOT = Path(__file__).resolve().parents[3]
router = APIRouter(prefix="/api/v1/analyze", tags=["analyze"])
_logger = logging.getLogger(__name__)

@router.post(
    "/api/v1/food/analyze",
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
) -> dict[str, object]:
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
    try:
        nparr = np.frombuffer(payload, np.uint8)
        image_rgb = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if image_rgb is not None:
            image_rgb = cv2.cvtColor(image_rgb, cv2.COLOR_BGR2RGB)
            overlay_rgb = render_overlay(image_rgb, result)
            overlay_bgr = cv2.cvtColor(overlay_rgb, cv2.COLOR_RGB2BGR)
            _, buffer = cv2.imencode(".jpg", overlay_bgr)
            visual_base64 = base64.b64encode(buffer).decode("utf-8")
        else:
            visual_base64 = None
    except (cv2.error, IndexError, TypeError, ValueError):
        visual_base64 = None

    if response_format == "nutrition":
        out = result.to_nutrition_dict(compact=True, unwrap_single=True)
    else:
        out = result.to_dict()

    if visual_base64:
        out["visual_base64"] = visual_base64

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
    image_url: str | None = None
    if cloudinary_is_configured():
        try:
            filename = image.filename or "food.jpg"
            image_url = _cld_upload(payload, filename=filename)
        except Exception:
            _logger.warning(
                "Cloudinary upload failed inside food/analyze; continuing without image_url",
                exc_info=True,
            )

    out["image_url"] = image_url  # Cloudinary URL or null

    return out