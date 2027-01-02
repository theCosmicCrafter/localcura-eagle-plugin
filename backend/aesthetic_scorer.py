"""
Real aesthetic scoring: CLIP ViT-L/14 embeddings + the LAION improved
aesthetic predictor MLP.

Replaces LLM-invented aesthetic numbers with a consistent measured score
(1-10 scale, same scale the plugin already expects). Weights download once
into models/aesthetic/ on first use; everything degrades gracefully to the
LLM-reported score when unavailable.
"""

import logging
import os
import threading
from pathlib import Path
from typing import List, Optional

import requests

logger = logging.getLogger("localcura")

PREDICTOR_URL = (
    "https://github.com/christophschuhmann/improved-aesthetic-predictor/"
    "raw/main/sac+logos+ava1-l14-linearMSE.pth"
)
CLIP_MODEL = "ViT-L-14"
# laion2b weights are plain state dicts — the 'openai' weights are TorchScript
# and torch.jit.load no longer exists in torch >= 2.16. This is also the
# standard pairing for the LAION aesthetic predictor across community tooling.
CLIP_PRETRAINED = "laion2b_s32b_b82k"

try:
    import torch
    from torch import nn
    import open_clip
    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False


def _default_model_dir() -> Path:
    # models/ sits next to backend/ in the project root
    return Path(__file__).resolve().parent.parent / "models" / "aesthetic"


class AestheticScorer:
    """Lazy-loading, thread-safe aesthetic scorer. Score range ~1-10."""

    def __init__(self, model_dir: Optional[Path] = None):
        self.model_dir = Path(model_dir) if model_dir else _default_model_dir()
        self._lock = threading.Lock()
        self._model = None
        self._preprocess = None
        self._head = None
        self._device = "cpu"
        self._load_attempted = False
        self._load_error: Optional[str] = None

    def _build_head(self):
        """Exact architecture of the LAION improved aesthetic predictor."""
        return nn.Sequential(
            nn.Linear(768, 1024),
            nn.Dropout(0.2),
            nn.Linear(1024, 128),
            nn.Dropout(0.2),
            nn.Linear(128, 64),
            nn.Dropout(0.1),
            nn.Linear(64, 16),
            nn.Linear(16, 1),
        )

    def _download_predictor(self, target: Path) -> bool:
        try:
            logger.info("Downloading aesthetic predictor weights (~4 MB)...")
            resp = requests.get(PREDICTOR_URL, timeout=120)
            resp.raise_for_status()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resp.content)
            return True
        except Exception as e:
            self._load_error = f"predictor download failed: {e}"
            logger.warning(self._load_error)
            return False

    def _load(self) -> bool:
        """Load CLIP + predictor head once. Returns True when ready."""
        if self._load_attempted:
            return self._model is not None
        self._load_attempted = True

        if not HAVE_TORCH:
            self._load_error = "torch/open_clip not installed"
            logger.info("Aesthetic scoring disabled: %s", self._load_error)
            return False

        try:
            self.model_dir.mkdir(parents=True, exist_ok=True)
            self._device = "cuda" if torch.cuda.is_available() else "cpu"

            predictor_path = self.model_dir / "aesthetic_predictor.pth"
            if not predictor_path.exists() and not self._download_predictor(predictor_path):
                return False

            logger.info(
                "Loading CLIP %s (%s) for aesthetic scoring on %s — first run "
                "downloads ~900 MB of weights...",
                CLIP_MODEL, CLIP_PRETRAINED, self._device,
            )
            model, _, preprocess = open_clip.create_model_and_transforms(
                CLIP_MODEL,
                pretrained=CLIP_PRETRAINED,
                cache_dir=str(self.model_dir),
                device=self._device,
            )
            model.eval()

            head = self._build_head()
            state = torch.load(predictor_path, map_location=self._device, weights_only=True)
            # The upstream checkpoint wraps the MLP in a container module, so
            # keys carry a "layers." prefix that a bare Sequential lacks.
            state = {
                (k[len("layers."):] if k.startswith("layers.") else k): v
                for k, v in state.items()
            }
            head.load_state_dict(state)
            head.to(self._device)
            head.eval()

            self._model = model
            self._preprocess = preprocess
            self._head = head
            logger.info("Aesthetic scorer ready (%s)", self._device)
            return True
        except Exception as e:
            self._load_error = str(e)
            logger.warning("Aesthetic scorer unavailable: %s", e)
            return False

    def available(self) -> bool:
        return self._load()

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    def score_batch(self, images: List) -> Optional[List[float]]:
        """Score a batch of PIL images. Returns None when unavailable."""
        if not images:
            return []
        with self._lock:
            if not self._load():
                return None
            try:
                tensors = [self._preprocess(img.convert("RGB")) for img in images]
                batch = torch.stack(tensors).to(self._device)
                with torch.no_grad():
                    features = self._model.encode_image(batch)
                    features = features / features.norm(dim=-1, keepdim=True)
                    raw = self._head(features.float()).squeeze(-1)
                scores = [max(1.0, min(10.0, float(s))) for s in raw.cpu()]
                return scores
            except Exception as e:
                logger.warning("Aesthetic scoring failed: %s", e)
                return None

    def embed_batch(self, images: List) -> Optional[list]:
        """Unit-normalized CLIP embeddings for a batch of PIL images.

        Same extraction the scorer performs — reused for semantic
        similarity so near-duplicate detection rides for free.
        Returns None when unavailable.
        """
        if not images:
            return []
        with self._lock:
            if not self._load():
                return None
            try:
                tensors = [self._preprocess(img.convert("RGB")) for img in images]
                batch = torch.stack(tensors).to(self._device)
                with torch.no_grad():
                    features = self._model.encode_image(batch)
                    features = features / features.norm(dim=-1, keepdim=True)
                return features.cpu().tolist()
            except Exception as e:
                logger.warning("CLIP embedding failed: %s", e)
                return None

    def score(self, image) -> Optional[float]:
        """Score a single PIL image (1-10). None when unavailable."""
        scores = self.score_batch([image])
        if not scores:
            return None
        return round(scores[0], 1)


_scorer: Optional[AestheticScorer] = None
_scorer_lock = threading.Lock()


def get_scorer() -> AestheticScorer:
    global _scorer
    with _scorer_lock:
        if _scorer is None:
            env_dir = os.getenv("AESTHETIC_MODEL_DIR")
            _scorer = AestheticScorer(Path(env_dir) if env_dir else None)
        return _scorer
