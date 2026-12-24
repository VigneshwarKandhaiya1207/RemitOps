Escalation notes for the on-call engineer. These notes have no headings, so the whole file is one
section named after the file.

Page the owning team first. If they do not acknowledge within fifteen minutes, page their manager.
If the incident affects payments, open a bridge call at once. Keep a written timeline in the
incident channel from the first page onwards: who was paged, when they answered, what was tried,
and what changed. Every action that touches production is written down before it is taken, with
the command and the expected result, so that anyone joining the call can follow what happened
without asking. When an action fails, write the error as it appeared, not a summary of it. When
the incident is resolved, the timeline becomes the first draft of the review, and the review is
due within five working days. The review names no one: it describes what the system allowed, not
who made a mistake. Actions from the review are tracked as tickets with an owner and a date, and
the review is closed only when every action is done or deliberately dropped with a reason. A
review that ends with "be more careful" has not found the cause. The cause is the condition that
let a reasonable person take an action that turned out to be harmful, and the fix changes that
condition. Examples are a missing confirmation, a dashboard that hid the error, or a runbook step
that was out of date. Each of these can be fixed, and each fix is checked at the next game day.
A game day replays a past incident against a staging copy of the system, with the fix in place,
and passes only when the same steps no longer cause the same harm. Game days are scheduled by
the team that owns the fix, announced a week ahead, and run by someone who was not on the
original call, so that the runbook is tested by a reader who does not already know the answer.
Whatever that reader had to ask is a gap in the runbook, and the gap is fixed before the game day
is marked as passed.
