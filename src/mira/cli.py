"""Click CLI for Mira."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC

import click

from mira import __version__
from mira.config import load_config
from mira.core.engine import ReviewEngine
from mira.exceptions import MiraError
from mira.llm import create_llm
from mira.models import ReviewResult, Severity
from mira.review_text import any_ci_config, is_ci_config_path, strip_check_status
from mira.tracing import datadog

# How long shutdown waits for open connections. A dashboard tab holds a stream
# that never ends, so without a limit the review shutdown might never run.
SHUTDOWN_CONNECTION_SECONDS = 5


def _format_text(result: ReviewResult) -> str:
    """Format review result as human-readable text."""
    lines: list[str] = []

    if result.thread_decisions:
        from mira.llm.prompts.verify_fixes import _extract_issue_description

        lines.append("Thread resolution:")
        for d in result.thread_decisions:
            status = "RESOLVE" if d.fixed else "KEEP"
            desc = _extract_issue_description(d.body)
            if len(desc) > 80:
                desc = desc[:77] + "..."
            lines.append(f"  [{status}] {d.path}:{d.line} — {desc}")
        fixed = sum(1 for d in result.thread_decisions if d.fixed)
        lines.append(f"  {fixed}/{len(result.thread_decisions)} thread(s) would be resolved.")
        lines.append("")

    if result.walkthrough:
        lines.append(result.walkthrough.to_markdown())
        lines.append("")
        lines.append("---")
        lines.append("")

    summary = strip_check_status(
        result.summary or "",
        keep_file_defects=any_ci_config(c.path for c in result.comments)
        or (
            result.walkthrough is not None
            and any_ci_config(fc.path for fc in result.walkthrough.file_changes)
        ),
    )
    if summary:
        lines.append(summary)
        lines.append("")

    visible = []
    for c in result.comments:
        keep = is_ci_config_path(c.path)
        title = strip_check_status(c.title, keep_file_defects=keep)
        body = strip_check_status(c.body or "", keep_file_defects=keep)
        suggestion = (
            strip_check_status(c.suggestion, keep_file_defects=keep) if c.suggestion else ""
        )
        if not any(part.strip() for part in (title, body, suggestion)):
            continue
        visible.append((c, title, body, suggestion))

    if not visible:
        lines.append("No issues found.")
        return "\n".join(lines)

    for i, (c, title, body, suggestion) in enumerate(visible, 1):
        lines.append(f"{i}. [{c.severity.name}] {c.path}:{c.line} — {title}")
        lines.append(f"   {body}")
        if suggestion:
            lines.append(f"   Suggestion: {suggestion}")
        lines.append("")

    lines.append(f"Reviewed {result.reviewed_files} files, {len(visible)} comments.")
    if result.token_usage:
        lines.append(f"Tokens used: {result.token_usage.get('total_tokens', 0)}")

    return "\n".join(lines)


def _format_json(result: ReviewResult) -> str:
    """Format review result as JSON."""
    walkthrough_data = None
    if result.walkthrough:
        # Group file changes by their group label for JSON output
        groups: dict[str, list[dict[str, str]]] = {}
        for fc in result.walkthrough.file_changes:
            label = fc.group or "Other"
            description = strip_check_status(
                fc.description, keep_file_defects=is_ci_config_path(fc.path)
            )
            groups.setdefault(label, []).append(
                {
                    "path": fc.path,
                    "change_type": fc.change_type.value,
                    "description": description,
                }
            )
        effort_data = None
        if result.walkthrough.effort:
            effort_data = {
                "level": result.walkthrough.effort.level,
                "label": result.walkthrough.effort.label,
                "minutes": result.walkthrough.effort.minutes,
            }
        keep_files = any_ci_config(fc.path for fc in result.walkthrough.file_changes)
        walkthrough_data = {
            "summary": strip_check_status(result.walkthrough.summary, keep_file_defects=keep_files),
            "change_groups": [{"label": label, "files": files} for label, files in groups.items()],
            "effort": effort_data,
            "sequence_diagram": result.walkthrough.sequence_diagram,
        }

    comments = []
    for c in result.comments:
        keep = is_ci_config_path(c.path)
        title = strip_check_status(c.title, keep_file_defects=keep)
        body = strip_check_status(c.body or "", keep_file_defects=keep)
        suggestion = (
            strip_check_status(c.suggestion, keep_file_defects=keep) if c.suggestion else None
        )
        if not any(part and part.strip() for part in (title, body, suggestion)):
            continue
        comments.append(
            {
                "path": c.path,
                "line": c.line,
                "end_line": c.end_line,
                "severity": c.severity.name.lower(),
                "category": c.category,
                "title": title,
                "body": body,
                "confidence": c.confidence,
                "suggestion": suggestion,
            }
        )
    data = {
        "summary": strip_check_status(
            result.summary or "",
            keep_file_defects=any_ci_config(c.path for c in result.comments)
            or (
                result.walkthrough is not None
                and any_ci_config(fc.path for fc in result.walkthrough.file_changes)
            ),
        ),
        "walkthrough": walkthrough_data,
        "comments": comments,
        "reviewed_files": result.reviewed_files,
        "token_usage": result.token_usage,
    }
    return json.dumps(data, indent=2)


@click.group()
@click.version_option(version=__version__, prog_name="mira")
def main() -> None:
    """Mira — AI-powered PR reviewer."""


@main.command()
@click.option("--pr", "pr_url", default=None, help="PR/MR URL (GitHub PR or GitLab MR)")
@click.option("--stdin", "use_stdin", is_flag=True, help="Read diff from stdin")
@click.option("--model", envvar="MIRA_MODEL", default=None, help="LLM model to use")
@click.option("--max-comments", envvar="MIRA_MAX_COMMENTS", type=int, default=None)
@click.option("--confidence", envvar="MIRA_CONFIDENCE_THRESHOLD", type=float, default=None)
@click.option("--token", envvar="MIRA_GIT_TOKEN", default=None, help="Git platform API token")
@click.option(
    "--github-token",
    envvar="GITHUB_TOKEN",
    default=None,
    help="GitHub API token (alias for --token)",
)
@click.option("--dry-run", is_flag=True, help="Don't post review, just print results")
@click.option("--output", "output_format", type=click.Choice(["text", "json"]), default="text")
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
@click.option("--config", "config_path", default=None, help="Path to .mira.yaml")
@click.option(
    "--trust-execution-settings",
    is_flag=True,
    help="Operator-only: allow --config to set Codex command, auth home, sandbox, and timeout",
)
@click.option(
    "--no-walkthrough",
    is_flag=True,
    help="Skip walkthrough generation. Useful in dry-run loops where only the "
    "inline review is needed and the extra LLM call should be saved.",
)
def review(
    pr_url: str | None,
    use_stdin: bool,
    model: str | None,
    max_comments: int | None,
    confidence: float | None,
    token: str | None,
    github_token: str | None,
    dry_run: bool,
    output_format: str,
    verbose: bool,
    config_path: str | None,
    trust_execution_settings: bool,
    no_walkthrough: bool,
) -> None:
    """Review a pull request or diff."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if not pr_url and not use_stdin:
        raise click.UsageError("Provide --pr <url> or --stdin")
    if trust_execution_settings and config_path is None:
        raise click.UsageError("--trust-execution-settings requires --config")

    overrides: dict[str, object] = {}
    if model:
        overrides["llm.model"] = model
    if max_comments is not None:
        overrides["filter.max_comments"] = max_comments
    if confidence is not None:
        overrides["filter.confidence_threshold"] = confidence
    if no_walkthrough:
        overrides["review.walkthrough"] = False

    try:
        config = load_config(
            config_path,
            overrides,
            trust_execution_settings=trust_execution_settings,
        )
    except MiraError as e:
        raise click.ClickException(str(e)) from e

    from mira.dashboard.models_config import llm_config_for

    llm = create_llm(llm_config_for("review", config.llm))
    indexing_llm = create_llm(llm_config_for("indexing", config.llm))
    security_llm = create_llm(llm_config_for("security", config.llm))

    git_token = token or github_token
    github_provider = None
    if pr_url:
        if not git_token:
            raise click.UsageError(
                "--token (or --github-token / GITHUB_TOKEN / MIRA_GIT_TOKEN) is required for PR review"
            )
        # Infer the platform from the URL shape; fall back to the configured default.
        if "/-/merge_requests/" in pr_url or "gitlab" in pr_url:
            provider_type = "gitlab"
        elif "/pulls/" in pr_url or "forgejo" in pr_url:
            provider_type = "forgejo"
        elif "/pull/" in pr_url or "github" in pr_url:
            provider_type = "github"
        else:
            provider_type = config.provider.type
        from mira.providers import create_provider, get_available_providers

        try:
            github_provider = create_provider(provider_type, git_token)
        except ValueError as err:
            available = ", ".join(get_available_providers()) or "(none)"
            raise click.UsageError(
                f"Unknown provider type {provider_type!r}. Available providers: {available}"
            ) from err

    engine = ReviewEngine(
        config=config,
        llm=llm,
        provider=github_provider,
        dry_run=dry_run,
        indexing_llm=indexing_llm,
        security_llm=security_llm,
    )

    try:
        if use_stdin:
            diff_text = sys.stdin.read()
            result = asyncio.run(engine.review_diff(diff_text))
        else:
            result = asyncio.run(engine.review_pr(pr_url))  # type: ignore[arg-type]
    except MiraError as e:
        raise click.ClickException(str(e)) from e

    if output_format == "json":
        click.echo(_format_json(result))
    else:
        click.echo(_format_text(result))

    # Exit with non-zero if blockers found
    if any(c.severity >= Severity.BLOCKER for c in result.comments):
        sys.exit(1)


