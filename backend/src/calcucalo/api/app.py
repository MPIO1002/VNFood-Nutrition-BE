from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..core.database import database_is_configured
from ..repositories.nutrition import NutritionDB
from ..services.analyzer import FoodImageAnalyzer
from ..services.cloudinary_upload import cloudinary_is_configured
from ..services.detector import create_detector
from ..services.portion import PortionEstimator
from ..services.segmenter import create_segmenter
from .auth import router as auth_router
from .diary import router as diary_router
from .ingredients import router as ingredients_router
from .nutrition_meals import router as nutrition_meals_router
from .profile_progress import router as profile_progress_router
from .analyze import router as analyze_router

PROJECT_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_ROOT = PROJECT_ROOT.parent / "frontend"
load_dotenv(PROJECT_ROOT / ".env")

EXPECTED_CLASS_COUNT = 88
app = FastAPI(title="CalcuCalo Vision API", version="0.5.1")
app.include_router(auth_router)
app.include_router(analyze_router)
app.include_router(nutrition_meals_router)
app.include_router(profile_progress_router)
app.include_router(diary_router)
app.include_router(ingredients_router)

def _model_readiness(info: dict[str, object]) -> dict[str, object]:
    class_count = int(info.get("class_count", 0) or 0)
    training = info.get("training") if isinstance(info.get("training"), dict) else {}
    metrics = info.get("metrics") if isinstance(info.get("metrics"), dict) else {}
    warnings: list[str] = []
    status = "unknown"

    if class_count != EXPECTED_CLASS_COUNT:
        status = "class_mismatch"
        warnings.append(
            f"Checkpoint có {class_count} lớp, trong khi pipeline VietFood88 mong đợi "
            f"{EXPECTED_CLASS_COUNT} lớp."
        )
    else:
        fraction = float(training.get("fraction", 1.0) or 1.0)
        planned_epochs = int(training.get("planned_epochs", training.get("epochs", 0)) or 0)
        completed_epochs = int(training.get("completed_epochs", 0) or 0)
        if (
            fraction < 1.0
            or (completed_epochs and completed_epochs <= 1)
            or (not completed_epochs and planned_epochs and planned_epochs <= 1)
        ):
            status = "smoke_test"
            warnings.append(
                "Checkpoint chỉ là smoke test hoặc chưa dùng toàn bộ dữ liệu; không dùng để kết luận độ chính xác."
            )
        elif completed_epochs and planned_epochs and completed_epochs < planned_epochs:
            status = "training_incomplete"
            warnings.append(
                f"Checkpoint mới hoàn thành {completed_epochs}/{planned_epochs} epoch; "
                "hãy resume đến hết kế hoạch và đánh giá lại trên tập test độc lập."
            )
        elif metrics:
            map50 = float(metrics.get("metrics/mAP50(B)", 0.0) or 0.0)
            status = "candidate" if map50 >= 0.50 else "development"
            if map50 < 0.50:
                warnings.append("mAP50 lưu trong checkpoint còn dưới 0.50.")
        else:
            status = "unverified"
            warnings.append("Checkpoint không chứa metric để xác minh chất lượng.")

    detector_candidate = status == "candidate"
    if detector_candidate:
        warnings.append(
            "Detector đạt ngưỡng candidate; vẫn cần đánh giá end-to-end khối lượng và dinh dưỡng trước production."
        )

    return {
        "status": status,
        "expected_class_count": EXPECTED_CLASS_COUNT,
        "warnings": warnings,
        "detector_candidate": detector_candidate,
        "production_ready": False,
    }


@app.get("/health")
def health() -> dict[str, object]:
    model_path, source = FoodImageAnalyzer.model_path()
    return {
        "status": "ok",
        "model_configured": model_path is not None,
        "model_exists": bool(model_path and model_path.is_file()),
        "model_file": model_path.name if model_path else None,
        "model_source": source,
        "analyzer_loaded": FoodImageAnalyzer.get_analyzer.cache_info().currsize > 0,
        "database_configured": database_is_configured(),
        "cloudinary_configured": cloudinary_is_configured(),
    }


@app.get("/api/v1/model/info")
def model_info() -> dict[str, object]:
    try:
        analyzer = FoodImageAnalyzer.get_analyzer()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    detector_info = (
        analyzer.detector.info()
        if hasattr(analyzer.detector, "info")
        else {"backend": type(analyzer.detector).__name__}
    )
    model_path, source = FoodImageAnalyzer.model_path()
    return {
        "api_version": app.version,
        "model_source": source,
        "model_exists": bool(model_path and model_path.is_file()),
        "detector": detector_info,
        "readiness": _model_readiness(detector_info),
        "pipeline": {
            "segmenter": type(analyzer.segmenter).__name__,
            "nutrition_catalog": analyzer.nutrition_catalog is not None,
            "portion_estimation": "metric_geometry_or_catalog_prior",
            "depth_measurement": False,
        },
    }


@app.get("/", include_in_schema=False)
def root() -> Response:
    if FRONTEND_ROOT.is_dir():
        return RedirectResponse(url="/test-ui/")
    return JSONResponse({"name": app.title, "status": "ok", "docs": "/docs"})


if FRONTEND_ROOT.is_dir():
    app.mount(
        "/test-ui",
        StaticFiles(directory=FRONTEND_ROOT, html=True),
        name="test-ui",
    )
