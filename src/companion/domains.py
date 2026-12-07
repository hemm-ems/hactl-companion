"""The config domains this service reads and writes: names, conventional files, shapes.

A leaf (D-29): this module imports nothing from ``companion``, so the routes,
the core modules (``blockrm``) and the spec generator (``openapi``) can all
take their domain lists from here without importing each other. Before it
existed, ``blockrm`` imported the helper list from ``routes.helpers`` and
``routes.wiring`` imported four sibling route modules for their constants.
``.importlinter`` keeps it a leaf.
"""

from __future__ import annotations

AUTOMATION_DOMAIN = "automation"
AUTOMATIONS_FILE = "automations.yaml"

SCRIPT_DOMAIN = "script"
SCRIPTS_FILE = "scripts.yaml"

TEMPLATE_DOMAIN = "template"
TEMPLATE_FILE = "template.yaml"

#: The helper domains with a YAML schema: what the helper routes can write.
HELPER_DOMAINS: frozenset[str] = frozenset(
    {
        "input_boolean",
        "input_number",
        "input_select",
        "input_text",
        "input_datetime",
        "counter",
        "timer",
        "schedule",
    }
)

#: Helper domains that exist only as UI/storage collections — `input_button` has
#: no YAML schema at all, so it can never appear in `HELPER_DOMAINS` (which is
#: the *writable* set) and would otherwise be unreadable here while `helper ls`
#: lists it from the live states.
STORAGE_ONLY_DOMAINS: frozenset[str] = frozenset({"input_button"})

#: Every helper domain whose definitions this service can *read*. Wider than
#: `HELPER_DOMAINS` on purpose: read and write have different reach, and the
#: read surface must cover everything the listing shows.
READABLE_HELPER_DOMAINS: frozenset[str] = HELPER_DOMAINS | STORAGE_ONLY_DOMAINS

#: Entity-domain keys a template block can declare. The presence of any of these
#: at the top level of a mapping is what makes it a "block" rather than a bare
#: entity item.
TEMPLATE_ENTITY_DOMAINS: tuple[str, ...] = (
    "sensor",
    "binary_sensor",
    "number",
    "select",
    "button",
    "image",
    "weather",
    "light",
    "switch",
    "lock",
    "cover",
    "fan",
    "device_tracker",
    "event",
    "alarm_control_panel",
    "update",
    "vacuum",
)

#: Block-level keys (both the modern plural and legacy singular spellings) that
#: make a template block trigger-based. A plain state-based entity must never be
#: merged into a block carrying any of these.
TEMPLATE_BLOCK_TRIGGER_KEYS: tuple[str, ...] = (
    "trigger",
    "triggers",
    "action",
    "actions",
    "condition",
    "conditions",
)


def helper_file(domain: str) -> str:
    """The conventional YAML file of a helper domain."""
    return f"{domain}.yaml"


#: Domain -> the file a create writes to when ``configuration.yaml`` names no other.
CONVENTIONAL_FILES: dict[str, str] = {
    AUTOMATION_DOMAIN: AUTOMATIONS_FILE,
    SCRIPT_DOMAIN: SCRIPTS_FILE,
    TEMPLATE_DOMAIN: TEMPLATE_FILE,
    **{domain: helper_file(domain) for domain in sorted(HELPER_DOMAINS)},
}
