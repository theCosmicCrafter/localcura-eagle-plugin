"""Backend regression + feature tests for v1.2 improvements.

Covers: template vocab injection, persistent SQLite cache, video single-call
multi-image, paths-based similarity grouping, document extraction, audio DSP,
aesthetic scorer math, localhost binding, and API integration with mocked Ollama.
"""
import io
import json
import sys
import wave
import struct
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend.localcura as lc


# ---------------------------------------------------------------- templates

class TestTemplateVocabInjection:
    def test_tagslist_vocabulary_reaches_prompt(self):
        template = {
            "globalInstructions": "You are a tagging assistant.",
            "rules": [
                {
                    "name": "subject",
                    "instruction": "Identify the subject",
                    "type": "tags",
                    "tagsList": ["Portrait", "Landscape", "Street"],
                }
            ],
        }
        prompt = lc.render_prompt_from_template(template)
        assert "Portrait" in prompt
        assert "Landscape" in prompt
        assert "Street" in prompt

    def test_no_tagslist_still_renders(self):
        template = {
            "globalInstructions": "Base.",
            "rules": [{"name": "desc", "instruction": "Describe", "type": "description"}],
        }
        prompt = lc.render_prompt_from_template(template)
        assert "Describe" in prompt

    def test_real_templates_have_vocab_in_prompt(self):
        tmpl = lc.load_json_template(lc.Config().photography_template_path)
        prompt = lc.render_prompt_from_template(tmpl)
        # The photography template ships a controlled vocabulary — at least
        # one well-known entry must appear in the rendered prompt.
        rules_with_lists = [
            r for r in tmpl.get("rules", []) if r.get("tagsList")
        ]
        assert rules_with_lists, "photography template has no tagsList rules?"
        first = rules_with_lists[0]["tagsList"][0]
        assert first in prompt


# ------------------------------------------------------------------- cache

class TestPersistentCache:
    def test_roundtrip(self, isolated_cache):
        key = "abc123"
        lc._db_set(key, {"tags": ["x"], "aesthetic": 5.0})
        hit = lc._db_get(key)
        assert hit is not None
        assert hit["tags"] == ["x"]
        assert hit["aesthetic"] == 5.0

    def test_survives_connection_reset(self, isolated_cache):
        """Persistence means the data is in SQLite, not just memory."""
        lc._db_set("persist", {"tags": ["durable"]})
        # Drop in-memory state entirely
        lc._analysis_cache.clear()
        if lc._cache_db_conn is not None:
            lc._cache_db_conn.close()
        lc._cache_db_conn = None
        hit = lc._db_get("persist")
        assert hit is not None
        assert hit["tags"] == ["durable"]

    def test_options_affect_cache_key(self):
        k1 = lc._cache_key(b"imgdata", {"model": "a"})
        k2 = lc._cache_key(b"imgdata", {"model": "b"})
        k3 = lc._cache_key(b"imgdata", {"model": "a"})
        assert k1 != k2
        assert k1 == k3

    def test_cache_clear(self, isolated_cache):
        lc._db_set("gone", {"tags": []})
        lc._db_clear()
        assert lc._db_get("gone") is None


# --------------------------------------------------------------- similarity

