"""
models.py

Loads the two trained checkpoints from <project root>/models/ and exposes
one predict() per model that takes the flat weather reading from
weather_api/weather.py.

The two checkpoints come from different training scripts and do NOT share a
schema, so each model class reads its own:

    solar_power_model.pt   keys: model_state_dict, x_mean, x_std, y_mean,
                           y_std, feature_cols, lags
                           Autoregressive: lag features are the model's own
                           last 3 outputs (power_lag_1..3).

    wind_power_model.pt    keys: state_dict, arch, raw_features, features,
                           x_mu, x_sd, y_mu, y_sd
                           NOT autoregressive. Inputs are 4 weather values
                           plus 4 engineered ones (ws2, ws3, rho, rho_ws3).

Both are plain ReLU MLPs; the network is rebuilt from the layer shapes in
the state_dict so a retrained checkpoint with a different width/depth still
loads. Loading fails loudly on any mismatch -- there is no silent fallback
model.

Units. Inputs are in the units of the checkpoints' own feature names
(W/m2, degC, hPa, %, and wind speed in m/s). Outputs are converted to kW
here, once, so everything downstream (safety, dispatch, API) is kW:

    solar: the checkpoint labels its target "Power (MW)" but the values are
           kW-scale for this site (59.6 "MW" from a 220 kW station is not
           physical), so the factor is 1.0.
    wind:  the checkpoint's target "pow_out" carries no unit; treated as kW.

If the training owner confirms a different unit, change the factor below
-- it is the only place a unit conversion happens.
"""

import os

import numpy as np
import torch
import torch.nn as nn

MODELS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "models")
SOLAR_CKPT_PATH = os.path.join(MODELS_DIR, "solar_power_model.pt")
WIND_CKPT_PATH = os.path.join(MODELS_DIR, "wind_power_model.pt")

# Model output -> kW. See the module docstring before changing these.
SOLAR_OUTPUT_TO_KW = 1.0
WIND_OUTPUT_TO_KW = 1.0

GAS_CONSTANT_DRY_AIR = 287.05  # J/(kg*K)


