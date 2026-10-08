from pipeline.postgres.cinemorgue_parse import (
    clean_character_name,
    extract_categories,
    extract_imdb_nconst,
    extract_imdb_tconst,
    extract_redirect_target,
    normalize_title_and_year,
    parse_person_page,
    parse_title_page,
    strip_wiki_markup,
)

# Real content sampled from the 2026-05-04 Cinemorgue Fandom dump
# (cinemorgue.fandom.com), used verbatim so these tests fail loudly if
# the parser regresses against actual site formatting.

VINCENT_PRICE_PAGE = """[[File:Edward-scissorhands2-screenshot.jpg|thumb|350px|Vincent Price in ''Edward Scissorhands'']]
[http://www.imdb.com/name/nm0001637/ Vincent Price] (1911 - 1993)

==Film Deaths==
*'''''[[Tower of London (1939)|Tower of London]]''[[Tower of London (1939)| (1939)]]''' [''[http://en.wikipedia.org/wiki/George_Plantagenet,_1st_Duke_of_Clarence Duke of Clarence]'']: Drowned in a vat of wine by [[Boris Karloff]] after being knocked unconscious by [[Basil Rathbone]].
*'''''Green Hell'' (1940)''' [''David Richardson'']: Shot with an arrow by a native.
*'''''[[The Pit and the Pendulum (1961)|Pit and the Pendulum]]''[[The Pit and the Pendulum (1961)| (1961)]]''' [''Nicholas/Sebastian Medina'']: Playing a dual role as father and son, "Sebastian" presumably dies (off-screen); he was only seen in flashbacks.

==Non-Death Roles==
*Some other section that should not be parsed.
"""

HOUSE_OF_WAX_PAGE = """
[[File:Houseofwax1.jpg|thumb]]House of Wax (1953)

Director: Andre De Toth

== Male Deaths ==
* [[Vincent Price]] [''Professor Henry Jarrod'']
* [[Roy Roberts]] [''Matthew Burke'']

== Female Deaths ==
* [[Carolyn Jones]] [''Cathy Gray'']
[[Category:1953 Films]]
[[Category:Films directed by André De Toth|Play Dirty (1968)]]
[[Category:Thriller]]
"""

TALES_OF_TERROR_PAGE = """[http://www.imdb.com/title/tt0056552/?ref_=nv_sr_2 Tales of Terror] (1962)

Director: Roger Corman

== Male Deaths ==
*[[Vincent Price]] [Locke/Fortunato/Valdemar]
*[[Basil Rathbone]]

== Female Deaths ==
* [[Leona Gage]]
[[Category:Anthology]]
[[Category:1962 Films]]
"""

TEN_COMMANDMENTS_SURVIVAL_PAGE = """==Male Deaths==
*[[Rushdy Abaza]] [''Hebrew at Golden Calf''] (presumably)
*[[Yul Brynner]] [''Rameses''] (passage of time)
"""


class TestStripWikiMarkup:
    def test_piped_wikilink(self):
        assert strip_wiki_markup("[[Tower of London (1939)|Tower of London]]") == "Tower of London"

    def test_bare_wikilink(self):
        assert strip_wiki_markup("[[Boris Karloff]]") == "Boris Karloff"

    def test_external_link_with_display_text(self):
        assert strip_wiki_markup("[http://example.com Duke of Clarence]") == "Duke of Clarence"

    def test_bold_and_italic_removed(self):
        assert strip_wiki_markup("'''''Green Hell''''' (1940)") == "Green Hell (1940)"


class TestCleanCharacterName:
    def test_dangling_single_quote_from_nickname_is_removed(self):
        # Real The Mad Magician bullet: a single-quoted nickname
        # ("'The Great") inside an already-italicized (''...'') field
        # loses its own closing quote to strip_wiki_markup's blind
        # "''" -> "" replacement, leaving one unpaired quote behind.
        assert clean_character_name("Don Gallico 'The Great") == "Don Gallico The Great"

    def test_word_internal_apostrophe_is_untouched(self):
        assert clean_character_name("O'Brien") == "O'Brien"

    def test_none_and_empty_pass_through(self):
        assert clean_character_name(None) is None
        assert clean_character_name("") == ""

    def test_balanced_quotes_are_untouched(self):
        assert clean_character_name("'Lucky' Jim") == "'Lucky' Jim"


