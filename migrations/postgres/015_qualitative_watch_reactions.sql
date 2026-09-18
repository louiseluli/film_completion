-- Film Completion v2 -- migration 015: qualitative watch reactions
-- (simplified revision -- the first version of this migration was
-- session-local and never populated with a real reaction; confirmed
-- empty before this rewrite, so it's revised in place rather than
-- layered under a new migration number.)
--
-- The first version had five independent categorical fields plus a
-- seven-dimension free-form tag system -- too elaborate for everyday
-- use. This keeps a reaction to one required choice, up to three
-- optional tags, an optional note, and an optional "more like this?".
-- engagement/rewatch_intent/recommendation_intent are kept as dormant
-- optional columns for possible future use, but nothing prompts for
-- them by default.

-- Fixed, small controlled vocabulary. Tags are referenced by stable
-- id everywhere else -- this is the one place spellings/labels live,
-- so "great acting"/"performances"/"good performances" can't coexist
-- as accidental duplicates.
CREATE TABLE personal.reaction_tag_definitions (
    tag_id    TEXT PRIMARY KEY,
    dimension TEXT NOT NULL CHECK (dimension IN ('experience', 'strength', 'reservation')),
    label     TEXT NOT NULL
);

INSERT INTO personal.reaction_tag_definitions (tag_id, dimension, label) VALUES
    ('moving',            'experience', 'Moving'),
    ('fun',               'experience', 'Fun'),
    ('tense',             'experience', 'Tense'),
    ('unsettling',        'experience', 'Unsettling'),
    ('comforting',        'experience', 'Comforting'),
    ('thought_provoking', 'experience', 'Thought-provoking'),
    ('acting',            'strength',   'Acting'),
    ('characters',        'strength',   'Characters'),
    ('direction',         'strength',   'Direction'),
    ('writing',           'strength',   'Writing'),
    ('atmosphere',        'strength',   'Atmosphere'),
    ('visuals',           'strength',   'Visuals'),
    ('music',             'strength',   'Music'),
    ('originality',       'strength',   'Originality'),
    ('predictable',       'reservation', 'Predictable'),
    ('slow',              'reservation', 'Slow'),
    ('confusing',         'reservation', 'Confusing'),
    ('shallow',           'reservation', 'Shallow'),
    ('too_long',          'reservation', 'Too long'),
    ('weak_ending',       'reservation', 'Weak ending');

CREATE TABLE personal.watch_reactions (
    reaction_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id      BIGINT NOT NULL REFERENCES personal.watch_sessions(session_id),
    user_id         BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst          TEXT NOT NULL REFERENCES core.titles(tconst),

    overall_feeling TEXT CHECK (overall_feeling IN ('loved', 'liked', 'mixed', 'not_for_me', 'disliked', 'unsure')),
    more_like_this  TEXT CHECK (more_like_this IN ('yes', 'some_aspects', 'no')),

    -- Dormant -- not asked by the CLI or the parser by default; kept
    -- only so a future feature doesn't need another migration to add
    -- them back.
    engagement            TEXT,
    rewatch_intent        TEXT,
    recommendation_intent TEXT,

    free_text       TEXT,
    source          TEXT NOT NULL DEFAULT 'manual_conversation',
    supersedes_reaction_id BIGINT REFERENCES personal.watch_reactions(reaction_id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_reactions_session ON personal.watch_reactions(session_id);
CREATE INDEX ix_reactions_user_title ON personal.watch_reactions(user_id, tconst);
CREATE INDEX ix_reactions_supersedes ON personal.watch_reactions(supersedes_reaction_id);

-- Up to three per reaction is a UX guideline enforced in
-- pipeline.postgres.watch_reactions (record_reaction), not a DB
-- constraint -- a hard "at most N rows per group" isn't expressible as
-- a plain CHECK, and a trigger for a single-user app's soft UX rule
-- was judged not worth the complexity.
CREATE TABLE personal.watch_reaction_tags (
    reaction_id BIGINT NOT NULL REFERENCES personal.watch_reactions(reaction_id),
    tag_id      TEXT NOT NULL REFERENCES personal.reaction_tag_definitions(tag_id),
    PRIMARY KEY (reaction_id, tag_id)
);
