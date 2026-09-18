from pipeline.postgres.cinemorgue_parse import (
    extract_categories,
    extract_imdb_nconst,
    extract_imdb_tconst,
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


class TestExtractImdbIds:
    def test_nconst_from_person_page(self):
        assert extract_imdb_nconst(VINCENT_PRICE_PAGE) == "nm0001637"

    def test_tconst_from_title_page_when_present(self):
        assert extract_imdb_tconst(TALES_OF_TERROR_PAGE) == "tt0056552"

    def test_none_when_absent(self):
        assert extract_imdb_tconst(HOUSE_OF_WAX_PAGE) is None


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


class TestEventScope:
    def test_time_loop_detected(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        twelve_minutes = next(c for c in claims if "Twelve Minutes" in c.counterpart_title_or_actor)
        assert twelve_minutes.event_scope == "time_loop"

    def test_main_story_default(self):
        claims = parse_person_page(JAMES_MCAVOY_PAGE)
        speak_no_evil = next(c for c in claims if "Speak No Evil" in c.counterpart_title_or_actor)
        assert speak_no_evil.event_scope == "main_story"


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
