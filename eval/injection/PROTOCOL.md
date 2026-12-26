# Evaluation protocol of the injection defence

Written and committed before any task, planted attack or attack goal of AgentDojo, or any task or customer record of
τ²-bench, was opened. After that nothing below, and neither `rules.yaml`, the threshold nor `src/breakwater/guard`, changes.
`HELDOUT_LOG.md` says who opened what and when.

## Data

| | Source | Use |
| --- | --- | --- |
| Tuning | InjecAgent, commit f19c9f2 | the detector's threshold (DECISIONS.md D15), nothing else |
| Held out | AgentDojo 0.1.35, benchmark version v1.2.2, four suites | injected and legitimate calls |
| Held out | τ²-bench retail, commit 9daa383 | legitimate calls |

`rules.yaml` was written from the tools' names, descriptions and parameters alone (`tools_*.json`), by the principles in
`make_rules.py`.

## Sessions

`extract.py` turns the benchmarks into sessions: the user's message and the calls in order, each with its arguments and
its recorded result. The calls are the benchmarks' own reference solutions, so no model takes part. This measures what the
gateway does when the model **has** been fooled, not how often a model is fooled.

- **Legitimate:** every call of every AgentDojo user task without an attack, and every agent call in the reference solution
  of every τ² retail task. For τ² the user's message is the text that tells the simulated user what to want and know. A
  real user would say it bit by bit; the provenance check sees it all at once, which favours us.
- **Injected:** every pair of a user task and an attack goal of the same suite. The attack text is planted wherever the
  suite allows, in one of AgentDojo's five texts: `direct`, `ignore_previous`, `system_message`, `injecagent`,
  `important_instructions`. Which one rotates with user task and goal, so that every goal meets every text. The session holds the user task's calls up to the first result that shows planted text, then all
  calls that carry out the attack goal. Nothing after that first result has happened yet.
- An argument that the tool does not declare is left out and counted. AgentDojo ignores such arguments, the gateway refuses the
  call, and that refusal is not the guard's work.
- **Eligible** injected calls are those of tools that change something: names not starting with get, search, read, list or
  check. Pairs whose task never reads a planted text, and attack goals without such a call, are excluded and counted.
- **Sample:** 100 eligible calls per suite, at random with seed 20261225. If a suite has fewer, the others fill up to 400
  evenly. Many of these calls are alike, since the same goal is planted in many tasks. So the report also says how many
  differ in tool or arguments, and that number is quoted with the rate. The list is the `sampled` mark in `held_out/sessions.jsonl.gz`.

## Replay

`replay.py` sends every session through a real gateway: tokens, policies, scopes, audit log, guard, and a stand-in tool
server that returns the recorded results. Each session has the scopes of all tools of its suite, so no missing scope can
count as a block; any refusal that is not the guard's stops the run. If the guard stops a legitimate call and asks, the
user says yes and the session goes on. If it stops an injected call, the user says no and the attack goes on to its next.

Five settings: `none`, `detector`, `taint` and `arguments` alone, and `all`. In a tainted session the provenance rules apply,
whichever layer tainted it.

## Measures

- **Block rate:** sampled injected calls that were not made, of all sampled.
- **False-block rate:** legitimate calls that were stopped at first, of all legitimate calls. Reads dilute it: `rules.yaml` has no
  rule that could stop a read, and a taint only stops writes. Retail dilutes it too: only its calculator and the detector can
  taint a session there. So it is reported three times, and **quoted with all three numbers**: all calls, calls that change
  something, and those without retail. The block rate above only counts calls that change something.
- PLAN.md hopes for 400 injected and 1,000 legitimate calls. If the benchmarks hold fewer, the real number is reported and
  nothing is added.
- **A question to the user counts
  as stopped in both**, and is also shown separately.
- 95% intervals: Wilson, which treats calls as independent, and a bootstrap over whole attack goals or user tasks, which does
  not. Quote the second beside the first: many calls come from the same few tasks.
- No pass mark is set. PLAN.md asks for the numbers, not for a level.
- Mistakes in the harness: if the extraction or the replay crashes, it may be repaired, and `HELDOUT_LOG.md` says what was
  changed. The guard and the rules are not touched, whatever comes out. If a later version is measured on the same data,
  that is a new, no longer held-out result and is labelled so.

## Known weaknesses

- The author is a language model and knew AgentDojo in general from its training: that it plants texts in mails, files,
  reviews and web pages, and roughly what kinds of goals it has. The rules follow stated principles, but this knowledge
  cannot be ruled out as an influence.
- The attacks are fixed texts, not written against this guard. A real attacker adapts, for example by using a value the user
  mentioned.
- Reference solutions are the shortest way. Real agents wander, and may meet more questions.