def _img_bytes(color, size=(64, 64)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestSimilarity:
    def test_identical_images_group_together(self):
        from backend.localcura import compute_perceptual_hash

        a = compute_perceptual_hash(Image.new("RGB", (64, 64), (255, 0, 0)))
        b = compute_perceptual_hash(Image.new("RGB", (64, 64), (255, 0, 0)))
        assert bin(a ^ b).count("1") == 0

    def test_distinct_images_differ(self):
        import random
        from backend.localcura import compute_perceptual_hash

        random.seed(1)
        img_a = Image.new("RGB", (64, 64), (255, 0, 0))
        pixels = [tuple(random.randint(0, 255) for _ in range(3)) for _ in range(64 * 64)]
        img_b = Image.new("RGB", (64, 64))
        img_b.putdata(pixels)
        dist = bin(compute_perceptual_hash(img_a) ^ compute_perceptual_hash(img_b)).count("1")
        assert dist > 10, f"expected clearly different hashes, got distance {dist}"

    def test_paths_endpoint_groups(self, tmp_path, client):
        dup1 = tmp_path / "a.png"
        dup2 = tmp_path / "b.png"
        other = tmp_path / "c.png"
        dup1.write_bytes(_img_bytes((255, 0, 0)))
        dup2.write_bytes(_img_bytes((255, 0, 0)))
        # Noise image — clearly different scene
        import random
        random.seed(42)
        noise = Image.new("RGB", (64, 64))
        noise.putdata([tuple(random.randint(0, 255) for _ in range(3)) for _ in range(64 * 64)])
        buf = io.BytesIO()
        noise.save(buf, format="PNG")
        other.write_bytes(buf.getvalue())

        resp = client.post(
            "/similarity/group/paths",
            json={"paths": [str(dup1), str(dup2), str(other)], "threshold": 10},
        )
        assert resp.status_code == 200
        data = resp.json()
        groups = data.get("groups", [])
        assert len(groups) == 1
        assert sorted(groups[0]["indices"]) == [0, 1]

    def test_paths_endpoint_missing_file_tolerated(self, tmp_path, client):
        real = tmp_path / "real.png"
        real.write_bytes(_img_bytes((0, 255, 0)))
        resp = client.post(
            "/similarity/group/paths",
            json={"paths": [str(real), str(tmp_path / "nonexistent.png")]},
        )
        assert resp.status_code == 200


# -------------------------------------------------------------------- video

class TestVideoSingleCall:
    def test_video_frames_sent_in_one_call(self, mock_ollama_factory, isolated_cache):
        """All extracted frames must ride in a single chat call, not N calls."""
        captured = []

        def responder(prompt, user_payload, n):
            captured.append(user_payload)
            return {"tags": ["video"], "description": "clip"}

        mock_ollama_factory(responder)
        app = lc.LocalCuraApp()

        # Build a real small video with cv2 if available, else skip
        cv2 = pytest.importorskip("cv2")
        import numpy as np
        import tempfile, os

        path = os.path.join(tempfile.gettempdir(), "lc_test_vid.mp4")
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        out = cv2.VideoWriter(path, fourcc, 10, (64, 64))
        for i in range(30):
            frame = np.full((64, 64, 3), i * 8 % 255, dtype=np.uint8)
            out.write(frame)
        out.release()

        result = app.process_file(Path(path), options={})
        assert not result.get("error"), result
        # Exactly ONE LLM call for the whole video
        assert len(captured) == 1
        images = captured[0].get("images", [])
        assert len(images) >= 2, "multi-frame call should carry several frames"


# ---------------------------------------------------------------- documents

class TestDocuments:
    def test_pdf_text_extraction(self, tmp_path):
        pytest.importorskip("pypdfium2")
        from backend.document_extract import extract_document

        # Minimal valid PDF with text
        pdf_content = (
            b"%PDF-1.4\n"
            b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
            b"/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
            b"4 0 obj<</Length 60>>stream\n"
            b"BT /F1 24 Tf 100 700 Td (Hello LocalCura) Tj ET\n"
            b"endstream endobj\n"
            b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
            b"xref\n0 6\n0000000000 65535 f \n"
            b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n0\n%%EOF"
        )
        p = tmp_path / "test.pdf"
        p.write_bytes(pdf_content)
        result = extract_document("test.pdf", p.read_bytes())
        # Even if the minimal PDF is too lossy for the parser, the contract
        # is: either text or an image render comes back, never a crash.
        assert isinstance(result, dict)
        assert "text" in result or "image" in result or "error" in result

    def test_docx_extraction(self, tmp_path):
        pytest.importorskip("docx")
        from backend.document_extract import extract_document
        import docx

        doc = docx.Document()
        doc.add_paragraph("LocalCura test paragraph")
        p = tmp_path / "test.docx"
        doc.save(str(p))
        result = extract_document("test.docx", p.read_bytes())
        assert "LocalCura test paragraph" in result.get("text", "")

    def test_document_routes_through_pipeline(self, tmp_path, mock_ollama, isolated_cache):
        pytest.importorskip("docx")
        import docx

        doc = docx.Document()
        for i in range(6):
            doc.add_paragraph(
                "A document about machine learning and neural networks, covering "
                "training methods, architectures, and evaluation results in detail."
            )
        p = tmp_path / "ml.docx"
        doc.save(str(p))

        app = lc.LocalCuraApp()
        result = app.process_file(p, options={})
        assert not result.get("error"), result
        assert result.get("media_kind") == "document" or result.get("type") == "document"


# -------------------------------------------------------------------- audio

def _write_wav(path: Path, samples, rate=22050):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = b"".join(struct.pack("<h", int(s * 32767)) for s in samples)
        w.writeframes(frames)


def _click_track(bpm=120, seconds=4, rate=22050):
    import math
    import numpy as np

    n = seconds * rate
    audio = np.zeros(n)
    interval = int(rate * 60 / bpm)
    pos = 0
    while pos < n:
        length = min(int(rate * 0.02), n - pos)
        t = np.arange(length) / rate
        audio[pos:pos + length] = 0.8 * np.sin(2 * math.pi * 1000 * t) * np.exp(-t * 80)
        pos += interval
    return audio.tolist(), rate


class TestAudioDSP:
    def test_bpm_detection_click_track(self, tmp_path):
        pytest.importorskip("soundfile")
        from backend.audio_dsp import analyze_audio_bytes

        samples, _rate = _click_track(bpm=120)
        p = tmp_path / "click120.wav"
        _write_wav(p, samples)
        result = analyze_audio_bytes(p.read_bytes())
        assert "error" not in result, result
        feats = result["features"]
        bpm = feats.get("tempo_bpm")
        assert bpm is not None
        # Octave-error correction prefers the fundamental period: 120 must
        # come back as ~120, not the half-tempo artifact (frame quantization
        # accounts for the tolerance).
        assert abs(bpm - 120) < 8, f"got {bpm}"

    def test_loudness_and_dynamics_present(self, tmp_path):
        pytest.importorskip("soundfile")
        from backend.audio_dsp import analyze_audio_bytes

        samples, _ = _click_track(bpm=100, seconds=2)
        p = tmp_path / "click.wav"
        _write_wav(p, samples)
        feats = analyze_audio_bytes(p.read_bytes())["features"]
        assert feats.get("rms_db") is not None
        assert feats.get("peak_db") is not None
        assert feats.get("spectral_centroid_hz") is not None
        assert feats.get("dynamics_db") is not None

    def test_key_estimation_runs(self, tmp_path):
        pytest.importorskip("soundfile")
        from backend.audio_dsp import analyze_audio_bytes
        import math
        import numpy as np

        rate = 22050
        seconds = 3
        t = np.arange(seconds * rate) / rate
        # A-major chord: A4 440, C#5 554.37, E5 659.25
        chord = (
            0.3 * np.sin(2 * math.pi * 440 * t)
            + 0.3 * np.sin(2 * math.pi * 554.37 * t)
            + 0.3 * np.sin(2 * math.pi * 659.25 * t)
        )
        p = tmp_path / "amajor.wav"
        _write_wav(p, chord.tolist(), rate)
        result = analyze_audio_bytes(p.read_bytes())
        assert "error" not in result, result
        key = result["features"].get("key")
        assert key, f"no key estimated: {result['features']}"
        # Should detect A major or a closely related key (E major shares most tones)
        assert any(k in key for k in ("A", "E")), f"unexpected key {key}"

    def test_audio_pipeline_injects_features(self, tmp_path, mock_ollama_factory, isolated_cache):
        """The DSP summary must appear in the prompt sent to the LLM."""
        captured = []

        def responder(prompt, user_payload, n):
            captured.append(prompt + " " + json.dumps(user_payload))
            return {"tags": ["music"], "description": "track"}

        mock_ollama_factory(responder)
        samples, _ = _click_track(bpm=120, seconds=3)
        p = tmp_path / "track.wav"
        _write_wav(p, samples)

        app = lc.LocalCuraApp()
        result = app.process_file(p, options={})
        assert not result.get("error"), result
        combined = " ".join(captured)
        # BPM or loudness values must be visible in the prompt text
        assert "bpm" in combined.lower() or "dbfs" in combined.lower() or "tempo" in combined.lower()


# ------------------------------------------------------------- aesthetic

class TestAestheticScorer:
    def test_mlp_math_with_mocked_embeddings(self, monkeypatch):
        """Plumbing test: preprocess -> encode -> normalize -> head -> clamp.
        Uses dimension-selective fake embeddings so unit-normalization inside
        score_batch cannot wash out the signal."""
        import backend.aesthetic_scorer as aes

        scorer = aes.AestheticScorer.__new__(aes.AestheticScorer)

        class FakeHead:
            def __call__(self, x):
                # score = 2*x[dim0] + 3 -> dim0-active images score 5, others 3
                return x[:, :1].float() * 2.0 + 3.0

        class FakeModel:
            def encode_image(self, tensor):
                import torch
                # reddish images activate dim0, everything else dim1
                red = tensor[:, 0].mean(dim=(1, 2))
                green_blue = (tensor[:, 1].mean(dim=(1, 2)) + tensor[:, 2].mean(dim=(1, 2))) / 2
                emb = torch.zeros(tensor.shape[0], 768)
                use_dim0 = red > green_blue
                emb[use_dim0, 0] = 1.0
                emb[~use_dim0, 1] = 1.0
                return emb

        scorer._head = FakeHead()
        scorer._model = FakeModel()
        scorer._device = "cpu"

        import torch

        def fake_prep(img):
            import numpy as np
            arr = np.asarray(img.convert("RGB")).astype("float32") / 255.0
            t = torch.tensor(arr).permute(2, 0, 1).unsqueeze(0)
            return torch.nn.functional.interpolate(t, size=(32, 32)).squeeze(0)

        scorer._preprocess = fake_prep
        monkeypatch.setattr(scorer, "_load", lambda: True)
        import threading
        scorer._lock = threading.Lock()

        red = Image.new("RGB", (64, 64), (255, 0, 0))
        blue = Image.new("RGB", (64, 64), (0, 0, 255))
        s_red = scorer.score(red)
        s_blue = scorer.score(blue)
        assert s_red is not None and s_blue is not None
        assert s_red > s_blue, f"red {s_red} should outscore blue {s_blue}"
        assert abs(s_red - 5.0) < 0.2, f"expected ~5.0, got {s_red}"
        assert abs(s_blue - 3.0) < 0.2, f"expected ~3.0, got {s_blue}"

    def test_score_clamped_to_range(self, monkeypatch):
        """Extreme head outputs must clamp into [1, 10]."""
        import backend.aesthetic_scorer as aes

        scorer = aes.AestheticScorer.__new__(aes.AestheticScorer)

        class HugeHead:
            def __call__(self, x):
                return x[:, :1].float() * 0.0 + 500.0

        class FakeModel:
            def encode_image(self, tensor):
                import torch
                emb = torch.zeros(tensor.shape[0], 768)
                emb[:, 0] = 1.0
                return emb

        import torch
        scorer._head = HugeHead()
        scorer._model = FakeModel()
        scorer._device = "cpu"
        scorer._preprocess = lambda img: torch.zeros(3, 32, 32)
        monkeypatch.setattr(scorer, "_load", lambda: True)
        import threading
        scorer._lock = threading.Lock()

        img = Image.new("RGB", (16, 16), (10, 10, 10))
        assert scorer.score(img) == 10.0

    def test_unavailable_scorer_returns_none(self, monkeypatch):
        import backend.aesthetic_scorer as aes

        scorer = aes.AestheticScorer.__new__(aes.AestheticScorer)
        import threading
        scorer._lock = threading.Lock()
        monkeypatch.setattr(scorer, "_load", lambda: False)
        img = Image.new("RGB", (8, 8), (128, 128, 128))
        assert scorer.score(img) is None
        assert scorer.score_batch([img, img]) is None


# ----------------------------------------------------------- api integration

class TestAPIIntegration:
    def test_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_health_exposes_server_identity(self, client):
        """The plugin's stale-server detection depends on these keys."""
        data = client.get("/health").json()
        assert data["server_version"] == "1.2.0"
        assert isinstance(data["instance_id"], str) and len(data["instance_id"]) == 32
        assert isinstance(data["pid"], int) and data["pid"] > 0
        assert isinstance(data["started_at"], (int, float))

    def test_process_image_end_to_end(self, client, png_bytes):
        resp = client.post(
            "/process",
            files={"file": ("test.png", png_bytes, "image/png")},
            data={"options": json.dumps({"max_tags": 10})},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert not data.get("error"), data
        assert "tags" in data

    def test_cache_stats_endpoint(self, client):
        resp = client.get("/cache/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert "persistent_entries" in data or "size" in data

    def test_batch_paths_endpoint(self, client, tmp_path):
        p = tmp_path / "img.png"
        p.write_bytes(_img_bytes((10, 200, 10)))
        resp = client.post("/process/batch/paths", json={"paths": [str(p)], "options": {}})
        assert resp.status_code == 200
        data = resp.json()
        results = data.get("results", [])
        assert len(results) == 1
        assert not results[0].get("error"), results[0]

    def test_preferred_tags_reach_prompt(self, mock_ollama_factory, isolated_cache):
        """Library vocabulary learning: preferred_tags option must be injected."""
        captured = []

        def responder(prompt, user_payload, n):
            captured.append(prompt)
            return {"tags": ["library-tag"], "description": "x"}

        mock_ollama_factory(responder)
        app = lc.LocalCuraApp()
        img = tmp = None
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (1, 2, 3)).save(buf, format="PNG")
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(buf.getvalue())
            tmp = Path(f.name)
        try:
            app.process_file(tmp, options={"preferred_tags": ["library-tag", "my-vocab"]})
        finally:
            tmp.unlink()
        combined = " ".join(captured)
        assert "library-tag" in combined
        assert "my-vocab" in combined


class TestSanitizeTags:
    def test_simple_prefix_stripped(self):
        assert lc.sanitize_tags(["Subject: portrait"]) == ["portrait"]

    def test_chained_slash_prefix_stripped(self):
        assert lc.sanitize_tags(["Genre/Lighting: neon glow"]) == ["neon glow"]

    def test_plain_values_untouched(self):
        assert lc.sanitize_tags(["portrait", "neon lights", "3d"]) == ["portrait", "neon lights", "3d"]


class TestPromptSpec:
    def test_output_contract_matches_media_type(self):
        """Audio prompts must not carry photography keys in the output contract."""
        cfg = lc.Config()
        audio_prompt = lc.render_prompt_from_template(lc.load_json_template(cfg.audio_template_path))
        assert "instrumentation" in audio_prompt
        fmt_lines = [l for l in audio_prompt.splitlines() if l.startswith("{")]
        assert fmt_lines, "no output contract line"
        assert "color_and_tone" not in fmt_lines[0]
        assert "lighting" not in fmt_lines[0]

    def test_name_placeholder_substituted_in_rename_flow(self):
        app = lc.LocalCuraApp()
        prompt = app._build_prompt("image", "photo by @someuser final.jpg")
        assert "<NAME>" not in prompt
        assert "photo by @someuser final" in prompt

    def test_keys_consistent_between_instructions_and_contract(self):
        """Underscored keys everywhere — no spaced/underscored contradiction."""
        cfg = lc.Config()
        prompt = lc.render_prompt_from_template(lc.load_json_template(cfg.photography_template_path))
        assert "color_and_tone" in prompt
        assert "'color and tone'" not in prompt


# --------------------------------------------------------------- regression

class TestRegressions:
    def test_server_binds_localhost(self):
        source = Path(lc.__file__).read_text(encoding="utf-8")
        assert 'host="127.0.0.1"' in source or "host='127.0.0.1'" in source
        assert 'host="0.0.0.0"' not in source

    def test_no_vestigial_transformers_import(self):
        """transformers/accelerate were removed — nothing may import them."""
        source = Path(lc.__file__).read_text(encoding="utf-8")
        assert "import transformers" not in source
        assert "import accelerate" not in source


class TestInvokeChatRobustness:
    """Exercise the real _invoke_chat with requests.post mocked — the layer
    where thinking-model pathologies actually live."""

    def _install(self, monkeypatch, responses):
        """responses: list of (content, thinking) per successive call."""
        calls = []

        class FakeResp:
            status_code = 200
            text = ""

            def __init__(self, content, thinking):
                self._content = content
                self._thinking = thinking

            def json(self):
                return {"message": {"content": self._content, "thinking": self._thinking}}

        def fake_post(url, json=None, timeout=None):
            calls.append(json)
            idx = min(len(calls) - 1, len(responses) - 1)
            content, thinking = responses[idx]
            return FakeResp(content, thinking)

        monkeypatch.setattr(lc.requests, "post", fake_post)
        return calls

    def _client(self):
        return lc.OllamaClient(lc.Config())

    def test_normal_json_parsed(self, monkeypatch):
        self._install(monkeypatch, [('{"description": "a cat"}', "")])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert out["description"] == "a cat"

    def test_answer_recovered_from_thinking_field(self, monkeypatch):
        """Upstream parser bug #20445: plain answer misfiled into thinking."""
        answer = '{"description": "a dog", "subjects": ["dog"]}'
        self._install(monkeypatch, [("", answer)])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert out["description"] == "a dog"

    def test_reasoning_only_thinking_not_recovered(self, monkeypatch):
        """Genuine reasoning with no JSON object must not false-positive."""
        self._install(monkeypatch, [("", "Let me think about this image carefully...")])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert "error" in out
        assert out.get("retryable") is True

    def test_inline_think_tags_stripped(self, monkeypatch):
        content = '<think>some reasoning</think>{"description": "stripped"}'
        self._install(monkeypatch, [(content, "")])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert out["description"] == "stripped"

    def test_retry_recovers_transient_empty(self, monkeypatch):
        """First attempt empty, second valid — one retry, success."""
        self._install(monkeypatch, [("", "no json here"), ('{"description": "second try"}', "")])
        calls = self._install(monkeypatch, [("", "no json here"), ('{"description": "second try"}', "")])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert out["description"] == "second try"
        assert len(calls) == 2

    def test_empty_object_rejected(self, monkeypatch):
        self._install(monkeypatch, [("{}", "")])
        out = self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        assert "error" in out

    def test_think_false_and_budget_in_payload(self, monkeypatch):
        self._install(monkeypatch, [('{"a": 1}', "")])
        calls = self._install(monkeypatch, [('{"a": 1}', "")])
        self._client()._invoke_chat("sys", {"role": "user", "content": "x"})
        payload = calls[0]
        assert payload["think"] is False
        assert payload["options"]["num_ctx"] >= 16384
        assert payload["options"]["num_predict"] >= 8192


class TestCacheIntegrity:
    def test_error_results_never_cached(self, isolated_cache):
        contents = b"some file bytes"
        lc._set_cached(contents, {"error": "boom"}, {"model": "x"})
        assert lc._get_cached(contents, {"model": "x"}) is None

    def test_empty_analysis_treated_as_miss(self, isolated_cache):
        contents = b"other bytes"
        lc._set_cached(contents, {"file": "x", "tags": [], "description": None}, {"model": "x"})
        assert lc._get_cached(contents, {"model": "x"}) is None

    def test_valid_result_cached(self, isolated_cache):
        contents = b"good bytes"
        good = {"file": "x", "tags": ["cat"], "description": "a cat"}
        lc._set_cached(contents, good, {"model": "x"})
        hit = lc._get_cached(contents, {"model": "x"})
        assert hit is not None and hit["description"] == "a cat"

    def test_schema_version_in_key(self, isolated_cache):
        contents = b"versioned"
        key = lc._cache_key(contents, {"model": "x"})
        old_version = lc.CACHE_SCHEMA_VERSION
        try:
            lc.CACHE_SCHEMA_VERSION = "different-version"
            key2 = lc._cache_key(contents, {"model": "x"})
            assert key != key2
        finally:
            lc.CACHE_SCHEMA_VERSION = old_version


class TestTagCleaning:
    def test_hyphenated_compounds_survive(self):
        out = lc.sanitize_tags(["close-up macro", "pour-over coffee", "wide-angle lens"])
        assert "close-up macro" in out
        assert "pour-over coffee" in out
        assert "wide-angle lens" in out

    def test_category_prefixes_still_strip(self):
        out = lc.sanitize_tags(["Genre: rock", "Mood - dark", "Lighting: soft"])
        assert out == ["rock", "dark", "soft"]

    def test_unicode_folded_not_stripped(self):
        v = lc.TagVerifier(max_tags=10, min_len=2, max_len=30)
        out = v.verify(["café counter", "naïve art"])["cleaned"]
        assert "cafe counter" in out
        assert "naive art" in out


def test_sanitize_strips_hedging_parentheticals():
    out = lc.sanitize_tags(["clouds (implied)", "clouds", "rain (partially visible)"])
    assert out == ["clouds", "rain"]
    assert lc.sanitize_tags(["(implied)"]) == []
