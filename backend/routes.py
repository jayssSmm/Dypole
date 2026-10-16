"""
routes.py

The microgrid dashboard endpoints. state.py and scheduler.py already
maintain all of this data (AppState.last_status, .last_schedule,
.history, .set_calamity(...)) but nothing previously exposed it over
HTTP -- this module is that missing piece, shaped to match the
mock_data.json structure (mockNormalStatus / mockNormalSchedule / etc.)
the frontend was clearly built against.
"""

import logging
import sys

import numpy as np
import torch
from fastapi import APIRouter, HTTPException, Query

import state as st
import backend.UseModel as um
from backend.UseModel import build_schedule, predict_power, DEFAULT_SITE_LAT, DEFAULT_SITE_LON
from backend.extension import PredictRequest, CalamityRequest

logger = logging.getLogger(__name__)

router = APIRouter()


# --------------------------------------------------------------------------
# Checkpoint-format shim.
#
# UseModel._load_model hard-codes ckpt["model_state_dict"] and expects
# x_mean / x_std / y_mean / y_std / feature_cols. The wind checkpoint uses
# different names (state_dict, x_mu, x_sd, y_mu, y_sd, features), so this
# replaces the loader with a tolerant version that normalises the keys.
# Remove it once UseModel.py itself is fixed.
# --------------------------------------------------------------------------
_STATE_DICT_KEYS = ("model_state_dict", "state_dict", "model_state", "model", "net")
_REQUIRED_KEYS = ("x_mean", "x_std", "y_mean", "y_std", "feature_cols")

# expected name -> alternatives seen in other checkpoints
_KEY_ALIASES = {
    "x_mean": ("x_mu",),
    "x_std": ("x_sd",),
    "y_mean": ("y_mu",),
    "y_std": ("y_sd",),
    "feature_cols": ("features",),
}


def _to_numpy(v):
    if torch.is_tensor(v):
        return v.detach().cpu().numpy()
    return np.asarray(v, dtype=np.float32)


def _tolerant_load_model(ckpt_path, device):
    try:
        ckpt = torch.load(ckpt_path, map_location=device, weights_only=False)
    except TypeError:
        ckpt = torch.load(ckpt_path, map_location=device)

    if not isinstance(ckpt, dict):
        raise RuntimeError(f"{ckpt_path}: expected a dict checkpoint, got {type(ckpt)}")

    # 1. weights
    state_dict = next(
        (ckpt[k] for k in _STATE_DICT_KEYS if isinstance(ckpt.get(k), dict)), None
    )
    if state_dict is None:
        raise RuntimeError(f"{ckpt_path}: no state_dict found. Top-level keys: {list(ckpt.keys())}")
    state_dict = {k.removeprefix("module."): v for k, v in state_dict.items()}

    # 2. normalise key names so _predict() and the feature builders work unchanged
    for expected, alts in _KEY_ALIASES.items():
        if expected not in ckpt:
            for alt in alts:
                if alt in ckpt:
                    ckpt[expected] = ckpt[alt]
                    break
    for k in ("x_mean", "x_std", "y_mean", "y_std"):
        if k in ckpt:
            ckpt[k] = _to_numpy(ckpt[k])

    missing = [k for k in _REQUIRED_KEYS if k not in ckpt]
    if missing:
        raise RuntimeError(f"{ckpt_path}: checkpoint is missing {missing}. Keys: {list(ckpt.keys())}")

    # 3. sanity-check the feature list against the first layer
    hidden, in_dim = state_dict["net.0.weight"].shape
    if len(ckpt["feature_cols"]) != in_dim:
        raise RuntimeError(
            f"{ckpt_path}: 'features' has {len(ckpt['feature_cols'])} entries but the "
            f"model expects {in_dim} inputs. features={ckpt['feature_cols']}, "
            f"raw_features={ckpt.get('raw_features')}"
        )

    # 4. build the model
    model = um.PowerMLP(
        in_dim=in_dim,
        hidden=hidden,
        use_batchnorm=um._detect_batchnorm_architecture(state_dict),
    ).to(device)
    model.load_state_dict(state_dict)
    model.eval()
    return model, ckpt