class TestExtractImdbIds:
    def test_nconst_from_person_page(self):
        assert extract_imdb_nconst(VINCENT_PRICE_PAGE) == "nm0001637"

    def test_tconst_from_title_page_when_present(self):
        assert extract_imdb_tconst(TALES_OF_TERROR_PAGE) == "tt0056552"

    def test_none_when_absent(self):
        assert extract_imdb_tconst(HOUSE_OF_WAX_PAGE) is None


class TestExtractRedirectTarget:
    def test_real_accent_variant_redirect(self):
        # Real Cinemorgue page, confirmed in the pinned snapshot:
        # "Francois Guetary" (ASCII) is a bare redirect to the page
        # that actually carries his death info.
        assert extract_redirect_target("#REDIRECT [[François Guétary]]") == "François Guétary"

    def test_real_nickname_variant_redirect(self):
        assert extract_redirect_target('#REDIRECT [[Pat Morita]]') == "Pat Morita"

    def test_piped_redirect_target_uses_link_not_display_text(self):
        assert extract_redirect_target("#REDIRECT [[Ricky Schroder|Rick Schroeder]]") == "Ricky Schroder"

    def test_ordinary_page_is_not_a_redirect(self):
        assert extract_redirect_target(VINCENT_PRICE_PAGE) is None

    def test_none_and_empty_text_are_not_redirects(self):
        assert extract_redirect_target(None) is None
        assert extract_redirect_target("") is None


class TestExtractCategories:
    def test_extracts_all_categories_ignoring_pipe_suffix(self):
        cats = extract_categories(HOUSE_OF_WAX_PAGE)
        assert "1953 Films" in cats
        assert "Films directed by André De Toth" in cats
        assert "Thriller" in cats


class TestNormalizeTitleAndYear:
    def test_standard_format(self):
        assert normalize_title_and_year("House of Wax (1953)") == ("House of Wax", 1953)

    def test_no_year(self):
        assert normalize_title_and_year("Vincent Price") == ("Vincent Price", None)


class TestParsePersonPage:
    def test_extracts_one_claim_per_bullet(self):
        claims = parse_person_page(VINCENT_PRICE_PAGE)
        assert len(claims) == 3

    def test_does_not_parse_outside_film_deaths_section(self):
        claims = parse_person_page(VINCENT_PRICE_PAGE)
        texts = [c.original_text_excerpt for c in claims]
        assert not any("Non-Death" in t or "other section" in t for t in texts)

    def test_title_year_and_character_extracted(self):
        claims = parse_person_page(VINCENT_PRICE_PAGE)
        green_hell = next(c for c in claims if "Green Hell" in c.counterpart_title_or_actor)
        assert green_hell.counterpart_title_or_actor == "Green Hell|1940"
        assert green_hell.character_name == "David Richardson"
        assert green_hell.outcome_claimed == "dies"

    def test_off_screen_and_implied_certainty_detected(self):
        claims = parse_person_page(VINCENT_PRICE_PAGE)
        pit = next(c for c in claims if "Pit and the Pendulum" in c.counterpart_title_or_actor)
        assert pit.presentation == "off_screen"
        assert pit.certainty == "probable"  # "presumably"
        assert pit.outcome_claimed == "dies"

    def test_piped_wikilink_title_resolved_correctly(self):
        claims = parse_person_page(VINCENT_PRICE_PAGE)
        tower = next(c for c in claims if "Tower of London" in c.counterpart_title_or_actor)
        assert tower.counterpart_title_or_actor == "Tower of London|1939"
        assert tower.character_name == "Duke of Clarence"

    def test_no_deaths_section_returns_empty(self):
        assert parse_person_page("Just some text with no sections.") == []


