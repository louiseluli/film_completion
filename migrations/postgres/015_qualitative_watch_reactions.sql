-- Film Completion v2 -- migration 015: qualitative watch reactions
-- A session-specific, multidimensional reaction -- never a single
-- numerical score. Every categorical field is nullable: Louise may
-- give only part of a reaction, and the recommender must be able to
-- tell "not for me" from "hasn't said yet" (both look like NULL absent
-- a real value, but only the former is a signal -- see reaction_id
-- IS NOT NULL as the actual "a reaction exists" check, not any one
-- field being non-null).
--
-- Rewatches get their own reaction (tied to the specific session, not
-- the title) since a reaction can genuinely change on a rewatch.
-- Corrections never overwrite -- supersedes_reaction_id chains to a
-- new row, exactly like watch_events' 'corrected' event type.

CREATE TABLE personal.watch_reactions (
    reaction_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id        BIGINT NOT NULL REFERENCES personal.watch_sessions(session_id),
    user_id           BIGINT NOT NULL REFERENCES personal.users(user_id),
    tconst            TEXT NOT NULL REFERENCES core.titles(tconst),

    overall_response  TEXT CHECK (overall_response IN (
                          'new_favorite', 'loved_it', 'enjoyed_it', 'admired_more_than_enjoyed',
                          'mixed_feelings', 'interesting_not_for_me', 'disliked_it',
                          'need_time_to_process', 'unfair_to_judge'
                        )),
    engagement        TEXT CHECK (engagement IN (
                          'completely_absorbed', 'consistently_engaged', 'engaged_in_parts',
                          'struggled_to_stay_interested', 'bored', 'stopped_watching'
                        )),
    more_like_this    TEXT CHECK (more_like_this IN (
                          'yes_very_similar', 'yes_certain_aspects', 'maybe_right_mood',
                          'no', 'actively_avoid_similar'
                        )),
    rewatch_intent    TEXT CHECK (rewatch_intent IN (
                          'rewatch_soon', 'rewatch_someday', 'rewatch_with_someone',
                          'worth_seeing_once', 'would_not_rewatch', 'never_again'
                        )),
    recommendation_intent TEXT CHECK (recommendation_intent IN (
                          'recommend_enthusiastically', 'recommend_to_right_person',
                          'recommend_with_caveats', 'would_not_recommend', 'not_sure_yet'
                        )),

    free_text         TEXT,             -- the original natural-language input, if any, verbatim
    source            TEXT NOT NULL DEFAULT 'manual_conversation',
    supersedes_reaction_id BIGINT REFERENCES personal.watch_reactions(reaction_id),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_reactions_session ON personal.watch_reactions(session_id);
CREATE INDEX ix_reactions_user_title ON personal.watch_reactions(user_id, tconst);
CREATE INDEX ix_reactions_supersedes ON personal.watch_reactions(supersedes_reaction_id);

-- Normalized tags: a dimension (what kind of tag this is), the tag
-- text itself (controlled vocabulary or custom free text -- is_custom
-- distinguishes them), and a stance (a tag like "disturbing" is not
-- inherently negative -- stance is what carries the actual valence).
CREATE TABLE personal.watch_reaction_tags (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reaction_id BIGINT NOT NULL REFERENCES personal.watch_reactions(reaction_id),
    dimension   TEXT NOT NULL CHECK (dimension IN (
                    'emotion', 'strength', 'reservation', 'personal_relationship',
                    'context', 'desired_more_of', 'desired_less_of'
                  )),
    tag         TEXT NOT NULL,
    stance      TEXT NOT NULL CHECK (stance IN (
                    'positive', 'negative', 'mixed', 'descriptive', 'want_more', 'want_less'
                  )),
    is_custom   BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX ix_reaction_tags_reaction ON personal.watch_reaction_tags(reaction_id);
CREATE INDEX ix_reaction_tags_dimension_tag ON personal.watch_reaction_tags(dimension, tag);