@main.command()
@click.option("--host", default="0.0.0.0", help="Host to bind to")
@click.option("--port", envvar="PORT", default=8000, type=int, help="Port to bind to")
@click.option(
    "--app-id",
    envvar="MIRA_GITHUB_APP_ID",
    default=None,
    help="GitHub App ID (enables the GitHub webhook route)",
)
@click.option(
    "--private-key",
    envvar="MIRA_GITHUB_PRIVATE_KEY",
    default=None,
    help="PEM contents or @path/to/key.pem",
)
@click.option(
    "--webhook-secret",
    envvar="MIRA_WEBHOOK_SECRET",
    default=None,
    help="Webhook secret from GitHub App settings",
)
@click.option(
    "--gitlab-token",
    envvar="MIRA_GITLAB_TOKEN",
    default=None,
    help="GitLab group/project access token (enables the GitLab webhook route)",
)
@click.option(
    "--gitlab-webhook-secret",
    envvar="MIRA_GITLAB_WEBHOOK_SECRET",
    default=None,
    help="Secret string configured on the GitLab project webhook (X-Gitlab-Token)",
)
@click.option(
    "--gitlab-base-url",
    envvar="MIRA_GITLAB_API_URL",
    default=None,
    help="GitLab API base for self-managed instances, e.g. https://gitlab.acme.com/api/v4",
)
@click.option(
    "--forgejo-token",
    envvar="MIRA_FORGEJO_TOKEN",
    default=None,
    help="Forgejo access token (enables the Forgejo webhook route)",
)
@click.option(
    "--forgejo-webhook-secret",
    envvar="MIRA_FORGEJO_WEBHOOK_SECRET",
    default=None,
    help="HMAC-SHA256 secret for verifying Forgejo webhook signatures (X-Forgejo-Signature header)",
)
@click.option(
    "--forgejo-base-url",
    envvar="MIRA_FORGEJO_API_URL",
    default=None,
    help="Forgejo API base, e.g. https://forgejo.example.com/api/v1",
)
@click.option(
    "--bot-name",
    envvar="MIRA_BOT_NAME",
    default=None,
    help="Bot @mention name. If unset, auto-detected from the platform's own identity.",
)
@click.option(
    "--config",
    "config_path",
    envvar="MIRA_CONFIG",
    type=click.Path(dir_okay=False),
    default=None,
    help=(
        "Path to a deployment-wide config YAML (model defaults, filter, review). "
        "Per-repo `.mira.yaml` files, when present, deep-merge over these defaults."
    ),
)
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
def serve(
    host: str,
    port: int,
    app_id: str | None,
    private_key: str | None,
    webhook_secret: str | None,
    gitlab_token: str | None,
    gitlab_webhook_secret: str | None,
    gitlab_base_url: str | None,
    forgejo_token: str | None,
    forgejo_webhook_secret: str | None,
    forgejo_base_url: str | None,
    bot_name: str | None,
    config_path: str | None,
    verbose: bool,
) -> None:
    """Run the Mira webhook server for GitHub, GitLab, and/or Forgejo."""
    # Before the imports below: they open database connections and build the app.
    datadog.setup("serve")
    try:
        import asyncio

        import uvicorn

        from mira.config import set_global_defaults
        from mira.platforms.forgejo.auth import ForgejoTokenAuth
        from mira.platforms.github.auth import GitHubAppAuth
        from mira.platforms.gitlab.auth import GitLabTokenAuth
        from mira.platforms.server import create_app
    except ImportError as exc:
        raise click.ClickException(
            f"Missing dependency: {exc}. Install with: pip install mira-reviewer[serve]"
        ) from exc

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if config_path:
        try:
            set_global_defaults(config_path)
            click.echo(f"Loaded deployment config: {config_path}")
        except Exception as exc:
            raise click.ClickException(f"Invalid --config file: {exc}") from exc

    github_configured = bool(app_id and private_key and webhook_secret)
    gitlab_configured = bool(gitlab_token and gitlab_webhook_secret)
    forgejo_configured = bool(forgejo_token and forgejo_webhook_secret)
    if not github_configured and not gitlab_configured and not forgejo_configured:
        raise click.ClickException(
            "No platform configured. Provide GitHub App creds (--app-id, --private-key, "
            "--webhook-secret) and/or GitLab creds (--gitlab-token, --gitlab-webhook-secret)."
        )

    app_auth = None
    gitlab_auth = None
    forgejo_auth = None

    if github_configured:
        assert private_key is not None
        assert app_id is not None
        if private_key.startswith("@"):
            key_path = private_key[1:]
            try:
                with open(key_path) as f:
                    private_key = f.read()
            except FileNotFoundError:
                raise click.ClickException(f"Private key file not found: {key_path}") from None
        app_auth = GitHubAppAuth(app_id=app_id, private_key=private_key)

    if gitlab_configured:
        assert gitlab_token is not None
        gitlab_auth = GitLabTokenAuth(gitlab_token, gitlab_base_url or "https://gitlab.com/api/v4")

    if forgejo_configured:
        assert forgejo_token is not None
        forgejo_auth = ForgejoTokenAuth(
            forgejo_token, forgejo_base_url or "https://codeberg.org/api/v1"
        )

    # Auto-detect the bot @mention from whichever platform's own identity when
    # the user didn't override it. Falls back to "miracodeai" on a lookup blip.
    if not bot_name:
        identity_auth = app_auth or gitlab_auth or forgejo_auth
        if identity_auth is not None:
            bot_name = asyncio.run(identity_auth.get_bot_identity()) or "miracodeai"
            click.echo(f"Detected bot @mention: @{bot_name}")
        else:
            bot_name = "miracodeai"

    # Persist the resolved name so the dashboard UI can show the real handle.
    try:
        from mira.dashboard.api import _app_db

        _app_db.set_setting("bot_name", bot_name)
    except Exception as exc:
        click.echo(f"Warning: could not persist bot_name for the dashboard: {exc}")

    app = create_app(
        app_auth=app_auth,
        webhook_secret=webhook_secret,
        bot_name=bot_name,
        gitlab_auth=gitlab_auth,
        gitlab_webhook_secret=gitlab_webhook_secret,
        forgejo_auth=forgejo_auth,
        forgejo_webhook_secret=forgejo_webhook_secret,
    )

    platforms = ", ".join(
        p
        for p, on in [
            ("GitHub", github_configured),
            ("GitLab", gitlab_configured),
            ("Forgejo", forgejo_configured),
        ]
        if on
    )
    click.echo(f"Starting Mira webhook server ({platforms}) on {host}:{port}")
    uvicorn.run(app, host=host, port=port, timeout_graceful_shutdown=SHUTDOWN_CONNECTION_SECONDS)


