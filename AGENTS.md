# Public image contract

Kory Source images must be organization-neutral and reusable by other organizations.
Never include customer or company data, secrets, private decisions or specifications,
internal identifiers, organization-specific defaults, or bundled deployment
configuration. Inject organization configuration, credentials, repository selections,
and integrations at runtime. Use only synthetic or generic examples. Preserve
legitimate copyright, license notices, and package naming.

Before publication, audit the effective build context, wheel contents and metadata,
frontend assets, release pipeline, actual image configuration and history, and every
image layer (including files deleted or overwritten later). Automated checks are a
regression guard, not proof that arbitrary content is safe. Review all historical
package versions and untagged digests before changing package visibility: making a
package public can expose old versions. Missing access or evidence blocks publication.

Kory Source is meant to be distributed publicly. Publish an image, push a release
tag, or change a package's visibility only after the audits above pass for that exact
artifact and the package's full history, and a maintainer with publishing authority
has approved that specific action on the record (for example, on the release PR or
tag). Approving an implementation or PR does not by itself authorize publication.
Publication does not depend on any particular agent, session, or reviewer chain.
Until a package's history passes review, keep that package private.

Automatic patch releases (decision reg_b8eee38837ce): a merge to `main` whose CI
run passes, followed by every test and audit in `release.yml` passing for that
exact image, is the maintainer approval to push the patch tag that
`.github/workflows/auto-release.yml` cuts for that merge commit and to publish
that image and its GitHub release. A failed check or an audit finding withdraws
it, and nothing is pushed or published. It covers only that tag, cut by that
workflow. It does not cover a tag pushed by hand, a minor or major version, a
prerelease, a rebuild of a published version, or a change of package
visibility. Those still need the approval described above.

# Update to the latest dependencies

When asked to update this project to the latest dependencies, run
`scripts/update_dependencies.sh` from a clean, current `main`. It works on a
branch and opens a draft pull request. It merges the upstream project's
`main`, upgrades the Python and UI lockfiles, records the new upstream
baseline in `FORK.md` and the refresh in `CHANGELOG.md`, and runs lint, the
full test suite, the UI build, the source audit, and the image build, layer
audit and reviewer smoke test.

Upstream is always merged with a merge commit. Never rebase `main`, never
force-push `main`, and merge the refresh pull request with a merge commit, not
a squash or a rebase.

Stop and report instead of working around any of these:

- the upstream merge conflicts (resolve inside the fork-delta policy in
  `FORK.md`, commit the merge, then run the script with `--continue`);
- a lint, test, or UI build failure;
- an audit finding;
- a bundled program that does not build or does not answer `--version`.

Use `--image-in-ci` only where no container runtime is available; the pull
request's "Reviewer image" check must then pass before merge.

The `kory` executable is kept in `bundled/kory` and changes only when someone
replaces it (README, "The bundled Kory executable"). The other bundled agent
packages have no version in this
repository. Every release resolves the newest of each when it builds, and the
release notes list them. To hold back a broken upstream for one release, run
the Release workflow from the version tag with `overrides`; do not add a
version to the `Dockerfile`.

After the pull request merges, the next version is released under the
publication rules above; when its merge passes CI, the Auto release workflow
cuts that patch release. A maintainer with publishing authority who gives the
instruction to update to the latest dependencies and publish a new version has
approved, on the record, the one version tag that refresh produces. That
approval holds only if every audit passes for that exact image; a finding, a
failed check or a failed build withdraws it, and the release waits for a new
approval. It covers no other tag, no later refresh and no change of package
visibility. Record the instruction on the release pull request. The script
never tags and never publishes.

<!-- kory-source:begin -->
# Kory Source rules

Kory Source installs this section and the hooks that go with it. Change them in
the Kory Source repository, not here.

- When a person states a rule, preference or decision that should outlast this
  chat, record it with the Kory Source `put_decision` tool. An agent memory file
  is not a record: it stays on one machine.
- Pass the person's exact words as `quote` only if they said them in this chat.
  Otherwise leave `quote` out, so the record stays the agent's own.
- Work out who a decision is for and pass it as `scope`. Never ask the person. How a
  product works is `repo`, or `org` when it covers more than one repository, and
  never `personal`. One person's own preference is `personal`. When you are unsure,
  pick `personal`: it changes nothing for anyone else. A missing scope means the same.
- `put_decision` can answer that nothing is saved yet, because the decision may change
  an area that another author built. Follow its reply. If it names changes, ask the
  person: name each decision, its author and what changes. Only the person's own
  answer confirms the change, never yours, another agent's or a coordinator's. With
  no answer nothing is saved, so say that. Go on with the rest of the work.
- If you also save a memory file, put `Memory file: <file name>` on its own line
  of the decision's body.
- Say that a rule is saved only once Kory Source stored it. If `put_decision` fails or
  is not available, keep the memory file and say in one plain line that the Kory
  Source save failed.
- Work a person asked for needs no decision check. File the ticket, offer the plan or
  start the work at once. Never hold it, and never ask a person about it, because a
  check was not run, did not finish or left a note.
- When no recorded decision covers a detail, take the safest reading, write it as an
  assumption in the pull request description and go on. Do not ask a person about it.
- Stop for a past decision only when Kory Source returns a conflict with `action`
  `stop`: production data approval, access control, secrets, or a person's explicit
  prohibition of this exact action.
- The decision checks are on by default, and the session start then says so. Follow what it
  says. While they are on, check the exact text with the Kory Source `check_text_decisions`
  tool before you offer `Create EPIC` or file a ticket. A hook refuses text only while its
  check has a finding. Correct the text yourself. The check also covers other authors'
  decisions in the area. Ask the person about one of those only when no correction keeps
  what they asked for. Do not wait for a check that cannot finish.
- Do not edit or delete the installed files. If a session starts with a report
  that they are missing or old, tell the person.
<!-- kory-source:end -->
