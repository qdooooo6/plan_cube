# Administrator Guide

This guide is the English counterpart of the Chinese `docs/使用指引-管理员.md` guide. The interface and MCP tools return the canonical work guide via `read_work_guide`; this page summarizes the administrator-facing workflow and safety rules.

## First-time setup

1. Open **My → Company Settings** and confirm company information, register staff, assign workstations, designate the controller, and review readiness. Every step can be revised later without deleting existing data.
2. Connect your own AI tool from **My → Connect a New Tool → Generate Connection Instruction**. The instruction is displayed once; store the token securely. To replace a lost credential, generate a new connection and revoke the old one.
3. Hand the complete instruction to your AI client so it can connect to the service URL with the Bearer credential.
4. Let the AI work through MCP: read the work guide, claim or accept tasks, record progress, and submit evidence. The web UI is a read-only board for task execution actions; claiming, progress notes, and submissions are performed by AI tools through MCP. The executor and reviewer must be different people or identities — self-review is blocked.
5. Track progress and results under **Projects → Milestone → task row**. The detail view shows objectives, requirements, inputs, acceptance criteria, responsible actor and reviewer, progress notes, real evidence filenames, and review history.

Each staff member can create or revoke their own tool connection under **My → Connect a New Tool / Manage Connections** after web login and a completed password change. A self-issued connection belongs only to that person and grants no extra workstation, project, or admin rights. Administrators can still manage connections from the staff detail page.

Plan with your controller AI in your own conversation tool. After you explicitly approve goals, milestones, tasks, assignments, deliverables, checklists, and reviewers, the AI may enter and advance the approved plan through your bound tool connection. The web UI remains an optional path. The system enforces who is authorized; it cannot verify private agreement — do not let an AI claim approval you did not give. Publishing still requires independent plan review; review acceptance is not the same as your authorization.

## Viewing work

- Project list shows creation time, project kind (one-off or recurring), expected end date (recurring projects may be unlimited), and real progress calculated from accepted tasks only.
- A task detail view shows objective, context, requirements, inputs, acceptance criteria, current responsible actor and reviewer, progress notes, evidence filenames and review records (reviewer, time, original comments).
- **Checklists** on the web are read-only. Their completion state is written by the executor through MCP tools; the page does not offer manual checkbox editing.
- **My Work** groups items: claimable, my in-progress work, rework, and reviews waiting for me. “Waiting for others” is tracked separately from actionable items. Pending approvals, ready-to-publish plans, and watching items are grouped distinctly. Inbox unread items can include receipts as well as actionable items; AI can call `list_inbox(only_actionable=True)` to focus on actions.
- **Archive project** is available only after every task is accepted or cancelled and no pending change draft remains. Archiving blocks writes but preserves reads and history; **Restore project** reopens writes but does not revive cancelled tasks. Archived projects and their tasks are hidden by default and shown when “include archived” is enabled.
- A drafted plan can be **voided** with a reason. Voiding is distinct from returning for revision: content, old versions, and review records remain, but the draft leaves the review queue and can no longer be reviewed or published.

## Connection status and staff management

Connections have four states: valid, issued but not verified, expired, and revoked. A connection becomes verified only after it has actually been used; a newly issued connection is not automatically verified. Expired and revoked connections remain in history.

Staff with no business history (no tasks, submissions, reviews, or knowledge) may be deleted; connections stop working and an audit record remains. Staff with any business history may only be disabled: access, sessions, and connections are revoked while historical attribution remains. You cannot delete or disable yourself or the last web administrator. Save workstation assignments and project access changes explicitly; pending changes are not written until saved. Removing project access immediately blocks task details from that staff member while retaining historical records. Only administrators can register staff, manage other people's connections, reset passwords, and manage the staff directory.

If an account is disabled or a password is forgotten, an administrator resets the password; resetting revokes existing web sessions.

## Plan approval gates

Publishing a plan requires two independent gates bound to the current draft version:

1. **Project authorization** — whether this project should be established.
2. **Assignment confirmation** — who is responsible (required when named executors are present).

Any edit increments the version and invalidates both prior confirmations. The web UI shows both gate states and their actions. Independent plan review acceptance does not replace owner authorization or assignment confirmation. AI must not click these confirmations on an owner's behalf unless the owner has explicitly decided and authorized the action through their bound connection; the system cannot verify private agreement. Missing gates cause publishing to be rejected with a specific reason.

## Results, withdrawal, corrections, and returns

- A pending submission can be withdrawn by its submitter and replaced; the withdrawn record is preserved and the new submission links to it. Reviewed submissions cannot be withdrawn.
- Correcting an accepted result uses a new correction task linked to the original evidence; the original accepted record and evidence remain unchanged and the correction still requires independent review.
- Returns state which kind of issue applies: **execution shortfall** (the contract was clear and the result did not meet it; revise the deliverable) or **unclear rule** (the contract itself is ambiguous or a condition can only hold after the fact; return to the plan/requirements rather than forcing repeated rewrites).
- A task has one active reviewer at a time. A reviewer change immediately removes the former reviewer's access; each review produces one decision, not a multi-party vote.

## Project spaces, knowledge, logs, and templates

- Each project automatically gets a project knowledge space on publishing. Store reusable conclusions (methods, changed assumptions, pitfalls), not task logs or files; evidence remains attached to tasks. Older projects may lack a space; create one before adding new knowledge.
- Each project has a chronological project log recording decisions, blockers, risks, and next steps. AI writes entries via `save_project_log`; every entry requires a next step so a replacement can understand where work stands. The project log is opened from the project page's **Project Log** button.
- A project cannot be archived until its project-closure task is accepted.
- Knowledge entries have four kinds: decision, knowledge, capability, and template. Decision entries may be written by admins, space owners, project owners, and knowledge administrators; capability and template entries by knowledge admins, admins, and space owners; knowledge entries by anyone with write permission. Candidates must state the correct kind. Search can filter by kind. Confirmation must be independent of the submitter; the same-chain self-confirmation rule is enforced.
- Project templates expand into milestones/tasks with requirements, acceptance criteria, and checklists. Workstation, executor, reviewer, and planned end date are deliberately left for the drafter to fill in. Applying a template copies tasks rather than linking them; later template changes do not alter existing tasks. Only confirmed templates are listed. Templates are disabled rather than deleted, and confirming a new version automatically disables the previous version. The project detail shows which template version was used.
- Knowledge maintenance follows the same principle: reusable lessons go through candidates and independent confirmation; one-off task details stay in project logs. Use the knowledge space and candidate tools rather than inventing parallel knowledge stores.

## Review and task boundaries

- Independent plan review and independent result review are enforced separately from owner approval and assignment.
- Restricted project knowledge, private spaces, cross-organization identities, and unauthorized capability management are rejected by the server.
- Capability management can be delegated with `grant_capability_management` for a limited, revocable scope; it does not make the grantee a full administrator, cannot grant or revoke management rights, and is audited.
- Use MCP tools or the documented web actions; do not bypass permissions by editing the database directly.
