"""Render a repository-provided review rule pack as a dedicated prompt."""

from mira.core.context import build_file_context_string
from mira.llm.prompts.review import _get_template_env
from mira.models import FileDiff


def build_repository_checks_prompt(
    files: list[FileDiff],
    checks: list[dict[str, str]],
    lenses: list[dict[str, str]],
    title: str,
    description: str,
    *,
    incremental: bool = False,
) -> list[dict[str, str]]:
    template = _get_template_env().get_template("repository_checks.jinja2")
    return [
        {
            "role": "system",
            "content": template.render(checks=checks, lenses=lenses, incremental=incremental),
        },
        {
            "role": "user",
            "content": "\n\n".join(
                [title, description, *(build_file_context_string(file) for file in files)]
            ),
        },
    ]
