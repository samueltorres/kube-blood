#!/usr/bin/env python3
"""OpenAPI v2 (Kubernetes swagger.json) -> Blood v0.0.19 struct & Resource generator.

Usage:
    kubectl get --raw /openapi/v2 > swagger.json
    python3 tools/openapi_gen.py swagger.json --namespace kube.core.v1 --prefix io.k8s.api.core.v1. --out generated_core_v1.blood
"""

import argparse
import json
import re
import sys
from typing import Any, Dict, List, Set

BLOOD_KEYWORDS: Set[str] = {
    "as", "break", "const", "continue", "defer", "else", "enum", "errdefer",
    "extern", "fail", "fails", "false", "fn", "for", "fork", "from", "if",
    "impl", "in", "is", "layer", "let", "linear", "loop", "match", "move",
    "mut", "namespace", "needs", "priv", "provide", "pub", "recur", "region",
    "requires", "return", "scope", "self", "Self", "service", "struct",
    "test", "trait", "true", "try", "type", "view", "where", "while",
}


def camel_to_snake(name: str) -> str:
    # Handle pluralized acronyms like podIPs -> pod_ips, podCIDRs -> pod_cidrs
    s = re.sub(r"([A-Z]{2,})s(?=[A-Z]|$)", lambda m: m.group(1).lower() + "s", name)
    s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", s)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def snake_to_camel(snake: str) -> str:
    parts = snake.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def escape_field(json_name: str) -> tuple[str, bool]:
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", json_name)
    snake = camel_to_snake(sanitized)
    if snake and snake[0].isdigit():
        snake = f"f_{snake}"
    needs_rename = snake_to_camel(snake) != json_name
    if snake in BLOOD_KEYWORDS:
        return f"r#{snake}", True
    return snake, needs_rename


def map_schema_type(prop: Dict[str, Any], prefix: str, known_types: Set[str]) -> tuple[str, str]:
    """Returns (blood_type, default_expr)."""
    if "$ref" in prop:
        ref = prop["$ref"].split("/")[-1]
        if ref == "io.k8s.apimachinery.pkg.apis.meta.v1.ObjectMeta":
            return "kube.ObjectMeta", "kube.ObjectMeta {}"
        if ref == "io.k8s.apimachinery.pkg.apis.meta.v1.Time":
            return "Option<str>", ".None"
        if ref.startswith(prefix):
            short = ref[len(prefix):]
            if short in known_types:
                return f"Option<{short}>", ".None"
        return "Option<str>", ".None"

    t = prop.get("type", "string")
    fmt = prop.get("format", "")
    if t == "string":
        return "Option<str>", ".None"
    if t == "boolean":
        return "Option<bool>", ".None"
    if t == "integer":
        return ("Option<i64>" if fmt == "int64" else "Option<i32>"), ".None"
    if t == "number":
        return "Option<f64>", ".None"
    if t == "array":
        items = prop.get("items", {})
        elem_ty, _ = map_schema_type(items, prefix, known_types)
        if elem_ty.startswith("Option<") and elem_ty.endswith(">"):
            elem_ty = elem_ty[len("Option<"):-1]
        return f"Vec<{elem_ty}>", "[]"
    if t == "object":
        addl = prop.get("additionalProperties")
        if isinstance(addl, dict) and addl.get("type") == "string":
            return "Map<str, str>", "Map.new()"
        return "Option<str>", ".None"
    return "Option<str>", ".None"


def guess_plural(kind: str) -> str:
    low = kind.lower()
    if low == "endpoints":
        return "endpoints"
    if low.endswith("s") or low.endswith("x"):
        return low + "es"
    if low.endswith("y") and len(low) > 1 and low[-2] not in "aeiou":
        return low[:-1] + "ies"
    return low + "s"


def extract_resource_paths(swagger: Dict[str, Any]) -> Dict[tuple[str, str, str], tuple[str, str]]:
    """Maps (group, version, kind) -> (plural, 'Namespaced' | 'Cluster') from swagger paths."""
    found: Dict[tuple[str, str, str], tuple[str, str]] = {}
    for path, methods in swagger.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        get_op = methods.get("get")
        if not isinstance(get_op, dict):
            continue
        if get_op.get("x-kubernetes-action") != "list":
            continue
        gvk = get_op.get("x-kubernetes-group-version-kind")
        if not isinstance(gvk, dict):
            continue
        key = (gvk.get("group", ""), gvk.get("version", ""), gvk.get("kind", ""))
        parts = [p for p in path.split("/") if p]
        if not parts:
            continue
        plural = parts[-1]
        is_namespaced = "namespaces" in parts and "{namespace}" in parts
        scope = "Namespaced" if is_namespaced else "Cluster"
        # Prefer namespaced entry if both all-namespaces and namespaced list paths exist
        if key not in found or is_namespaced:
            found[key] = (plural, scope)
    return found


