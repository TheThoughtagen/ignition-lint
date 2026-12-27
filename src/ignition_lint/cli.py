#!/usr/bin/env python3
"""Unified CLI entry point for Ignition linting."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from .json_linter import JsonLinter
from .json_linter import ValidationError as NamingError
from .perspective.linter import IgnitionPerspectiveLinter
from .reporting import LintIssue, LintReport, LintSeverity, format_report_text
from .schemas import SCHEMA_FILES, schema_path_for
from .schemas.generate import GenerateError, extract_components
from .scripts.linter import IgnitionScriptLinter, ScriptLintIssue
from .scripts.linter import LintSeverity as ScriptSeverity
from .suppression import build_suppression_config

PROFILE_CHECKS = {
    "default": {"perspective", "naming", "scripts"},
    "perspective-only": {"perspective", "naming"},
    "scripts-only": {"scripts"},
    "naming-only": {"naming"},
    "full": {"perspective", "naming", "scripts"},
}


def check_linter_availability(schema_mode: str) -> bool:
    try:
        path = schema_path_for(schema_mode)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return False

    if not path.exists():
        print(f"❌ Schema file not found: {path}", file=sys.stderr)
        return False

    print("✅ Perspective schema available", file=sys.stderr)
    print(f"   Mode: {schema_mode} -> {path}", file=sys.stderr)
    return True


def convert_script_issues(issues: Sequence[ScriptLintIssue]) -> Iterable[LintIssue]:
    severity_map = {
        ScriptSeverity.ERROR: LintSeverity.ERROR,
        ScriptSeverity.WARNING: LintSeverity.WARNING,
        ScriptSeverity.INFO: LintSeverity.INFO,
        ScriptSeverity.STYLE: LintSeverity.STYLE,
    }
    for issue in issues:
        yield LintIssue(
            severity=severity_map.get(issue.severity, LintSeverity.INFO),
            code=issue.code,
            message=issue.message,
            file_path=issue.file_path,
            line_number=issue.line_number,
            column=issue.column,
            suggestion=issue.suggestion,
        )


def convert_naming_errors(errors: Sequence[NamingError]) -> Iterable[LintIssue]:
    for error in errors:
        location = error.location or "props"
        message = f"{error.error_type.title()} name '{error.name}' does not match {error.expected_style}"
        yield LintIssue(
            severity=LintSeverity.STYLE,
            code=f"NAMING_{error.error_type.upper()}",
            message=message,
            file_path=error.file_path,
            component_path=location,
        )


def lint_perspective(
    target: Path,
    schema_mode: str,
    component_type: str | None,
    verbose: bool,
    modules: Sequence[Path] = (),
) -> LintReport:
    report = LintReport()
    schema_path = schema_path_for(schema_mode)
    linter = IgnitionPerspectiveLinter(str(schema_path), module_paths=modules)
    linter.lint_project(str(target), target_component_type=component_type)
    report.extend(linter.issues)
    return report


def lint_perspective_files(
    view_files: list[Path],
    schema_mode: str,
    component_type: str | None,
    index_root: Path | None = None,
    modules: Sequence[Path] = (),
) -> LintReport:
    """Lint an explicit list of view.json files.

    `index_root` enables the cross-view checks on this path too. Without it the
    per-file loop has no project context, and rules like EMBED_VIEW_NOT_FOUND
    silently do nothing -- which is indistinguishable from a clean run. The
    linter walks up from this path to find the views root, so a narrowed
    --target still gets a complete index.
    """
    report = LintReport()
    schema_path = schema_path_for(schema_mode)
    linter = IgnitionPerspectiveLinter(str(schema_path), module_paths=modules)
    if index_root is not None:
        linter.build_view_index(str(index_root))
    for vf in view_files:
        linter.lint_file(str(vf), target_component_type=component_type)
    report.extend(linter.issues)
    return report


def lint_scripts(target: Path, verbose: bool) -> LintReport:
    report = LintReport()
    linter = IgnitionScriptLinter()
    linter.lint_directory(str(target))
    report.extend(convert_script_issues(linter.issues))
    return report


def lint_target_directory(
    target: Path,
    schema_mode: str,
    component_type: str | None,
    checks: set[str],
    component_style: str,
    parameter_style: str,
    component_style_rgx: str | None,
    parameter_style_rgx: str | None,
    allow_acronyms: bool,
    modules: Sequence[Path] = (),
) -> LintReport:
    """Lint an arbitrary directory recursively, auto-discovering view.json and .py files."""
    report = LintReport()

    view_files = list(target.rglob("view.json"))
    py_files = list(target.rglob("*.py"))

    if not view_files and not py_files:
        print(f"ℹ️  No view.json or .py files found under {target}", file=sys.stderr)
        return report

    # Perspective checks on any view.json found
    if "perspective" in checks and view_files:
        print(f"📁 Found {len(view_files)} view.json files", file=sys.stderr)
        report.merge(
            lint_perspective_files(
                view_files,
                schema_mode,
                component_type,
                index_root=target,
                modules=modules,
            )
        )

    # Naming checks on any view.json found
    if "naming" in checks and view_files:
        pattern = str(target / "**/view.json")
        report.merge(
            lint_naming(
                [pattern],
                component_style,
                parameter_style,
                component_style_rgx,
                parameter_style_rgx,
                allow_acronyms,
            )
        )

    # Script checks on any .py files found
    if "scripts" in checks and py_files:
        report.merge(lint_scripts(target, verbose=False))

    return report


def lint_naming(
    patterns: Iterable[str],
    component_style: str,
    parameter_style: str,
    component_style_rgx: str | None,
    parameter_style_rgx: str | None,
    allow_acronyms: bool,
) -> LintReport:
    linter = JsonLinter(
        component_style=component_style,
        parameter_style=parameter_style,
        component_style_rgx=component_style_rgx,
        parameter_style_rgx=parameter_style_rgx,
        allow_acronyms=allow_acronyms,
    )
    errors = linter.lint_files(list(patterns))
    report = LintReport()
    report.extend(convert_naming_errors(errors))
    return report


def determine_checks(profile: str, explicit: str | None, naming_only: bool) -> set[str]:
    if explicit:
        return {check.strip().lower() for check in explicit.split(",") if check.strip()}
    if naming_only:
        return {"naming"}
    return PROFILE_CHECKS.get(profile, PROFILE_CHECKS["default"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lint Ignition projects using built-in validators",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--project",
        "-p",
        help="Path to Ignition project directory (expects standard Ignition layout)",
    )
    parser.add_argument(
        "--target",
        "-t",
        help="Path to any directory; recursively lints all view.json and .py files found",
    )
    parser.add_argument(
        "--files", help="Comma-separated list of file patterns for naming linting"
    )
    parser.add_argument(
        "--component", "-c", help="Filter Perspective linting to component type prefix"
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable verbose diagnostic output"
    )
    parser.add_argument(
        "--schema-mode",
        choices=SCHEMA_FILES.keys(),
        default="robust",
        help="Perspective schema strictness",
    )
    parser.add_argument(
        "--module",
        action="append",
        type=Path,
        default=[],
        metavar="PATH",
        help="Third-party Ignition module whose Perspective components views "
        "use (.modl, .jar, *.components.json, or a folder of them); repeatable",
    )
    parser.add_argument(
        "--profile",
        choices=PROFILE_CHECKS.keys(),
        default="default",
        help="Preset bundle of checks",
    )
    parser.add_argument(
        "--checks",
        help="Comma-separated list of checks to run (perspective,naming,scripts)",
    )
    parser.add_argument(
        "--naming-only", action="store_true", help="Only run naming validation"
    )
    parser.add_argument(
        "--component-style", default="PascalCase", help="Naming style for components"
    )
    parser.add_argument(
        "--parameter-style", default="camelCase", help="Naming style for parameters"
    )
    parser.add_argument(
        "--component-style-rgx", help="Custom regex for component names"
    )
    parser.add_argument(
        "--parameter-style-rgx", help="Custom regex for parameter names"
    )
    parser.add_argument(
        "--allow-acronyms", action="store_true", help="Allow acronyms in names"
    )
    parser.add_argument(
        "--report-format",
        choices=["text", "json"],
        default="text",
        help="Output format",
    )
    parser.add_argument(
        "--fail-on",
        choices=[level.value for level in LintSeverity],
        default=LintSeverity.ERROR.value,
        help="Severity threshold that causes a non-zero exit code",
    )
    parser.add_argument(
        "--check-linter",
        action="store_true",
        help="Verify schema assets are available and exit",
    )
    parser.add_argument(
        "--ignore-codes", help="Comma-separated rule codes to suppress globally"
    )
    parser.add_argument(
        "--ignore-file",
        help="Path to ignore file (default: {project}/.ignition-lintignore)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.check_linter:
        return 0 if check_linter_availability(args.schema_mode) else 1

    project_root = Path(args.project).resolve() if args.project else None
    target_root = Path(args.target).resolve() if getattr(args, "target", None) else None
    ignore_file = Path(args.ignore_file) if args.ignore_file else None
    suppression = build_suppression_config(
        ignore_codes=args.ignore_codes,
        project_root=project_root or target_root,
        ignore_file=ignore_file,
    )
    report = LintReport(suppression=suppression)
    fail_threshold = LintSeverity.from_string(args.fail_on)

    if args.module:
        try:
            extract_components(args.module)
        except GenerateError as e:
            print(f"❌ --module: {e}", file=sys.stderr)
            return 1

    if args.files:
        patterns = [
            pattern.strip() for pattern in args.files.split(",") if pattern.strip()
        ]
        report.merge(
            lint_naming(
                patterns,
                args.component_style,
                args.parameter_style,
                args.component_style_rgx,
                args.parameter_style_rgx,
                args.allow_acronyms,
            )
        )
    elif target_root:
        # --target: scan any directory recursively for view.json and .py
        if not target_root.exists():
            print(f"❌ Target path does not exist: {target_root}", file=sys.stderr)
            return 1
        if not target_root.is_dir():
            print(f"❌ Target path is not a directory: {target_root}", file=sys.stderr)
            return 1

        checks = determine_checks(args.profile, args.checks, args.naming_only)
        report.merge(
            lint_target_directory(
                target_root,
                args.schema_mode,
                args.component,
                checks,
                args.component_style,
                args.parameter_style,
                args.component_style_rgx,
                args.parameter_style_rgx,
                args.allow_acronyms,
                modules=args.module,
            )
        )
    elif args.project:
        project_path = Path(args.project).resolve()
        if not project_path.exists():
            print(f"❌ Project path does not exist: {project_path}", file=sys.stderr)
            return 1

        checks = determine_checks(args.profile, args.checks, args.naming_only)

        if "perspective" in checks:
            perspective_path = (
                project_path / "com.inductiveautomation.perspective" / "views"
            )
            if perspective_path.exists():
                report.merge(
                    lint_perspective(
                        perspective_path,
                        args.schema_mode,
                        args.component,
                        args.verbose,
                        modules=args.module,
                    )
                )
            else:
                print(
                    f"ℹ️  No Perspective views found at {perspective_path}",
                    file=sys.stderr,
                )

        if "naming" in checks:
            perspective_path = (
                project_path / "com.inductiveautomation.perspective" / "views"
            )
            if perspective_path.exists():
                pattern = str(perspective_path / "**/view.json")
                report.merge(
                    lint_naming(
                        [pattern],
                        args.component_style,
                        args.parameter_style,
                        args.component_style_rgx,
                        args.parameter_style_rgx,
                        args.allow_acronyms,
                    )
                )
            else:
                print(
                    "ℹ️  Skipping naming checks (no Perspective views found)",
                    file=sys.stderr,
                )

        if "scripts" in checks:
            scripts_path = project_path / "ignition" / "script-python"
            if scripts_path.exists():
                report.merge(lint_scripts(scripts_path, args.verbose))
            else:
                print(
                    f"ℹ️  No script-python directory found at {scripts_path}",
                    file=sys.stderr,
                )
    else:
        print("❌ One of --project, --target, or --files is required", file=sys.stderr)
        return 1

    if args.report_format == "json":
        output = {
            "issues": [
                {
                    "severity": issue.severity.value,
                    "code": issue.code,
                    "message": issue.message,
                    "file_path": issue.file_path,
                    "component_path": issue.component_path,
                    "component_type": issue.component_type,
                    "line_number": issue.line_number,
                    "column": issue.column,
                    "suggestion": issue.suggestion,
                }
                for issue in report.issues
            ],
            "summary": report.summary,
        }
        print(json.dumps(output, indent=2))
    else:
        text = format_report_text(report)
        if encoding := getattr(sys.stdout, "encoding", None):
            text = text.encode(encoding, errors="backslashreplace").decode(encoding)
        print(text)

    return 1 if report.has_failures(fail_threshold) else 0


if __name__ == "__main__":
    raise SystemExit(main())
