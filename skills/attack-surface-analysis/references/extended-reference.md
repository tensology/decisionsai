## The results

- **Ids**: stage 1 numbers its candidates and findings from F101, stage 2 its findings from F201, stage 3 from F301, up to 99 each; what goes beyond stays in inventory.md, and the report says so. Anything flagged along the way that is no finding of the stage's gets an id, and both records, of its own.
- **The results record**: beside each evidence record the stage agent writes `<id>.json`, one JSON object. It holds:
  - `id`, and `title`: one line that says what is wrong;
  - `outcome`: `confirmed`, `refuted` or `unresolved`, as the clean agent answered; `unproven`, where the stage itself could not prove it; `observed`, where something flagged went to no clean agent, with its `file` and `line`;
  - `verification`:
    - for a confirmed finding, only what the clean agent narrowed or corrected in the claim, empty if nothing (a lower rating goes in `checked_severity`, and `title` and `impact` say what was confirmed);
    - for an observed one, why it went to no clean agent;
    - otherwise the refuting evidence, or what blocked the check or the trace;
  - `question`: an open question for the user that bears on it, if any, with what follows from each answer, and no severity;
  - `chain`: a chain that the report describes and this record's other keys do not, in which one finding or flagged item opens the way to another, or widens who can reach it: one text with the ids, each step and any caveat, at most 60 words, no severity. Shorten no other key for it.
- **A confirmed finding's record** also holds:
  - `severity`, the stage agent's rating as written before the check, and `checked_severity`, the clean agent's;
  - `cwe_id`: the one CWE that names the weakness (`CWE-306`); `CWE-1188` for code that is only reachable by default and unused;
  - `file`, `line` and `symbol` (the function around it): in stage 1, the first line of the code that is reached (not of the entry point that leads to it), or, where a setting, a script or a document exposes the whole program, the line that does so; in stage 2, the first line that runs too early; in stage 3, the check that the combination of settings defeats; for a flagged flaw, its own line;
  - `snippet`: the code on that line as it stands, or empty if it holds a credential;
  - `impact`: what an attacker gains as the code stands, or that nothing is claimed;
  - `description`: two or three sentences on what is reachable or switched off, why nothing stops it, and which part rests on knowledge and not on code that was read;
  - `exploit_scenario`: what an attacker sends, and what then runs;
  - `preconditions`, a list, empty if nothing is needed: the login, each option with its value, the number of changes from the default configuration;
  - `recommendation`: the smallest change that closes it, and what its patch, if any, changes for users. Name no path to the patch: the results script adds it.
- **Severity** rates what an attacker gains from the code as it stands, never the bugs that exposed code might hold. `CRITICAL`: severe impact with nothing in the attacker's way. `HIGH`: severe impact behind one real hurdle. `MEDIUM`: bounded impact, or severe impact behind several hurdles. `LOW`: limited impact and demanding exploitation. A hurdle is a login, a victim's action, a defense to defeat, or each option that must be changed from its default. Where nobody gains anything yet, because code merely runs early or by default, the severity is `LOW`, and `exploit_scenario` ends by saying that no flaw in the exposed code is claimed. Between two tiers, take the lower.
- **A gate's claim** of no change to default behavior goes to the clean agent as its finding's id with `-gate` added (F101-gate). Its outcome sets only the gate's name and `gate` in its finding's record, and what the clean agent found goes into `recommendation`, not `verification`, worded as a reading of the code: nothing was run. `gate` replaces no prefix: a gate with none is ready only where each finding that it names has `gate` `confirmed`.
- **A patch's name** opens with the id of each of its stage's findings that it closes (F101-legacy-off.patch, F301-F302-F304-auth.patch: every id is written out). Before the ids stands `refuted-` or `unresolved-` when its finding, or a gate's own claim, has that outcome, or `waiting-` when it hangs on the user's answer. If more than one applies, use the first of these: `refuted-`, `unresolved-`, `waiting-`. Write no patch for an unproven finding that waits on no answer.

## The handoff

The handoff is a compression, not an archive: facts the next stage would otherwise re-derive, never the reasoning. Keep it under about 150 lines; evidence stays in findings/, and traces are never inlined.

Every handoff carries:

- **Target**: name, the pin as the starting instructions give it, checkout path.
- **Entry points**: the inventoried entry points, one line each with file:line.
- **Summary numbers**: the stage's headline measurements.
- **Open items**: unproven and unresolved items and questions for the user, one line each.

Stage-specific additions:

- **Stage 1 to stage 2**: what the default configuration actually enables; the confirmed candidates (reachable by default, unused by default functionality), one line each with their axis movement; the gates designed; regression.patch.
- **Stage 2 to stage 3**: the authentication boundary locations, one per mechanism, with file:line; a summary of the implemented state machine (state variables and dispatch structure); the security enforcement points recorded along the way — these seed stage 3's enforcement-point inventory; counts of intended-early and unintended-early items.

The receiving stage treats handoff claims as leads to verify, not facts to republish: any handoff claim that enters the stage's own findings is re-proven by the stage's own method first. If the handoff's pin differs from the stage's own `pin:` line, the stage uses nothing in the handoff, works as with `handoff: none`, and says so in its report.

## Adversarial validation: the clean agent

- After a stage's findings are proven, and before the report is written, each finding goes to a **clean agent**: a fresh agent context that has not seen the stage agent's reasoning, working notes, traces, or transcript.
- The clean agent receives: the path of this file (its rules bind the clean agent too), the checkout path, the finding's id, its claim stated as a single falsifiable sentence with its coordinates — the entry point, the code location, the option names and values — and any materials the stage file names for that kind of claim. It never receives the recorded trace or the stage agent's analysis, and reads nothing under the output directory but those materials.
- Its brief: try to prove the claim wrong as hard as you try to prove it right. Re-derive the claim from the code itself. Check the cheap refutations first: a guard the claim missed, a configuration the program rejects, an effect that is documented after all.
- One clean agent may batch several of a stage's findings; clean means no access to the stage agent's reasoning, not one agent per finding.
- Each finding's validation record gets one outcome: **confirmed** (the clean agent independently established the claim), **refuted** (the clean agent found evidence the claim is wrong — recorded in full), or **unresolved** (neither established, with what blocked it). With each finding that it confirms, the clean agent gives its own severity, on the scale under "The results". It is not told the stage agent's rating. A finding that is confirmed with no severity counts as unresolved. A gate's claim has no severity.
- Something flagged along the way that claims a flaw in the target goes to the clean agent, and is recorded as a finding. What the stage file asks of its own findings does not bind it, and no patch bears its id. A note that some code could not be read claims no flaw.