@main.command("backfill-contributors")
@click.option(
    "--repo",
    "repo_spec",
    default=None,
    help="owner/repo to backfill. Omit to backfill every registered repo.",
)
@click.option("--app-id", envvar="MIRA_GITHUB_APP_ID", required=True, help="GitHub App ID")
@click.option(
    "--private-key",
    envvar="MIRA_GITHUB_PRIVATE_KEY",
    required=True,
    help="PEM contents or @path/to/key.pem",
)
@click.option(
    "--since",
    default=None,
    help="Only events on/after this ISO date (e.g. 2024-01-01). Enables an incremental top-up.",
)
@click.option(
    "--no-commits",
    is_flag=True,
    help="Skip the per-commit phase (much lighter on the GitHub API).",
)
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
def backfill_contributors(
    repo_spec: str | None,
    app_id: str,
    private_key: str,
    since: str | None,
    no_commits: bool,
    verbose: bool,
) -> None:
    """Backfill historical contributor activity (PRs, reviews, commits) from GitHub."""
    datadog.command("backfill-contributors")(_backfill_contributors)(
        repo_spec, app_id, private_key, since, no_commits, verbose
    )


def _backfill_contributors(
    repo_spec: str | None,
    app_id: str,
    private_key: str,
    since: str | None,
    no_commits: bool,
    verbose: bool,
) -> None:
    import asyncio
    from datetime import datetime

    from mira.platforms.github.auth import GitHubAppAuth
    from mira.platforms.github.contributor_backfill import (
        backfill_all_repos,
        backfill_repo_contributions,
    )

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if private_key.startswith("@"):
        key_path = private_key[1:]
        try:
            with open(key_path) as f:
                private_key = f.read()
        except FileNotFoundError:
            raise click.ClickException(f"Private key file not found: {key_path}") from None

    app_auth = GitHubAppAuth(app_id=app_id, private_key=private_key)

    since_epoch: float | None = None
    if since:
        try:
            since_epoch = datetime.fromisoformat(since).replace(tzinfo=UTC).timestamp()
        except ValueError:
            raise click.ClickException("--since must be an ISO date, e.g. 2024-01-01") from None

    include_commits = not no_commits
    if repo_spec:
        if "/" not in repo_spec:
            raise click.UsageError("--repo must be in the form owner/repo")
        owner, repo = repo_spec.split("/", 1)
        counts = asyncio.run(
            backfill_repo_contributions(
                owner, repo, app_auth, since=since_epoch, include_commits=include_commits
            )
        )
        click.echo(f"Backfilled {owner}/{repo}: {counts}")
    else:
        totals = asyncio.run(
            backfill_all_repos(app_auth, since=since_epoch, include_commits=include_commits)
        )
        click.echo(f"Backfill complete: {totals}")