# Patch every loaded copy of UseModel (it may be imported as both
# "backend.UseModel" and "UseModel").
for _name in ("backend.UseModel", "UseModel"):
    _mod = sys.modules.get(_name)
    if _mod is not None:
        _mod._load_model = _tolerant_load_model
logger.info("Installed tolerant checkpoint loader over UseModel._load_model")


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------
@router.get("/status")
def get_status():
    """Current battery/diesel/telemetry snapshot -- shape matches
    mockNormalStatus/mockBlizzardStatus plus a telemetry block."""
    try:
        snap = st.state.snapshot()
    except Exception:
        logger.exception("Failed to take state snapshot in /status")
        raise HTTPException(status_code=500, detail="Failed to read grid state")

    if snap.get("last_error"):
        logger.error("Scheduler reported an error: %s", snap["last_error"])

    if not snap.get("status"):
        logger.warning("/status called but no status has been computed yet")

    return {
        **(snap["status"] or {}),
        # Live toggle always wins over the (possibly stale, pre-toggle)
        # severity baked into the last computed status -- set_calamity()
        # takes effect immediately, but last_status only refreshes once
        # per tick (every POLL_INTERVAL_SECONDS).
        "severity": snap["severity"],
        "telemetry": snap["telemetry"],
        "using_real_models": snap["using_real_models"],
        "last_updated": snap["last_updated"],
        "last_error": snap["last_error"],
    }


@router.get("/schedule")
def get_schedule(
    lat: float = Query(DEFAULT_SITE_LAT, description="Latitude (defaults to configured site)"),
    lon: float = Query(DEFAULT_SITE_LON, description="Longitude (defaults to configured site)"),
    is_calamity: bool = Query(False, description="Storm-prep mode: prioritize charging the battery over consumption"),
):
    """12-hour (H+0..H+11) dispatch schedule -- see build_schedule()."""
    logger.info("GET /schedule lat=%s lon=%s is_calamity=%s", lat, lon, is_calamity)
    try:
        return build_schedule(lat, lon, is_calamity=is_calamity, hours=12)
    except RuntimeError as e:
        logger.exception("Schedule unavailable (503): %s", e)
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Unexpected error building schedule")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history")
def get_history():
    try:
        return st.state.snapshot()["history"]
    except Exception:
        logger.exception("Failed to read history")
        raise HTTPException(status_code=500, detail="Failed to read history")


@router.post("/calamity")
def set_calamity(req: CalamityRequest):
    """Toggle the storm-prep / calamity dispatch mode. Takes effect on the
    next tick() (every POLL_INTERVAL_SECONDS) and immediately for any
    /api/schedule call made afterwards."""
    logger.info("POST /calamity active=%s", req.active)
    try:
        severity = st.state.set_calamity(req.active)
    except Exception:
        logger.exception("Failed to set calamity mode")
        raise HTTPException(status_code=500, detail="Failed to set calamity mode")
    return {"severity": severity}


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/predict")
def predict_get(
    lat: float = Query(..., description="Latitude"),
    lon: float = Query(..., description="Longitude"),
    uncertainty: bool = Query(False, description="Also return MC-dropout uncertainty"),
):
    logger.info("GET /predict lat=%s lon=%s uncertainty=%s", lat, lon, uncertainty)
    try:
        return predict_power(lat, lon, estimate_uncertainty=uncertainty)
    except RuntimeError as e:
        logger.exception("Predict unavailable (503): %s", e)
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Unexpected error in predict")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/predict")
def predict_post(req: PredictRequest):
    logger.info("POST /predict lat=%s lon=%s uncertainty=%s", req.lat, req.lon, req.uncertainty)
    try:
        return predict_power(req.lat, req.lon, estimate_uncertainty=req.uncertainty)
    except RuntimeError as e:
        logger.exception("Predict unavailable (503): %s", e)
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Unexpected error in predict")
        raise HTTPException(status_code=500, detail=str(e))


@router.api_route("/ping", methods=["GET", "HEAD"])
def ping():
    # Not logged on purpose: keep-alive pings would flood the terminal.
    return {"status": "ok"}