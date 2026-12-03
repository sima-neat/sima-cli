# VAK issue triage

Host CLI installation, SDK environments, board flashing and updates, model downloads, and CloudEx clients.

New and updated open issues join [VAK Projects](https://github.com/orgs/sima-neat/projects/17)
through the project's built-in auto-add rule for `sima-neat/sima-cli` with
`is:issue is:open`. This rule is configured in the project, separately from
this repository workflow, and needs no project-access token in Actions.

The workflow uses the shared Codex triager and writes the organization's native
Priority field (`39559438`), which is displayed in VAK Projects.

- Urgent: evidenced critical impact needing immediate human attention; recommend
  it for maintainer assignment. Never assign Urgent automatically.
- High: major broken behavior with concrete observed or reproduction evidence and
  no adequate workaround. Automatic assignment requires a bug, high confidence,
  and no pending human review. For other categories, recommend it to maintainers.
- Medium: actionable, meaningful impact with a workable alternative, or planned
  functionality that is not a critical blocker.
- Low: minor impact, cosmetic work, or optional improvements.
- Leave Priority empty when essential information is missing. Ask a focused
  question; do not infer urgency from wording such as "release blocker" alone.

Automatic Priority fills an empty value only on the first `issues.opened` run.
Edits, reopens, retries and manual dispatches provide recommendations and preserve
maintainer choices. Manual dispatch defaults to dry run. The shared runner reads
back a Priority write; API failures are reported as warnings in its logs.

The workflow does not reprioritize the existing backlog. Project auto-add works
independently of Codex triage, so a triage failure does not prevent issue intake.
