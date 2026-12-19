"""CorpusContent's parsing and projection limits, selected by the profile (U8 plan Step 23;
performance-design § 11, P9, BR8.7, NFR8.8).

- `SYNTHETIC_LIMITS`, every earlier realm's values: 20,000 elements, a depth of 128,
  2 MiB of source, at most 256 chunks, and a block over 8 KB refused.
- `PRODUCTION_LIMITS`, for the production profile and the composed realm: 250,000
  elements, a depth of 256, 16 MiB of source and at most 800 chunks. L1-74 lowered the
  chunk limit from 2,000 to N because one paper's chunks were written in one statement,
  and L1-81 measured N = 200; the first dry run (2026-12-17) found four of v1's six real
  papers between 241 and 647 chunks. By your decision of 2026-12-17 ("Split the write,
  remove the limit") an imported paper's chunks are written in batches
  (`repository.IMPORT_BATCH_CHUNKS`), so the write time no longer bounds the count; 800
  is what S4's headroom admits for the largest paper (`test_largest_admitted_write.py`).
  A block over 8 KB, or over `BLOCK_TOKENS` estimated tokens of the search model
  (`estimated_tokens`), is split at sentence boundaries into pieces within both; each
  piece keeps its block's anchor and carries its piece number, so a citation still leads
  to the block.

The token bound is your decision of 2026-12-19 ("split chunks by tokens"): in dry run
469ae4db the search model, asked with a 2,048-token context and no truncation
(`local_embedding.OPTIONS`), refused a 4,518-byte chunk written almost wholly in LaTeX, and
that one refusal ended the run. `estimated_tokens` estimates bge-m3's XLM-RoBERTa pieces:
after the tokenizer's own NFKC normalisation, a run of lowercase ASCII letters or of digits
as one piece per two characters (at least one), and every other character (a capital, a
symbol, any non-ASCII letter) as a piece of its own, plus a piece for a word that starts
with a symbol and the two the model adds. Measured against the model on 2026-12-19 over
the six v1 papers' 2,089 chunks under these limits, the real count was never more than
1.064 times the estimate (five short LaTeX formula blocks of 1312.5434) and about half of
it for prose; no chunk passed 1,512 tokens. `BLOCK_TOKENS` leaves an eighth of the context,
14 % above itself, for what the estimate misses. A word too long for a piece is cut by
characters: no piece of the model covers less than one character, so that cut holds
whatever the estimate.

A source beyond its limits is refused with `CorpusLimitExceeded`, whose reason is the
migration's misfit reason `exceeds-v2-limit`. A block refused for its 8 KB names itself
(`limit="block"`, U8 plan Step 68(i)); the one refusal a converted document model raises
unnamed is its chunk count.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

BLOCK_BYTES = 8192
# The search model's context (`local_embedding.CONTEXT_TOKENS`) and the estimated tokens one
# chunk may carry under it: seven eighths, the rest a margin for the estimate.
CONTEXT_TOKENS = 2048
BLOCK_TOKENS = 1792
# <s> and </s>, which the model adds to every input.
SPECIAL_TOKENS = 2
EXCEEDS_LIMIT = "exceeds-v2-limit"
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s+")
_RUNS = re.compile(r"[a-z]+|[0-9]+|.", re.DOTALL)


class CorpusLimitExceeded(ValueError):
    """A source beyond the profile's corpus limits; `reason` is its misfit reason."""

    reason = EXCEEDS_LIMIT

    def __init__(self, *args: object, limit: str | None = None):
        super().__init__(*args)
        self.limit = limit


@dataclass(frozen=True)
class CorpusLimits:
    name: str
    max_elements: int
    max_depth: int
    max_source_bytes: int
    max_chunks: int
    split_large_blocks: bool
    # The estimated tokens a chunk may carry (`estimated_tokens`); None bounds bytes only.
    block_tokens: int | None = None

    def __post_init__(self) -> None:
        for value in (self.max_elements, self.max_depth, self.max_source_bytes, self.max_chunks):
            if type(value) is not int or value <= 0:
                raise ValueError("corpus limits must be finite positive integers")
        if self.block_tokens is not None and (
                type(self.block_tokens) is not int
                or not SPECIAL_TOKENS < self.block_tokens <= CONTEXT_TOKENS):
            raise ValueError("a chunk's token bound must fit the search model's context")

    def fits(self, text: str) -> bool:
        """Whether `text` is one chunk: at most 8 KB and, where bounded, `block_tokens`."""
        return len(text.encode()) <= BLOCK_BYTES and (
            self.block_tokens is None or estimated_tokens(text) <= self.block_tokens)

    def pieces(self, text: str) -> list[str]:
        """The block itself while it fits; beyond that refused, or split at sentence
        boundaries into pieces that fit."""
        if self.fits(text):
            return [text]
        if not self.split_large_blocks:
            raise CorpusLimitExceeded("source block requires an explicit bounded chunking policy",
                                      limit="block")
        return split_block(text, self.block_tokens)


