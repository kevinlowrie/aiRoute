# Billiron coding crew handoff

Start a main Codex session on d-menace in the homelab checkout. Use one aiRoute
pull request with a reproducible CI failure as the first pilot.

## What is verified

- Ducky had the Hermes CLI and SSH installed. From the managed session, both
  Billiron and d-menace failed DNS resolution and the Tailscale socket was
  inaccessible. No live Hermes job, board update, or GitHub CI run was verified.
- The homelab runbook at `docs/integrations/worker-lifecycle.md` documents
  d-menace's authenticated front door for fixed, on-demand worker profiles and
  persisted job status. Recheck the deployed services from d-menace.
- Homie Gang Leader's `docs/workstation-run.md` documents a coding queue and PR
  pipeline. The Hermes adapter and the board's job mapping still need live
  verification. The homelab's separately documented Billiron inference queue
  was marked inactive and serves inference jobs.
- The operator identified j-bot and m-bot as Omarchy peers with A2A connections
  from Billiron's Hermes gateway. Those connections were not exercised.

## Pilot

1. Resolve the working authenticated Hermes endpoint, both A2A peer routes, and
   the existing Kanban board. Verify GitHub Actions access for the chosen PR.
2. Give the Billiron foreman one task packet with the PR number, exact head SHA,
   owned paths, and the focused regression command. Use the homelab
   `AGENTS.md` 3-amigos guidance and `skills/clean-green-owner-loop/SKILL.md`.
3. Record the expected RED failure before handing off to GREEN. Use one writer
   at a time and require independent QA. Keep short-lived, non-secret ownership
   and status in the approved Redis coordination service and durable evidence
   on the PR.
4. Make the board card show the foreman, crew assignment, job ID and status, PR
   link, exact commit, and GitHub Actions run. Verify the card traces to the
   worker result and CI for that commit. Obtain separate authorization for
   merge, deployment, or credential changes.

For usage attribution, give each harness its own model-scoped LiteLLM virtual
key under the same user. Use the user total for central accounting and the key
alias for host attribution. Compare those records with each harness's local
tally. Keep the development crew's frontier model access separate from customer
free-only routes.
