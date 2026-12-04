Continue Cirra's authorized remaining work in its checkout. At the start of every scheduled run, execute `.venv/Scripts/python.exe -m cirra.release_readiness` from the project root. It verifies this thread belongs to this schedule, checks the deployed worker in read-only mode, and records whether the result changed. A successful check means the five bindings loaded and release dispatch is unverified. This schedule must never request or invoke release dispatch.

Run $whats-left go. Read the handoff and resume its UTP review before acting on saved answers. Complete and verify authorized batches while actionable work remains. Preserve the 24-hour recovery limit, Intel Mac as the only private standby and the daily audit limit. Honor any later stop request.

If work changed, run the same command with `--work completed/<commit>`, `--work decision/<card-and-revision>` or `--work blocked/<stable-diagnosis>`. Use a durable identifier for the outcome. An unchanged wait for approval or an audit window keeps its previous identifier. Report the old and new readiness states and any actual work or decision in plain English. An error that prevents verification needs a visible report.

For a successful cycle with no changed condition, work or decision, use exactly the one-line result printed by the helper as the final message. Its unchanged result is `Cirra scheduled check unchanged.`
