"""Command line entry point.

    python main.py --repo acme/pricing-service --run-id 4821 --offline
    python main.py --repo owner/repo --run-id 12345 --no-comment
    python main.py --serve --port 8787
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import Settings
from .diagnoser import ConfigurationError, LLMDiagnoser, ReplayDiagnoser
from .model_client import ModelQuotaError
from .github_gateway import GitHubError, GitHubService
from .logging_utils import configure_logging
from .mock_github import FixtureGateway
from .models import TriageReport
from .project import PYTHON_RUNTIME, detect
from .sandbox import SandboxError
from .triage import RepositoryNotAllowed, TriageService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ci-triage-agent",
        description="Diagnose a failed GitHub Actions run and propose a verified fix.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}",
                        help="print the version and exit")
    parser.add_argument("--repo", help="owner/repo of the failing workflow")
    parser.add_argument("--run-id", type=int, help="workflow run id")
    parser.add_argument("--offline", action="store_true",
                        help="replay a recorded run from demo/fixtures instead of calling GitHub")
    parser.add_argument("--fixtures", default=None, help="fixtures directory for offline mode")
    parser.add_argument("--sandbox", choices=["docker", "local"], default=None,
                        help="override SANDBOX_MODE for this run")
    parser.add_argument("--no-comment", action="store_true", help="never post to the pull request")
    parser.add_argument("--no-archive", action="store_true", help="do not write files to reports/")
    parser.add_argument("--test-command", default=None,
                        help="override TEST_COMMAND for this run, e.g. '.venv/bin/python -m pytest -q'")
    parser.add_argument("--install-command", default=None,
                        help="override the detected dependency install, e.g. 'pip install -e .'")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--list-fixtures", action="store_true",
                        help="list recorded runs available in offline mode")
    parser.add_argument("--serve", action="store_true", help="run the webhook service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--log-level", default=None)
    return parser


def _print_summary(report: TriageReport, path: Path | None) -> None:
    context = report.context
    print()
    print(f"repository   {context.repo}")
    print(f"run          {context.run_id}  ({context.workflow_name} on {context.branch})")
    print(f"status       {report.status.value.upper()}")
    print(f"root cause   {report.root_cause.summary}")
    if report.root_cause.file:
        location = report.root_cause.file
        if report.root_cause.line:
            location += f":{report.root_cause.line}"
        print(f"location     {location}")
    print(f"confidence   {report.root_cause.confidence:.0%}")
    if report.patch:
        print(f"patch        {len(report.patch.files_touched)} file(s): "
              f"{', '.join(report.patch.files_touched)}")
    if report.verification:
        if report.verification.install_failed:
            state = "dependencies failed to install"
        else:
            state = "passed" if report.verification.passed else "failed"
        print(f"verification {state} in {report.verification.runner} "
              f"({report.verification.duration_seconds:.1f}s)")
    elif report.baseline is not None and report.baseline.passed:
        print("verification not run: the suite already passes without a patch")
    if report.guard_violations:
        print("guard        patch rejected:")
        for violation in report.guard_violations:
            print(f"             - {violation}")
    print(f"comment      {'posted ' + (report.comment_url or '') if report.comment_posted else 'not posted'}")
    print(f"cost         ${report.estimated_cost_usd:.4f} ({report.total_tokens} tokens, "
          f"{report.duration_seconds:.1f}s)")
    if path:
        print(f"report       {path}")
    print()


def _run_triage(args: argparse.Namespace, settings: Settings) -> int:
    workspace_root: Path | None = None
    if args.offline:
        gateway = FixtureGateway(args.fixtures)
        repos = gateway.repositories()
        repo = args.repo or repos[0]
        runs = gateway.runs_for(repo)
        run_id = args.run_id or (int(next(iter(runs))) if runs else None)
        if run_id is None:
            print(f"error: no recorded runs for {repo}", file=sys.stderr)
            return 2
        workspace_root = gateway.workspace_path(repo)
        recorded = gateway.recorded_run(repo, run_id)
        diagnoser = ReplayDiagnoser(
            gateway.patch_for(repo, run_id),
            target_file=recorded.patch_target,
            note="offline replay: diagnosis taken from demo/fixtures, patch verified for real",
        )
    else:
        if not args.repo or not args.run_id:
            print("error: --repo and --run-id are required (or use --offline)", file=sys.stderr)
            return 2
        if not settings.github_token:
            print("error: GITHUB_TOKEN is not set", file=sys.stderr)
            return 2
        repo, run_id = args.repo, args.run_id
        gateway = GitHubService(settings.github_token, settings.github_api_url)
        diagnoser = LLMDiagnoser(settings)

    mode = args.sandbox or ("local" if args.offline else settings.sandbox_mode)
    settings = settings.model_copy(update={"sandbox_mode": mode})

    if args.test_command:
        settings = settings.model_copy(update={"test_command": args.test_command})
    if args.install_command:
        settings = settings.model_copy(update={"install_command": args.install_command})
    if (
        args.offline
        and mode == "local"
        and not args.test_command
        and workspace_root is not None
        and detect(workspace_root).runtime == PYTHON_RUNTIME
    ):
        # The offline demo runs the suite on this host, inside a temporary copy of the
        # workspace, so a bare ``python`` would resolve to whatever happens to be first
        # on PATH (and that interpreter usually has no pytest). Use the interpreter
        # running this command, and say so rather than doing it silently. A repository
        # that is not Python keeps its detected command, which is not Python-specific.
        settings = settings.model_copy(
            update={"test_command": f"{sys.executable} -m pytest -q"}
        )
        # Notes go to stderr so ``--json`` stays parseable: stdout carries the
        # report and nothing else.
        print(f"note: local sandbox will run: {settings.test_command}", file=sys.stderr)
        print("      (override with --test-command or TEST_COMMAND)", file=sys.stderr)

    service = TriageService(
        settings,
        gateway,
        diagnoser=diagnoser,
        archive=not args.no_archive,
    )

    try:
        report = service.run(repo, run_id, post_comment=False if args.no_comment else None)
    except RepositoryNotAllowed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except SandboxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (GitHubError, FileNotFoundError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ConfigurationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ModelQuotaError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        # ASCII only: a redirected Windows stdout uses cp1252 and would otherwise
        # write bytes that are not valid JSON.
        print(json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=True))
    else:
        slug = report.context.repo.replace("/", "__")
        path = Path(settings.report_dir) / f"{slug}-run-{report.context.run_id}.md"
        _print_summary(report, path if path.is_file() else None)
        if report.notes:
            for note in report.notes:
                print(f"note: {note}")
    return 0


def _list_fixtures(settings: Settings) -> int:
    gateway = FixtureGateway()
    for repo in gateway.repositories():
        print(repo)
        for run_id, raw in gateway.runs_for(repo).items():
            print(f"  {run_id}  {raw.get('title', '')}  ({raw.get('branch', '')})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = Settings()
    if args.log_level:
        settings = settings.model_copy(update={"log_level": args.log_level})
    configure_logging(settings.log_level)

    if args.serve:
        import uvicorn

        from .webhook import create_app

        try:
            app = create_app(settings)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            print("hint: set GITHUB_WEBHOOK_SECRET, or WEBHOOK_SECRET_REQUIRED=false "
                  "for a local experiment", file=sys.stderr)
            return 2
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0

    if args.list_fixtures:
        return _list_fixtures(settings)

    return _run_triage(args, settings)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