def _split_repo_spec(spec: str) -> tuple[str, str, str | None]:
    """Parse owner/repo or owner/repo=/checkout."""
    checkout: str | None = None
    repo_spec = spec
    if "=" in spec:
        repo_spec, checkout = spec.split("=", 1)
    if repo_spec.count("/") != 1:
        raise click.UsageError("--repo must be owner/repo or owner/repo=/checkout")
    owner, repo = repo_spec.split("/", 1)
    return owner, repo, checkout or None


@main.command("index-repos")
@click.option(
    "--repo",
    "repo_specs",
    multiple=True,
    envvar="MIRA_INDEX_REPOS",
    help="owner/repo, or owner/repo=/path/to/checkout so git can detect renames. "
    "Repeatable; MIRA_INDEX_REPOS (whitespace-separated) supplies them at runtime.",
)
@click.option(
    "--symbols-only/--with-llm",
    default=True,
    help="Extract symbols without a model. --with-llm also writes file summaries.",
)
def index_repos(repo_specs: tuple[str, ...], symbols_only: bool) -> None:
    """Index repositories into the code graph.

    Pass --repo owner/repo or --repo owner/repo=/checkout explicitly, or set
    MIRA_INDEX_REPOS. Configure database access and credentials at runtime.
    """
    datadog.command("index-repos")(_index_repos)(repo_specs, symbols_only)