def _load_checkpoint(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Model checkpoint not found: {os.path.abspath(path)}")
    # weights_only=False: checkpoints carry plain python/numpy metadata next
    # to the tensors. These are our own trusted files, not user uploads.
    ckpt = torch.load(path, map_location="cpu", weights_only=False)
    if not isinstance(ckpt, dict):
        raise RuntimeError(f"{path}: expected a dict checkpoint, got {type(ckpt).__name__}")
    return ckpt


def _vector(value):
    if torch.is_tensor(value):
        value = value.detach().cpu().numpy()
    return np.asarray(value, dtype=np.float32).reshape(-1)


def _scalar(value):
    return float(_vector(value)[0])


def _build_mlp(state_dict):
    """Rebuild the Linear/ReLU stack from the state_dict. Layer positions
    are taken from the key names (net.<pos>.weight) so they line up with
    the checkpoint exactly. A gap right after a Linear is its ReLU; any
    other gap is a Dropout, which is the identity at inference time."""
    weights = {}
    for key, tensor in state_dict.items():
        name = key.removeprefix("module.").removeprefix("net.")
        weights[name] = tensor
    positions = sorted(int(name.split(".")[0]) for name in weights if name.endswith(".weight"))

    layers = []
    for pos in range(positions[-1] + 1):
        if pos in positions:
            out_dim, in_dim = weights[f"{pos}.weight"].shape
            layers.append(nn.Linear(in_dim, out_dim))
        elif pos - 1 in positions:
            layers.append(nn.ReLU())
        else:
            layers.append(nn.Identity())

    net = nn.Sequential(*layers)
    net.load_state_dict(weights)  # strict: any unexpected/missing key raises
    return net.eval()


def _forward(net, features, x_mean, x_std, y_mean, y_std):
    x = (np.asarray(features, dtype=np.float32) - x_mean) / x_std
    with torch.inference_mode():
        y_scaled = net(torch.from_numpy(x.astype(np.float32)).unsqueeze(0)).item()
    return y_scaled * y_std + y_mean


class SolarModel:
    def __init__(self, path=SOLAR_CKPT_PATH):
        ckpt = _load_checkpoint(path)
        self.net = _build_mlp(ckpt["model_state_dict"])
        self.feature_cols = list(ckpt["feature_cols"])
        self.lags = list(ckpt.get("lags", [1, 2, 3]))
        self.x_mean, self.x_std = _vector(ckpt["x_mean"]), _vector(ckpt["x_std"])
        self.y_mean, self.y_std = _scalar(ckpt["y_mean"]), _scalar(ckpt["y_std"])

        in_dim = self.net[0].in_features
        if not (in_dim == len(self.feature_cols) == len(self.x_mean)):
            raise RuntimeError(
                f"{path}: network expects {in_dim} inputs but the checkpoint lists "
                f"{len(self.feature_cols)} features / {len(self.x_mean)} scaler entries"
            )

    @property
    def max_lag(self):
        return max(self.lags)

    def predict(self, raw, history):
        """Returns kW. history: this model's own past outputs, oldest first. Missing
        history bootstraps to 0.0."""
        lag_values = {
            f"power_lag_{lag}": (history[-lag] if len(history) >= lag else 0.0)
            for lag in self.lags
        }
        features = [lag_values[c] if c in lag_values else raw[c] for c in self.feature_cols]
        return SOLAR_OUTPUT_TO_KW * _forward(
            self.net, features, self.x_mean, self.x_std, self.y_mean, self.y_std
        )


class WindModel:
    def __init__(self, path=WIND_CKPT_PATH):
        ckpt = _load_checkpoint(path)
        self.net = _build_mlp(ckpt["state_dict"])
        self.feature_cols = list(ckpt["features"])
        self.x_mean, self.x_std = _vector(ckpt["x_mu"]), _vector(ckpt["x_sd"])
        self.y_mean, self.y_std = _scalar(ckpt["y_mu"]), _scalar(ckpt["y_sd"])

        in_dim = self.net[0].in_features
        if not (in_dim == len(self.feature_cols) == len(self.x_mean)):
            raise RuntimeError(
                f"{path}: network expects {in_dim} inputs but the checkpoint lists "
                f"{len(self.feature_cols)} features / {len(self.x_mean)} scaler entries"
            )
        unknown = set(self.feature_cols) - set(self.engineer({"wind_speed": 1.0, "temp": 15.0, "prs": 1000.0, "hum%": 50.0}))
        if unknown:
            raise RuntimeError(f"{path}: don't know how to compute wind features {sorted(unknown)}")

    @staticmethod
    def engineer(raw):
        """Raw weather -> every feature the wind model may have been trained
        on. rho is dry-air density from the ideal gas law (inferred from the
        checkpoint's own scaler: it reproduces the saved rho mean)."""
        ws, temp, prs, hum = raw["wind_speed"], raw["temp"], raw["prs"], raw["hum%"]
        rho = prs * 100.0 / (GAS_CONSTANT_DRY_AIR * (temp + 273.15))
        return {
            "wind_speed": ws,
            "temp": temp,
            "prs": prs,
            "hum%": hum,
            "ws2": ws ** 2,
            "ws3": ws ** 3,
            "rho": rho,
            "rho_ws3": rho * ws ** 3,
        }

    def predict(self, raw):
        """Returns kW."""
        feats = self.engineer(raw)
        features = [feats[c] for c in self.feature_cols]
        return WIND_OUTPUT_TO_KW * _forward(
            self.net, features, self.x_mean, self.x_std, self.y_mean, self.y_std
        )


def load_models():
    """Returns (solar_model, wind_model). Raises if either is unusable."""
    return SolarModel(), WindModel()