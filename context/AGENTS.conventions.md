# Shared working conventions

`AGENTS.md` is the canon for workflow, constraints, verification and writing style. This file adds cross-repository working conventions that do not fit inside the canon. A repository's own `AGENTS.override.md` and project references still win on conflict.

## Facts and answers

- Answer the question asked. Do not expand the answer to neighboring people, teams or entities unless that context changes the answer, and then keep it to one line.
- Numbers, dates, statuses and identifiers come from the source system or a script, not from memory.
- Do not expose a bare internal identifier when a person needs the answer. Give the human-readable name first and the identifier only when it is needed for a command or lookup.
- A status is claimed only after the artifact was seen in the system where it is expected to live. Words alone, including a manager's words, are unverified: say what is missing for verification.
- If access to the source system is unavailable, the status stays unverified. Loss of authorization is not evidence that work is done.
- Before creating a file, search the project and its git history for an existing one. A second copy next to a moved or renamed file is worse than no file.

## Sources of truth

Keep these three kinds of information separate:

1. **Heard or read** in a meeting, message or document.
2. **Checked independently** in a tracker, wiki, calendar, repository or another system.
3. **Assumed** by the agent.

Every signal carries its source and date. A signal without a source cannot be shown to a person, because the natural answer is "where did you get that?". When there are two sources, cite both: where the requirement came from and where the current state was checked.

Do not mix independently found facts into a report about what was discussed. A participant can immediately see a line that was not said, and one such line devalues the rest of the report.

## Dates

- Never state a date from memory or infer it from a conversation. Recalculate it against the current signed or authoritative source.
- If a message and the authoritative document disagree, trust the document and flag the discrepancy. Messages often discuss a draft that was changed later.
- Check the weekday and timezone before naming a date or scheduling a slot.
- Where the repository has a date-calculating script or skill, use it and report the dates it returns together with their basis.

## Evaluating completed work

Evaluate the artifact, not only its formal location: can it be read, is it complete, does it answer the request. Storage in a different place is a discrepancy to name once, not automatically proof that the work was not done. The owner decides how the discrepancy is resolved; record that decision.

## Text conventions

These extend **Writing style** in `AGENTS.md`; they do not replace it.

- Keep the requester's wording where it is the requirement, even when it is informal. If you paraphrase, say whose words they are. If you added an interpretation, say that it is yours.
- Call a draft a draft and separate hypotheses from requirements. A smooth formulation with nothing behind it is worse than an honest unfinished one.
- Do not invent requirements. If a document does not contain a requirement, say so or mark the statement as team practice.
- Leave room for disagreement when assigning an owner, route or priority: state the proposal and invite correction rather than presenting it as already decided.
- Link the thing you name: a card, article, regulation, meeting or repository gets a link with readable text, not only a name, number or raw identifier. Where markup does not render, write the label and then the URL.
- Keep process metadata out of human-facing text. Marks made for routing, classification or the agent's own mechanism belong in the machine-readable artifact or not at all.
- A heading states a question or a direct action. A task title reads as a live request, not as a document topic with qualifiers.
