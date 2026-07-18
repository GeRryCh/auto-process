---
name: next-task
description: >-
  Work through the project's TODO.md task queue one item at a time. Use this
  whenever the user says "next task", "work on the todo", "pick up the next
  item", "what should I do next", "continue the todo list", or otherwise asks
  you to start, claim, or finish work tracked in TODO.md. Handles claiming a
  task (marking it in-progress), skipping tasks another agent already claimed,
  and closing out a finished task (marking it done). Trigger even when the user
  doesn't say the file name — any request to advance the project's task list
  means this skill.
---

# next-task

TODO.md is a shared work queue. Several agents may read it at once, so the
markers exist to prevent two agents grabbing the same item. Respect them and the
queue stays sane; ignore them and two agents redo each other's work.

## The three task states

Each task is one Markdown checkbox line. State lives in the checkbox + an
optional `(in-progress):` tag right after it:

| State | Line looks like | Meaning |
|-------|-----------------|---------|
| todo | `- [ ] wire up the exporter` | free to claim |
| in-progress | `- [ ] (in-progress): wire up the exporter` | someone is on it — hands off |
| done | `- [x] wire up the exporter` | finished |

Sub-bullets indented under a task are its detail, not separate tasks — leave
them attached to their parent.

## Claiming the next task

When asked to start work:

1. Read TODO.md top to bottom.
2. Take the **first** `- [ ]` line that does **not** carry `(in-progress):`.
   Skip every in-progress one — another agent owns it, and stepping on it is the
   exact collision these markers prevent.
3. Claim it by inserting `(in-progress): ` right after the checkbox, preserving
   the original task text:
   - Before: `- [ ] wire up the exporter`
   - After:  `- [ ] (in-progress): wire up the exporter`
4. Save TODO.md, then tell the user which task you claimed, and do the work.

If every `- [ ]` is already in-progress, or only `- [x]` lines remain, don't
invent a task — report that there's nothing free to pick up and stop.

## Closing a finished task

When the work for a claimed task is done:

1. Find that task's line (it still reads `- [ ] (in-progress): ...`).
2. Flip the checkbox to `[x]` **and** drop the `(in-progress): ` tag — a done
   task carries neither an empty box nor the in-progress mark:
   - Before: `- [ ] (in-progress): wire up the exporter`
   - After:  `- [x] wire up the exporter`
3. Save TODO.md.

Only close the task you actually finished. If you claimed one but the work isn't
complete, leave it `(in-progress):` so it's still marked as owned.

## Rules that keep the queue trustworthy

- One in-progress claim per unit of work — claim, do it, close it, then claim the
  next. Don't mark several todos in-progress at once.
- Never delete or reword a task, and never reorder the list, unless the user asks
  — the queue is the user's record.
- Match the file's existing style exactly (same `(in-progress):` spelling and
  spacing you see in the file) so the markers stay greppable.
