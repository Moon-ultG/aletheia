import spacy
import pytest

from extraction import (
    compress,
    extract_action_states,
    extract_entities,
    select_key_sentences,
)


@pytest.fixture(scope="module")
def nlp():
    return spacy.load("en_core_web_sm")


def test_extract_entities_basic(nlp):
    doc = nlp("Sarah scheduled a meeting with Acme Corp for next Tuesday in Boston.")
    ents = extract_entities(doc)
    assert "PERSON" in ents and "Sarah" in ents["PERSON"]
    assert "ORG" in ents and "Acme Corp" in ents["ORG"]
    assert "GPE" in ents and "Boston" in ents["GPE"]


def test_action_state_simple(nlp):
    doc = nlp("The team approved the budget.")
    states = extract_action_states(doc)
    assert len(states) >= 1
    s = states[0]
    assert s.verb == "approve"
    assert "budget" in (s.obj or "")
    assert s.negated is False


def test_action_state_negation(nlp):
    doc = nlp("The manager will not deploy the update.")
    states = extract_action_states(doc)
    assert any(s.negated and s.verb == "deploy" for s in states)


def test_action_state_modal(nlp):
    doc = nlp("We should cancel the contract.")
    states = extract_action_states(doc)
    assert any(s.modal == "should" and s.verb == "cancel" for s in states)


def test_key_sentence_selection_nonempty(nlp):
    text = (
        "John joined the call late. "
        "The team decided to delay the launch to next month. "
        "Everyone agreed this was reasonable given the bug backlog."
    )
    doc = nlp(text)
    ents = extract_entities(doc)
    sentences = select_key_sentences(doc, ents, max_sentences=2)
    assert 1 <= len(sentences) <= 2


def test_compress_end_to_end_compresses(nlp):
    raw = (
        "Hi, I wanted to follow up on yesterday's discussion about the API redesign. "
        "Maria proposed switching to GraphQL for the new mobile client. "
        "The backend team agreed to evaluate it by Friday. "
        "We also need to decide whether to deprecate the old REST endpoints. "
        "John said he will not approve removing v1 endpoints until Q3. "
        "Acme Corp is waiting on our decision before they finalize their integration."
    ) * 3  # simulate a longer evicted history

    result, summary = compress(nlp, "session-123", raw)
    assert result.raw_byte_length > 0
    assert result.summary_byte_length > 0
    # The core promise of the system: summary should be meaningfully
    # smaller than the raw input it replaces.
    assert result.summary_byte_length < result.raw_byte_length
    assert "session-123" in summary
    assert "Entities" in summary or "Actions" in summary


def test_compress_handles_empty_gracefully(nlp):
    result, summary = compress(nlp, "session-empty", "   ")
    assert result.raw_byte_length >= 0
    assert isinstance(summary, str)
