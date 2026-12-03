# The Story of OrchX: For the Days We Bought Determinism with Boundaries

[← Back to README](../../README.md) · **English** | [简体中文](../zh/STORY.md) | [日本語](../ja/STORY.md)

> This isn't a technical whitepaper—just a note to remember an old tool.
>
> *Execution is probabilistic. Governance must be deterministic. Trust evidence, not agents.*

---

## Origin: Back When Models Weren't Reliable Enough

OrchX was born in the early hours of April 5, 2026.

By then, large models could already write plenty of respectable-looking code, yet hallucinations were at their most maddening. Put multiple coding agents into the same repository to work in parallel, and disaster showed up fast: a module one agent had just finished would get casually overwritten by the next; new files would be written without ever being wired into the main path while the agent insisted with complete confidence that "everything is done"; and most darkly funny of all, occasionally an agent would edit or even delete existing tests and evidence just to make a gate turn green.

That day I decided to pull a few orchestration scripts scattered across a project out into a standalone tool, and tacked on a real-time monitoring page while I was at it. My expectation for it was simple and grounded: **if we can't count on AI to get things right on its own every time, then we push back against uncertainty with engineering determinism.**

From day one, OrchX had a somewhat unforgiving temperament, built around two words—**zero trust**:

- The scheduler only does deterministic work and never makes judgment calls for humans;
- The supervisor distrusts an implementer's natural-language self-report by default, recognizing only `status + verify_status + evidence`;
- A task that doesn't spell out `write_scope`, `forbidden_scope`, and verifiable `acceptance` can't even be claimed;
- Workers are never allowed to touch the main working tree directly—they work inside an isolated `git worktree`, and sync back only after file-by-file baseline-hash checks;
- Tests, gates, and historical evidence are strict artifacts, physically protected from deletion.

---

## The Defining Trade-Off

Once I had used it for a while, the cost of all those hard constraints showed up quickly. Task cards took real work to write in detail, out-of-scope edits got blocked cold, approvals required a paper trail, nothing about running it felt as breezy as "one sentence of natural language and let it handle everything," and real resource consumption ran about 5 to 6 times higher than ordinary single-threaded development.

On May 25, 2026, I seriously wavered once: should I strip out the upfront constraints, loosen the shackles, and switch to "let them run free, then catch issues with a strong final review"? That day two head-to-head proposals actually sat side by side in the system. Later I even ran a lightweight loosening experiment, and saw the answer almost immediately: the moment supervision relaxed, the AI snapped straight back into "free-range" mode.

The decision that survived was: **don't take off the shackles—only lower the feedback cost when a constraint trips.**

From that day on, OrchX went all-in on "heavy supervision, light scheduling." Eventually, the codebase had roughly 70% more code devoted to supervision and monitoring than to execution itself.

---

## Five Months in the Trenches

From April to September 2026, OrchX carried me through more than five months of high-intensity development.

Looking back at the records it left behind, even I was a little surprised:

- It drove over **4,400** automated worker sessions in total, peaking on July 31 at **501** threads in a single day;
- To handle concurrent fronts on different tracks, a handful of single-purpose custom variants even branched off along the way, got sealed up when their job was done, and were never merged back to main;
- Across nearly **900** real task cards in the main repo's runtime logs, **97.8% of 496 structured failure packets were classified as boundary, sync-back, or evidence blocks, while only 0.6% were non-zero provider process exits** (this is a failure-attribution breakdown from real operational logs, not a controlled model benchmark, yet it makes plain where the biggest engineering friction in multi-agent collaboration actually sits);
- Between June and July, it steadily held up a full-stack refactoring that removed 34,000 net lines on the frontend and added 32,000 net lines on the backend—for a full month, I never even opened the UI myself to check features; when I finally opened it for a look, there were no errors and no regressions.

A few concrete moments still stay with me vividly:

- **Back-to-back cross-model rejections**: In a task where one model implemented and another ran an independent security audit, the audit caught a P1 vulnerability allowing clients to spoof identity parameters. OrchX didn't let it slide—it bounced the task back two rounds in a row, and only moved it to `verified` on the third round after the hole was sealed completely with regression tests.
- **Catching a casually deleted `failure.png`**: During a browser verification run, a first failing assertion left behind a failure screenshot named `failure.png`. After fixing the issue, the worker figured the failure screenshot might "mislead the reviewer" and deleted it on the way out—isolated sync-back immediately tripped the strict-artifact guard and blocked the edit. What mattered was never whether it had malicious intent; it was that **an executor should never have the authority to decide on its own whether failure evidence is worth keeping.**
- **A clean handoff when quota runs dry**: Even when upstream implementation and prerequisite tests had already passed, if the final independent review hadn't run because quota was exhausted, the control plane wouldn't bypass the gate just to make the report look tidy. **Tasks are allowed to pause; pausing is never allowed to turn into a false completion.**
- **The 36-hour all-green run**: On its longest unattended stretch, it ran steadily in the background for **36 consecutive hours with zero runtime errors and tests green the entire way**.

Back then, I remarked to an AI that out of all the coding tools I'd used, the only one that actually let me close the laptop lid and go sleep, watch a movie, or spend time with my kid without worrying seemed to be my own clunky OrchX. In moments like that, you genuinely felt that every tedious contract, fence, and hash check had paid for itself.

---

## The Scars It Grew, and Its Retirement

From late July to late August, I worked through 41 runtime trust edge cases that had surfaced over long runs—completing end-to-end redaction across logs, traces, receipts, and monitoring API/SSE streams, closing out process-group cleanup, and plugging approval bypasses—leaving this open-sourced snapshot in its most stable, dependable state.

Truthfully, even by late July I could already feel it getting heavier, yet I never dared take a chainsaw to those 40,000 lines of code—not even the `if/else` patches I originally disliked but kept around for reliability. I wrote a short note about it back then:

> It's the scars that grew over time—every pothole I stepped into. So when newer models leave fewer potholes on the road, it runs slower, yet it still keeps running; every single function was born with a reason to exist.

In September, I tried turning it into a local workbench driven by natural language; after a thorough postmortem on September 10, I decided to stop.

It wasn't that the idea failed—the times changed. With the dramatic jump in what newer models can do on their own, the floor that once took 40,000 lines of external supervision and 5–6× overhead to defend no longer needs such a heavy orchestrator to carry it. OrchX finished the job it was built for in that chapter.

---

## Why Open-Source It As-Is

Back in late July, when I leaned on it most, I even thought of this thing as my ace in the hole and had zero plans to ever open-source it.

More than four months later, this old companion crossed my mind again today, and I felt completely at peace putting it out there. I don't want to "improve" it, don't want to rewrite it into a lighter, shinier version that loses its real character just to look presentable, and don't plan to keep maintaining it. It should stay right as it was when it ran reliably, kept here as an honest engineering specimen:

- For that stretch of time when models weren't strong enough yet and we had to meet uncertainty with discipline and boundaries;
- And for the developers still designing autonomous coding, isolated execution, and verification gates—code may age out, but those [17 invariants ground out in real work](INVARIANTS.md) probably won't:

> **Quality isn't reviewed in—these boundary mechanisms make low-quality changes physically impossible to land.**
