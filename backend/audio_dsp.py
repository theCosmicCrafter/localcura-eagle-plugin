"""
Signal-level audio feature extraction using numpy-only DSP.

Computes measured musical/perceptual features (tempo, key, loudness,
brightness, dynamics) so the LLM reasons about real signal properties
instead of guessing from file metadata.
"""

from io import BytesIO
from typing import Any, Dict, Optional

import numpy as np
import soundfile as sf

# Cap analysis length — musical features are stable within a minute and
# long files otherwise blow up memory/time.
MAX_ANALYSIS_SECONDS = 60.0

N_FFT = 2048
HOP = 512

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Krumhansl-Schmuckler key profiles
MAJOR_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def _stft_magnitude(x: np.ndarray, n_fft: int = N_FFT, hop: int = HOP) -> np.ndarray:
    """Magnitude STFT, frames x frequency bins. Pads short inputs."""
    if len(x) < n_fft:
        x = np.pad(x, (0, n_fft - len(x)))
    n_frames = 1 + (len(x) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n_frames)[:, None]
    window = np.hanning(n_fft).astype(np.float32)
    framed = x[idx] * window
    return np.abs(np.fft.rfft(framed, axis=1))


def estimate_tempo(S: np.ndarray, sr: int, hop: int = HOP) -> Optional[float]:
    """Tempo in BPM via spectral-flux onset autocorrelation."""
    if S.shape[0] < 8:
        return None
    diff = np.diff(S, axis=0)
    diff[diff < 0] = 0.0
    flux = diff.sum(axis=1)
    if flux.std() < 1e-6:
        return None  # no onsets — silence or a steady tone

    # Reject content with no real transients: steady tones produce non-zero
    # flux from numerical noise, but it is a negligible fraction of the
    # sustained spectral magnitude. Measured flux_std/frame_mag: steady
    # chord ~0.0025, quiet beat under a loud pad ~0.005, music with a beat
    # ~0.02, click track ~2.3.
    frame_mag_mean = float(S.sum(axis=1).mean())
    onset_strength = float(flux.std()) / (frame_mag_mean + 1e-12)
    if onset_strength < 0.004:
        return None

    flux = flux - flux.mean()
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    if ac[0] <= 0:
        return None
    ac = ac / ac[0]

    frames_per_sec = sr / hop
    min_lag = max(1, int((60.0 / 240.0) * frames_per_sec))  # 240 BPM ceiling
    max_lag = min(len(ac) - 1, int((60.0 / 40.0) * frames_per_sec))  # 40 BPM floor
    if max_lag <= min_lag:
        return None
    window = ac[min_lag:max_lag]
    best = int(np.argmax(window)) + min_lag
    if window.max() < 0.3:
        return None  # no meaningful periodicity (white noise peaks ~0.06)

    # Octave-error correction: a signal periodic at T also correlates at 2T,
    # so the strongest peak can land on double the true lag (half the true
    # tempo). If the half-lag correlates nearly as well, the shorter period
    # is the fundamental. Iterate once more for the 4x case.
    def _peak_near(lag: int) -> float:
        lo = max(min_lag, lag - 1)
        hi = min(len(ac) - 1, lag + 1)
        return float(ac[lo:hi + 1].max()) if hi >= lo else 0.0

    for _ in range(2):
        half = best // 2
        if half < min_lag:
            break
        if _peak_near(half) >= 0.55 * float(ac[best]):
            best = half
        else:
            break

    return round(60.0 * frames_per_sec / best, 1)


def spectral_flatness(S: np.ndarray) -> float:
    """Mean spectral flatness — 1.0 is white noise, ~0 is tonal."""
    mean_spec = S.mean(axis=0) + 1e-12
    gm = float(np.exp(np.log(mean_spec).mean()))
    am = float(mean_spec.mean())
    return gm / (am + 1e-12)


def estimate_key(S: np.ndarray, sr: int) -> Optional[str]:
    """Key estimate via chroma + Krumhansl-Schmuckler templates."""
    # Percussive/noisy content has no meaningful key — chroma on broadband
    # noise produces garbage. Measured: tonal ~0.00-0.01, click track ~0.13,
    # white noise ~1.0.
    if spectral_flatness(S) > 0.08:
        return None

    freqs = np.fft.rfftfreq(N_FFT, 1.0 / sr)
    mask = (freqs >= 55.0) & (freqs <= 4000.0)
    if not mask.any():
        return None
    band = freqs[mask]
    midi = 69 + 12 * np.log2(band / 440.0)
    classes = np.mod(np.round(midi), 12).astype(int)

    mag = S[:, mask].sum(axis=0)
    chroma = np.zeros(12)
    for c in range(12):
        chroma[c] = mag[classes == c].sum()
    total = chroma.sum()
    if total <= 0:
        return None
    chroma = chroma / total

    # Correlate against all rotations of both templates
    best_corr, best_key = -1.0, None
    chroma_c = chroma - chroma.mean()
    denom = np.sqrt((chroma_c ** 2).sum())
    if denom <= 0:
        return None
    for template, mode in ((MAJOR_PROFILE, "major"), (MINOR_PROFILE, "minor")):
        tmpl_c = template - template.mean()
        for rotation in range(12):
            rotated = np.roll(tmpl_c, rotation)
            corr = float((chroma_c * rotated).sum() / (denom * np.sqrt((rotated ** 2).sum()) + 1e-12))
            if corr > best_corr:
                best_corr = corr
                best_key = f"{NOTE_NAMES[rotation]} {mode}"
    # Weak correlation means atonal content (speech, noise) — don't claim a key
    if best_corr < 0.3:
        return None
    return best_key