def _index_repos(repo_specs: tuple[str, ...], symbols_only: bool) -> None:
    import asyncio
    import os
    import time
    from pathlib import Path

    from mira.index.indexer import index_repo
    from mira.index.local import index_checkout
    from mira.index.store import IndexStore

    if not repo_specs:
        raise click.UsageError(
            "Pass at least one --repo owner/repo explicitly, or set MIRA_INDEX_REPOS"
        )
    specs = list(repo_specs)
    for spec in specs:
        owner, repo, checkout = _split_repo_spec(spec)
        store = IndexStore.open(owner, repo)
        try:
            if checkout:
                stats = index_checkout(owner, repo, Path(checkout), store)
                click.echo(
                    f"{owner}/{repo}: {stats.symbols} symbols, {stats.files} files, "
                    f"{stats.seconds:.1f}s, commit {stats.commit[:12]}"
                )
                continue
            started = time.perf_counter()
            token = os.environ.get("MIRA_GIT_TOKEN") or os.environ.get("GITHUB_TOKEN")
            count = asyncio.run(
                index_repo(owner, repo, token=token, store=store, symbols_only=symbols_only)
            )
            elapsed = time.perf_counter() - started
            click.echo(
                f"{owner}/{repo}: {store.count_symbols()} symbols, "
                f"{count} files indexed, {elapsed:.1f}s"
            )
        finally:
            store.close()


