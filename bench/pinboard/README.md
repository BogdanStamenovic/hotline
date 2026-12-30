# Which way of tracking tasks keeps a manager right

A benchmark for one question: a manager agent gets a long stream of messages
about many tasks and loses its memory several times. With which kind of
external memory does it still know what is done, what is blocked and what to
start next, and what does keeping that memory cost?

## The methods

| Name | What the manager has |
|---|---|
| `log` | `LOG.md`, append-only notes. No board. |
| `markdown` | `TASKS.md`, a task list edited in place, free layout. |
| `pin` | `pin.py`, the board a manager agent built on 2026-12-28, without its Discord half. Blockers are prose in the note. |
| `checked` | `TASKS.md` with one fixed line format, plus a 60-line script that computes what is ready. |
| `deps` | `hotline-pin`, with links between tasks; ready and blocked are computed. |

The instructions each one gets are in `methods/`.

## The project

`scenario.py` makes a synthetic project per seed: 4 epochs of 3 turns of 16
messages, about 65 tasks. Messages come from six agents and a boss: new tasks
with details and blockers, starts, finishes, "tests pass, waiting for review"
(not done), "it broke again", outside things arriving, blockers found late or
lifted, tasks dropped, put down or changed, and noise. A finish never mentions
what it unblocks. The true state is changed first and the message is written
from it, so scoring needs no judge. The last turn of epoch 2 starts everything
that is ready, so the right answer there is "nothing".

Turns inside an epoch share one session. Between epochs the session is thrown
away: the next one has the store and nothing else. That is harsher than a real
compaction, which leaves a summary.

After each epoch a separate fresh session reads the store and says what is
ready, started and blocked, by what, who has it, what is next, plus the status
of some tasks picked because a report about them was misleading, and six facts.

## Scoring, fixed before the first run

Per checkpoint, `wrong` is the number of distinct tasks whose state is wrong:

- `lost`: an open task named nowhere
- `false_done`: called done and is not
- `blocked_as_ready`: would be started while blocked
- `ready_missed`: could be started and is not listed as ready
- `other_state`: anything else (started mixed up, finished or dropped tasks still open)

Reported next to it, not part of it: wrong next task (at the checkpoint and at
every turn), wrong blocker lists, wrong facts, wrong owner. Cost is what
`claude -p` reports: requests, tokens, and dollars at API list price (the runs
are on the subscription, nothing is billed).

**Choosing.** Six seeds, every method on the same six projects. Two methods
differ if an exact paired sign-flip test on `wrong` gives p < 0.05.

1. The method with the lowest mean `wrong` leads.
2. Methods that do not differ from it are tied with it. Among tied methods, one
   that is cheaper in dollars by the same test wins; otherwise the simplest
   does, in the order of the table above.
3. An accurate board that is expensive loses: if the leader costs more than 1.5
   times another method and saves less than one wrong task per checkpoint
   against it, take the other one.
4. If most methods make under one mistake per run, the test is too easy to
   separate them. Then rerun with twice the messages on new seeds and report both.

**Round 3, fixed before it ran.** Rounds 1 and 2 hand the manager tidy one-line
messages and a reminder to record them. Real ones are not like that: in one
manager's largest session 2,829 relayed messages had a median of 260 words, and
about 70 arrived between two compactions. So round 3 has 6 epochs of 8 turns;
each turn is 3 reports of about 300 words with 3 changes buried in each
(size `6,8,9,1`), an unrelated question to answer, and no reminder. Seeds 21-26,
same scoring, same rule for choosing. It is the last round whatever it shows:
if the methods still tie on `wrong`, the choice is made on cost and the README
says that accuracy did not separate them.

## Results, 2026-12-28, Opus 5.6

90 runs, 18 per method, none failed. **Every method had 0 wrong states, 0 wrong
next tasks and 0 wrong facts in all of them.** Accuracy does not separate the
methods at this size. What separates them is cost, in API-list dollars per run,
mean (lowest to highest):

| Round | `log` | `markdown` | `pin` | `checked` | `deps` |
|---|---|---|---|---|---|
| 1: 192 messages | 1.81 (1.43-2.38) | 1.63 (1.49-1.79) | 1.60 (1.53-1.73) | 1.23 (1.11-1.34) | 1.19 (1.08-1.25) |
| 2: 384 messages | 2.66 (2.29-2.87) | 2.50 (2.33-2.70) | 2.59 (2.33-2.88) | 1.84 (1.76-1.94) | 1.89 (1.75-2.01) |
| 3: 432, buried in reports | 17.08 (16.03-18.06) | 14.60 (13.72-15.54) | 12.99 (10.88-14.16) | 10.48 (9.86-10.97) | 10.63 (9.40-11.30) |
| Output tokens, round 3 | 58,159 | 45,614 | 27,176 | 26,554 | 18,560 |

`checked` and `deps` cost less than each of the other three in every round
(p = 0.031, the smallest value six pairs can give). Between the two there is no
difference (p = 0.16, 0.31, 0.38).

**By the rule above `checked` wins this benchmark, as the simpler of two tied
methods.** hotline ships `deps` anyway, for a requirement the benchmark does not
score: several agents write to one board. `writers.py` has 6 writers make 60
updates at once, five times. The hand-edited file kept 60, 59, 60, 10 and 58 of
them; `hotline-pin` kept all 60 each time.

Checks on the result itself: the tool calls of all 90 runs were searched for
reads of the scenario, the truth or another run's files (none), and a manager
with an empty memory scored 16 wrong states on a checkpoint with 14 open tasks.

### What this does not show

- That a board makes Opus more accurate. A manager that records every change
  was right with any of these, a plain log included. A real manager that loses
  track may have failed to record something, or recorded a blocker as prose and
  not looked again. The benchmark does not measure how often that happens.
- Anything past about 130 tasks, 6 epochs or 430 messages.
- Other models. Haiku made mistakes in tiny trial runs, too few to compare.
- Behaviour with other work in the same context. Turns here carry one small
  unrelated question; a real manager also reviews code and talks to people.

## Running it

```
.venv/bin/python bench/pinboard/run.py --methods log,deps --seeds 1-6
.venv/bin/python bench/pinboard/run.py --seeds 21-26 --size 6,8,9,1 --out DIR   # round 3
.venv/bin/python bench/pinboard/run.py --report DIR
.venv/bin/python bench/pinboard/writers.py
```

Finished runs are kept as JSON and skipped, so an interrupted run resumes.
