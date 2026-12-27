"""Verify the complete deployed admission envelope before granting workspace access."""

import copy


def normalize(spec):
    # The API server defaults these selectors and rule scopes. Any selector
    # limiting a rule, or a binding with its own matchResources, is drift.
    spec = copy.deepcopy(spec)
    if "matchConstraints" in spec:
        match = spec["matchConstraints"]
        match.setdefault("matchPolicy", "Equivalent")
        match.setdefault("namespaceSelector", {})
        match.setdefault("objectSelector", {})
        for rule in match["resourceRules"]:
            rule.setdefault("scope", "*")
    return spec


def check(desired, deployed):
    live = {(obj["kind"], obj["metadata"]["name"]): obj for obj in deployed}
    errors = []
    for expected in desired:
        kind, name = expected["kind"], expected["metadata"]["name"]
        obj = live.get((kind, name))
        if not obj or obj["metadata"].get("deletionTimestamp"):
            errors.append(name + " missing " + kind)
            continue
        if normalize(obj["spec"]) != normalize(expected["spec"]):
            errors.append(name + " unexpected " + kind)
        if kind == "ValidatingAdmissionPolicy":
            status = obj.get("status", {})
            if (
                status.get("observedGeneration") != obj["metadata"]["generation"]
                or status.get("typeChecking", {}).get("expressionWarnings")
                or any(
                    c["type"] == "TypeChecking" and c["status"] == "False"
                    for c in status.get("conditions", [])
                )
            ):
                errors.append(name + " pending or invalid expressions")
    return errors
