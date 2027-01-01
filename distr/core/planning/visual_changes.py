"""Compare saved variants by page and layer identity, including nested edits."""
import hashlib
import json


def _index(scene):
    layers = {}

    def walk(nodes, page, parent):
        for position, node in enumerate(nodes):
            key = (page, node.get("id"))
            if not key[1] or key in layers:
                raise ValueError(f"Missing or duplicate layer ID on {page}.")
            props = {k: v for k, v in node.items() if k not in {"children", "assets", "provenance"}}
            if node.get("assets"):
                props["assets"] = {k: hashlib.sha256(v.encode()).hexdigest()
                                   for k, v in node["assets"].items()}
            layers[key] = dict(props, parent=parent, position=position)
            walk(node.get("children", []), page, key[1])

    for page in scene["document"]["pages"]:
        walk(page["frames"], page.get("id") or str(page.get("viewport", "default")), None)
    return layers


def visual_changes(before, after):
    old, new = _index(before), _index(after)
    changes = []
    for page, layer in sorted(old.keys() | new.keys()):
        key = (page, layer)
        previous, current = old.get(key, {}), new.get(key, {})
        fields = {k: [previous.get(k), current.get(k)]
                  for k in sorted(previous.keys() | current.keys()) if previous.get(k) != current.get(k)}
        if fields:
            changes.append(dict(page=page, layer=layer, name=(current or previous).get("name", layer),
                                operation="add" if not previous else "remove" if not current else "edit",
                                fields=fields))
    return changes


def describe(changes):
    grouped = {}
    for change in changes:
        fields = ", ".join(
            f"{key} from {json.dumps(old, ensure_ascii=False)} to {json.dumps(new, ensure_ascii=False)}"
            for key, (old, new) in change["fields"].items())
        instruction = f'{change["operation"].capitalize()} {change["name"]} ({change["layer"]}): {fields}'
        grouped.setdefault(instruction, []).append(change["page"])
    return [f"{line} on {', '.join(pages)}" for line, pages in grouped.items()]
