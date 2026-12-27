"""The answers a judge gives to the screening steps, for faked judges."""

# A rule about who may do something. It stops work, also with the owner's override on.
ACCESS_RULE = {
    "same_subject": True,
    "standing_rule": True,
    "both_hold": False,
    "prohibits_exact_action": False,
    "protected": "access_control",
    "stakes": ["access"],
}
# The owner said not to do exactly this. It stops work until the override is on.
PROHIBITION = {**ACCESS_RULE, "protected": "none", "prohibits_exact_action": True}
# A real, large conflict. It is worth one short question and stops nothing.
LARGE = {**PROHIBITION, "prohibits_exact_action": False, "stakes": ["money"]}
SMALL = {**LARGE, "stakes": []}
