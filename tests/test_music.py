"""Music models: the words field and keeping only the sound of a reply."""

import tomllib
from pathlib import Path

import pytest

from engine_replicate import Engine, InputFile

AUD_DIR = Path(__file__).resolve().parent.parent / "engine_replicate/endpoints/AUD-Models"


def _engine(name, tmp_path, props=()):
    data = tomllib.loads((AUD_DIR / f"{name}.toml").read_text())
    profile = {**data.get("general", {}), "endpoint": data["endpoint"], "media_type": "audio"}
    engine = Engine(profile, tmp_path)
    engine._input_props_cache = {key: {"type": "string"} for key in props}
    return engine


@pytest.mark.parametrize(
    "name, words, props",
    [
        ("ace-step", "tags", ["tags", "lyrics"]),
        ("minimax-music-01", "lyrics", ["lyrics"]),
        ("riffusion", "prompt_a", ["prompt_a", "prompt_b"]),
        ("minimax-music-2.6", "prompt", ["prompt", "lyrics"]),
    ],
)
def test_words_go_to_the_models_own_field(tmp_path, name, words, props):
    engine = _engine(name, tmp_path, props)
    item = InputFile(path=Path("a.md"), prompt="hello", reference_urls=[])
    assert engine._build_replicate_input({}, "hello", item, "audio") == {words: "hello"}


def test_cover_sends_the_song_as_audio_url(tmp_path):
    engine = _engine("minimax-music-cover", tmp_path, ["prompt", "audio_url"])
    item = InputFile(path=Path("a.md"), prompt="hello", reference_urls=["https://x/s.mp3"])
    sent = engine._build_replicate_input({}, "hello", item, "audio")
    assert sent == {"prompt": "hello", "audio_url": "https://x/s.mp3"}


@pytest.mark.parametrize(
    "name, sound_field, picture_field",
    [("riffusion", "audio", "spectrogram"), ("flux-music", "wav", "melspectrogram")],
)
def test_spectrogram_is_not_saved(tmp_path, name, sound_field, picture_field):
    sound = tmp_path / "out.wav"
    sound.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt music")
    picture = tmp_path / "spec.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")
    reply = {sound_field: sound.as_uri(), picture_field: picture.as_uri()}
    saved = _engine(name, tmp_path / "out")._save_results(reply, "audio", "a", 0)
    assert [(p.suffix, p.read_bytes()) for p in saved] == [(".wav", sound.read_bytes())]


@pytest.mark.parametrize("named", [True, False])
def test_every_take_is_saved(tmp_path, named):
    takes = []
    for name, data in (("a.wav", b"RIFFa"), ("b.mp3", b"ID3b")):
        (tmp_path / name).write_bytes(data)
        takes.append((tmp_path / name).as_uri())
    reply = {"variation_01": takes[0], "variation_02": takes[1]} if named else takes
    saved = _engine("musicgen-looper", tmp_path / "out")._save_results(reply, "audio", "a", 0)
    assert [(p.suffix, p.read_bytes()) for p in saved] == [(".wav", b"RIFFa"), (".mp3", b"ID3b")]
