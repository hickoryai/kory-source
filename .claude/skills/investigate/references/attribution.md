# Attribution

Who:

- `author_kind` `human` and `authority_tier` `explicit_human` is a person. Use `decided_by` when it is a name or email.
- `author_kind` `agent`, or `authority_tier` `bot_proposal`, is an agent. Say an agent inferred it. Never call it a human decision.
- Any other `author_kind` or `authority_tier` is unknown. Say the values. Do not call it a person. Do not call it an agent.
- `basis` `repository_analysis` is an inference from the repository. Say that, even when a person is named.
- `basis` `merged_pr` and `status` `approved` means an agent proposed it and a merged pull request approved it. Say both facts. When `status` is `proposed`, do not say a merged pull request approved it.
- `status` `proposed` is a proposal. It does not go in **Today**. Do not say anyone decided it.
- `status` `rejected` was rejected. `status` `retired` was retired. `status` `superseded` was superseded.

A `session:` source is a coding-agent session. A Linear URL is a ticket. A GitHub URL is a file or a pull request.

If step 3 and step 4 find no decision, keep the four sections above. Under **How it got this way**, write this sentence and the query words:

> Kory Source has no decision for this question. I did not invent a history.

Still write **Today**, **Code**, and **Gaps**. Label any code sentence as code. Do not call it a decision.

When only work records matched, that sentence says so. Do not summarize them.

A question that assumes a fact the code contradicts gets that correction in **Today**. Do not repeat the assumption as a finding.