def generate_blood(swagger: Dict[str, Any], namespace: str, prefix: str) -> str:
    defs: Dict[str, Any] = swagger.get("definitions", {})
    path_index = extract_resource_paths(swagger)
    selected = {
        k[len(prefix):]: v
        for k, v in defs.items()
        if k.startswith(prefix) and "." not in k[len(prefix):] and isinstance(v, dict) and "properties" in v
    }
    known_types = set(selected.keys())

    lines: List[str] = [
        "// Generated by tools/openapi_gen.py from Kubernetes OpenAPI schema.",
        f"namespace {namespace}",
        "",
    ]

    for type_name in sorted(selected.keys()):
        schema = selected[type_name]
        props: Dict[str, Any] = schema.get("properties", {})
        gvks = schema.get("x-kubernetes-group-version-kind", [])
        meta_prop = props.get("metadata", {})
        is_object_resource = bool(gvks) and isinstance(meta_prop, dict) and meta_prop.get("$ref", "").endswith(".ObjectMeta")
        gvk = gvks[0] if is_object_resource else {}
        group = gvk.get("group", "")
        version = gvk.get("version", "v1")
        kind = gvk.get("kind", type_name)
        api_version = f"{group}/{version}" if group else version

        lines.append("@derive(std.Json, std.Eq, std.Show)")
        lines.append('@std.Json(rename_all: "camelCase")')
        lines.append(f"pub struct {type_name} {{")
        for json_key in sorted(props.keys()):
            prop = props[json_key]
            field_name, needs_rename = escape_field(json_key)
            blood_ty, default_val = map_schema_type(prop, prefix, known_types)
            if is_object_resource and json_key == "apiVersion":
                default_val = f'.Some("{api_version}")'
            elif is_object_resource and json_key == "kind":
                default_val = f'.Some("{kind}")'
            if is_object_resource and json_key == "metadata":
                lines.append(f"    pub {field_name}: {blood_ty} = {default_val},")
            else:
                if needs_rename:
                    lines.append(f'    @std.Json(rename: "{json_key}", omit_empty: true)')
                else:
                    lines.append("    @std.Json(omit_empty: true)")
                lines.append(f"    pub {field_name}: {blood_ty} = {default_val},")
        lines.append("}")
        lines.append("")

        if is_object_resource:
            plural, scope = path_index.get((group, version, kind), (guess_plural(kind), "Namespaced"))
            lines.append(f"impl kube.Resource for {type_name} {{")
            lines.append("    fn api_resource() -> kube.ApiResource {")
            lines.append(
                f'        kube.ApiResource.new("{group}", "{version}", "{kind}", "{plural}", kube.Scope.{scope})'
            )
            lines.append("    }")
            lines.append("")
            lines.append(f"    fn meta(obj: {type_name}) -> view kube.ObjectMeta from {{ obj }} {{")
            lines.append("        obj.metadata")
            lines.append("    }")
            lines.append("}")
            lines.append("")
            lines.append(f"impl kube.HasObjectMeta for {type_name} {{")
            lines.append(f"    fn object_meta(obj: {type_name}) -> view kube.ObjectMeta from {{ obj }} {{")
            lines.append("        obj.metadata")
            lines.append("    }")
            lines.append("}")
            lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Blood structs from Kubernetes OpenAPI v2 JSON.")
    parser.add_argument("schema", help="Path to Kubernetes swagger.json")
    parser.add_argument("--namespace", required=True, help="Target Blood namespace (e.g. kube.core.v1)")
    parser.add_argument("--prefix", required=True, help="Definition prefix (e.g. io.k8s.api.core.v1.)")
    parser.add_argument("--out", help="Output .blood file (stdout if omitted)")
    args = parser.parse_args()

    with open(args.schema, "r", encoding="utf-8") as f:
        swagger = json.load(f)

    code = generate_blood(swagger, args.namespace, args.prefix)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(code)
    else:
        sys.stdout.write(code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