@main.group()
def registry() -> None:
    """Decision registry tools."""


_TTL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_ttl(value: str) -> int:
    text = value.strip().lower()
    unit = text[-1:] if text[-1:] in _TTL_UNITS else "s"
    number = text[:-1] if text[-1:] in _TTL_UNITS else text
    if not number.isdigit() or int(number) <= 0:
        raise click.BadParameter("use a positive whole number with s, m, h or d, like 24h")
    return int(number) * _TTL_UNITS[unit]


@registry.command("mint-token")
@click.option(
    "--kind", type=click.Choice(["agent", "human"]), required=True, help="Who the token names"
)
@click.option("--sub", required=True, help="The caller's stable id (the token's sub claim)")
@click.option("--model", default="", help="The agent's model; required for --kind agent")
@click.option("--owner", default="", help="The person whose agent this is (the owner claim)")
@click.option("--client", default="", help="Where the agent runs, like a CLI (the client claim)")
@click.option("--ttl", default="24h", show_default=True, help="Lifetime: 900s, 15m, 24h, 7d")
@click.option(
    "--secret-env",
    default=None,
    metavar="NAME",
    help="Sign HS256 with the secret in this environment variable "
    "(default REGISTRY_JWT_SECRET). The secret is never read from the command line.",
)
@click.option(
    "--private-key-file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Sign RS256 with this PEM private key file",
)
def mint_token_cmd(
    kind: str,
    sub: str,
    model: str,
    owner: str,
    client: str,
    ttl: str,
    secret_env: str | None,
    private_key_file: str | None,
) -> None:
    """Print a registry JWT for /mcp. Only the token goes to stdout."""
    import os

    from mira.registry.auth import AuthError, mint_token

    if secret_env and private_key_file:
        raise click.UsageError("--secret-env and --private-key-file are mutually exclusive")
    lifetime = _parse_ttl(ttl)
    if private_key_file:
        with open(private_key_file, encoding="utf-8") as f:
            key, alg = f.read(), "RS256"
    else:
        name = secret_env or "REGISTRY_JWT_SECRET"
        key, alg = os.environ.get(name, ""), "HS256"
        if not key:
            raise click.UsageError(f"{name} is not set")
    try:
        token = mint_token(
            kind, sub, model=model, ttl=lifetime, key=key, alg=alg, owner=owner, client=client
        )
    except AuthError as exc:
        raise click.UsageError(str(exc)) from None
    click.echo(token)