def spectral_brightness(S: np.ndarray, sr: int) -> Optional[float]:
    """Mean spectral centroid in Hz — perceptual brightness."""
    freqs = np.fft.rfftfreq(N_FFT, 1.0 / sr)
    total = S.sum()
    if total <= 0:
        return None
    centroid = float((S * freqs[None, :]).sum() / total)
    return round(centroid, 1)


def loudness_and_dynamics(x: np.ndarray, sr: int) -> Dict[str, float]:
    """RMS/peak loudness in dBFS plus a short-term dynamics estimate."""
    out: Dict[str, float] = {}
    peak = float(np.abs(x).max()) if len(x) else 0.0
    rms = float(np.sqrt(np.mean(x ** 2))) if len(x) else 0.0
    eps = 1e-12
    out["rms_db"] = round(20 * np.log10(rms + eps), 1)
    out["peak_db"] = round(20 * np.log10(peak + eps), 1)

    # Short-term loudness spread (100ms windows) — wide spread = dynamic material.
    # Windows below -60 dBFS are effectively silence and excluded, otherwise
    # quiet gaps would inflate the spread with noise-floor readings.
    win = max(1, int(sr * 0.1))
    n_win = len(x) // win
    if n_win >= 4:
        trimmed = x[: n_win * win].reshape(n_win, win)
        st_rms = np.sqrt((trimmed ** 2).mean(axis=1)) + eps
        st_db = 20 * np.log10(st_rms)
        audible = st_db[st_db > -60.0]
        if len(audible) >= 2:
            out["dynamics_db"] = round(float(np.percentile(audible, 95) - np.percentile(audible, 10)), 1)
        else:
            out["dynamics_db"] = 0.0
    else:
        out["dynamics_db"] = 0.0
    return out


def zero_crossing_rate(x: np.ndarray) -> float:
    if len(x) < 2:
        return 0.0
    signs = np.signbit(x)
    return float((signs[1:] != signs[:-1]).mean())


def analyze_audio_bytes(contents: bytes) -> Dict[str, Any]:
    """
    Decode audio bytes and compute signal-level features.

    Returns {"features": {...}, "summary": "..."} or {"error": "..."}.
    """
    try:
        data, sr = sf.read(BytesIO(contents), dtype="float32", always_2d=True)
    except Exception as e:
        return {"error": f"Audio decode failed: {e}"}

    if data.size == 0 or sr <= 0:
        return {"error": "Empty or invalid audio stream"}

    channels = data.shape[1]
    duration = len(data) / sr
    mono = data.mean(axis=1)

    cap = int(MAX_ANALYSIS_SECONDS * sr)
    if len(mono) > cap:
        mono = mono[:cap]

    S = _stft_magnitude(mono)

    feats: Dict[str, Any] = {
        "duration_s": round(duration, 1),
        "sample_rate": int(sr),
        "channels": int(channels),
    }
    feats.update(loudness_and_dynamics(mono, sr))

    bpm = estimate_tempo(S, sr)
    if bpm:
        feats["tempo_bpm"] = bpm
    key = estimate_key(S, sr)
    if key:
        feats["key"] = key
    centroid = spectral_brightness(S, sr)
    if centroid:
        feats["spectral_centroid_hz"] = centroid
    feats["zero_crossing_rate"] = round(zero_crossing_rate(mono), 4)

    # Human-readable summary for the LLM prompt
    parts = [
        f"Duration: {feats['duration_s']}s",
        f"Sample rate: {sr} Hz, Channels: {channels}",
        f"Loudness: {feats['rms_db']} dBFS RMS (peak {feats['peak_db']} dBFS)",
    ]
    dyn = feats["dynamics_db"]
    dyn_word = "very compressed/flat" if dyn < 4 else "moderate" if dyn < 10 else "highly dynamic"
    parts.append(f"Dynamics: {dyn} dB short-term spread ({dyn_word})")
    if bpm:
        parts.append(f"Tempo: ~{bpm} BPM (measured)")
    else:
        parts.append("Tempo: no clear beat periodicity (ambient, speech, or arrhythmic)")
    if key:
        parts.append(f"Estimated key: {key}")
    if centroid:
        if centroid < 1000:
            bright = "dark/muffled"
        elif centroid < 2000:
            bright = "warm"
        elif centroid < 3500:
            bright = "bright"
        else:
            bright = "very bright/harsh or noisy"
        parts.append(f"Brightness: {centroid} Hz centroid ({bright})")
    zcr = feats["zero_crossing_rate"]
    if zcr > 0.15:
        parts.append("High zero-crossing rate — noisy, percussive, or distorted content")

    return {"features": feats, "summary": "\n".join(parts)}
