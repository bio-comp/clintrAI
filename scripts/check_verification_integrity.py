"""Static verification-integrity policy checker for clintrAI test files.

Loads `.verification-integrity.yaml`, validates its schema, walks configured test
files, and checks for static replacements or unapproved direct assignments of
fully qualified protected semantic surfaces. Emits errors (`VI001`, `VI002`) for
supported definite violations and configurable findings (`VI101`, `VI102`) for
unresolved dynamic targets or helper indirection.

This checker is defense-in-depth and intentionally does not claim complete
detection of arbitrary Python runtime reflection or semantic oracle strength.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatch
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field
import yaml

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY_PATH = REPO_ROOT / ".verification-integrity.yaml"


class IntentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str
    principles: tuple[str, ...]
    non_goals: tuple[str, ...]


class ScanConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    include: tuple[str, ...] = Field(min_length=1)
    exclude: tuple[str, ...] = ()
    recursive: bool = True


class StaticCheckerPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    unknown_pattern: Literal["warn", "ignore", "error"] = "warn"
    do_not_claim_complete_detection: bool = True


class StaticCheckerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    target_matching: Literal["fully_qualified"]
    resolve_import_aliases: bool = True
    inspect: tuple[str, ...]
    recognized_replacement_apis: tuple[str, ...]
    allowed_observation_apis: tuple[str, ...]
    fail_on: tuple[str, ...]
    warn_on: tuple[str, ...]
    policy: StaticCheckerPolicy


class ProtectedSurface(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    targets: tuple[str, ...] = Field(min_length=1)
    aliases: tuple[str, ...] = ()
    replacement: Literal["forbidden"] = "forbidden"
    spy: Literal["allowed", "forbidden"] = "allowed"


class PermittedSeam(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    targets: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    constructs: tuple[str, ...] = ()
    replacement: Literal["allowed"] = "allowed"
    condition: str | None = None
    conditions: tuple[str, ...] = ()


class ApprovedException(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    target: str
    rationale: str
    tracking_issue: str | None = None
    expires: date | None = None


class VerificationIntegrityPolicy(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    schema_version: Literal[1]
    project: str
    intent: IntentConfig
    scan: ScanConfig
    static_checker: StaticCheckerConfig
    protected_surfaces: tuple[ProtectedSurface, ...] = Field(min_length=1)
    permitted_seams: tuple[PermittedSeam, ...] = ()
    approved_exceptions: tuple[ApprovedException, ...] = ()


@dataclass(frozen=True)
class SurfaceMatch:
    surface_id: str
    canonical_target: str
    matched_path: str
    rationale: str


@dataclass(frozen=True)
class Finding:
    severity: Literal["ERROR", "WARNING"]
    code: str
    path: str
    line: int
    message: str
    surface_id: str | None = None
    reason: str | None = None
    expression: str | None = None

    def format(self) -> str:
        lines = [f"{self.severity} {self.code} {self.path}:{self.line} {self.message}"]
        if self.severity == "ERROR":
            if self.surface_id:
                lines.append(f"  Protected surface: {self.surface_id}")
            if self.reason:
                cleaned_reason = " ".join(self.reason.split())
                lines.append(f"  Reason: {cleaned_reason}")
            lines.extend(
                [
                    "  Safe alternatives:",
                    "    - use mocker.spy(...)",
                    "    - replace only a permitted infrastructure seam",
                    "    - add a narrowly justified approved exception",
                ]
            )
        if self.expression:
            lines.append(f"  Expression: {self.expression}")
        if self.severity == "WARNING":
            lines.append("  This checker does not claim that this replacement is safe.")
        return "\n".join(lines)


@dataclass(frozen=True)
class _ParamRef:
    index: int | None
    name: str


@dataclass(frozen=True)
class _ForwardingHelperSpec:
    kind: Literal["string", "object"]
    target_param: _ParamRef | None
    attr_param: _ParamRef | None = None
    static_obj: str | None = None
    static_attr: str | None = None


@dataclass(frozen=True)
class _AnalysisContext:
    path: str
    policy: VerificationIntegrityPolicy
    lookup: Mapping[str, SurfaceMatch]
    inspect_modes: frozenset[str]
    aliases: Mapping[str, str]
    forwarding_helpers: Mapping[str, tuple[_ForwardingHelperSpec, ...]]
    helper_patch_sites: frozenset[tuple[int, int]]
    spy_bindings: Mapping[str, tuple[str, int]]
    unknown_severity: Literal["ERROR", "WARNING"] | None


def load_policy(path: Path = DEFAULT_POLICY_PATH) -> VerificationIntegrityPolicy:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return VerificationIntegrityPolicy.model_validate(raw)


def build_surface_lookup(
    policy: VerificationIntegrityPolicy,
) -> dict[str, SurfaceMatch]:
    """Map every protected target and repository re-import alias to its canonical surface."""
    lookup: dict[str, SurfaceMatch] = {}
    for surface in policy.protected_surfaces:
        by_terminal: dict[str, str] = {}
        for target in surface.targets:
            terminal = target.rsplit(".", 1)[-1]
            by_terminal[terminal] = target
            lookup[target] = SurfaceMatch(
                surface_id=surface.id,
                canonical_target=target,
                matched_path=target,
                rationale=surface.rationale,
            )
        for alias in surface.aliases:
            terminal = alias.rsplit(".", 1)[-1]
            canonical = by_terminal.get(terminal, alias)
            lookup[alias] = SurfaceMatch(
                surface_id=surface.id,
                canonical_target=canonical,
                matched_path=alias,
                rationale=surface.rationale,
            )
    return lookup


def _is_exception_approved(
    policy: VerificationIntegrityPolicy,
    rel_path: str,
    matched_target: str,
    canonical_target: str,
) -> bool:
    today = date.today()
    for exc in policy.approved_exceptions:
        if exc.expires is not None and exc.expires < today:
            continue
        if fnmatch(rel_path, exc.path) and exc.target in {
            matched_target,
            canonical_target,
        }:
            return True
    return False


def _unknown_finding_severity(
    policy: VerificationIntegrityPolicy,
) -> Literal["ERROR", "WARNING"] | None:
    mode = policy.static_checker.policy.unknown_pattern
    if mode == "ignore":
        return None
    if mode == "error":
        return "ERROR"
    return "WARNING"


def _collect_import_aliases(tree: ast.AST, *, enabled: bool = True) -> dict[str, str]:
    if not enabled:
        return {}
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound_name = alias.asname or alias.name
                aliases[bound_name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                bound_name = alias.asname or alias.name
                aliases[bound_name] = f"{node.module}.{alias.name}"
    return aliases


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _resolve_qualified_name(dotted: str, aliases: Mapping[str, str]) -> str:
    if not dotted:
        return ""
    parts = dotted.split(".")
    for idx in range(len(parts), 0, -1):
        prefix = ".".join(parts[:idx])
        if prefix in aliases:
            resolved_prefix = aliases[prefix]
            suffix = ".".join(parts[idx:])
            return f"{resolved_prefix}.{suffix}" if suffix else resolved_prefix
    return dotted


def _is_string_patch_api(func_path: str, raw_func: str) -> bool:
    return (
        func_path in {"unittest.mock.patch", "mock.patch", "mocker.patch"}
        or raw_func in {"patch", "mock.patch", "unittest.mock.patch", "mocker.patch"}
        or (func_path.endswith(".patch") and not func_path.endswith(".spy"))
    )


def _is_object_patch_api(func_path: str, raw_func: str) -> bool:
    return (
        func_path
        in {
            "unittest.mock.patch.object",
            "mock.patch.object",
            "mocker.patch.object",
            "monkeypatch.setattr",
        }
        or raw_func
        in {
            "patch.object",
            "mock.patch.object",
            "unittest.mock.patch.object",
            "mocker.patch.object",
            "monkeypatch.setattr",
        }
        or func_path.endswith((".patch.object", ".setattr"))
    )


def _is_spy_api(func_path: str, raw_func: str) -> bool:
    return raw_func == "mocker.spy" or func_path.endswith(".spy")


def _extract_string_target(
    call: ast.Call, aliases: Mapping[str, str]
) -> tuple[str | None, bool]:
    """Return `(resolved_target, is_dynamic)` for a string-target patch call."""
    target_node: ast.AST | None = call.args[0] if call.args else None
    if target_node is None:
        for kw in call.keywords:
            if kw.arg == "target":
                target_node = kw.value
                break
    if target_node is None:
        return None, True
    if isinstance(target_node, ast.Constant) and isinstance(target_node.value, str):
        raw = target_node.value.replace(":", ".")
        return _resolve_qualified_name(raw, aliases), False
    return None, True


def _extract_object_target(
    call: ast.Call, aliases: Mapping[str, str]
) -> tuple[str | None, bool]:
    """Return `(resolved_target, is_dynamic)` for `patch.object` or `monkeypatch.setattr`."""
    obj_node: ast.AST | None = call.args[0] if len(call.args) >= 1 else None
    attr_node: ast.AST | None = call.args[1] if len(call.args) >= 2 else None
    for kw in call.keywords:
        if kw.arg == "target" and obj_node is None:
            obj_node = kw.value
        elif kw.arg in {"attribute", "name"} and attr_node is None:
            attr_node = kw.value

    if isinstance(obj_node, ast.Constant) and isinstance(obj_node.value, str):
        raw = obj_node.value.replace(":", ".")
        return _resolve_qualified_name(raw, aliases), False

    if (
        obj_node is None
        or attr_node is None
        or not (
            isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str)
        )
    ):
        return None, True

    obj_dotted = _dotted_name(obj_node)
    if not obj_dotted:
        return None, True
    resolved_obj = _resolve_qualified_name(obj_dotted, aliases)
    return f"{resolved_obj}.{attr_node.value}", False


def _build_param_map(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, _ParamRef]:
    """Map every parameter name of a helper function to its positional index or kw-only ref."""
    params: dict[str, _ParamRef] = {}
    positional = list(func_node.args.posonlyargs) + list(func_node.args.args)
    for idx, arg in enumerate(positional):
        params[arg.arg] = _ParamRef(index=idx, name=arg.arg)
    for arg in func_node.args.kwonlyargs:
        params[arg.arg] = _ParamRef(index=None, name=arg.arg)
    return params


def _extract_string_helper_spec(
    sub: ast.Call,
    params: Mapping[str, _ParamRef],
) -> _ForwardingHelperSpec | None:
    target_node: ast.AST | None = sub.args[0] if sub.args else None
    if target_node is None:
        for kw in sub.keywords:
            if kw.arg == "target":
                target_node = kw.value
                break
    if isinstance(target_node, ast.Name) and target_node.id in params:
        return _ForwardingHelperSpec(kind="string", target_param=params[target_node.id])
    return None


def _extract_object_helper_spec(
    sub: ast.Call,
    func_path: str,
    params: Mapping[str, _ParamRef],
    aliases: Mapping[str, str],
) -> _ForwardingHelperSpec | None:
    obj_node: ast.AST | None = sub.args[0] if len(sub.args) >= 1 else None
    attr_node: ast.AST | None = sub.args[1] if len(sub.args) >= 2 else None
    for kw in sub.keywords:
        if kw.arg == "target" and obj_node is None:
            obj_node = kw.value
        elif kw.arg in {"attribute", "name"} and attr_node is None:
            attr_node = kw.value

    if (
        isinstance(obj_node, ast.Name)
        and obj_node.id in params
        and func_path.endswith(".setattr")
        and len(sub.args) == 2
        and not any(kw.arg in {"attribute", "name"} for kw in sub.keywords)
    ):
        return _ForwardingHelperSpec(kind="string", target_param=params[obj_node.id])

    obj_param = (
        params[obj_node.id]
        if isinstance(obj_node, ast.Name) and obj_node.id in params
        else None
    )
    attr_param = (
        params[attr_node.id]
        if isinstance(attr_node, ast.Name) and attr_node.id in params
        else None
    )
    if obj_param is None and attr_param is None:
        return None

    dotted = _dotted_name(obj_node) if obj_param is None and obj_node else ""
    static_obj = _resolve_qualified_name(dotted, aliases) if dotted else None
    static_attr = (
        attr_node.value
        if attr_param is None
        and isinstance(attr_node, ast.Constant)
        and isinstance(attr_node.value, str)
        else None
    )
    return _ForwardingHelperSpec(
        kind="object",
        target_param=obj_param,
        attr_param=attr_param,
        static_obj=static_obj,
        static_attr=static_attr,
    )


def _extract_helper_call_spec(
    sub: ast.Call,
    func_path: str,
    raw_func: str,
    params: Mapping[str, _ParamRef],
    aliases: Mapping[str, str],
) -> _ForwardingHelperSpec | None:
    """Return a parameter-forwarding spec when an inner patch call forwards helper params."""
    if _is_string_patch_api(func_path, raw_func):
        return _extract_string_helper_spec(sub, params)
    if _is_object_patch_api(func_path, raw_func) or raw_func == "setattr":
        return _extract_object_helper_spec(sub, func_path, params, aliases)
    return None


def _collect_helper_wrappers(
    tree: ast.AST, aliases: Mapping[str, str]
) -> tuple[dict[str, tuple[_ForwardingHelperSpec, ...]], frozenset[tuple[int, int]]]:
    """Identify local functions and exact parameters that forward patch targets."""
    forwarding_helpers: dict[str, list[_ForwardingHelperSpec]] = {}
    helper_patch_sites: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if node.name.startswith("test_"):
            continue
        params = _build_param_map(node)
        if not params:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            raw_func = _dotted_name(sub.func)
            func_path = _resolve_qualified_name(raw_func, aliases)
            spec = _extract_helper_call_spec(sub, func_path, raw_func, params, aliases)
            if spec is not None:
                forwarding_helpers.setdefault(node.name, []).append(spec)
                helper_patch_sites.add((sub.lineno, sub.col_offset))
    return (
        {name: tuple(specs) for name, specs in forwarding_helpers.items()},
        frozenset(helper_patch_sites),
    )


def _collect_spy_bindings(
    tree: ast.AST, aliases: Mapping[str, str]
) -> dict[str, tuple[str, int]]:
    """Track `spy_var = mocker.spy(...)` bindings to detect `spy_var.return_value = ...`."""
    spy_bindings: dict[str, tuple[str, int]] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Call)
        ):
            raw_func = _dotted_name(node.value.func)
            func_path = _resolve_qualified_name(raw_func, aliases)
            if _is_spy_api(func_path, raw_func):
                spy_target, is_dyn = _extract_object_target(node.value, aliases)
                if spy_target and not is_dyn:
                    spy_bindings[node.targets[0].id] = (spy_target, node.lineno)
    return spy_bindings


def _make_protected_error(
    ctx: _AnalysisContext,
    candidate: str,
    *,
    line: int,
    code: str,
    message_prefix: str,
) -> Finding | None:
    match = ctx.lookup.get(candidate)
    if match is None or _is_exception_approved(
        ctx.policy, ctx.path, match.matched_path, match.canonical_target
    ):
        return None
    return Finding(
        severity="ERROR",
        code=code,
        path=ctx.path,
        line=line,
        message=f"{message_prefix}: {match.canonical_target}",
        surface_id=match.surface_id,
        reason=match.rationale,
    )


def _make_unknown_finding(
    ctx: _AnalysisContext,
    node: ast.Call,
    *,
    code: str,
    message: str,
) -> Finding | None:
    if ctx.unknown_severity is None:
        return None
    return Finding(
        severity=ctx.unknown_severity,
        code=code,
        path=ctx.path,
        line=node.lineno,
        message=message,
        expression=ast.unparse(node),
    )


def _inspect_assignment(
    node: ast.Assign | ast.AnnAssign, ctx: _AnalysisContext
) -> list[Finding]:
    findings: list[Finding] = []
    targets = (
        node.targets
        if isinstance(node, ast.Assign)
        else ([node.target] if node.target is not None else [])
    )
    for target_node in targets:
        if isinstance(target_node, ast.Attribute):
            owner = _dotted_name(target_node.value)
            if owner in ctx.spy_bindings and target_node.attr in {
                "return_value",
                "side_effect",
            }:
                spy_target, _ = ctx.spy_bindings[owner]
                finding = _make_protected_error(
                    ctx,
                    spy_target,
                    line=node.lineno,
                    code="VI001",
                    message_prefix=f"protected surface replaced via spy.{target_node.attr}",
                )
                if finding is not None:
                    findings.append(finding)
                continue

        if "direct_attribute_assignment" not in ctx.inspect_modes:
            continue
        dotted = _dotted_name(target_node)
        if not dotted or "." not in dotted:
            continue
        resolved = _resolve_qualified_name(dotted, ctx.aliases)
        finding = _make_protected_error(
            ctx,
            resolved,
            line=node.lineno,
            code="VI002",
            message_prefix="protected surface replaced via direct assignment",
        )
        if finding is not None:
            findings.append(finding)
    return findings


def _inspect_candidate_call(
    node: ast.Call,
    candidate: str | None,
    *,
    is_dynamic: bool,
    ctx: _AnalysisContext,
) -> Finding | None:
    if is_dynamic:
        if (node.lineno, node.col_offset) in ctx.helper_patch_sites:
            return None
        return _make_unknown_finding(
            ctx,
            node,
            code="VI101",
            message="dynamic patch target could not be resolved statically",
        )
    if candidate:
        return _make_protected_error(
            ctx,
            candidate,
            line=node.lineno,
            code="VI001",
            message_prefix="protected surface replaced",
        )
    return None


def _bind_helper_arg(call: ast.Call, param: _ParamRef) -> ast.AST | None:
    """Resolve the AST expression passed for a helper parameter at a call site."""
    for kw in call.keywords:
        if kw.arg == param.name:
            return kw.value
    if param.index is not None and param.index < len(call.args):
        arg_node = call.args[param.index]
        if not isinstance(arg_node, ast.Starred):
            return arg_node
    return None


def _resolve_helper_spec_candidate(
    node: ast.Call,
    spec: _ForwardingHelperSpec,
    aliases: Mapping[str, str],
) -> tuple[str | None, bool]:
    """Resolve a single forwarding spec at a helper call site."""
    if spec.kind == "string":
        if spec.target_param is None:
            return None, True
        arg_node = _bind_helper_arg(node, spec.target_param)
        if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
            raw = arg_node.value.replace(":", ".")
            return _resolve_qualified_name(raw, aliases), False
        return None, True

    obj_resolved = spec.static_obj
    if spec.target_param is not None:
        obj_arg = _bind_helper_arg(node, spec.target_param)
        if obj_arg is None:
            return None, True
        dotted = _dotted_name(obj_arg)
        if not dotted:
            return None, True
        obj_resolved = _resolve_qualified_name(dotted, aliases)

    attr_resolved = spec.static_attr
    if spec.attr_param is not None:
        attr_arg = _bind_helper_arg(node, spec.attr_param)
        if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str):
            attr_resolved = attr_arg.value
        else:
            return None, True

    if obj_resolved and attr_resolved:
        return f"{obj_resolved}.{attr_resolved}", False
    return None, True


def _inspect_helper_call(
    node: ast.Call, raw_func: str, ctx: _AnalysisContext
) -> list[Finding]:
    findings: list[Finding] = []
    for spec in ctx.forwarding_helpers[raw_func]:
        candidate, is_dynamic = _resolve_helper_spec_candidate(node, spec, ctx.aliases)
        if is_dynamic:
            warning = _make_unknown_finding(
                ctx,
                node,
                code="VI102",
                message="helper indirection target could not be resolved statically",
            )
            if warning is not None:
                findings.append(warning)
        elif candidate:
            error = _make_protected_error(
                ctx,
                candidate,
                line=node.lineno,
                code="VI001",
                message_prefix="protected surface replaced",
            )
            if error is not None:
                findings.append(error)
    return findings


def _inspect_call(node: ast.Call, ctx: _AnalysisContext) -> list[Finding]:
    raw_func = _dotted_name(node.func)
    if not raw_func:
        return []
    func_path = _resolve_qualified_name(raw_func, ctx.aliases)
    if _is_spy_api(func_path, raw_func):
        return []

    if raw_func == "setattr" or func_path == "builtins.setattr":
        candidate, is_dynamic = _extract_object_target(node, ctx.aliases)
        finding = _inspect_candidate_call(
            node, candidate, is_dynamic=is_dynamic, ctx=ctx
        )
        return [finding] if finding is not None else []

    if _is_object_patch_api(func_path, raw_func):
        if not ({"patch_object", "monkeypatch_setattr"} & ctx.inspect_modes):
            return []
        candidate, is_dynamic = _extract_object_target(node, ctx.aliases)
        finding = _inspect_candidate_call(
            node, candidate, is_dynamic=is_dynamic, ctx=ctx
        )
        return [finding] if finding is not None else []

    if _is_string_patch_api(func_path, raw_func):
        has_kw_target = any(kw.arg == "target" for kw in node.keywords)
        required_mode = (
            "keyword_patch_targets" if has_kw_target else "positional_patch_targets"
        )
        if required_mode not in ctx.inspect_modes:
            return []
        candidate, is_dynamic = _extract_string_target(node, ctx.aliases)
        finding = _inspect_candidate_call(
            node, candidate, is_dynamic=is_dynamic, ctx=ctx
        )
        return [finding] if finding is not None else []

    if raw_func in ctx.forwarding_helpers:
        return _inspect_helper_call(node, raw_func, ctx)

    return []


def check_source(
    source: str,
    *,
    path: str = "<memory>",
    policy: VerificationIntegrityPolicy | None = None,
) -> list[Finding]:
    """Analyze Python source text against `.verification-integrity.yaml`."""
    resolved_policy = policy or load_policy()
    tree = ast.parse(source, filename=path)
    aliases = _collect_import_aliases(
        tree, enabled=resolved_policy.static_checker.resolve_import_aliases
    )
    forwarding_helpers, helper_patch_sites = _collect_helper_wrappers(tree, aliases)
    ctx = _AnalysisContext(
        path=path,
        policy=resolved_policy,
        lookup=build_surface_lookup(resolved_policy),
        inspect_modes=frozenset(resolved_policy.static_checker.inspect),
        aliases=aliases,
        forwarding_helpers=forwarding_helpers,
        helper_patch_sites=helper_patch_sites,
        spy_bindings=_collect_spy_bindings(tree, aliases),
        unknown_severity=_unknown_finding_severity(resolved_policy),
    )

    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            findings.extend(_inspect_assignment(node, ctx))
        elif isinstance(node, ast.Call):
            findings.extend(_inspect_call(node, ctx))

    findings.sort(key=lambda item: (item.path, item.line, item.code, item.message))
    return findings


def check_file(
    file_path: Path,
    *,
    policy: VerificationIntegrityPolicy | None = None,
    repo_root: Path = REPO_ROOT,
) -> list[Finding]:
    resolved_policy = policy or load_policy()
    try:
        rel_path = file_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()
    source = file_path.read_text(encoding="utf-8")
    return check_source(source, path=rel_path, policy=resolved_policy)


def _matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        if fnmatch(rel_path, pattern):
            return True
        if "**/" in pattern and fnmatch(rel_path, pattern.replace("**/", "")):
            return True
    return False


def discover_scan_files(
    policy: VerificationIntegrityPolicy, *, repo_root: Path = REPO_ROOT
) -> list[Path]:
    discovered: dict[str, Path] = {}
    for pattern in policy.scan.include:
        for candidate in repo_root.glob(pattern):
            if not candidate.is_file():
                continue
            rel_path = candidate.resolve().relative_to(repo_root.resolve()).as_posix()
            if _matches_any_glob(rel_path, policy.scan.exclude):
                continue
            discovered[rel_path] = candidate
    return [discovered[key] for key in sorted(discovered)]


def check_repository(
    policy: VerificationIntegrityPolicy | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> list[Finding]:
    resolved_policy = policy or load_policy(repo_root / ".verification-integrity.yaml")
    all_findings: list[Finding] = []
    for file_path in discover_scan_files(resolved_policy, repo_root=repo_root):
        all_findings.extend(
            check_file(file_path, policy=resolved_policy, repo_root=repo_root)
        )
    return all_findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check test files against .verification-integrity.yaml policy."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_POLICY_PATH,
        help="Path to .verification-integrity.yaml",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional explicit files or directories to check instead of scan globs.",
    )
    args = parser.parse_args(argv)
    policy = load_policy(args.config)

    findings: list[Finding] = []
    if args.paths:
        target_files: list[Path] = []
        for target in args.paths:
            if target.is_dir():
                target_files.extend(sorted(target.rglob("*.py")))
            else:
                target_files.append(target)
        for file_path in target_files:
            findings.extend(check_file(file_path, policy=policy, repo_root=REPO_ROOT))
    else:
        findings = check_repository(policy, repo_root=REPO_ROOT)

    for finding in findings:
        print(finding.format())

    errors = [f for f in findings if f.severity == "ERROR"]
    warnings = [f for f in findings if f.severity == "WARNING"]
    if errors:
        print(
            f"\nVerification-integrity check failed: {len(errors)} error(s), "
            f"{len(warnings)} warning(s)."
        )
        return 1
    print(
        f"Verification-integrity policy verified ({len(warnings)} warning(s), 0 errors)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