class TestParseTitlePage:
    def test_extracts_claims_from_both_male_and_female_sections(self):
        claims = parse_title_page(HOUSE_OF_WAX_PAGE)
        actors = {c.counterpart_title_or_actor for c in claims}
        assert actors == {"Vincent Price", "Roy Roberts", "Carolyn Jones"}

    def test_character_extracted_per_actor(self):
        claims = parse_title_page(HOUSE_OF_WAX_PAGE)
        price = next(c for c in claims if c.counterpart_title_or_actor == "Vincent Price")
        assert price.character_name == "Professor Henry Jarrod"

    def test_actor_with_no_character_bracket_still_parsed(self):
        claims = parse_title_page(TALES_OF_TERROR_PAGE)
        rathbone = next(c for c in claims if c.counterpart_title_or_actor == "Basil Rathbone")
        assert rathbone.character_name is None

    def test_slash_separated_dual_role_character_kept_as_is(self):
        # Known limitation, documented: dual-role entries aren't split
        # into separate claims -- the raw text is preserved for review.
        claims = parse_title_page(TALES_OF_TERROR_PAGE)
        price = next(c for c in claims if c.counterpart_title_or_actor == "Vincent Price")
        assert price.character_name == "Locke/Fortunato/Valdemar"

    def test_presumably_note_marks_probable_certainty_not_unclear_outcome(self):
        claims = parse_title_page(TEN_COMMANDMENTS_SURVIVAL_PAGE)
        abaza = next(c for c in claims if c.counterpart_title_or_actor == "Rushdy Abaza")
        assert abaza.certainty == "probable"
        assert abaza.outcome_claimed == "dies"

    def test_no_male_or_female_deaths_section_returns_empty(self):
        assert parse_title_page("No relevant sections here.") == []

    def test_character_marker_with_nested_interwiki_link_resolves_to_display_text(self):
        # Real Star Wars: A New Hope bullet: the character marker itself
        # contains a nested [[starwars:Page|Display]] link (a tie-in-wiki
        # cross-reference), which used to truncate character_name at the
        # link's own internal "]]" instead of the marker's own closing "]".
        page = (
            "==Male Deaths==\n"
            "*[[Alec Guinness]] [''[[starwars:Obi-Wan_Kenobi|Obi-Wan (Ben) Kenobi]]'']\n"
        )
        claims = parse_title_page(page)
        guinness = next(c for c in claims if c.counterpart_title_or_actor == "Alec Guinness")
        assert guinness.character_name == "Obi-Wan (Ben) Kenobi"


class TestSurvivalDetection:
    def test_explicit_survives_overrides_default_dies(self):
        claims = parse_person_page(
            "==Film Deaths==\n*'''''Some Film'' (1999)''' [''Hero'']: Shot but survives the film.\n"
        )
        assert claims[0].outcome_claimed == "survives"

    def test_negated_survive_does_not_trigger_survival(self):
        claims = parse_person_page(
            "==Film Deaths==\n*'''''Some Film'' (1999)''' [''Hero'']: He does not survive the crash.\n"
        )
        assert claims[0].outcome_claimed == "dies"

    def test_wont_survive_is_also_a_negation(self):
        # Real Interstellar/Older Murphy text: "won't survive" was
        # previously missed by NEGATED_SURVIVE_RE (only "does not/
        # doesn't/never/fails to" were covered), so SURVIVE_RE's bare
        # match on "survive" flipped this dies-claim to 'survives' --
        # exactly backwards from what the sentence says.
        claims = parse_person_page(
            "==Film Deaths==\n*'''''Interstellar'' (2014)''' [''Older Murphy'']: Likely dies of old age; "
            "given her age and poor health, it's easy to say that she won't survive too long.\n"
        )
        assert claims[0].outcome_claimed == "dies"


# Real content sampled from James McAvoy's Cinemorgue page (as supplied
# directly by the user from the live site, and confirmed identical to
# what the 2026-05-04 dump already had stored). Exercises the medium/
# finality/appearance_status/event_scope qualifiers added after this
# richer example was reviewed.
JAMES_MCAVOY_PAGE = """[http://www.imdb.com/name/nm0564215/ James McAvoy] (1979 - )

==Film Deaths==
*'''''Speak No Evil''' (2024)''' [''Paddy'']: Bludgeoned to death with a brick by [[Dan Hough]] for avenging himself.
*'''''[[The Chronicles of Narnia: Prince Caspian (2008)|The Chronicles of Narnia: Prince Caspian]]''''' '''[[The Chronicles of Narnia: Prince Caspian (2008)|(2008)]]''' [''Mr. Tumnus'']: Whilst James doesn't appear in this movie, it is revealed that his character had died of old age during the passage of time since the previous movie.
*'''''[[The Chronicles of Narnia: The Lion, the Witch, and the Wardrobe (2005)|The Chronicles of Narnia: The Lion, the Witch, and the Wardrobe]]''''' '''[[The Chronicles of Narnia: The Lion, the Witch, and the Wardrobe (2005)|(2005)]]''' [''Mr. Tumnus, the Faun'']: Turned into stone by [[Tilda Swinton]]; he is later restored by Aslan's powers.
*'''''Submergence''' (2017)''' [''James More'']: Possibly killed in an airstrike; his fate remains unknown, but given the injuries he could have sustained in the explosion, he may die.

==Television Deaths==
*'''''Band of Brothers: Replacements''' (2001)''' [''Private James W. Miller'']: Killed in an explosion when a shell hits his trench during a battle.

==Video Game Deaths==
*'''''Twelve Minutes'' (2021)''' [''Husband'']: Strangled to death, as Daisy Ridley looks on in horror. He survives in the rest of the time loops (his death is undone when everything resets twelve minutes earlier).
"""


