import random

from app.services.filler_picker import FillerPicker
from app.services.voice_service import FILLER_LINES

LINES = ("a", "b", "c", "d")


def test_every_line_is_used_before_any_repeat() -> None:
    picker = FillerPicker(LINES, random.Random(1))
    for _ in range(5):
        cycle = [picker.pick(LINES) for _ in LINES]
        assert sorted(cycle) == sorted(LINES)


def test_no_back_to_back_repeat_across_cycles() -> None:
    for seed in range(60):
        picker = FillerPicker(LINES, random.Random(seed))
        picks = [picker.pick(LINES) for _ in range(40)]
        assert all(first != second for first, second in zip(picks, picks[1:]))


def test_only_ready_clips_are_picked_and_late_clips_join_in() -> None:
    picker = FillerPicker(LINES, random.Random(3))
    assert picker.pick([]) is None
    assert picker.pick(["b"]) == "b"
    assert picker.pick(["b"]) == "b"
    later = {picker.pick(LINES) for _ in range(8)}
    assert later == set(LINES)


def test_single_line_can_repeat_when_it_is_the_only_option() -> None:
    picker = FillerPicker(LINES, random.Random(0))
    assert [picker.pick(["a"]) for _ in range(3)] == ["a", "a", "a"]


def test_filler_set_is_varied_and_includes_natural_hesitations() -> None:
    assert len(set(FILLER_LINES)) == len(FILLER_LINES) >= 16
    spoken = " ".join(FILLER_LINES).lower()
    assert "umm" in spoken and "hmm" in spoken
    assert all(len(line.split()) <= 6 for line in FILLER_LINES)
