"""Repository rules read from Git.

Kory Source reviews with the rules merged on each repository's default
branch: the root ``AGENTS.md``, every ``AGENTS.md`` in a folder above a
changed file, and the documents those files tell readers to follow.

- :mod:`mira.registry.repo_rules.resolve` finds and scopes rules at one commit. It does no
  I/O and gives the same answer for the same input.
- :mod:`mira.registry.repo_rules.mirror` keeps one snapshot per repository current with its
  default branch and reports how fresh it is.
- :mod:`mira.registry.repo_rules.inventory` checks each active dashboard rule for an
  equivalent Git rule with the same scope and switches a repository to Git-only
  rules once every one is matched.
- :mod:`mira.registry.repo_rules.review` pins one default-branch revision for a review and
  gives each chunk the rules that apply to its files.
"""
