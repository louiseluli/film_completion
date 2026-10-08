"""Cinemorgue wikitext parsing: extracts IMDb identity evidence and
death/survival claims from person and title pages. Cinemorgue is
crowdsourced with no enforced page structure -- this is a best-effort,
regex-based extractor built directly against real dump content (see
the commit introducing this module for the actual sampled pages), not
a formal grammar. It will misparse some pages; every claim keeps its
`original_text_excerpt` and starts `manual_verification_status =
'unverified'` precisely so those cases can be found and reviewed
rather than silently trusted.

Source authority: IMDb URLs embedded directly in a page's wikitext
(`imdb.com/name/nmXXXXXXX` on person pages, `imdb.com/title/ttXXXXXXX`
on some title pages) are the highest-confidence identity evidence
available -- an exact id, not a name/title string to fuzzy-match. Used
whenever present; title pages without one fall back to normalized
title+year matching against core.titles.

Only the page's own subject (a person page's IMDb-linked person, or
the actor named at the start of a title-page bullet) ever becomes a
claim's subject -- a [[linked name]] mentioned INSIDE a description
(the killer, a witness, a co-star) is never treated as a second death
subject. There is currently no structural way for this parser to do
otherwise: character/actor extraction only reads the bullet's own
leading position, never arbitrary wikilinks in the free-text tail.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

IMDB_NAME_RE = re.compile(r"imdb\.com/name/(nm\d+)", re.IGNORECASE)
IMDB_TITLE_RE = re.compile(r"imdb\.com/title/(tt\d+)", re.IGNORECASE)

REDIRECT_RE = re.compile(r"^\s*#REDIRECT\s*:?\s*\[\[([^\]|]+)", re.IGNORECASE)


def extract_redirect_target(wikitext: str | None) -> str | None:
    """A Cinemorgue page whose wikitext is a bare MediaWiki redirect
    (confirmed real, ~2,653 pages in the pinned snapshot -- e.g.
    "Francois Guetary" -> "#REDIRECT [[François Guétary]]", "Rick
    Schroeder" -> "#REDIRECT [[Ricky Schroder]]") has no death/actor
    content of its own; every one of these is an accent/spelling/
    nickname variant of a page that DOES. Returns the target page
    title to follow, or None if this isn't a redirect."""
    if not wikitext:
        return None
    m = REDIRECT_RE.match(wikitext)
    return m.group(1).strip() if m else None

SURVIVE_RE = re.compile(r"\bsurviv(e[sd]?|ing)\b", re.IGNORECASE)
NEGATED_SURVIVE_RE = re.compile(
    r"\b(does not|doesn'?t|never|fails to|won'?t|will not|wouldn'?t|would not|"
    r"can'?t|cannot|couldn'?t|could not)\s+surviv", re.IGNORECASE,
)
PARENTHETICAL_RE = re.compile(r"\([^)]*\)")
# Explicit "the real-world story resolves this as survival" language --
# distinct from SURVIVE_RE (which, unscoped, wrongly fired on asides
# about a co-victim, e.g. "Jodie Foster (who survives the assault)").
CANONICAL_SURVIVES_RE = re.compile(
    r"\bsurvive[sd]?\b.{0,25}\bin reality\b|\breal\b.{0,30}\bsurvives\b|"
    r"\bsurvives?\b.{0,25}\b(actual|real)\s+(movie|film)\b|"
    r"\b(survives?|resuscitated|revived)\b.{0,25}\btheatrical\b",
    re.IGNORECASE,
)
FEIGNED_DEATH_RE = re.compile(
    r"\bfaked\b|\bfeign(s|ed)?\s+(his|her|their)?\s*death\b|\bfake[sd]?\s+(his|her|their)?\s*death\b",
    re.IGNORECASE,
)
# Distinct from FEIGNED_DEATH_RE: here OTHER characters stage or report
# a death that never happened, without the "victim"'s own agency (a
# hoax pulled on a third party) -- The Craft's Mr. Bailey ("this turns
# out to be an illusion that the other girls have created...since it's
# a hoax") is the real case this exists for.
FABRICATED_DEATH_RE = re.compile(
    r"\bturns? out to be an illusion\b|\bstaged\b.{0,20}\bdeath\b|\ba\s+hoax\b|\bfabricated\b.{0,20}\bdeath\b",
    re.IGNORECASE,
)
DELETED_SCENE_RE = re.compile(
    r"\bdeleted(\s*/\s*\w+)?\s+scenes?\b|\bcut from the film\b|\babandoned version\b|\bnever released\b|"
    r"\bunused footage\b|\berased and buried\b|\balternate cut\b|\bworkprint\b|\balternate ending\b",
    re.IGNORECASE,
)
UNCLEAR_RE = re.compile(
    r"\b(unclear|unknown fate|ambiguous|fate remains unknown|may die|possibly killed|it'?s arguable)\b",
    re.IGNORECASE,
)
OFF_SCREEN_RE = re.compile(r"\boff[\s-]?screen\b", re.IGNORECASE)
ON_SCREEN_RE = re.compile(r"\bon[\s-]?screen\b", re.IGNORECASE)
MENTIONED_RE = re.compile(r"\b(mentioned|off-screen death is mentioned|it is mentioned|is revealed that)\b", re.IGNORECASE)
ARCHIVAL_RE = re.compile(r"\barchival?\s+footage\b|\bstock footage\b", re.IGNORECASE)

PROBABLE_CERTAINTY_RE = re.compile(r"\(presumably\)|\bpresumably\b|\bprobably\b", re.IGNORECASE)
POSSIBLE_CERTAINTY_RE = re.compile(
    r"\bmay die\b|\bpossibly\b|\bfate remains unknown\b|\bit'?s arguable\b", re.IGNORECASE,
)

REFERENCED_ONLY_RE = re.compile(
    r"\b(does not|doesn'?t|didn'?t)\s+appear\s+in\s+this\s+(movie|film)\b", re.IGNORECASE,
)
VOICE_RE = re.compile(r"\bvoice(d|s)?\s+(role|only|of)?\b|\bvoice[\s-]?over\b", re.IGNORECASE)

FLASHBACK_RE = re.compile(r"\bflashback\b", re.IGNORECASE)
TIME_LOOP_RE = re.compile(r"\btime[\s-]?loop\b|\bloops?\b", re.IGNORECASE)
VISION_RE = re.compile(r"\b(vision|dream|daydream|hallucination|premonition)\b", re.IGNORECASE)
ALTERNATE_TIMELINE_RE = re.compile(r"\balternate\s+(timeline|universe|reality)\b", re.IGNORECASE)

REVERSED_FINALITY_RE = re.compile(
    r"\brestored\b|\bbrought back\b|\bundone\b|\bresurrect|\brevived\b|\bsuspended animation\b|"
    r"\b(comes?|came|coming)\s+back\s+(to\s+life|from\s+the\s+dead)\b", re.IGNORECASE,
)
# A revival is not a true reversal if the text goes on to describe the
# SAME character being killed again afterward -- a real, confirmed
# case: Night of the Living Dead's Harry Cooper is shot, reanimates as
# a zombie, and "is shot repeatedly in the head" a second time; that
# second death is what actually sticks. Checked against only the text
# AFTER the revival match, so an unrelated death-method word earlier
# in the sentence (how the character died the FIRST time) never
# disqualifies a genuine reversal -- Cry of the Banshee's Roderick
# "comes back to life and kills [other characters]" has no death-
# method word applied to HIMSELF after his own revival, so his claim
# is correctly still a reversal.
REDEATH_AFTER_REVIVAL_RE = re.compile(
    r"\bshot\b|\bshoots?\b|\bstab(bed|s)?\b|\bdrown(ed|s|ing)?\b|\bburn(ed|s|t|ing)?\b|"
    r"\bstrangl(ed|es|ing)\b|\bchoked\b|\bhang(ed|s|ing)\b|\bpoison(ed|s|ing)?\b|"
    r"\bcrush(ed|es|ing)?\b|\bexplo(sion|des|ded)\b|\bbludgeon(ed|s|ing)?\b|"
    r"\bdecapitat(ed|es|ing)\b|\bbeheaded\b|\bkilled\s+again\b|\bdies\s+again\b|\bis\s+killed\b",
    re.IGNORECASE,
)
RETCONNED_FINALITY_RE = re.compile(r"\breveal(s|ed)?\b.{0,40}\b(actually|really)\b", re.IGNORECASE)

METHOD_KEYWORDS = [
    ("shooting", r"\bshot\b|\bshoots?\b|\bgunned down\b"),
    ("stabbing", r"\bstab(bed|s)?\b|\bknifed\b"),
    ("drowning", r"\bdrown(ed|s|ing)?\b"),
    ("burning", r"\bburn(ed|s|t|ing)?\b|\bfire\b|\bcrematorium\b"),
    ("strangulation", r"\bstrangl(ed|es|ing)\b|\bchoked\b"),
    ("hanging", r"\bhang(ed|s|ing)\b|\bneck snaps?\b"),
    ("poisoning", r"\bpoison(ed|s|ing)?\b"),
    ("crushing", r"\bcrush(ed|es|ing)?\b"),
    ("explosion", r"\bexplo(sion|des|ded)\b|\bblast\b|\bbomb(ed|s)?\b"),
    ("bludgeoning", r"\bbludgeon(ed|s|ing)?\b|\bhammer\b|\bbrick\b"),
    ("stone", r"\bturn(ed|s)?\s+(in)?to\s+stone\b"),
    ("illness", r"\bseptic(a)?emia\b|\bdisease\b|\billness\b|\brespiratory failure\b|\bmuscular dystrophy\b"),
    ("old_age", r"\bold age\b|\bpassage of time\b"),
    ("suicide", r"\bsuicide\b|\bkill(s|ed)? himself\b|\bkill(s|ed)? herself\b"),
    ("car_crash", r"\bcar crash\b|\brun over\b|\bvehicle\b"),
    ("falling", r"\bfalls?\b.{0,15}\b(off|from|into)\b|\bfell\b"),
]


def strip_wiki_markup(text: str) -> str:
    """[[target|display]] -> display; [[target]] -> target;
    [url display] -> display; strips bold/italic markers. Deliberately
    simple -- good enough for the bullet-list content this targets,
    not a general wikitext renderer."""
    text = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", text)
    text = re.sub(r"\[\[([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\s+([^\]]+)\]", r"\1", text)
    text = re.sub(r"\[https?://\S+\]", "", text)
    text = text.replace("'''", "").replace("''", "")
    return text


STRAY_QUOTE_RE = re.compile(r"(?<=\s)'(?=[A-Z])")


def clean_character_name(name: str | None) -> str | None:
    """A single-quoted informal nickname inside an already-italicized
    (''...'') character field (e.g. "Don Gallico 'The Great") collides
    with strip_wiki_markup's blind "''" -> "" replacement: the
    nickname's own closing quote gets consumed as if it were part of
    the italic markup's closing pair, leaving one dangling opening
    quote behind. An odd total apostrophe count is a reliable signal
    something was left unbalanced; removes the stray opening quote
    rather than guess where a closing one belongs -- "Don Gallico
    'The Great" -> "Don Gallico The Great", not a fabricated "'The
    Great'". A genuine word-internal apostrophe (O'Brien) always
    keeps an even count and is never touched."""
    if not name or name.count("'") % 2 == 0:
        return name
    return STRAY_QUOTE_RE.sub("", name, count=1).strip()


def extract_imdb_nconst(raw_wikitext: str) -> str | None:
    m = IMDB_NAME_RE.search(raw_wikitext)
    return m.group(1) if m else None


def extract_imdb_tconst(raw_wikitext: str) -> str | None:
    m = IMDB_TITLE_RE.search(raw_wikitext)
    return m.group(1) if m else None


def extract_categories(raw_wikitext: str) -> list[str]:
    return re.findall(r"\[\[Category:([^\]|]+)(?:\|[^\]]*)?\]\]", raw_wikitext)


def normalize_title_and_year(page_title: str) -> tuple[str, int | None]:
    """'House of Wax (1953)' -> ('House of Wax', 1953)."""
    m = re.search(r"^(.*?)\s*\((\d{4})\)\s*$", page_title.strip())
    if m:
        return m.group(1).strip(), int(m.group(2))
    return page_title.strip(), None


@dataclass
class RawClaim:
    character_name: str | None
    outcome_claimed: str      # 'dies' | 'survives' | 'unclear'
    original_text_excerpt: str
    presentation: str | None    # 'on_screen' | 'off_screen' | 'mentioned' | 'archival' | None
    certainty: str            # 'confirmed' | 'probable' | 'possible' | 'disputed'
    medium: str               # 'film' | 'television_episode' | 'television_series' | 'video_game'
    finality: str             # 'permanent' | 'temporary' | 'reversed' | 'retconned' | 'unknown'
    appearance_status: str | None   # 'credited' | 'voice' | 'character_referenced_only' | None
    event_scope: str          # 'main_story' | 'flashback' | 'vision' | 'alternate_timeline' | 'time_loop'
    method_normalized: str | None
    death_depiction: str | None    # what kind of death scene this is -- see cinemorgue_parse module docstring
    canonical_outcome: str         # what happens to the character in the released, primary story
    counterpart_title_or_actor: str | None = None   # the OTHER side of the claim, unresolved here
    needs_manual_review: bool = False   # a composite/multi-role character that couldn't be confidently split
    has_details: bool = True   # False for a bare bullet with no descriptive text at all -- its
    # outcome_claimed/canonical_outcome are a DEFAULT ("dies", for lack of anything else to say),
    # not an actual independent assertion, and must not out-vote a detailed claim's explicit outcome
    # when reconciling multiple sources for the same character (see cinemorgue_reconcile.populate_claims).
    scope_evidence: str | None = None   # the exact sentence that produced a non-main_story event_scope
    # (None for main_story) -- see _classify_event_scope. Makes the classification auditable: a UI can
    # show precisely which text justified "vision"/"flashback"/etc. instead of a black-box label.


def _classify_outcome(description: str) -> str:
    """The survival check is scoped away from parenthetical asides --
    "Jodie Foster (who survives the assault)" describes a co-victim,
    not the claim's subject, and must not flip the whole claim to
    'survives'. A GENUINE canonical-survival resolution ("he survives
    the film in reality") is never parenthetical in the real examples
    found so far, so this scoping doesn't lose real signal -- see
    _classify_canonical_outcome for that separate, still-detected case."""
    if not description:
        return "dies"
    scoped = PARENTHETICAL_RE.sub("", description)
    if SURVIVE_RE.search(scoped) and not NEGATED_SURVIVE_RE.search(scoped):
        return "survives"
    if UNCLEAR_RE.search(description):
        return "unclear"
    return "dies"


def _classify_death_depiction(description: str, outcome: str, event_scope: str, finality: str, certainty: str) -> str | None:
    """What KIND of death scene this is -- independent of whether the
    character canonically survives (see _classify_canonical_outcome).
    A vision death and a permanent death are both "a death was
    depicted"; only the canonical outcome differs."""
    if description and FABRICATED_DEATH_RE.search(description):
        return "fabricated_or_illusory_death"
    if description and FEIGNED_DEATH_RE.search(description):
        return "feigned_death"
    if description and DELETED_SCENE_RE.search(description):
        return "deleted_scene_death"
    if finality in ("reversed", "retconned") or event_scope == "time_loop":
        return "temporary_or_reversed_death"
    # A vision/flashback/alternate-timeline scope is itself evidence a
    # death was DEPICTED there, regardless of what outcome_claimed ended
    # up as -- "he survives the film in reality" can be true at the same
    # time as "he is killed in a hallucination". Checked independently
    # of outcome, unlike the branches below.
    if event_scope in ("vision", "flashback", "alternate_timeline"):
        return "dream_or_vision_death"
    if outcome == "unclear":
        return "ambiguous_event"
    if outcome == "dies":
        return "apparent_death" if certainty in ("probable", "possible") else "permanent_death"
    return None   # outcome == 'survives' with no death-scene evidence at all -- nothing depicted


def _classify_canonical_outcome(description: str, death_depiction: str | None, outcome: str) -> str:
    """What happens to the character in the released, primary-reality
    story -- as distinct from what was merely DEPICTED (a vision, a
    feigned death, a deleted scene). Explicit "survives ... in reality"
    / "the real X survives" language always wins, since it's a direct
    statement about the canonical story regardless of what depiction
    classification applies."""
    if description and CANONICAL_SURVIVES_RE.search(description):
        return "survives"
    if death_depiction in ("feigned_death", "temporary_or_reversed_death", "fabricated_or_illusory_death"):
        return "survives"
    if death_depiction == "deleted_scene_death":
        return "not_applicable"
    if death_depiction == "dream_or_vision_death":
        return "unresolved"   # depicted outside the main story; real-world fate not stated
    if outcome == "dies":
        return "dies"
    if outcome == "survives":
        return "survives"
    return "unresolved"


def _classify_presentation(description: str) -> str | None:
    if not description:
        return None
    if ARCHIVAL_RE.search(description):
        return "archival"
    if OFF_SCREEN_RE.search(description):
        return "off_screen"
    if ON_SCREEN_RE.search(description):
        return "on_screen"
    if MENTIONED_RE.search(description):
        return "mentioned"
    return None


def _classify_certainty(description: str) -> str:
    if not description:
        return "confirmed"
    if POSSIBLE_CERTAINTY_RE.search(description):
        return "possible"
    if PROBABLE_CERTAINTY_RE.search(description):
        return "probable"
    return "confirmed"


def _classify_appearance_status(description: str) -> str | None:
    if not description:
        return None
    if REFERENCED_ONLY_RE.search(description):
        return "character_referenced_only"
    if VOICE_RE.search(description):
        return "voice"
    return None


BACKWARD_REFERENCE_RE = re.compile(
    r"\b(is|was)\s+(shown|depicted|revealed|seen)\b.{0,40}\b(flashback|dream|vision|hallucination)\b|"
    r"\b(his|her|their|the)\s+death\b",
    re.IGNORECASE,
)
_SCOPE_PATTERNS = [
    ("time_loop", TIME_LOOP_RE), ("flashback", FLASHBACK_RE),
    ("alternate_timeline", ALTERNATE_TIMELINE_RE), ("vision", VISION_RE),
]


def _classify_event_scope(description: str) -> tuple[str, str | None]:
    """Scope is classified from the sentence that actually describes
    the death, not the whole (possibly multi-sentence) claim -- a
    LATER, unrelated sentence can mention a scope word without it
    applying to the death itself. Real example: Titanic's Jack Dawson
    ("Freezes to death... He later appears in the afterlife/dream to
    Kate at the end of the movie.") was getting vision-scoped purely
    because "dream" appeared in a trailing sentence about a posthumous
    epilogue apparition -- an unrelated, LATER event, not the death's
    own depiction.

    The death sentence is assumed to be the first one (true in every
    real example sampled so far). A LATER sentence's scope word only
    counts if it explicitly refers BACK to the death itself -- either
    a passive "is/was shown/depicted/revealed/seen ... in a flashback/
    dream/vision" construction (Marnie: "This is shown in a
    flashback..."; Wristcutters' Desiree: "she is shown falling... in
    a flashback...") or an explicit "his/her/their/the death" phrase
    (a real Twelve Minutes claim: "He survives in the rest of the time
    loops (his death is undone...)") -- as opposed to an ACTIVE,
    forward-moving new event that never re-mentions the death at all
    ("he later appears...", not a depiction of the death itself).

    Returns (scope, evidence_sentence) -- evidence_sentence is the
    exact sentence that produced a non-default scope, None for
    main_story, so the classification is auditable rather than a
    black box."""
    if not description:
        return "main_story", None
    if DELETED_SCENE_RE.search(description):
        return "deleted_scene", description
    sentences = re.split(r"(?<=[.;])\s+", description)
    death_sentence = sentences[0]
    for scope, pattern in _SCOPE_PATTERNS:
        if pattern.search(death_sentence):
            return scope, death_sentence
    for sentence in sentences[1:]:
        if not BACKWARD_REFERENCE_RE.search(sentence):
            continue
        for scope, pattern in _SCOPE_PATTERNS:
            if pattern.search(sentence):
                return scope, sentence
    return "main_story", None


def _classify_finality(description: str, outcome: str) -> str:
    if not description:
        return "unknown"
    reversal = REVERSED_FINALITY_RE.search(description)
    if reversal and not REDEATH_AFTER_REVIVAL_RE.search(description[reversal.end():]):
        return "reversed"
    if RETCONNED_FINALITY_RE.search(description):
        return "retconned"
    if outcome == "dies":
        return "permanent"
    return "unknown"


def _normalize_method(description: str) -> str | None:
    if not description:
        return None
    for method, pattern in METHOD_KEYWORDS:
        if re.search(pattern, description, re.IGNORECASE):
            return method
    return None


def _build_claim(character, description, excerpt, medium, counterpart) -> RawClaim:
    outcome = _classify_outcome(description)
    certainty = _classify_certainty(description)
    finality = _classify_finality(description, outcome)
    event_scope, scope_evidence = _classify_event_scope(description)
    depiction = _classify_death_depiction(description, outcome, event_scope, finality, certainty)
    return RawClaim(
        character_name=character or None,
        outcome_claimed=outcome,
        original_text_excerpt=excerpt,
        presentation=_classify_presentation(description),
        certainty=certainty,
        medium=medium,
        finality=finality,
        appearance_status=_classify_appearance_status(description),
        event_scope=event_scope,
        method_normalized=_normalize_method(description),
        death_depiction=depiction,
        canonical_outcome=_classify_canonical_outcome(description, depiction, outcome),
        counterpart_title_or_actor=counterpart,
        has_details=bool(description and description.strip()),
        scope_evidence=scope_evidence,
    )


QUOTED_NAME_RE_TEMPLATE = r'"{name}"'


def try_split_composite_character(character: str, description: str, excerpt: str, medium: str, counterpart) -> list[RawClaim] | None:
    """A composite character like "Nicholas/Sebastian Medina" sometimes
    has each sub-character's own outcome spelled out in the
    description, quoted by first name: '"Sebastian" presumably dies
    ... "Nicholas" falls onto a cave stalagmite...'. When at least two
    sub-names are found quoted in distinguishable sentences, this
    splits the composite into one RawClaim per sub-character with its
    own outcome. Returns None (never a guess) when the text doesn't
    support a confident split -- e.g. Cinemorgue's own bare title-page
    listings with no description at all, or a non-quoted pattern like
    Running Man's "the doppelganger"/"the real X" -- so the caller can
    fall back to a single composite claim marked for manual review."""
    if not character or "/" not in character or not description:
        return None
    sub_names = [s.strip() for s in character.split("/") if s.strip()]
    if len(sub_names) < 2:
        return None
    short_names = [s.split()[0] for s in sub_names]
    sentences = re.split(r"(?<=[.;])\s+", description)
    matches: dict[str, str] = {}
    for short in short_names:
        pattern = re.compile(QUOTED_NAME_RE_TEMPLATE.format(name=re.escape(short)))
        for sent in sentences:
            if pattern.search(sent):
                matches[short] = sent
                break
    if len(matches) < 2:
        return None
    return [
        _build_claim(full_name, matches[short], excerpt, medium, counterpart)
        for short, full_name in zip(short_names, sub_names, strict=True)
        if short in matches
    ]


DOPPELGANGER_SUFFIX_RE = re.compile(
    r"\b(doppelganger|duplicate|clone|double|impostor|copy)\b", re.IGNORECASE,
)


def try_split_doppelganger_character(character: str, description: str, excerpt: str, medium: str, counterpart) -> list[RawClaim] | None:
    """A second, narrower splitting strategy for composites
    try_split_composite_character can't handle: one sub-name is the
    other plus a look-alike suffix ("Ben Richards" / "Ben Richards
    Doppelganger"), so both share the same first word and the
    quoted-short-name anchor collides. Never quoted in the real
    examples found so far, so this anchors differently: the suffix
    word itself (doppelganger/duplicate/clone/double/impostor/copy)
    marks the sentence(s) about the look-alike, and "real {name}"
    marks the sentence(s) about the original. Returns None (never a
    guess) unless BOTH anchors are found in the text, so an unrelated
    composite never gets force-split."""
    if not character or "/" not in character or not description:
        return None
    sub_names = [s.strip() for s in character.split("/") if s.strip()]
    if len(sub_names) != 2:
        return None
    a, b = sub_names
    if b.lower().startswith(a.lower() + " ") and DOPPELGANGER_SUFFIX_RE.search(b[len(a):]):
        original, variant = a, b
    elif a.lower().startswith(b.lower() + " ") and DOPPELGANGER_SUFFIX_RE.search(a[len(b):]):
        original, variant = b, a
    else:
        return None
    sentences = re.split(r"(?<=[.;])\s+", description)
    variant_sentences = [s for s in sentences if DOPPELGANGER_SUFFIX_RE.search(s)]
    real_re = re.compile(r"\breal\b.{0,30}" + re.escape(original.split()[0]), re.IGNORECASE)
    original_sentences = [s for s in sentences if real_re.search(s)]
    if not variant_sentences or not original_sentences:
        return None
    return [
        _build_claim(original, " ".join(original_sentences), excerpt, medium, counterpart),
        _build_claim(variant, " ".join(variant_sentences), excerpt, medium, counterpart),
    ]


def _try_split_composite(character: str, description: str, excerpt: str, medium: str, counterpart) -> list[RawClaim] | None:
    """Tries every known composite-splitting strategy in order, falling
    through to the next when one can't confidently split the text.
    Never guesses -- see the two strategies' own docstrings."""
    return (
        try_split_composite_character(character, description, excerpt, medium, counterpart)
        or try_split_doppelganger_character(character, description, excerpt, medium, counterpart)
    )


# section header pattern -> medium. Order matters: more specific
# headers (Television/Video Game) are matched before the generic
# "Film Deaths" section they're distinguished from.
PERSON_SECTION_MEDIA = [
    (re.compile(r"==\s*Film Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "film"),
    (re.compile(r"==\s*Television Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "television_episode"),
    (re.compile(r"==\s*Video Game Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL), "video_game"),
]
PERSON_BULLET_RE = re.compile(
    r"^\*\s*(?P<title_year>.+?)\s*\[(?P<character>[^\]]*)\]:\s*(?P<description>.+)$",
)


def parse_person_page(raw_wikitext: str) -> list[RawClaim]:
    """Returns one RawClaim per bullet under Film/Television/Video Game
    Deaths, tagged with the medium its own section implies. The
    (unresolved) title string + year is kept in
    counterpart_title_or_actor for the caller to resolve against
    core.titles -- television episodes and video games won't resolve
    against core.titles (movie-scoped) and are correctly left
    unmatched rather than forced into a false movie match."""
    claims = []
    for section_re, medium in PERSON_SECTION_MEDIA:
        section_match = section_re.search(raw_wikitext)
        if not section_match:
            continue
        for line in section_match.group(1).splitlines():
            line = line.strip()
            if not line.startswith("*"):
                continue
            cleaned = strip_wiki_markup(line)
            m = PERSON_BULLET_RE.match(cleaned)
            if not m:
                continue
            title_year = m.group("title_year")
            year_match = re.search(r"\((\d{4})\)\s*$", title_year)
            title = title_year[: year_match.start()].strip() if year_match else title_year.strip()
            year = int(year_match.group(1)) if year_match else None
            description = m.group("description").strip()
            character = clean_character_name(m.group("character").strip())
            counterpart = f"{title}|{year}" if year else title
            split = _try_split_composite(character, description, line, medium, counterpart)
            if split:
                claims.extend(split)
            else:
                claim = _build_claim(character, description, line, medium, counterpart)
                if character and "/" in character:
                    claim.needs_manual_review = True
                claims.append(claim)
    return claims


TITLE_DEATHS_SECTION_RE = re.compile(
    r"==\s*(Male|Female)\s+Deaths\s*==(.*?)(?=\n==[^=]|\Z)", re.IGNORECASE | re.DOTALL,
)
TITLE_BULLET_RE = re.compile(
    r"^\*\s*\[\[(?P<actor>[^\]|]+)(?:\|[^\]]+)?\]\]\s*"
    r"(?:\[(?P<character>(?:[^\[\]]|\[\[[^\]]*\]\])*)\])?\s*(?P<note>.*)$",
)


def parse_title_page(raw_wikitext: str) -> list[RawClaim]:
    """Returns one RawClaim per '==Male/Female Deaths==' bullet, with
    the (unresolved) actor name kept in counterpart_title_or_actor.
    Always medium='film' -- title pages here are only ever created for
    films (see cinemorgue_ingest.classify_page)."""
    claims = []
    for _gender, section_text in TITLE_DEATHS_SECTION_RE.findall(raw_wikitext):
        for line in section_text.splitlines():
            line = line.strip()
            if not line.startswith("*"):
                continue
            cleaned = line.replace("'''", "").replace("''", "")
            m = TITLE_BULLET_RE.match(cleaned)
            if not m:
                continue
            note = (m.group("note") or "").lstrip(": ").strip()
            # the character marker can itself contain a nested wikilink
            # (e.g. an inter-wiki "[[starwars:Page|Display]]" for a
            # tie-in-universe character name) -- resolve that separately
            # from the outer single-bracket marker match above.
            character = clean_character_name(strip_wiki_markup((m.group("character") or "")).strip())
            actor = m.group("actor").strip()
            split = _try_split_composite(character, note, line, "film", actor)
            if split:
                claims.extend(split)
            else:
                claim = _build_claim(character, note, line, "film", actor)
                if character and "/" in character:
                    claim.needs_manual_review = True
                claims.append(claim)
    return claims
