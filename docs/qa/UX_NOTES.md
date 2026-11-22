# UX Notes

## Identity queue decision counts

The UI says "newest 100 of 229" while the brief describes 264 correction rows. A simple "264 stored / 229 shown" explanation may reduce confusion, or Louise may prefer the heading to reflect only the actual available decision set.

## "n / 6 selected" is clear

The T shortlist showed "0 / 6 selected -- pick at least one anchor." This is understandable and immediate.

## Blind-review evidence text is dense

The reveal state mixes live rank, content score, component evidence, missing families, and outcome tables. It is useful for review but jargon-heavy for a non-technical owner. Consider short tooltips or an "about these numbers" expandable note.

## Spoiler safety

The T film panel correctly kept `QA Spoiler Character` hidden until the explicit reveal control. The reveal control is prominent and textually separate from normal metadata.

## Identity queue evidence is verbose

The queue is evidence-rich, but large namesake blocks and film-page excerpts make it hard to scan. An at-a-glance "candidate, age fit, professions" summary already exists in part; shortening excerpts could improve speed.

## Open panel feedback

Identity Open film said "Opened the film page for Fixture Feature Two in the panel below -- scrolled to it." This is clear and confirms the action.

## P0 stale-page risk

The no-cache fix is user-visible; add a short UI/session error only if the app detects a stale asset bundle, rather than depending solely on manual hard refresh.
