import json
from typing import Any


def _item_chars(item: dict[str, Any]) -> int:
    return len(json.dumps(item, ensure_ascii=False))


def _group_atomic_units(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group working_items so function_call and function_call_output stay together."""
    units: list[list[dict[str, Any]]] = []
    idx = 0
    n = len(items)
    while idx < n:
        item = items[idx]
        if item.get("type") == "function_call":
            group = [item]
            call_id = item.get("call_id")
            idx += 1
            while idx < n:
                nxt = items[idx]
                if nxt.get("type") == "function_call_output" and nxt.get("call_id") == call_id:
                    group.append(nxt)
                    idx += 1
                    break
                if nxt.get("type") in ("function_call", "function_call_output"):
                    group.append(nxt)
                    idx += 1
                else:
                    break
            units.append(group)
        else:
            units.append([item])
            idx += 1
    return units


def prepare_context_items(
    items: list[dict[str, Any]],
    max_items: int = 24,
    max_chars: int = 12_000,
    compact_tool_outputs_older_than: int = 6,
) -> list[dict[str, Any]]:
    """Compact stale tool outputs and trim oldest atomic units without breaking call pairs."""
    if not items:
        return []

    cutoff = max(0, len(items) - compact_tool_outputs_older_than)
    compacted: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if (
            idx < cutoff
            and item.get("type") == "function_call_output"
            and len(str(item.get("output", ""))) > 240
        ):
            raw_out = str(item.get("output", ""))
            compacted.append(
                {
                    **item,
                    "output": json.dumps(
                        {"compacted": True, "original_chars": len(raw_out)}
                    ),
                }
            )
        else:
            compacted.append(item)

    units = _group_atomic_units(compacted)
    total_items = sum(len(u) for u in units)
    total_chars = sum(_item_chars(it) for u in units for it in u)

    while len(units) > 1 and (total_items > max_items or total_chars > max_chars):
        dropped = units.pop(0)
        total_items -= len(dropped)
        total_chars -= sum(_item_chars(it) for it in dropped)

    return [it for unit in units for it in unit]