def word_tokens(word: str) -> int:
    """The estimated tokens of one word (text without white space), its own leading
    piece included; see the module's note."""
    normal = unicodedata.normalize("NFKC", word)
    count = 0 if normal[:1].isalnum() else 1
    for run in _RUNS.findall(normal):
        count += 1 + (len(run) - 1) // 2 if run[0] in "abcdefghijklmnopqrstuvwxyz0123456789" \
            else 1
    return count


def _tokens(text: str) -> int:
    """The estimated tokens of `text`'s words, without the model's two."""
    return sum(word_tokens(word) for word in text.split())


def estimated_tokens(text: str) -> int:
    """An estimate of the search model's tokens for `text`, the two it adds included
    (how close it came on real papers: the module's note)."""
    return _tokens(text) + SPECIAL_TOKENS


def _within(size: int, tokens: int, block_tokens: int | None) -> bool:
    return size <= BLOCK_BYTES and (
        block_tokens is None or tokens + SPECIAL_TOKENS <= block_tokens)


def _character_weight(character: str) -> int:
    """The most pieces one character can become: one for each character its NFKC form
    has (no piece of the model covers less than one)."""
    return max(1, len(unicodedata.normalize("NFKC", character)))


def _cut_word(word: str, block_tokens: int | None) -> list[str]:
    """A word longer than a piece, cut on character boundaries: each part's bytes within
    8 KB and its characters' weights, with its leading piece, within the token bound."""
    parts, current, size, weight = [], "", 0, 1
    for character in word:
        width, cost = len(character.encode()), _character_weight(character)
        if current and not _within(size + width, weight + cost, block_tokens):
            parts.append(current)
            current, size, weight = "", 0, 1
        current, size, weight = current + character, size + width, weight + cost
    return [*parts, current] if current else parts


def _units(sentence: str, block_tokens: int | None) -> list[tuple[str, bool]]:
    """A sentence as it is while it fits a piece; else its words, and a word too long for
    a piece cut by characters. Each unit says whether it may be joined to its neighbours
    by a space: a cut word's parts may not, so no space is put inside a word."""
    if _within(len(sentence.encode()), _tokens(sentence), block_tokens):
        return [(sentence, True)]
    units = []
    for word in sentence.split():
        if _within(len(word.encode()), word_tokens(word), block_tokens):
            units.append((word, True))
        else:
            units.extend((part, False) for part in _cut_word(word, block_tokens))
    return units


def split_block(text: str, block_tokens: int | None = None) -> list[str]:
    """`text` in pieces of at most 8 KB and, where given, `block_tokens` estimated tokens:
    whole sentences joined by a space while they fit, else whole words, else a word's
    characters. A unit's words are the joined text's words, so a joined estimate is the
    sum of its units'."""
    pieces, current, size, tokens = [], "", 0, 0
    for sentence in _SENTENCE_END.split(text.strip()):
        for unit, joinable in _units(sentence, block_tokens):
            width, cost = len(unit.encode()), _tokens(unit)
            if joinable and current and _within(size + 1 + width, tokens + cost,
                                                block_tokens):
                current, size, tokens = f"{current} {unit}", size + 1 + width, tokens + cost
                continue
            if current:
                pieces.append(current)
            if joinable:
                current, size, tokens = unit, width, cost
            else:
                pieces.append(unit)
                current, size, tokens = "", 0, 0
    if current:
        pieces.append(current)
    return [piece for piece in pieces if piece.strip()]


# 2 MiB equals U3's WORKSPACE_BYTES, so every earlier realm's bound is unchanged.
SYNTHETIC_LIMITS = CorpusLimits("synthetic", 20_000, 128, 2 * 1024 * 1024, 256, False)
PRODUCTION_LIMITS = CorpusLimits("production", 250_000, 256, 16 * 1024 * 1024, 800, True,
                                 BLOCK_TOKENS)
COMPOSED_REALM = "service-operations"


def for_profile(profile) -> CorpusLimits:
    """Production's limits for the production profile and the composed realm; every
    earlier realm keeps the synthetic ones."""
    if getattr(profile, "is_production", False) or getattr(profile, "realm", None) == (
        COMPOSED_REALM
    ):
        return PRODUCTION_LIMITS
    return SYNTHETIC_LIMITS