class TestMediumClassification:
    def test_film_deaths_section_tagged_film(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.medium == "film"

    def test_television_deaths_section_tagged_television_episode(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        band_of_brothers = next(c for c in claims if "Band of Brothers" in c.counterpart_title_or_actor)
        assert band_of_brothers.medium == "television_episode"

    def test_video_game_deaths_section_tagged_video_game(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        twelve_minutes = next(c for c in claims if "Twelve Minutes" in c.counterpart_title_or_actor)
        assert twelve_minutes.medium == "video_game"


class TestAppearanceStatus:
    def test_character_referenced_only_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        caspian = next(c for c in claims if "Prince Caspian" in c.counterpart_title_or_actor)
        assert caspian.appearance_status == "character_referenced_only"

    def test_normal_appearance_has_no_special_status(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.appearance_status is None


class TestFinality:
    def test_reversed_death_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        narnia1 = next(c for c in claims if "Lion, the Witch" in c.counterpart_title_or_actor)
        assert narnia1.finality == "reversed"

    def test_plain_death_defaults_permanent(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.finality == "permanent"

    def test_comes_back_to_life_detected_as_reversed(self):
        # Real excerpt from Cinemorgue's Patrick Mower person page,
        # "Cry of the Banshee" (tt0065597) -- this exact wording
        # ("comes back to life", not "revived"/"resurrect"/"brought
        # back") previously fell through to the outcome=='dies'
        # default of 'permanent', which then disagreed with the same
        # film's own title-page bullet ("(revived)", correctly
        # 'reversed') and produced a false certainty='disputed' event.
        page = (
            "[http://www.imdb.com/name/nm0610273/ Patrick Mower] (1938 - )\n\n"
            "==Film Deaths==\n"
            "*'''''[[Cry of the Banshee (1970)|Cry of the Banshee]]'' (1970)''' [''Roderick'']: "
            "Shot in the head by [[Hilary Dwyer]] when he transforms into his demonic form and "
            "tries to kill [[Vincent Price]]. He later mysteriously comes back to life and kills "
            "Hilary, [[Carl Rigg]], [[Andrew McCulloch]] and Vincent.\n"
        )
        claims = parse_person_page(page)
        roderick = next(c for c in claims if "Banshee" in c.counterpart_title_or_actor)
        assert roderick.finality == "reversed"
        assert roderick.death_depiction == "temporary_or_reversed_death"
        assert roderick.canonical_outcome == "survives"

    def test_revival_followed_by_a_second_death_stays_permanent(self):
        # Real excerpt from Cinemorgue's Night of the Living Dead page,
        # Harry Cooper/"Karl" (tt0063350) -- a revival is not a true
        # reversal when the SAME character is killed again afterward.
        # Flipping this to 'reversed'/'survives' would have been just
        # as wrong as the original 'permanent' bug on Roderick, in the
        # opposite direction.
        page = (
            "[http://www.imdb.com/name/nm0999999/ Fixture Actor] (1930 - )\n\n"
            "==Film Deaths==\n"
            "*'''''[[Night of the Living Dead (1968)|Night of the Living Dead]]''''' "
            "'''[[Night of the Living Dead (1968)|(1968)]]''' [''Harry Cooper'']: Shot in the "
            "chest with a shotgun during a struggle with [[Duane Jones]]; he then goes down into "
            "the basement and dies of ripping his arm. Shortly afterwards, Karl comes back to "
            "life as a zombie and is shot repeatedly in the head (off-camera) by Duane.\n"
        )
        claims = parse_person_page(page)
        harry = next(c for c in claims if "Living Dead" in c.counterpart_title_or_actor)
        assert harry.finality == "permanent"
        assert harry.death_depiction == "permanent_death"
        assert harry.canonical_outcome == "dies"


class TestEventScope:
    def test_time_loop_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        twelve_minutes = next(c for c in claims if "Twelve Minutes" in c.counterpart_title_or_actor)
        assert twelve_minutes.event_scope == "time_loop"

    def test_main_story_default(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.event_scope == "main_story"


class TestSentenceLocalScope:
    def test_later_unrelated_sentence_does_not_change_scope(self):
        # Real Titanic/Jack Dawson text: "dream" appears in a later
        # sentence about a posthumous afterlife apparition -- an
        # unrelated, later event, not a depiction of the death itself.
        text = (
            "==Film Deaths==\n*'''''Titanic'' (1997)''' [''Jack Dawson'']: Freezes to death while "
            "hanging on to the side of a makeshift raft in the water, after ensuring Kate Winslet is "
            "safely aboard the raft. He later appears in the afterlife/dream to Kate at the end of "
            "the movie.\n"
        )
        claims = parse_person_page(text)
        assert claims[0].event_scope == "main_story"
        assert claims[0].scope_evidence is None

    def test_backward_referencing_flashback_sentence_still_counts(self):
        # Real Marnie/Sailor text: the death sentence itself has no
        # scope keyword, but the NEXT sentence explicitly refers back
        # to it ("This is shown in a flashback...").
        text = (
            "==Film Deaths==\n*'''''Marnie'' (1964)''' [''Sailor'']: Beaten to death with a fireplace "
            "poker by Melody Thomas Scott, while Bruce is attacking Louise Latham. This is shown in a "
            "flashback when Tippi Hedren finally remembers her long-repressed childhood trauma.\n"
        )
        claims = parse_person_page(text)
        assert claims[0].event_scope == "flashback"
        assert "This is shown in a flashback" in claims[0].scope_evidence

    def test_explicit_death_backreference_also_counts(self):
        # Real Twelve Minutes text: the later sentence isn't passive
        # ("is shown"), but explicitly re-mentions "his death" -- a
        # different, equally valid way of referring back.
        text = (
            "==Film Deaths==\n*'''''Twelve Minutes'' (2021)''' [''Husband'']: Strangled to death, as "
            "Daisy Ridley looks on in horror. He survives in the rest of the time loops (his death is "
            "undone when everything resets twelve minutes earlier).\n"
        )
        claims = parse_person_page(text)
        assert claims[0].event_scope == "time_loop"
        assert "his death is undone" in claims[0].scope_evidence

    def test_scope_keyword_in_the_death_sentence_itself_is_always_used(self):
        text = (
            "==Film Deaths==\n*'''''Yes Man'' (2008)''' [''Carl Allen'']: In a dream sequence, Jim is "
            "found dead on his couch. (Jim survives the film in reality.)\n"
        )
        claims = parse_person_page(text)
        assert claims[0].event_scope == "vision"
        assert claims[0].scope_evidence.startswith("In a dream sequence")


class TestUncertainOutcome:
    def test_fate_remains_unknown_is_unclear_and_possible(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        submergence = next(c for c in claims if "Submergence" in c.counterpart_title_or_actor)
        assert submergence.outcome_claimed == "unclear"
        assert submergence.certainty == "possible"


class TestMethodNormalization:
    def test_bludgeoning_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.method_normalized == "bludgeoning"

    def test_explosion_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        band_of_brothers = next(c for c in claims if "Band of Brothers" in c.counterpart_title_or_actor)
        assert band_of_brothers.method_normalized == "explosion"

    def test_stone_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        narnia1 = next(c for c in claims if "Lion, the Witch" in c.counterpart_title_or_actor)
        assert narnia1.method_normalized == "stone"


# --- Regression tests for the semantic corrections identified while
# reviewing the pilot: subject-scoped survival detection, feigned/
# deleted-scene depictions, canonical outcome vs. depicted death, and
# dual-role splitting. All text below is real, sampled from the
# 2026-05-04 dump's actual pages for these titles.

class TestSubjectScopedSurvival:
    def test_brave_one_co_victim_survival_does_not_flip_subjects_outcome(self):
        # Naveen Andrews/David Kirmani is beaten to death; Jodie Foster,
        # a co-victim mentioned in a parenthetical aside, survives --
        # that aside must not flip THIS claim to 'survives'.
        text = (
            "==Film Deaths==\n"
            "*'''''The Brave One''''' '''(2007)''' [''David Kirmani'']: Beaten to death by "
            "Luis Da Silva Jr., Blaze Foster and Rafael Sardina, when they attack Naveen and "
            "Jodie Foster (who survives the assault) in an alley.\n"
        )
        claims = parse_person_page(text)
        assert claims[0].outcome_claimed == "dies"
        assert claims[0].canonical_outcome == "dies"

    def test_running_man_real_character_survival_still_detected(self):
        # Unlike the parenthetical aside above, "The real Ben Richards
        # survives the film" is its own independent clause about the
        # claim's own subject (in the dual-role sense) -- must still
        # register as a survival signal. This composite now splits
        # cleanly into two claims via try_split_doppelganger_character
        # (see TestDualRoleSplitting), so neither needs manual review.
        text = (
            "==Film Deaths==\n"
            "*'''''The Running Man'' (1987)''' [''Ben Richards / Ben Richards Doppelganger'']: "
            "Playing dual roles, the doppelganger is impaled on a spiked wall by Jesse Ventura. "
            "The real Ben Richards survives the film.\n"
        )
        claims = parse_person_page(text)
        real = next(c for c in claims if c.character_name == "Ben Richards")
        assert real.outcome_claimed == "survives"
        assert real.needs_manual_review is False


class TestFeignedDeath:
    def test_faked_marker_classified_as_feigned_death_with_canonical_survival(self):
        text = "* [[Cary Grant]] [''Roger Thornhill''] (faked)"
        claims = parse_title_page(f"==Male Deaths==\n{text}\n")
        assert claims[0].death_depiction == "feigned_death"
        assert claims[0].canonical_outcome == "survives"

    def test_faked_word_inside_a_compound_parenthetical_still_detected(self):
        # Real The Dark Knight Rises bullet: "faked" isn't the sole
        # content of its parenthetical (unlike North by Northwest's
        # bare "(faked)"), so the original \(faked\)-only pattern
        # missed it entirely.
        text = "*[[Christian Bale]] (Bruce Wayne / Batman; '''faked''')"
        claims = parse_title_page(f"==Male Deaths==\n{text}\n")
        assert claims[0].death_depiction == "feigned_death"
        assert claims[0].canonical_outcome == "survives"


class TestFabricatedOrIllusoryDeath:
    def test_hoax_death_staged_by_other_characters_is_not_feigned_by_the_victim(self):
        # Real The Craft (1996) bullet for Mr. Bailey: OTHER characters
        # stage a fake death report about him as a hoax to manipulate a
        # third party -- he never fakes his own death (that would be
        # feigned_death), and the text is explicit that this isn't a
        # real death at all.
        text = (
            "* [[Mr. Bailey]]: His death in a plane crash is reported in a TV news bulletin, "
            "but this turns out to be an illusion that the other girls have created in order "
            "to draw out the target. (Since this is a hoax, I wasn't sure whether to list it.)"
        )
        claims = parse_title_page(f"==Male Deaths==\n{text}\n")
        assert claims[0].death_depiction == "fabricated_or_illusory_death"
        assert claims[0].canonical_outcome == "survives"


class TestPremonitionIsAVisionScope:
    def test_premonition_death_with_explicit_reality_survival_is_a_vision_death(self):
        # Real Final Destination/Clear Rivers text: the franchise's
        # central device is a "premonition", not covered by the
        # original vision/dream/hallucination keyword list, so this
        # depicted death within it was missed entirely (depiction=None)
        # despite an explicit "survives in reality" resolution.
        text = (
            "==Film Deaths==\n*'''''Final Destination'' (2000)''' [''Clear Rivers'']: Blown up on Flight 180 "
            "during a premonition. However, she survives in reality.\n"
        )
        claims = parse_person_page(text)
        assert claims[0].event_scope == "vision"
        assert claims[0].death_depiction == "dream_or_vision_death"
        assert claims[0].canonical_outcome == "survives"


class TestCanonicalSurvivesPhraseVariants:
    def test_survives_the_actual_movie_counts_as_canonical_survival(self):
        # Real Final Destination/Alex Browning text: "survives the
        # actual movie" wasn't recognized by the original CANONICAL_
        # SURVIVES_RE (only "...in reality" / "real...survives" were).
        text = (
            "==Film Deaths==\n*'''''Final Destination'' (2000)''' [''Alex Browning'']: Although he survives "
            "the actual movie, the DVD includes an alternate ending in which he is electrocuted.\n"
        )
        claims = parse_person_page(text)
        assert claims[0].death_depiction == "deleted_scene_death"
        assert claims[0].canonical_outcome == "survives"


class TestDeletedSceneDeath:
    def test_deleted_scene_footage_excluded_from_released_film_canon(self):
        text = (
            "*'''''The Big Boss'' (1971)''' [''Cheng Choa-An'']: According to new deleted scenes "
            "footage he was originally killed first of the film for breaking the ice. There's "
            "footage that exists of the manager throwing his severed head into an ice box. "
            "This was later erased and buried."
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert claims[0].death_depiction == "deleted_scene_death"
        assert claims[0].canonical_outcome == "not_applicable"

    def test_slash_joined_deleted_extended_scene_is_recognized(self):
        # Real There's Something About Mary/Sully text: "deleted/
        # extended scene" wasn't recognized by the original
        # \bdeleted scenes?\b pattern (the slash-joined second word
        # breaks the literal phrase), leaving this claim's depiction
        # as None and canonical_outcome falling to the raw 'survives'
        # -- which then falsely disputed against a bare title-page
        # bullet defaulting to 'dies'.
        text = (
            "*'''''There's Something About Mary'' (1998)''' [''Sully'']: Although he survives in "
            "the theatrical version, the US DVD includes a deleted/extended scene in which he is "
            "devoured by a pet snake."
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert claims[0].death_depiction == "deleted_scene_death"

    def test_resuscitated_in_theatrical_release_counts_as_canonical_survival(self):
        # Real 28 Days Later/Jim text: "resuscitated" wasn't
        # recognized as survival language (only "survive[sd]?" was),
        # so this claim's canonical_outcome fell to the depiction-
        # based 'not_applicable' default instead of the more precise,
        # explicitly-stated 'survives'.
        text = (
            "*'''''28 Days Later'' (2002)''' [''Jim'']: Goes into cardiac arrest after being shot "
            "in the chest. He is resuscitated in the theatrical release, but dies in the alternate "
            "ending included in the US DVD."
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert claims[0].canonical_outcome == "survives"


class TestVisionDeathWithCanonicalSurvival:
    def test_avengers_hallucination_death_resolves_to_canonical_survival(self):
        text = (
            "*'''''[[Avengers: Age of Ultron (2015)|Avengers: Age of Ultron]]''''' "
            "'''[[Avengers: Age of Ultron (2015)|(2015)]]''' [''Thor'']: Killed (off-screen) in "
            "a fight with aliens in a hallucination that Robert Downey Jr. experiences while "
            "under the influence of Elizabeth Olsen's powers; he survives the film in reality."
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert claims[0].death_depiction == "dream_or_vision_death"
        assert claims[0].canonical_outcome == "survives"

    def test_serious_man_dream_sequence_resolves_to_canonical_survival(self):
        text = (
            "*'''''[[A Serious Man (2009)|A Serious Man]]''''' '''[[A Serious Man (2009)|(2009)]]''' "
            "[''Larry Gopnick'']: In a dream sequence, he is shot in the head by Peter Breithmater "
            "after Peter shoots Richard Kind. (He survives the movie in reality - however, the "
            "conversation that he has over the phone with his doctor in the final scene strongly "
            "implies that he has been diagnosed with cancer)."
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert claims[0].death_depiction == "dream_or_vision_death"
        assert claims[0].canonical_outcome == "survives"

    def test_bare_title_page_vision_note_has_no_canonical_claim_either_way(self):
        # The title page's terse "(dream sequence)" note has no
        # explicit survival language -- canonical_outcome should be
        # 'unresolved', not silently defaulted to 'dies' or 'survives'.
        claims = parse_title_page("==Male Deaths==\n*[[Chris Hemsworth]] [Thor Odinson] (dream sequence)\n")
        assert claims[0].death_depiction == "dream_or_vision_death"
        assert claims[0].canonical_outcome == "unresolved"


class TestDualRoleSplitting:
    def test_pit_and_pendulum_splits_into_two_independent_claims(self):
        text = (
            "*'''''[[The Pit and the Pendulum (1961)|Pit and the Pendulum]]''[[The Pit and the "
            "Pendulum (1961)| (1961)]]''' [''Nicholas/Sebastian Medina'']: Playing a dual role as "
            'father and son, "Sebastian" presumably dies (off-screen); he was only seen in '
            'flashbacks. "Nicholas" falls onto a cave stalagmite in a struggle with Patrick Westwood.'
        )
        claims = parse_person_page(f"==Film Deaths==\n{text}\n")
        assert len(claims) == 2
        by_char = {c.character_name: c for c in claims}
        assert set(by_char) == {"Nicholas", "Sebastian Medina"}
        assert by_char["Sebastian Medina"].outcome_claimed == "dies"
        assert by_char["Sebastian Medina"].certainty == "probable"
        assert by_char["Nicholas"].outcome_claimed == "dies"
        assert not any(c.needs_manual_review for c in claims)

    def test_tales_of_terror_bare_composite_marked_for_review_not_split(self):
        # No description text at all on the title page -- nothing to
        # split on, so it stays one composite claim, flagged.
        claims = parse_title_page("==Male Deaths==\n*[[Vincent Price]] [Locke/Fortunato/Valdemar]\n")
        assert len(claims) == 1
        assert claims[0].character_name == "Locke/Fortunato/Valdemar"
        assert claims[0].needs_manual_review is True

    def test_running_man_doppelganger_splits_into_real_and_double(self):
        # Neither sub-name is quoted, and both share the same first
        # word ("Ben"), so the quoted-short-name splitter can't
        # distinguish them -- try_split_doppelganger_character anchors
        # on the "doppelganger" keyword and the "real {name}" phrase
        # instead.
        text = (
            "* [[Arnold Schwarzenegger]] [Ben Richards / Ben Richards Doppelganger]: Playing dual "
            "roles, the doppelganger is impaled on a spiked wall by [[Jesse Ventura]]. The real "
            "Ben Richards survives the film."
        )
        claims = parse_title_page(f"==Male Deaths==\n{text}\n")
        assert len(claims) == 2
        by_char = {c.character_name: c for c in claims}
        assert set(by_char) == {"Ben Richards", "Ben Richards Doppelganger"}
        assert by_char["Ben Richards"].outcome_claimed == "survives"
        assert by_char["Ben Richards"].death_depiction is None
        assert by_char["Ben Richards"].canonical_outcome == "survives"
        assert by_char["Ben Richards Doppelganger"].outcome_claimed == "dies"
        assert by_char["Ben Richards Doppelganger"].death_depiction == "permanent_death"
        assert by_char["Ben Richards Doppelganger"].canonical_outcome == "dies"
        assert not any(c.needs_manual_review for c in claims)

    def test_doppelganger_split_declines_without_both_anchors(self):
        # A composite that happens to share a first word but has
        # neither a "doppelganger"-style suffix keyword nor a "real
        # {name}" clause must not be force-split.
        claims = parse_title_page(
            "==Male Deaths==\n*[[Some Actor]] [Ben Richards / Ben Richards Jones]: Both die.\n",
        )
        assert len(claims) == 1
        assert claims[0].character_name == "Ben Richards / Ben Richards Jones"
        assert claims[0].needs_manual_review is True


class TestDeletedSceneEventScope:
    def test_big_boss_deleted_scene_gets_deleted_scene_scope_not_main_story(self):
        claims = parse_person_page(
            "==Film Deaths==\n"
            "*'''''The Big Boss'' (1971)''' [''Cheng Choa-An'']: According to new deleted scenes "
            "footage he was originally killed first of the film for breaking the ice. There's "
            "footage that exists of the manager throwing his severed head into an ice box. This "
            "was later erased and buried.\n",
        )
        assert claims[0].death_depiction == "deleted_scene_death"
        assert claims[0].event_scope == "deleted_scene"
