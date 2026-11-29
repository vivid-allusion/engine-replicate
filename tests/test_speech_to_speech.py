"""Speech to speech: a sound with no words, and the cloned voice's reply."""

import sys
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

from engine_replicate import Engine, InputFile

from fake_client import FakeClient

AUD_DIR = Path(__file__).resolve().parent.parent / "engine_replicate/endpoints/AUD-Models"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt voice"
CLIP = "https://example.com/take.wav"


def test_sound_without_words_runs_and_keeps_the_cloned_voice(tmp_path):
    data = tomllib.loads((AUD_DIR / "voice-cloning.toml").read_text())
    profile = {**data["general"], "endpoint": data["endpoint"], "media_type": "audio"}
    preview = tmp_path / "preview.wav"
    preview.write_bytes(WAV)
    client = FakeClient()
    client.run.return_value = {
        "voice_id": "voice123",
        "preview": preview.as_uri(),
        "model": "speech-02-turbo",
    }
    sdk = MagicMock()
    sdk.Client.return_value = client
    engine = Engine(profile, tmp_path / "out", api_key="r8_test")
    engine._input_props_cache = {"voice_file": {"type": "string"}}
    item = InputFile(path=Path("take.md"), prompt="", reference_urls=[CLIP])

    with patch.dict(sys.modules, {"replicate": sdk}):
        [result] = engine.run([item])

    assert client.run.call_args.kwargs["input"] == {"voice_file": CLIP}
    assert result.status == "ok"
    assert result.path.read_bytes() == WAV
    assert result.path.with_suffix(".voice_id.txt").read_text() == "voice123\n"
    assert len(list((tmp_path / "out").iterdir())) == 2
