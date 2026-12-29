"""Structured-output tool schemas the model fills in via tool calling.

The ``submit_*`` schemas for the review, critique, thread-reply, and
walkthrough passes. Distinct from ``agentic_tools`` (the read_file/grep
tools the model calls while reasoning) — these are the shapes it returns.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from mira import decision_checks

SUBMIT_REVIEW_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_review",
        "description": "Submit your code review findings including comments, key issues, and a summary.",
        "parameters": {
            "type": "object",
            "properties": {
                "comments": {
                    "type": "array",
                    "description": "List of review comments on specific lines of code.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Relative file path."},
                            "line": {
                                "type": "integer",
                                "description": "Line number in the target file.",
                            },
                            "end_line": {
                                "type": ["integer", "null"],
                                "description": "End line for multi-line comments, or null.",
                            },
                            "severity": {
                                "type": "string",
                                "enum": ["blocker", "warning", "suggestion", "nitpick"],
                            },
                            "category": {
                                "type": "string",
                                "enum": [
                                    "bug",
                                    "security",
                                    "performance",
                                    "error-handling",
                                    "race-condition",
                                    "resource-leak",
                                    "maintainability",
                                    "clarity",
                                    "configuration",
                                    "other",
                                ],
                            },
                            "title": {
                                "type": "string",
                                "description": "Short imperative title (<80 chars).",
                            },
                            "body": {
                                "type": "string",
                                "description": (
                                    "Imperative fix instructions for the LLM that will apply them. "
                                    "Name the file and line, the expected behavior, and one way to "
                                    "verify. No courtesy prose. No triple-backtick fences. When "
                                    "a person may want to decide something (product behavior, a "
                                    "migration, ambiguous intent), start with a line "
                                    "'HUMAN ATTENTION:', say what, and tell the agent to take the "
                                    "safest reading, write it as an assumption in the pull request "
                                    "description and go on. That is a note and never "
                                    "blocks. Never use it about how the reviewer sorts or "
                                    "prints decisions (decision rows, verdict names, the "
                                    "Decisions section); file an ordinary finding instead. "
                                    "Never ask a person to choose a cap or a limit."
                                ),
                            },
                            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                            "existing_code": {
                                "type": "string",
                                "description": "Verbatim copy of the code from the diff that this comment targets. Must be an exact substring.",
                            },
                            "suggestion": {
                                "type": ["string", "null"],
                                "description": "Optional replacement code to fix the issue. Raw code only — do NOT wrap in backticks or markdown fences.",
                            },
                            "agent_prompt": {
                                "type": ["string", "null"],
                                "description": (
                                    "The same fix as one plain-text paragraph: file, line, "
                                    "expected behavior, and how to verify."
                                ),
                            },
                        },
                        "required": [
                            "path",
                            "line",
                            "severity",
                            "category",
                            "title",
                            "body",
                            "confidence",
                            "existing_code",
                        ],
                    },
                },
                "key_issues": {
                    "type": "array",
                    "description": (
                        "1-3 most critical findings the fixing agent must handle first. "
                        "Imperative text. Start with 'HUMAN ATTENTION:' when a human must decide. "
                        "Do not mention CI, status checks, test runs, or checklist items about them. "
                        "A defect in a CI config file this diff changes is still in scope."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "issue": {"type": "string"},
                            "path": {"type": "string"},
                            "line": {"type": "integer"},
                        },
                        "required": ["issue", "path", "line"],
                    },
                },
                "summary": {
                    "type": "string",
                    "description": (
                        "Instructions for the fixing agent covering only the filed findings. "
                        "Name files. No courtesy. Mark HUMAN ATTENTION findings. "
                        "Do not mention CI, status checks, test runs, or checklist items about them. "
                        "A defect in a CI config file this diff changes is still in scope."
                    ),
                },
                "metadata": {
                    "type": "object",
                    "properties": {
                        "reviewed_files": {"type": "integer"},
                        "skipped_reason": {"type": ["string", "null"]},
                    },
                },
            },
            "required": ["comments", "summary"],
        },
    },
}


# What a model may do while the decision checks are on: stop a merge until a person decides.
_DECIDES = {
    "body": (
        "Imperative fix instructions for the LLM that will apply them. Name the file and line, "
        "the expected behavior, and one way to verify. No courtesy prose. No triple-backtick "
        "fences. If a person must decide before merge (the change goes against a recorded "
        "decision, a risky migration, or security policy), set decision_required and say what "
        "must be decided; never label it 'HUMAN ATTENTION:'. Start with a line 'HUMAN ATTENTION:' only "
        "for information that does not block. Never use either about how the reviewer sorts or "
        "prints decisions (decision rows, verdict names, the Decisions section); file an "
        "ordinary finding instead. Never ask a person to choose a cap or a limit."
    ),
    "agent_prompt": (
        "The same fix as one plain-text paragraph: file, line, expected behavior, and how to "
        "verify. With decision_required, say what a person must decide and that the agent must "
        "not change it until then."
    ),
}


def submit_review_tool() -> dict[str, Any]:
    """The review tool. Decision flags are offered only while the decision checks are on."""
    if not decision_checks.on():
        return SUBMIT_REVIEW_TOOL
    tool = deepcopy(SUBMIT_REVIEW_TOOL)
    fields = tool["function"]["parameters"]["properties"]["comments"]["items"]["properties"]
    for name, text in _DECIDES.items():
        fields[name]["description"] = text
    fields["category"]["enum"].append("uncovered-choice")
    fields["decision_required"] = {
        "type": "boolean",
        "description": (
            "True when this change cannot proceed until a person decides: it goes against a "
            "recorded decision, or it carries a risk that a person must accept. The finding is "
            "always a Blocker. Leave false for information a person may want to know."
        ),
    }
    fields["decision_missing"] = {
        "type": "boolean",
        "description": (
            "True only with category uncovered-choice, when the only reason for this finding is "
            "that no recorded decision covers the point. Leave decision_required false then. "
            "The finding is a Warning. Leave this false for a defect, when the change goes "
            "against a recorded decision, and for a major change nobody asked for."
        ),
    }
    return tool


SUBMIT_CRITIQUE_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_critique",
        "description": (
            "For each draft review comment, grade how well the evidence in "
            "the diff supports the claimed issue."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "verdicts": {
                    "type": "array",
                    "description": "One verdict per draft comment, in input order.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {
                                "type": "integer",
                                "description": "Zero-based index of the draft comment.",
                            },
                            "evidence": {
                                "type": "string",
                                "enum": ["proven", "plausible", "unsupported", "speculative"],
                                "description": (
                                    "proven: the shown code demonstrates the issue and the "
                                    "reasoning is correct. "
                                    "plausible: the issue is consistent with the shown code "
                                    "but depends on behaviour or code not shown — this is a "
                                    "valid grade for real findings, not a failure. "
                                    "unsupported: the shown code contradicts the claim, the "
                                    "reasoning is wrong (including a wrong claim about how a "
                                    "language, library, or database behaves), or it's a style "
                                    "preference dressed up as an issue. "
                                    "speculative: the failure needs a hypothetical caller or "
                                    "test, a guess about the environment, or treats a change the "
                                    "code says is intended as a regression; or it asks for tests or "
                                    "hygiene without naming wrong behaviour."
                                ),
                            },
                            "reason": {
                                "type": "string",
                                "description": "One short sentence explaining the verdict.",
                            },
                        },
                        "required": ["index", "evidence", "reason"],
                    },
                },
            },
            "required": ["verdicts"],
        },
    },
}


SUBMIT_THREAD_REPLY_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_thread_reply",
        "description": (
            "Reply to a human's comment on one of your previous PR review "
            "suggestions. Classify their intent and write a short reply."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": ["disagreement", "question", "agreement", "other"],
                    "description": (
                        "disagreement = human refutes the suggestion / says it doesn't apply. "
                        "question = human is asking for clarification. "
                        "agreement = human is acknowledging or thanking. "
                        "other = anything else (off-topic, unclear)."
                    ),
                },
                "reply": {
                    "type": "string",
                    "description": (
                        "Instruction for the LLM that will act, 1-2 short sentences, "
                        "plain text, no markdown. No emojis, no apologies, no greetings, "
                        'no "as an AI". Refer to yourself only as Kory Source. '
                        "Disagreement: tell the agent to drop the finding. "
                        "Question: state the fact and the next action. "
                        "Agreement: tell the agent to apply the fix. "
                        "If a human must decide, start with 'HUMAN ATTENTION:'."
                    ),
                },
            },
            "required": ["intent", "reply"],
        },
    },
}


SUBMIT_WALKTHROUGH_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_walkthrough",
        "description": "Submit a high-level walkthrough summary of the pull request.",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": (
                        "Brief overall summary of the pull request. Do not mention CI, "
                        "status checks, test runs, or checklist items about them. "
                        "A defect in a CI config file this diff changes is still in scope."
                    ),
                },
                "confidence_score": {
                    "type": "object",
                    "properties": {
                        "score": {"type": "integer", "minimum": 1, "maximum": 5},
                        "label": {"type": "string"},
                        "reason": {
                            "type": "string",
                            "description": (
                                "One sentence on the diff. Do not mention CI, status checks, "
                                "test runs, or checklist items about them, and do not lower "
                                "the score because of them. "
                                "A defect in a CI config file this diff changes is still in scope."
                            ),
                        },
                    },
                    "required": ["score", "label", "reason"],
                },
                "change_groups": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "files": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "path": {"type": "string"},
                                        "change_type": {
                                            "type": "string",
                                            "enum": ["added", "modified", "deleted", "renamed"],
                                        },
                                        "description": {"type": "string"},
                                    },
                                    "required": ["path", "change_type", "description"],
                                },
                            },
                        },
                        "required": ["label", "files"],
                    },
                },
                "effort": {
                    "type": "object",
                    "properties": {
                        "level": {"type": "integer", "minimum": 1, "maximum": 5},
                        "label": {"type": "string"},
                        "minutes": {"type": "integer"},
                    },
                    "required": ["level", "label", "minutes"],
                },
                "sequence_diagram": {
                    "type": ["string", "null"],
                    "description": "Mermaid sequence diagram or null.",
                },
            },
            "required": ["summary", "change_groups"],
        },
    },
}
