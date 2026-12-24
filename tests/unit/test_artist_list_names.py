"""Whether a catalog's names are exactly a file's joined artist text (``names.listed``)."""

from __future__ import annotations

import pytest

from shijhon.artist_lists.names import (
    SPLIT_NAMES,
    SPLIT_TEXT,
    listed,
    listed_in_any_order,
    maybe_joined,
    one_of,
    split,
    split_around,
)

WIDE = "\uff2c\uff55\uff4d\uff45\uff4e"  # "Lumen" in full-width letters


@pytest.mark.parametrize(
    ("text", "names", "expected"),
    [
        ("Lumen Vale, Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale & Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale and Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale x Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale; Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale/Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale + Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale with Orrin Pike", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        # Three names, an Oxford comma, separators without spaces.
        ("Ash, Bell, and Cora", ["Ash", "Bell", "Cora"], ["Ash", "Bell", "Cora"]),
        ("Ash,Bell&Cora", ["Ash", "Bell", "Cora"], ["Ash", "Bell", "Cora"]),
        # A name with a comma of its own, as the catalog names it.
        (
            "Tyler Quill, The Maker & Kali Fen",
            ["Tyler Quill, The Maker", "Kali Fen"],
            ["Tyler Quill, The Maker", "Kali Fen"],
        ),
        # ... also escaped, as some taggers write it.
        (
            "Tyler Quill\\, The Maker & Kali Fen",
            ["Tyler Quill, The Maker", "Kali Fen"],
            ["Tyler Quill, The Maker", "Kali Fen"],
        ),
        # Letter case and compatibility forms aside; the file's own spelling is written.
        ("LUMEN vale, orrin PIKE", ["Lumen Vale", "Orrin Pike"], ["LUMEN vale", "orrin PIKE"]),
        (WIDE + ", Orrin", ["Lumen", "Orrin"], [WIDE, "Orrin"]),
        ("Lumen   Vale ,  Orrin Pike ", ["Lumen Vale", "Orrin Pike"], ["Lumen Vale", "Orrin Pike"]),
        # A name that begins like a separator word, or with a separator's character.
        ("Quill & X Harbor", ["Quill", "X Harbor"], ["Quill", "X Harbor"]),
        ("Quill & And Then", ["Quill", "And Then"], ["Quill", "And Then"]),
        ("Quill + +44 Echo", ["Quill", "+44 Echo"], ["Quill", "+44 Echo"]),
        ("Quill & Withers", ["Quill", "Withers"], ["Quill", "Withers"]),
    ],
)
def test_names_that_are_exactly_the_text_are_listed(
    text: str, names: list[str], expected: list[str]
) -> None:
    assert listed(text, names) == expected


@pytest.mark.parametrize(
    ("text", "names"),
    [
        # Never split on the text's own separators: the catalog's names decide.
        ("Tyler Quill, The Maker & Kali Fen", ["Tyler Quill", "Kali Fen"]),
        ("Salt, Ash & Ember", ["Salt, Ash & Ember"]),
        # Spaces alone separate nothing.
        ("Lumen Vale Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        # Not a separator: "feat." (Navidrome splits it itself), "vs.", a dash.
        ("Lumen Vale feat. Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale vs. Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale - Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        # A separator word inside a word.
        ("LumenxOrrin", ["Lumen", "Orrin"]),
        ("Lumenand Orrin", ["Lumen", "Orrin"]),
        # Another order than the catalog's.
        ("Orrin Pike & Lumen Vale", ["Lumen Vale", "Orrin Pike"]),
        # Something left over: a featured artist the text does not name, or one too few.
        ("Lumen Vale", ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale & Orrin Pike", ["Lumen Vale", "Orrin Pike", "Juno Reef"]),
        ("Lumen Vale & Orrin Pike & Juno Reef", ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale & Orrin Pike (Live)", ["Lumen Vale", "Orrin Pike"]),
        # A separator at either end.
        ("& Lumen Vale & Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        ("Lumen Vale & Orrin Pike &", ["Lumen Vale", "Orrin Pike"]),
        # One name, the same name twice, "Various Artists", an empty name.
        ("Lumen Vale", ["Lumen Vale"]),
        ("Lumen & lumen", ["Lumen", "lumen"]),
        ("Various Artists & Lumen", ["Various Artists", "Lumen"]),
        ("Lumen & ", ["Lumen", ""]),
        ("", ["Lumen", "Orrin"]),
        # Another script or a transliteration is no match (left as it is).
        ("Лумен & Оррин", ["Lumen", "Orrin"]),
        # A part of a name.
        ("Lumen Valeria & Orrin", ["Lumen Vale", "Orrin"]),
    ],
)
def test_names_that_are_not_exactly_the_text_are_not(text: str, names: list[str]) -> None:
    assert listed(text, names) is None


@pytest.mark.parametrize(
    ("text", "joined"),
    [
        ("Lumen Vale, Orrin Pike", True),
        ("Lumen & Orrin", True),
        ("Lumen and Orrin", True),
        ("Lumen x Orrin", True),
        ("Lumen/Orrin", True),
        ("Tyler Quill\\, The Maker", True),
        ("Lumen Vale", False),
        ("Andromeda", False),
        ("Mix Master", False),
        ("Lumen x", False),
        ("x Lumen", False),
        ("", False),
    ],
)
def test_texts_that_may_join_several_artists(text: str, joined: bool) -> None:
    assert maybe_joined(text) is joined


@pytest.mark.parametrize(
    ("text", "names", "expected"),
    [
        ("Mira Dune, Kael Tor", ["Kael Tor", "Mira Dune"], ["Mira Dune", "Kael Tor"]),
        ("Ash Vane, Bell Orrin, Cole Wren", ["Ash Vane", "Cole Wren", "Bell Orrin"],
         ["Ash Vane", "Bell Orrin", "Cole Wren"]),
        ("ash vane & BELL ORRIN", ["Bell Orrin", "Ash Vane"], ["ash vane", "BELL ORRIN"]),
        # Still the whole text and nothing else, in whatever order.
        ("Mira Dune, Kael Tor", ["Kael Tor", "Mira Dune", "Sol Fen"], None),
        ("Mira Dune, Kael Tor & Sol Fen", ["Kael Tor", "Mira Dune"], None),
        ("Mira Dune", ["Mira Dune"], None),
    ],
)  # fmt: skip
def test_names_in_another_order_are_listed_in_the_text_s_order(
    text: str, names: list[str], expected: list[str] | None
) -> None:
    assert listed_in_any_order(text, names) == expected
    if expected is not None and names != expected:
        assert listed(text, names) is None  # (the catalog's own order alone is not it)


@pytest.mark.parametrize(
    ("text", "name", "expected"),
    [
        ("do not resurrect, Ak3k", "Ak3k", True),
        ("do not resurrect, Ak3k", "Do Not Resurrect", True),
        ("Mira Dune and Kael Tor", "kael tor", True),
        ("Mira Dune x Kael Tor", "Mira Dune", True),
        ("Mira Dune, Kael Tor", "Mira Dune, Kael Tor", False),  # (all of it)
        ("Ashen Vale & Bell", "Ash", False),  # (part of a name)
        ("Mira Dune, Kael Tor", "Dune", False),
        ("Mira Dune, Kael Tor", "Kael", False),
        ("Mira Dune, Kael Tor", "Mira", False),
        ("Mira Dune, Kael Tor", "Sol Fen", False),
    ],
)
def test_one_of_several_names_in_a_text(text: str, name: str, expected: bool) -> None:
    assert one_of(text, name) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MIRO VANTE, Selka, Ondrew", ["MIRO VANTE", "Selka", "Ondrew"]),
        ("7rune & Calla Mer", ["7rune", "Calla Mer"]),
        ("Ash,Bell&Cora", ["Ash", "Bell", "Cora"]),
        ("Ash, Bell, and Cora", ["Ash", "Bell", "Cora"]),
        ("Ash,,Bell", ["Ash", "Bell"]),
        ("Lumen  Vale with Orrin Pike", ["Lumen Vale", "Orrin Pike"]),
        ("Rook Tam AND Ivy Sel", ["Rook Tam", "Ivy Sel"]),
        # A band's name is cut too: only a proposal, which an administrator confirms or not.
        ("Salt, Ash & Ember", ["Salt", "Ash", "Ember"]),
        # An escaped separator stays in its name; so does one that begins a name.
        ("Tyler Quill\\, The Maker & Kali Fen", ["Tyler Quill, The Maker", "Kali Fen"]),
        ("Ash\\, Ember & Bell", ["Ash, Ember", "Bell"]),
        ("Ash & +44", ["Ash", "+44"]),
        ("Ash +44", ["Ash", "44"]),
        # No separator, one name, or names that would not count: no proposal.
        ("Lumen Vale", None),
        ("Malcolm Ivo X", None),
        ("Bell &", None),
        ("& Bell", None),
        ("Ash & ash", None),
        ("Various Artists, Bell", None),
        ("", None),
    ],
)
def test_a_joined_text_split_at_its_separators(text: str, expected: list[str] | None) -> None:
    assert split(text) == expected
    if expected is not None:  # (what the album pass writes for a list of these names)
        assert listed(text, expected) == expected


def test_a_split_is_proposed_for_a_bounded_number_of_names_and_characters() -> None:
    names = [f"Name {n}" for n in range(1, 1_101)]
    assert split(", ".join(names)) is None  # (no recursion through 1,100 names)
    assert split(", ".join(names[:SPLIT_NAMES])) == names[:SPLIT_NAMES]
    assert split(", ".join(names[: SPLIT_NAMES + 1])) is None
    long = "A" * (SPLIT_TEXT - 4) + " & B"
    assert split(long) == ["A" * (SPLIT_TEXT - 4), "B"]
    assert split("A" + long) is None


@pytest.mark.parametrize(
    ("text", "name", "expected"),
    [
        ("Kali Fen & Orrin Pike", "Kali Fen", ["Kali Fen", "Orrin Pike"]),
        ("Kali Fen & Orrin Pike", "orrin pike", ["Kali Fen", "Orrin Pike"]),
        ("Rook Tam x Ivy Sel", "Ivy Sel", ["Rook Tam", "Ivy Sel"]),
        ("Rook Tam with Ivy Sel and Cora", "Ivy Sel", ["Rook Tam", "Ivy Sel", "Cora"]),
        ("Mira Dune,Kael Tor", "Kael Tor", ["Mira Dune", "Kael Tor"]),
        # Cut around the name alone: the rest stays whole, a band or not.
        ("Kali Fen, Salt, Ash & Ember", "Kali Fen", ["Kali Fen", "Salt, Ash & Ember"]),
        # A word beside punctuation, and punctuation beginning a name, stay in it.
        ("Malcolm Ivo X & Bell", "Bell", ["Malcolm Ivo X", "Bell"]),
        ("Bell & X Ravens", "Bell", ["Bell", "X Ravens"]),
        ("Ash & +44", "Ash", ["Ash", "+44"]),
        ("Tyler Quill\\, The Maker & Kali Fen", "Kali Fen", ["Tyler Quill, The Maker", "Kali Fen"]),
        # Not one of several names: the whole text, a part of a name, or absent.
        ("Quill & Marrow", "Quill & Marrow", None),
        ("Salt, Ash & Ember", "SALT, ASH & EMBER", None),
        ("Ashen Vale & Bell", "Ash", None),
        ("Kali Fen & Orrin Pike", "Sol Fen", None),
        ("Ash & ash", "Ash", None),
        ("Ash & Bell", "", None),
    ],
)
def test_a_joined_text_cut_around_one_of_its_names(
    text: str, name: str, expected: list[str] | None
) -> None:
    assert split_around(text, name) == expected
    if expected is not None:  # (cut only where the name is one of several)
        assert one_of(text, name)
