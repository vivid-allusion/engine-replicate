"""Text to speech: the words field and saving the sound."""

import tomllib
from pathlib import Path

import pytest

from engine_replicate import Engine, InputFile

AUD_DIR = Path(__file__).resolve().parent.parent / "engine_replicate/endpoints/AUD-Models"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt speech"
MP3 = b"ID3\x04\x00\x00speech"


def _engine(name, tmp_path, props):
    data = tomllib.loads((AUD_DIR / f"{name}.toml").read_text())
    profile = {**data.get("general", {}), "endpoint": data["endpoint"], "media_type": "audio"}
    engine = Engine(profile, tmp_path)
    engine._input_props_cache = {key: {"type": "string"} for key in props}
    return engine


@pytest.mark.parametrize(
    "name, words, props",
    [
        ("f5-tts", "gen_text", ["gen_text"]),
        ("seamless-communication", "input_text", ["input_text"]),
        ("voicecraft", "target_transcript", ["target_transcript"]),
        ("gemini-3.1-flash-tts", "text", ["text", "prompt"]),
        ("elevenlabs-v3", "prompt", ["prompt"]),
    ],
)
def test_words_go_to_the_models_own_field(tmp_path, name, words, props):
    engine = _engine(name, tmp_path, props)
    item = InputFile(path=Path("a.md"), prompt="hello", reference_urls=[])
    assert engine._build_replicate_input({}, "hello", item, "audio") == {words: "hello"}


@pytest.mark.parametrize("data, ext", [(WAV, ".wav"), (MP3, ".mp3")])
@pytest.mark.parametrize("field", ["audio_output", "generated_audio", "audio_out"])
def test_named_reply_saves_only_the_sound(tmp_path, data, ext, field):
    sound = tmp_path / f"output{ext}"
    sound.write_bytes(data)
    reply = {
        "text_output": "words",
        "whisper_transcript_orig_audio": "words",
        "prompt_npz": "https://x/prompt.npz",
        field: sound.as_uri(),
    }
    engine = _engine("bark", tmp_path / "out", ["prompt"])
    saved = engine._save_results(reply, "audio", "a", 0)
    assert [(p.suffix, p.read_bytes()) for p in saved] == [(ext, data)]


def test_reply_with_words_only_saves_nothing(tmp_path):
    engine = _engine("seamless-communication", tmp_path, ["input_text"])
    assert engine._save_results({"text_output": "words"}, "audio", "a", 0) == []


@pytest.mark.parametrize("data, ext", [(WAV, ".wav"), (MP3, ".mp3")])
def test_sound_stream_is_named_from_its_bytes(tmp_path, data, ext):
    assert _engine("bark", tmp_path, ["prompt"])._sniff_extension(data, "audio") == ext
