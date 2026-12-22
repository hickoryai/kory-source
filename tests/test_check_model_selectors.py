"""The guard against versioned model ids in selections. All ids are synthetic."""

import subprocess
import sys
from pathlib import Path

import pytest
from scripts.check_model_selectors import main, model_ids, scan_text

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-9-1",
        "claude-9-1-sonnet-20990101",
        "claude-opus-9.1",
        "claude-haiku-9-1@20990101",
        "sonnet-9.1",
        "opus-9-1[1m]",
        "anthropic/claude-sonnet-9-1",
        "claude@account-1/claude-opus-9-1",
        "openrouter/anthropic/claude-sonnet-9.1:free",
        "us.anthropic.claude-sonnet-9-1-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-haiku-9-v1:0",
        "amazon.nova-pro-v9:0",
        "amazon.unlisted-family-v9:0",
        "openai/gpt-9",
        "gpt-9.1-mini",
        "gpt-4o",
        "codex@account-1/gpt-9.1-sol",
        "codex/sol-9.1",
        "openai/o9",
        "o9-mini",
        "google/gemini-9.1-pro-preview",
        "gemini-flash-9",
        "grok/grok-9.1",
        "grok-code-fast-9",
        "meta-llama/llama-9.1-70b-instruct",
        "llama9.1:70b",
        "mistral-large-9901",
        "deepseek/deepseek-v9-pro",
        "qwen/qwen9-coder",
        "moonshotai/kimi-k9",
        "z-ai/glm-9.1",
        "minimax/MiniMax-M9.1",
    ],
)
def test_versioned_ids_are_rejected(model):
    assert scan_text("src/app/config.py", f'MODEL = "{model}"\n')
    assert scan_text("deploy/config.yaml", f"model: {model}\n")


@pytest.mark.parametrize(
    "name",
    [
        "auto",
        "router-default",
        "sonnet",
        "opus[1m]",
        "anthropic/claude-sonnet",
        "claude/opus",
        "claude@account-1/opus",
        "grok@00000000000000000000000000000000",
        "grok@account-9.1/grok",
        "codex@account-1/sol",
        "google/gemini-pro",
        "gemini-flash-latest",
        "openai/gpt-oss-120b",
        "claude-code-9.1",
        "node_modules/@openai/codex-linux-x64",
        "resol-9",
        "o9",
    ],
)
def test_stable_names_are_allowed(name):
    assert not list(model_ids(name))


BLOCKED = {
    "shell env default": (
        "scripts/start.sh",
        'export APP_MODEL="${APP_MODEL:-anthropic/claude-sonnet-9-1}"\n',
    ),
    "shell nested default": ("scripts/start.sh", 'M="${A:-${B:-gpt-9.1}}"\n'),
    "shell assign default": ("scripts/start.sh", ': "${APP_MODEL:=grok/grok-9.1}"\n'),
    "shell version default": ("scripts/start.sh", 'M="claude-sonnet-${VERSION:-9-1}"\n'),
    "shell indirect version": ("scripts/start.sh", 'V=9-1\nM="claude-sonnet-${V}"\n'),
    "shell flag": ("scripts/start.sh", "agent --model claude-opus-9-1 run\n"),
    "terraform account-qualified": (
        "infra/main.tf",
        'variable "seat" {\n  default = "claude@account-1/claude-opus-9-1"\n}\n',
    ),
    "terraform local version": (
        "infra/main.tf",
        'locals {\n  ver = "9.1"\n  model = "grok/grok-${local.ver}"\n}\n',
    ),
    "terraform heredoc": ("infra/main.tf", "env = <<-EOT\n  M=gpt-9.1\nEOT\n"),
    "python indirect fallback": (
        "src/app/llm.py",
        '_BACKUP = "openai/gpt-9.1"\n\ndef pick(cfg):\n    return cfg.fallback or _BACKUP\n',
    ),
    "python env default": (
        "src/app/llm.py",
        'import os\nM = os.environ.get("M", "gemini-9.1-pro")\n',
    ),
    "python assembled": (
        "src/app/llm.py",
        'VERSION = "9-1"\nFAMILY = "claude-sonnet-"\nA = f"claude-opus-{VERSION}"\nB = FAMILY + VERSION\n',
    ),
    "python argument default": ("src/app/llm.py", 'def f(model="opus-9.1"): ...\n'),
    "js agent model option": (
        "src/agent.mjs",
        'agent(prompt, { label: "x", model: "claude-haiku-9-1" });\n',
    ),
    "js template constant": ("src/agent.ts", 'const VER = "9.1";\nrun(`grok-${VER}`);\n'),
    "js concatenation": ("src/agent.js", "run('claude-sonnet-' + '9-1');\n"),
    "tsx nullish fallback": ("src/a.tsx", 'const m = props.model ?? "gpt-9.1";\n'),
    "rust fallback": ("src/a.rs", "fn m<'a>(x: &'a str) { x.unwrap_or(\"grok-9.1\") }\n"),
    "json default": ("config/app.json", '{"default_model": "gemini-9.1-flash"}\n'),
    "yaml list": ("config/app.yaml", "fallbacks:\n  - auto\n  - gpt-9.1-mini\n"),
    "workflow input default": (
        ".github/workflows/x.yml",
        "inputs:\n  model:\n    default: gpt-9.1\n",
    ),
    "dockerfile": ("Dockerfile", "ENV APP_MODEL=claude-sonnet-9-1\n"),
    "docs copied config": ("docs/a.md", "```yaml\nllm:\n  model: claude-sonnet-9-1\n```\n"),
    "docs inline list": ("docs/a.md", '```yaml\nfallback_models: ["auto", "gpt-9.1"]\n```\n'),
    "docs yaml list": ("docs/a.md", "```yaml\nfallbacks:\n  - auto\n  - gpt-9.1\n```\n"),
    "docs exported env": ("docs/a.md", "```bash\nexport APP_MODEL=gpt-9.1\n```\n"),
    "docs shell default": ("docs/a.md", '```bash\nrun "${APP_MODEL:-gpt-9.1}"\n```\n'),
    "record name in code": ("src/app/a.py", 'actual_model = "gpt-9.1"\n'),
}


