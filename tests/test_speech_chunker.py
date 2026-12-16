from app.services.knowledge_prefetch import should_prefetch
from app.services.speech_chunker import FirstSentenceSplitter, remaining_after_first_sentence


def _feed_all(splitter: FirstSentenceSplitter, text: str, size: int = 4) -> list[str]:
    released = []
    for index in range(0, len(text), size):
        sentence = splitter.feed(text[index:index + size], request_index=1)
        if sentence:
            released.append(sentence)
    return released


def test_releases_first_sentence_once_after_tag_is_stripped() -> None:
    splitter = FirstSentenceSplitter()
    released = _feed_all(splitter, "[peaceful] We open at nine on weekdays. Want me to check a time?")
    assert released == ["We open at nine on weekdays."]


def test_waits_for_whitespace_after_terminator() -> None:
    splitter = FirstSentenceSplitter()
    assert splitter.feed("We open at nine on weekdays.", request_index=1) is None
    assert splitter.feed(" Anything", request_index=1) == "We open at nine on weekdays."


def test_merges_tiny_opening_sentence_into_next() -> None:
    splitter = FirstSentenceSplitter()
    released = _feed_all(splitter, "Sure. We open at nine on weekdays. Anything else?")
    assert released == ["Sure. We open at nine on weekdays."]


def test_does_not_split_on_abbreviations() -> None:
    splitter = FirstSentenceSplitter(min_chars=5)
    released = _feed_all(splitter, "Dr. Patel can see you tomorrow morning. Does that work?")
    assert released == ["Dr. Patel can see you tomorrow morning."]


def test_no_terminator_means_nothing_released() -> None:
    assert _feed_all(FirstSentenceSplitter(), "We open at nine on weekdays and close at five") == []


def test_new_model_request_resets_unspoken_buffer() -> None:
    splitter = FirstSentenceSplitter()
    assert splitter.feed("Let me see", request_index=1) is None
    assert splitter.feed("We are open from nine to five today. ", request_index=2) == "We are open from nine to five today."


def test_remaining_text_after_early_sentence() -> None:
    reply = "[peaceful] We open at nine on weekdays.  Want me to check a time?"
    assert remaining_after_first_sentence(reply, "We open at nine on weekdays.") == "Want me to check a time?"
    assert remaining_after_first_sentence("We open at nine on weekdays.", "We open at nine on weekdays.") == ""


def test_remaining_text_is_whole_reply_when_early_text_came_from_earlier_step() -> None:
    assert remaining_after_first_sentence("Ten is open.", "Let me look at the schedule for you.") == "Ten is open."
    assert remaining_after_first_sentence("Ten is open.", "") == "Ten is open."


def test_should_prefetch_skips_scheduling_only_messages() -> None:
    assert should_prefetch("Is 3 PM open on Tuesday?") is False
    assert should_prefetch("Book a teeth cleaning for Alex at 3 PM tomorrow.") is False
    assert should_prefetch("I need to cancel my appointment") is False


def test_should_prefetch_keeps_clinic_questions() -> None:
    assert should_prefetch("How much does teeth whitening cost?") is True
    assert should_prefetch("Do you take Delta Dental insurance?") is True
    assert should_prefetch("Is there parking nearby?") is True
    assert should_prefetch("What is the cancellation fee if I cancel my appointment tomorrow?") is True
    assert should_prefetch("What does a filling involve?") is True
