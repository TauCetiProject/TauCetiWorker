## Review findings still open at this head

The review of the head you started from asks for changes. Your push moves the head and review runs again, so a push that only integrates `main` brings the same findings back. This round therefore has one more task: after resolving the conflict, settle those findings in the same push. Nothing else is added to the scope above.

- Read the review, a sticky scoreboard comment plus one thread per flagged rubric:
  - `gh pr view __PR__ --repo TauCetiProject/TauCeti --json comments`
  - `gh api "/repos/TauCetiProject/TauCeti/pulls/__PR__/comments?per_page=100"` (each thread root carries a `<!--tauceti-rubric:NAME-->` marker, and the finding text + suggested fix).
- The open findings are the rubrics marked ⛔ (block) or 🟡 (changes requested) on the scoreboard. If none is marked at the starting head any more, only resolve the conflict.
- Judge each finding on its merits, in the tree with `main` integrated. If it is correct, make the smallest change that clears it and check that it builds. If it is wrong, do not comply: reply on that rubric's thread with evidence (`gh api -X POST "/repos/TauCetiProject/TauCeti/pulls/__PR__/comments/<ROOT_ID>/replies" -f body="..."`); the next review reads the reply.
- Do not degrade a rubric the scoreboard already approves (✅).
- Make these changes before the final verification above, so that it covers them, and commit them after the merge as `<type>: <subject>` commits under the same rules.
- A finding you could not settle does not hold back the conflict resolution: push the verified resolution and name the finding in your report.
