from __future__ import annotations

from collections.abc import Awaitable, Callable
import hashlib
import json
from pathlib import Path

from scripts.harness.scenarios import Scenario

PCM_BYTES_PER_SECOND = 24000 * 2
FIXTURE_DIR = Path(__file__).resolve().parents[2] / "reports" / "audio_fixtures"
Synth = Callable[[str], Awaitable[bytes]]


def fixture_name(text: str, voice: str) -> str:
    return hashlib.sha1(f"{voice}|{text}".encode()).hexdigest()[:16] + ".pcm"


async def build_fixtures(scenarios: list[Scenario], synth: Synth, voice: str, directory: Path = FIXTURE_DIR) -> dict[str, dict]:
    directory.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict] = {}
    for scenario in scenarios:
        path = directory / fixture_name(scenario.text, voice)
        if not path.exists():
            path.write_bytes(await synth(scenario.text))
        size = path.stat().st_size
        manifest[scenario.id] = {
            "text": scenario.text,
            "file": path.name,
            "voice": voice,
            "seconds": round(size / PCM_BYTES_PER_SECOND, 2),
        }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def load_pcm(scenario: Scenario, voice: str, directory: Path = FIXTURE_DIR) -> bytes:
    path = directory / fixture_name(scenario.text, voice)
    if not path.exists():
        raise FileNotFoundError(f"Missing fixture for {scenario.id}; run `build-fixtures` first.")
    return path.read_bytes()