AGENT_KEY_ENV = "KORY_SOURCE_AGENT_KEY"


@registry.command("observe-merge")
@click.option(
    "--server", required=True, help="Kory Source base URL, like https://registry.example.com"
)
@click.option("--repo", required=True, help="owner/name of the repository merged into")
@click.option("--target-branch", required=True, help="The branch the merge landed on")
@click.option("--base-sha", required=True, help="The target branch commit before the merge")
@click.option("--head-sha", required=True, help="The last commit of the merged work")
@click.option("--merge-sha", required=True, help="The commit the merge produced")
@click.option("--pr-number", type=click.IntRange(min=1), default=None, help="The PR, if any")
@click.option("--commit-sha", "commit_shas", multiple=True, help="A merged commit; repeatable")
@click.option("--session-id", "session_ids", multiple=True, help="An agent session; repeatable")
@click.option(
    "--merged-at",
    default=None,
    help="When the merge happened, ISO-8601 (for example git log -1 --format=%cI)",
)
@click.option("--model", default="ci", show_default=True, help="Model named in the token")
@click.option("--timeout", default=30.0, show_default=True, help="Seconds per request")
def observe_merge_cmd(
    server: str,
    repo: str,
    target_branch: str,
    base_sha: str,
    head_sha: str,
    merge_sha: str,
    pr_number: int | None,
    commit_shas: tuple[str, ...],
    session_ids: tuple[str, ...],
    merged_at: str | None,
    model: str,
    timeout: float,
) -> None:
    """Report a merge so its decisions are marked merged, without a webhook.

    Reads the agent API key from KORY_SOURCE_AGENT_KEY, exchanges it for a
    registry token, and posts the merge. Prints the ids that changed.
    """
    import os

    import httpx

    key = os.environ.get(AGENT_KEY_ENV, "").strip()
    if not key:
        raise click.UsageError(f"{AGENT_KEY_ENV} is not set")
    base = server.rstrip("/")
    if not _secure_server(base):
        raise click.UsageError(
            "--server must use https:// (plain http is allowed only to localhost), "
            "so the agent key never crosses the network in cleartext"
        )
    payload: dict = {
        "repo": repo,
        "target_branch": target_branch,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_sha": merge_sha,
        "commit_shas": list(commit_shas),
        "session_ids": list(session_ids),
    }
    if pr_number is not None:
        payload["pr_number"] = pr_number
    if merged_at:
        payload["merged_at"] = merged_at
    try:
        with httpx.Client(timeout=timeout) as client:
            minted = client.post(
                f"{base}/api/registry/token",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model},
            )
            if minted.status_code != 200:
                raise click.ClickException(
                    f"token exchange failed ({minted.status_code}): {_error_text(minted)}"
                )
            token = _json_field(minted, "token", "token exchange")
            if not isinstance(token, str) or not token:
                raise click.ClickException("token exchange answered without a token")
            reply = client.post(
                f"{base}/api/registry/observe-merge",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise click.ClickException(f"could not reach {base}: {type(exc).__name__}") from None
    if reply.status_code != 200:
        raise click.ClickException(
            f"observe-merge failed ({reply.status_code}): {_error_text(reply)}"
        )
    changed = _json_field(reply, "changed", "observe-merge")
    matched_by = _json_field(reply, "matched_by", "observe-merge")
    if not isinstance(changed, list) or not isinstance(matched_by, list):
        raise click.ClickException("observe-merge answered with an unexpected body")
    click.echo(f"{len(changed)} changed (matched by {', '.join(map(str, matched_by))})")
    for object_id in changed:
        click.echo(object_id)


def _secure_server(base: str) -> bool:
    """HTTPS, or plain HTTP to a loopback host, the rule the server enforces."""
    import ipaddress
    from urllib.parse import urlsplit

    parts = urlsplit(base)
    if parts.scheme == "https" and parts.hostname:
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def _json_field(response: object, field: str, call: str) -> object:
    """One field of a JSON object reply, or a ClickException instead of a traceback."""
    try:
        body = response.json()  # type: ignore[attr-defined]
    except ValueError:
        raise click.ClickException(f"{call} answered with a body that is not JSON") from None
    if not isinstance(body, dict) or field not in body:
        raise click.ClickException(f"{call} answered without {field}")
    return body[field]


def _error_text(response: object) -> str:
    try:
        return str(response.json().get("error") or "")  # type: ignore[attr-defined]
    except Exception:
        return ""


@main.command("review-gate")
@click.option("--server", envvar="KORY_SOURCE_URL", required=True, help="Kory Source base URL")
@click.option("--repo", required=True, help="owner/name")
@click.option("--base-sha", required=True, help="Base commit of the diff (40 hex)")
@click.option("--head-sha", required=True, help="Head commit of the diff (40 hex)")
@click.option("--diff-stdin", is_flag=True, help="Read the unified diff from stdin")
@click.option("--role", type=click.Choice(["gate", "opinion"]), default="gate")
@click.option("--token", envvar="KORY_SOURCE_REVIEW_TOKEN", default="", help="Review API token")
@click.option("--timeout", type=float, default=1800.0, help="Seconds to wait for the verdict")
@click.option("--json", "as_json", is_flag=True, help="Print the verdict and job as JSON")
@click.option(
    "--job",
    "job_id",
    default="",
    help="Re-read this finished review of --head-sha instead of submitting a new one",
)
def review_gate(
    server: str,
    repo: str,
    base_sha: str,
    head_sha: str,
    diff_stdin: bool,
    role: str,
    token: str,
    timeout: float,
    as_json: bool,
    job_id: str,
) -> None:
    """Review a diff on the server and exit 0 (pass), 1 (Blocker) or 2 (no verdict).

    Contradicted approved decisions are printed as notes and never block. A
    finding a person must decide blocks until a cited decision resolves it;
    ``--job`` re-reads a finished review of the same head with its current
    dispositions.
    """
    from mira.review_api import gate_client

    job = None
    error = ""
    if job_id:
        try:
            job = gate_client.read_job(server, token, job_id, head_sha)
            code = gate_client.verdict(job)
            if code == gate_client.ERROR:
                error = gate_client.job_error(job)
        except gate_client.GateError as exc:
            job, code, error = exc.job, gate_client.ERROR, str(exc)
        except Exception as exc:
            code, error = gate_client.ERROR, f"unexpected error: {type(exc).__name__}: {exc}"
    elif not diff_stdin:
        code, error = gate_client.ERROR, "pass the diff on stdin with --diff-stdin"
    else:
        request = gate_client.GateRequest(
            server=server,
            token=token,
            repo=repo,
            base_sha=base_sha,
            head_sha=head_sha,
            diff=sys.stdin.read(),
            role=role,
            timeout=timeout,
        )
        try:
            job = gate_client.run_gate(request)
            code = gate_client.verdict(job)
            if code == gate_client.ERROR:
                error = gate_client.job_error(job)
        except gate_client.GateError as exc:
            job, code, error = exc.job, gate_client.ERROR, str(exc)
        except Exception as exc:
            # Exit 1 means a Blocker finding; any other failure is no verdict.
            code, error = gate_client.ERROR, f"unexpected error: {type(exc).__name__}: {exc}"
    if as_json:
        label = {gate_client.PASS: "pass", gate_client.BLOCK: "block"}.get(code, "error")
        out = {"verdict": label, "exit_code": code, "error": error or None, "job": job}
        click.echo(json.dumps(out, indent=2))
    else:
        click.echo(gate_client.format_text(job, code, error))
    sys.exit(code)