@pytest.mark.parametrize(("path", "text"), BLOCKED.values(), ids=BLOCKED.keys())
def test_automated_selections_are_blocked(path, text):
    assert scan_text(path, text)


ALLOWED = {
    "shell runtime input": ("scripts/start.sh", 'agent --model "${1:?model required}"\n'),
    "shell stable default": ("scripts/start.sh", 'M="${M:-anthropic/claude-sonnet}"\n'),
    "terraform stable account": ("infra/main.tf", 'default = "claude@account-1/opus"\n'),
    "terraform comment": ("infra/main.tf", '# was "grok-9.1"\nmodel = "grok/grok"\n'),
    "python docstring": ("src/app/a.py", '"""Accepts ids such as gpt-9.1."""\n# gpt-9.1\n'),
    "js comment": ("src/a.ts", '// "grok-9.1" is a wire id\n/* "gpt-9.1" */ const m = "auto";\n'),
    "yaml comment": ("config/app.yaml", "model: auto  # served as gpt-9.1\n"),
    "docs runtime flag": ("docs/a.md", "```bash\nagent --model claude-sonnet-9-1 run\n```\n"),
    "docs runtime env": ("docs/a.md", "```bash\nAPP_MODEL=gpt-9.1 agent run\n```\n"),
    "docs prose": ("docs/a.md", "The reply came from `grok/grok-9.1`.\n"),
    "docs audit record": (
        "docs/a.md",
        '```json\n{"requested_model": "auto", "actual_model": "grok/grok-9.1"}\n```\n',
    ),
    "docs audit list": ("docs/a.md", "```yaml\nactual_models:\n  - gpt-9.1\n```\n"),
    "json audit list": ("data/run.json", '{"actual": ["gpt-9.1", "grok/grok-9.1"]}\n'),
    "catalog metadata": ("src/mira/llm/models.json", '{"openai/gpt-9.1": {"label": "x"}}\n'),
    "python test": ("tests/test_app.py", 'MODEL = "gpt-9.1"\n'),
    "fixture": ("tests/fixtures/config.yml", "model: gpt-9.1\n"),
    "ui test": ("ui/mira/src/pages/a.test.tsx", 'const m = "gpt-9.1";\n'),
}


@pytest.mark.parametrize(("path", "text"), ALLOWED.values(), ids=ALLOWED.keys())
def test_runtime_input_records_and_metadata_are_allowed(path, text):
    assert scan_text(path, text) == []


def test_exemptions_do_not_reach_neighbouring_paths():
    for path in ("src/mira/llm/other.json", "src/models.json", "src/contests/a.json"):
        assert scan_text(path, '{"model": "gpt-9.1"}\n')


def test_documented_exception_covers_only_its_line():
    reason = "# model-version-ok: wire id returned by the vendor API"
    assert scan_text("src/a.py", f'A = "gpt-9.1"  {reason}\n') == []
    assert scan_text("src/a.py", f'{reason}\nA = "gpt-9.1"\n') == []
    trailing = scan_text("src/a.py", f'A = "gpt-9.1"  {reason}\nB = "gpt-9.2"\n')
    assert [finding.line for finding in trailing] == [2]


def test_documented_exception_covers_one_markdown_fence():
    fence = '```json\n{\n  "model": "gpt-9.1"\n}\n```\n'
    marker = "<!-- model-version-ok: evidence records the exact run target -->\n"
    assert scan_text("docs/a.md", marker + fence) == []
    assert [f.line for f in scan_text("docs/a.md", marker + fence + fence)] == [9]


def test_exception_without_a_reason_is_rejected():
    details = [f.detail for f in scan_text("src/a.py", 'A = "gpt-9.1"  # model-version-ok:\n')]
    assert len(details) == 2
    assert "model-version-ok needs a reason" in details


def test_findings_report_the_source_line():
    text = 'import os\n\nM = os.getenv(\n    "M",\n    "openai/gpt-9.1",\n)\n'
    finding = scan_text("src/a.py", text)[0]
    assert (finding.line, finding.detail) == (5, "versioned model id 'openai/gpt-9.1'")


def test_main_fails_on_a_finding_and_skips_binary_files(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("bad.yaml").write_text("model: gpt-9.1\n")
    Path("good.yaml").write_text("model: auto\n")
    Path("image.png").write_bytes(b"\xff\xfe\x00gpt-9.1")
    assert main(["good.yaml", "image.png"]) == 0
    assert main(["good.yaml", "bad.yaml"]) == 1
    assert "bad.yaml:1: versioned model id 'gpt-9.1'" in capsys.readouterr().out


def test_hook_is_blocking_and_runs_the_guard():
    import yaml

    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hooks = {hook["id"]: hook for repo in config["repos"] for hook in repo["hooks"]}
    hook = hooks["model-selectors"]
    assert "stages" not in hook
    result = subprocess.run(
        [sys.executable, *hook["entry"].split()[1:], "/dev/null"], cwd=ROOT, check=False
    )
    assert result.returncode == 0
