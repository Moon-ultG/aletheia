"""
extraction.py
=============
Pure-SpaCy compression core for Project Aletheia.

No LLM calls happen here. We use:
  - Named Entity Recognition (NER)   -> who/what/where/when is in play
  - Dependency parsing               -> subject-verb-object triples,
                                         which we treat as "action states"
  - Sentence segmentation + simple
    salience scoring                 -> pick the few sentences worth
                                         keeping verbatim in the summary

The output is a small, deterministic JSON structure that is dense enough
to restore working context without re-feeding the raw transcript.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import spacy
from spacy.language import Language
from spacy.tokens import Doc, Span

# A modal/negation set we care about because it flips the meaning of an
# action state ("will NOT deploy" is a different state than "will deploy").
NEGATION_DEPS = {"neg"}
MODALS = {"will", "should", "must", "can", "cannot", "won't", "shall", "may"}

# Verbs/lemmas that typically mark a *decision* or *commitment* rather than
# idle chat -- these are weighted higher when choosing action states.
DECISION_LEMMAS = {
    "decide", "agree", "approve", "reject", "confirm", "cancel",
    "schedule", "assign", "deploy", "release", "fix", "block",
    "require", "need", "want", "prefer", "choose", "set", "change",
    "remove", "add", "create", "delete", "update", "rename",
}


def load_model(name: str = "en_core_web_sm") -> Language:
    """Load the SpaCy pipeline once; callers should cache this."""
    try:
        return spacy.load(name)
    except OSError as exc:  # pragma: no cover - environment guard
        raise RuntimeError(
            f"SpaCy model '{name}' is not installed. "
            f"Run: python -m spacy download {name}"
        ) from exc


@dataclass
class ActionState:
    subject: str
    verb: str
    obj: str | None
    negated: bool
    modal: str | None
    sentence: str

    def as_text(self) -> str:
        neg = "NOT " if self.negated else ""
        modal = f"{self.modal} " if self.modal else ""
        obj = f" {self.obj}" if self.obj else ""
        return f"{self.subject} {modal}{neg}{self.verb}{obj}".strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "verb": self.verb,
            "object": self.obj,
            "negated": self.negated,
            "modal": self.modal,
            "text": self.as_text(),
            "source_sentence": self.sentence,
        }


@dataclass
class ExtractionResult:
    entities: dict[str, list[str]]
    action_states: list[ActionState]
    key_sentences: list[str]
    raw_byte_length: int
    summary_byte_length: int = field(default=0)

    def compression_ratio(self) -> float:
        if self.raw_byte_length == 0:
            return 0.0
        return round(self.summary_byte_length / self.raw_byte_length, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entities": self.entities,
            "action_states": [a.to_dict() for a in self.action_states],
            "key_sentences": self.key_sentences,
            "raw_byte_length": self.raw_byte_length,
            "summary_byte_length": self.summary_byte_length,
            "compression_ratio": self.compression_ratio(),
        }


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def extract_entities(doc: Doc) -> dict[str, list[str]]:
    """Group named entities by label, deduplicated, frequency-ordered."""
    buckets: dict[str, Counter] = defaultdict(Counter)
    for ent in doc.ents:
        buckets[ent.label_][_clean(ent.text)] += 1

    out: dict[str, list[str]] = {}
    for label, counter in buckets.items():
        out[label] = [text for text, _ in counter.most_common()]
    return out


def _find_negation(token) -> bool:
    """
    In spaCy's en_core_web_sm, 'neg' almost always attaches directly to the
    head verb (e.g. "is not pretty" -> neg(is, not); "will not deploy" ->
    neg(deploy, not), with "will" as a sibling aux child). We check direct
    children first, and also check an aux child's children as a defensive
    fallback in case a sentence structure routes negation through the aux.
    """
    for child in token.children:
        if child.dep_ in NEGATION_DEPS:
            return True
        if child.dep_ == "aux":
            if any(grandchild.dep_ in NEGATION_DEPS for grandchild in child.children):
                return True
    return False


def _find_modal(token) -> str | None:
    for child in token.children:
        if child.dep_ != "aux":
            continue
        # SpaCy splits contractions ("won't" -> "wo" + "n't"), so match on
        # the lemma rather than the surface form to catch these reliably.
        candidate = child.lemma_.lower() if child.lemma_ else child.lower_
        if candidate in MODALS or child.lower_ in MODALS:
            return child.lower_
    return None


def _span_text(span: Span | None) -> str | None:
    if span is None:
        return None
    return _clean(span.text)


def extract_action_states(doc: Doc) -> list[ActionState]:
    """
    Walk the dependency tree per sentence, pulling out subject-verb-object
    triples. This is the rule-based stand-in for "what happened / what was
    decided" that an LLM summarizer would otherwise infer.
    """
    states: list[ActionState] = []

    for sent in doc.sents:
        sent_text = _clean(sent.text)
        for token in sent:
            if token.pos_ != "VERB":
                continue

            subj_tokens = [c for c in token.children if c.dep_ in ("nsubj", "nsubjpass")]
            obj_tokens = [c for c in token.children if c.dep_ in ("dobj", "attr", "oprd", "pobj")]
            if not subj_tokens:
                continue

            subj_token = subj_tokens[0]
            subject = _span_text(doc[subj_token.left_edge.i: subj_token.right_edge.i + 1])
            obj_text = None
            if obj_tokens:
                obj_text = _span_text(doc[obj_tokens[0].left_edge.i: obj_tokens[0].right_edge.i + 1])

            states.append(
                ActionState(
                    subject=subject or token.sent.root.text,
                    verb=token.lemma_,
                    obj=obj_text,
                    negated=_find_negation(token),
                    modal=_find_modal(token),
                    sentence=sent_text,
                )
            )

    # Rank: decision-lemma verbs first, then by sentence order, then dedupe
    # by (subject, verb, obj) so we don't repeat the same fact.
    seen = set()
    deduped: list[ActionState] = []
    for state in states:
        key = (state.subject.lower(), state.verb.lower(), (state.obj or "").lower())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(state)

    deduped.sort(key=lambda s: (s.verb not in DECISION_LEMMAS,))
    return deduped


def select_key_sentences(doc: Doc, entities: dict[str, list[str]], max_sentences: int = 5) -> list[str]:
    """
    Lightweight extractive salience score per sentence:
      + 1 point per named entity it contains
      + 1 point if it contains a decision-lemma verb
      + 1 point if it's short and dense (information per token)
    No embeddings, no LLM -- just counts over SpaCy's own annotations.
    """
    entity_strings = {e.lower() for values in entities.values() for e in values}

    scored: list[tuple[float, str]] = []
    for sent in doc.sents:
        text = _clean(sent.text)
        if len(text) < 3:
            continue
        score = 0.0
        lowered = text.lower()
        score += sum(1 for e in entity_strings if e in lowered)
        score += sum(1 for tok in sent if tok.lemma_ in DECISION_LEMMAS)
        token_count = max(len([t for t in sent if not t.is_punct]), 1)
        score += min(1.0, 8.0 / token_count)  # reward concise sentences
        scored.append((score, text))

    scored.sort(key=lambda x: x[0], reverse=True)
    top = [text for score, text in scored if score > 0][:max_sentences]
    if not top:  # fallback: first few sentences if nothing scored
        top = [_clean(s.text) for s in list(doc.sents)[:max_sentences]]
    return top


def build_summary_text(result: ExtractionResult, session_id: str) -> str:
    """
    Render the dense summary payload that gets prepended back onto the
    Redis active window. Deliberately terse -- this is meant to be cheap
    in tokens/bytes while still letting a downstream LLM "remember" the
    evicted history.
    """
    lines = [f"[CONTEXT SUMMARY :: session={session_id}]"]

    if result.entities:
        ent_parts = []
        for label, values in result.entities.items():
            ent_parts.append(f"{label}: {', '.join(values[:8])}")
        lines.append("Entities -> " + " | ".join(ent_parts))

    if result.action_states:
        action_lines = "; ".join(a.as_text() for a in result.action_states[:10])
        lines.append("Actions/decisions -> " + action_lines)

    if result.key_sentences:
        lines.append("Key facts -> " + " / ".join(result.key_sentences))

    return "\n".join(lines)


def compress(nlp: Language, session_id: str, raw_text: str) -> tuple[ExtractionResult, str]:
    """
    Entry point used by the Flask service. Takes the concatenated raw text
    of evicted blocks, returns (ExtractionResult, summary_text).
    """
    raw_bytes = len(raw_text.encode("utf-8"))
    doc = nlp(raw_text)

    entities = extract_entities(doc)
    action_states = extract_action_states(doc)
    key_sentences = select_key_sentences(doc, entities)

    result = ExtractionResult(
        entities=entities,
        action_states=action_states,
        key_sentences=key_sentences,
        raw_byte_length=raw_bytes,
    )
    summary_text = build_summary_text(result, session_id)
    result.summary_byte_length = len(summary_text.encode("utf-8"))
    return result, summary_text
