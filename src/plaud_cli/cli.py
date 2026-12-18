"""Plaud CLI – unofficial command-line tool for plaud.ai."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from typing import Any

import click
from rich.console import Console
from rich.table import Table
from rich import box

from plaud_cli import api as plaud_api
from plaud_cli import config as cfg
from plaud_cli import normalizer

console = Console()
err_console = Console(stderr=True, style="red")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_token(token_opt: str | None) -> str:
    if token_opt:
        return token_opt
    token = cfg.get_token()
    # Auto-refresh: v2 tokens expire (browser-captured ~24h, credential-login
    # ~30 days). If stored credentials are available (env vars or config.yaml)
    # and the token is missing/stale, mint a fresh one transparently so
    # unattended syncs keep working.
    email, password = cfg.get_credentials()
    if email and password and plaud_api.token_needs_refresh(token):
        try:
            # Log in via the discovery host (it routes to the account's region);
            # the data-plane api_base may be a stale regional override.
            token = plaud_api.authenticate(email, password)
            cfg.save_token(token)
        except plaud_api.PlaudApiError as exc:
            if not token:
                err_console.print(
                    f"[bold red]Auto-login failed ({exc.category}):[/bold red] {exc}"
                )
                sys.exit(1)
            # Otherwise fall through and try the existing (possibly stale) token.
    if not token:
        err_console.print(
            "[bold red]No token found.[/bold red] "
            "Run [bold]plaud login[/bold] first, or pass --token."
        )
        sys.exit(1)
    return token


def _reauth_with_credentials() -> str:
    """Mint and store a new token from the stored credentials.

    Used by the client when the API answers 401 although the token has not
    reached its exp: Plaud revokes sessions server-side (seen 2026-12-18, a
    token with 22 h left was refused), and the exp check never sees that.
    """
    email, password = cfg.get_credentials()
    if not (email and password):
        raise plaud_api.PlaudApiError("auth", "No stored credentials to re-mint a token.")
    token = plaud_api.authenticate(email, password)
    cfg.save_token(token)
    return token


def _make_client(token: str) -> plaud_api.PlaudClient:
    email, password = cfg.get_credentials()
    reauth = _reauth_with_credentials if email and password else None
    return plaud_api.PlaudClient(token=token, api_base=cfg.get_api_base(), reauth=reauth)


def _fmt_ms(ms: int) -> str:
    if not ms:
        return "—"
    total_sec = ms // 1000
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _fmt_ts(ms: int) -> str:
    if not ms:
        return "—"
    try:
        dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(ms)


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------

@click.group()
@click.version_option("2.3.2", prog_name="plaud")
@click.option(
    "--config", "config_path",
    type=click.Path(dir_okay=False),
    default=None,
    metavar="FILE",
    help="Path to config YAML file. Overrides the default location "
         "(~/.config/plaud-cli/config.yaml).",
)
@click.pass_context
def main(ctx: click.Context, config_path: str | None) -> None:
    """Unofficial Plaud.ai CLI – manage recordings from the command line."""
    ctx.ensure_object(dict)
    if config_path:
        cfg.set_config_path(config_path)


# ---------------------------------------------------------------------------
# login / logout / whoami
# ---------------------------------------------------------------------------

@main.command()
@click.option("--token", default=None,
              help="Bearer token from web.plaud.ai (paste-based login).")
@click.option("--email", default=None,
              help="Account email — enables credential login that can auto-refresh.")
@click.option("--password", default=None,
              help="Account password (omit to be prompted securely).")
@click.option("--save-credentials/--no-save-credentials", default=True,
              help="Store email+password in config.yaml so the token auto-refreshes "
                   "(default: yes). Use --no-save-credentials if you set "
                   "PLAUD_EMAIL / PLAUD_PASSWORD env vars instead.")
def login(token: str | None, email: str | None, password: str | None,
          save_credentials: bool) -> None:
    """Store a token, or log in with email+password to mint one that auto-refreshes.

    With --email/--password the CLI calls the Plaud web login endpoint and (by
    default) saves the credentials so it can re-mint the short-lived token
    automatically before each command. Without them it stores a token you paste.
    """
    if email is not None or password is not None:
        if not email:
            email = click.prompt("Plaud email")
        if not password:
            password = click.prompt("Plaud password", hide_input=True)
        try:
            # Discovery host routes the login to the account's home region.
            new_token = plaud_api.authenticate(email, password)
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]Login failed ({exc.category}):[/bold red] {exc}")
            sys.exit(1)
        location = cfg.save_token(new_token)
        if save_credentials:
            cfg.save_credentials(email, password)
            console.print(
                f"[green]Logged in[/green] and saved credentials for auto-refresh → "
                f"[bold]{location}[/bold]"
            )
            console.print(
                "[dim]Your password is stored in plaintext in that gitignored file. "
                "To avoid that, set PLAUD_EMAIL / PLAUD_PASSWORD env vars and re-run "
                "with --no-save-credentials.[/dim]"
            )
        else:
            console.print(f"[green]Logged in.[/green] Token saved → [bold]{location}[/bold]")
        return

    if not token:
        token = click.prompt(
            "Plaud token (starts with 'bearer eyJ…' or just the JWT)", hide_input=True
        )
    token = token.strip()
    if not token:
        err_console.print("Token cannot be empty.")
        sys.exit(1)
    location = cfg.save_token(token)
    console.print(f"[green]Token saved[/green] → [bold]{location}[/bold]")


@main.command()
def logout() -> None:
    """Remove the stored Plaud API token."""
    cfg.delete_token()
    console.print("[yellow]Token removed.[/yellow]")


@main.command()
@click.option("--token", default=None, hidden=True)
def whoami(token: str | None) -> None:
    """Verify token by fetching the file list (prints count on success)."""
    tok = _require_token(token)
    with _make_client(tok) as client:
        try:
            files = client.list_files()
            console.print(
                f"[green]Token is valid.[/green] "
                f"Account has [bold]{len(files)}[/bold] recording(s)."
            )
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]{exc.category}:[/bold red] {exc}")
            sys.exit(1)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

@main.group()
def config() -> None:
    """Manage CLI configuration."""


@config.command("set-api")
@click.argument("url")
def config_set_api(url: str) -> None:
    """Override the API base URL (default: https://api.plaud.ai)."""
    cfg.set_api_base(url)
    console.print(f"API base set to [bold]{url}[/bold].")


@config.command("show")
def config_show() -> None:
    """Print current configuration and the config file path."""
    token = cfg.get_token()
    api_base = cfg.get_api_base()
    config_path = cfg._config_file()
    console.print(f"[bold]config file:[/bold] {config_path}")
    console.print(f"[bold]api_base:[/bold]    {api_base}")
    if token:
        preview = token[:12] + "…" if len(token) > 12 else token
        console.print(f"[bold]token:[/bold]       {preview} [dim](use 'plaud logout' to remove)[/dim]")
    else:
        console.print("[bold]token:[/bold]       [red]not set[/red] [dim]— edit the config file or run 'plaud login'[/dim]")


@config.command("init")
@click.option("--force", is_flag=True, help="Overwrite existing config file.")
def config_init(force: bool) -> None:
    """Create a starter config.yaml with a token placeholder."""
    import yaml
    config_path = cfg._config_file()
    if config_path.exists() and not force:
        console.print(
            f"Config file already exists: [bold]{config_path}[/bold]\n"
            "Use [bold]--force[/bold] to overwrite."
        )
        return
    starter: dict[str, str] = {
        "api_base": "https://api.plaud.ai",
        "token": "bearer eyJ...",
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        yaml.dump(starter, default_flow_style=False, allow_unicode=True),
        encoding="utf-8",
    )
    console.print(
        f"[green]Created[/green] {config_path}\n"
        "Set your token with [bold]plaud login[/bold] (paste a token) or "
        "[bold]plaud login --email you@example.com[/bold] (credential login). "
        "See the README \"Obtaining your token\" section to capture one from "
        "[bold]web.plaud.ai[/bold]."
    )


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

@main.command("list")
@click.option("--token", default=None, help="Override stored token.")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
@click.option("--no-trash/--trash", "no_trash", default=True, show_default=True,
              help="Hide trashed recordings (default). Use --trash to include them.")
@click.option("--limit", default=0, help="Limit number of results (0 = all).")
def list_files(token: str | None, as_json: bool, no_trash: bool, limit: int) -> None:
    """List all recordings in your Plaud account."""
    tok = _require_token(token)
    with _make_client(tok) as client:
        try:
            files = client.list_files()
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]{exc.category}:[/bold red] {exc}")
            sys.exit(1)

    if no_trash:
        files = [f for f in files if not f.get("is_trash")]

    if limit > 0:
        files = files[:limit]

    if as_json:
        click.echo(json.dumps(files, indent=2, ensure_ascii=False))
        return

    table = Table(box=box.SIMPLE_HEAD, show_lines=False)
    table.add_column("#", style="dim", width=4)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Date", style="green")
    table.add_column("Duration", justify="right")
    table.add_column("Title / File Name")

    for i, rec in enumerate(files, 1):
        rec_id = rec.get("file_id") or rec.get("id") or "?"
        start_ms = rec.get("start_time", 0) or 0
        duration_ms = rec.get("duration", 0) or 0
        title = rec.get("file_name") or rec.get("filename") or rec.get("title") or "—"
        table.add_row(
            str(i),
            rec_id,
            _fmt_ts(start_ms),
            _fmt_ms(duration_ms),
            title,
        )

    console.print(table)
    console.print(f"[dim]{len(files)} recording(s)[/dim]")


# ---------------------------------------------------------------------------
# detail
# ---------------------------------------------------------------------------

@main.command()
@click.argument("file_id")
@click.option("--token", default=None, help="Override stored token.")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
@click.option("--hydrate/--no-hydrate", default=True, show_default=True,
              help="Fetch full transcript/summary "
                   "(POST /file/list, falling back to signed URLs).")
def detail(file_id: str, token: str | None, as_json: bool, hydrate: bool) -> None:
    """Show full detail for a single recording."""
    tok = _require_token(token)
    with _make_client(tok) as client:
        try:
            raw = client.get_file_detail_hydrated(file_id) if hydrate else client.get_file_detail(file_id)
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]{exc.category}:[/bold red] {exc}")
            sys.exit(1)

    if as_json:
        click.echo(json.dumps(raw, indent=2, ensure_ascii=False))
        return

    norm = normalizer.normalize(raw)
    _print_detail(norm)


def _print_detail(norm: dict[str, Any]) -> None:
    console.rule(f"[bold]{norm['title'] or norm['file_id']}[/bold]")
    console.print(f"[bold]ID:[/bold]       {norm['id']}")
    console.print(f"[bold]File ID:[/bold]  {norm['file_id']}")
    console.print(f"[bold]Date:[/bold]     {_fmt_ts(norm['start_time_ms'])}")
    console.print(f"[bold]Duration:[/bold] {_fmt_ms(norm['duration_ms'])}")

    if norm["summary"]:
        console.rule("[dim]Summary[/dim]")
        console.print(norm["summary"])

    if norm["highlights"]:
        console.rule("[dim]Highlights[/dim]")
        for h in norm["highlights"]:
            console.print(f"  • {h}")

    if norm["transcript"]:
        console.rule("[dim]Transcript[/dim]")
        console.print(norm["transcript"])

    console.rule()


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

EXPORT_FORMATS = ["markdown", "json", "txt"]
CONTENT_TYPES = ["transcript", "summary", "highlights", "recording"]
ALL_TEXT_TYPES = {"transcript", "summary", "highlights"}
FORMATTED_TYPES = {"summary", "highlights", "transcript"}


@main.command()
@click.argument("file_id")
@click.option("--token", default=None, help="Override stored token.")
@click.option("--format", "fmt", type=click.Choice(EXPORT_FORMATS), default="markdown",
              show_default=True,
              help="Output format for the included text content "
                   "(summary, highlights, and transcript).")
@click.option("--output", "-o", type=click.Path(), default=None,
              help="Output file path (base name). All selected text content is "
                   "written to this one file; an included recording is saved alongside.")
@click.option("--hydrate/--no-hydrate", default=True, show_default=True)
@click.option(
    "--include", "include_types", multiple=True,
    type=click.Choice(CONTENT_TYPES, case_sensitive=False),
    help="Content to include. Repeat to select multiple "
         "(e.g. --include transcript --include summary). "
         "Defaults to all text types (transcript, summary, highlights).",
)
def export(file_id: str, token: str | None, fmt: str, output: str | None,
          hydrate: bool, include_types: tuple[str, ...]) -> None:
    """Export a recording to Markdown, JSON, or plain text.

    \b
    The --format option applies to all included text content (summary,
    highlights, and transcript), which is rendered into a single file.
    An included recording is downloaded as a separate audio file using
    the same base name.
    """
    includes = set(include_types) if include_types else ALL_TEXT_TYPES
    tok = _require_token(token)
    with _make_client(tok) as client:
        try:
            raw = client.get_file_detail_hydrated(file_id) if hydrate else client.get_file_detail(file_id)
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]{exc.category}:[/bold red] {exc}")
            sys.exit(1)

        norm = normalizer.normalize(raw)

        if "recording" in includes:
            try:
                audio_bytes, audio_ext = client.download_recording(raw)
            except plaud_api.PlaudApiError as exc:
                err_console.print(f"[yellow]Recording download failed:[/yellow] {exc}")
                audio_bytes, audio_ext = None, None
        else:
            audio_bytes, audio_ext = None, None

    base = pathlib.Path(output).stem if output else (norm["title"] or file_id)
    base_dir = pathlib.Path(output).parent if output else pathlib.Path(".")

    formatted_includes = includes & FORMATTED_TYPES

    if formatted_includes:
        ext_map = {"markdown": "md", "json": "json", "txt": "txt"}
        ext = ext_map[fmt]
        if fmt == "json":
            rendered = json.dumps(_filter_norm(norm, formatted_includes), indent=2, ensure_ascii=False)
        elif fmt == "txt":
            rendered = _render_txt(norm, formatted_includes)
        else:
            rendered = _render_markdown(norm, formatted_includes)

        if output:
            out_path = base_dir / f"{base}.{ext}"
            out_path.write_text(rendered, encoding="utf-8")
            console.print(f"[green]Exported to[/green] {out_path}")
        else:
            click.echo(rendered)

    if audio_bytes is not None:
        audio_out = base_dir / f"{base}.{audio_ext}"
        audio_out.write_bytes(audio_bytes)
        console.print(f"[green]Recording saved to[/green] {audio_out}")


def _filter_norm(norm: dict[str, Any], includes: set[str]) -> dict[str, Any]:
    filtered = dict(norm)
    if "summary" not in includes:
        filtered["summary"] = ""
    if "highlights" not in includes:
        filtered["highlights"] = []
    if "transcript" not in includes:
        filtered["transcript"] = ""
    return filtered


def _render_markdown(norm: dict[str, Any], includes: set[str] | None = None) -> str:
    if includes is None:
        includes = FORMATTED_TYPES
    lines: list[str] = []
    title = norm["title"] or norm["file_id"]
    lines.append(f"---")
    lines.append(f"file_id: {norm['file_id']}")
    lines.append(f"date: {_fmt_ts(norm['start_time_ms'])}")
    lines.append(f"duration: {_fmt_ms(norm['duration_ms'])}")
    lines.append(f"---")
    lines.append("")
    lines.append(f"# {title}")
    lines.append("")

    if "summary" in includes and norm["summary"]:
        lines.append("## Summary")
        lines.append("")
        lines.append(norm["summary"])
        lines.append("")

    if "highlights" in includes and norm["highlights"]:
        lines.append("## Highlights")
        lines.append("")
        for h in norm["highlights"]:
            lines.append(f"- {h}")
        lines.append("")

    if "transcript" in includes and norm["transcript"]:
        lines.append("## Transcript")
        lines.append("")
        lines.append(norm["transcript"])
        lines.append("")

    return "\n".join(lines)


def _render_txt(norm: dict[str, Any], includes: set[str] | None = None) -> str:
    if includes is None:
        includes = FORMATTED_TYPES
    title = norm["title"] or norm["file_id"]
    lines: list[str] = [
        title,
        "=" * len(title),
        f"Date:     {_fmt_ts(norm['start_time_ms'])}",
        f"Duration: {_fmt_ms(norm['duration_ms'])}",
        "",
    ]
    if "summary" in includes and norm["summary"]:
        lines += ["SUMMARY", "-------", norm["summary"], ""]
    if "highlights" in includes and norm["highlights"]:
        lines += ["HIGHLIGHTS", "----------"]
        for h in norm["highlights"]:
            lines.append(f"  * {h}")
        lines.append("")
    if "transcript" in includes and norm["transcript"]:
        lines += ["TRANSCRIPT", "----------", norm["transcript"], ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# sync  (bulk export / folder synchronisation)
# ---------------------------------------------------------------------------

REGISTRY_FILENAME = ".plaud_registry.json"


def _load_registry(dest: pathlib.Path) -> dict[str, Any]:
    """Load the download registry from dest/.plaud_registry.json.

    A corrupt registry is NOT silently reset: that would re-download every
    recording and, for any recording whose title changed since first download,
    write it under a new filename — duplicating it downstream. Instead the
    corrupt file is preserved and the run aborts loudly.
    """
    path = dest / REGISTRY_FILENAME
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            # Do NOT move the corrupt file out of the way: that would let the
            # next unattended run start from an empty registry and silently
            # re-download everything (duplicating any re-titled recording). Keep
            # it in place so every run fails loudly until a human intervenes,
            # and drop a copy for inspection.
            stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = path.with_name(path.name + f".corrupt-{stamp}")
            try:
                backup.write_bytes(path.read_bytes())
            except OSError:
                backup = path
            raise click.ClickException(
                f"registry {path} is corrupt ({exc}); copy saved as {backup}. "
                "Fix or restore it before syncing. To force a full re-download, "
                "delete it deliberately (WARNING: re-titled recordings will "
                "re-download under new names and may duplicate downstream)."
            )
    return {}


def _save_registry(dest: pathlib.Path, registry: dict[str, Any]) -> None:
    """Persist the download registry atomically (temp file + rename)."""
    path = dest / REGISTRY_FILENAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(registry, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _make_filename(norm: dict[str, Any], ext: str) -> str:
    title = norm["title"] or norm["file_id"]
    # Replace filesystem-illegal chars AND control chars (tab/newline/CR would
    # corrupt downstream TSV state and are legal-but-hostile in filenames).
    # Truncation can leave a trailing space/dot, which Windows rejects — strip
    # after cutting.
    safe_title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title)[:80].strip().rstrip(" .")
    if not safe_title:
        safe_title = norm["file_id"]
    date_str = ""
    if norm["start_time_ms"]:
        try:
            # Local date, not UTC: a 00:30 CEST recording belongs to that day.
            dt = datetime.fromtimestamp(norm["start_time_ms"] / 1000, tz=timezone.utc).astimezone()
            date_str = dt.strftime("%Y-%m-%d_")
        except Exception:
            pass
    return f"{date_str}{safe_title}.{ext}"


def _render_content(norm: dict[str, Any], fmt: str, includes: set[str] | None = None) -> str:
    if includes is None:
        includes = FORMATTED_TYPES
    if fmt == "json":
        return json.dumps(_filter_norm(norm, includes), indent=2, ensure_ascii=False)
    if fmt == "txt":
        return _render_txt(norm, includes)
    return _render_markdown(norm, includes)


@main.command()
@click.argument("output_dir", type=click.Path())
@click.option("--token", default=None, help="Override stored token.")
@click.option(
    "--mode",
    type=click.Choice(["one-way", "two-way"]),
    default="one-way",
    show_default=True,
    help=(
        "Sync mode. "
        "one-way: download missing/updated recordings from remote to local. "
        "two-way: same as one-way, plus warn about local files whose recording "
        "has been deleted from the remote."
    ),
)
@click.option("--format", "fmt", type=click.Choice(EXPORT_FORMATS), default="markdown",
              show_default=True,
              help="Output format for the included text content "
                   "(summary, highlights, and transcript).")
@click.option("--no-trash/--trash", "no_trash", default=True, show_default=True,
              help="Skip trashed recordings (default). Use --trash to include them.")
@click.option("--hydrate/--no-hydrate", default=True, show_default=True,
              help="Fetch full transcript/summary "
                   "(POST /file/list, falling back to signed URLs).")
@click.option(
    "--since", default=None, metavar="DATE",
    help="Only sync recordings newer than this ISO-8601 date (e.g. 2024-01-01).",
)
@click.option(
    "--registry/--no-registry",
    default=False,
    show_default=True,
    help=(
        "Maintain a " + REGISTRY_FILENAME + " file in the output directory. "
        "Tracks which file_ids have been downloaded so that moved or renamed "
        "local files are not downloaded again."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print what would be downloaded/warned about without writing any files.",
)
@click.option(
    "--only-ready",
    is_flag=True,
    default=False,
    help="Skip recordings until every requested --include text type is ready "
         "(e.g. both summary and transcript). Useful to avoid downloading "
         "incomplete results.",
)
@click.option(
    "--ready-timeout-days", type=int, default=0, show_default=True,
    help="With --only-ready: once a recording is older than N days, sync it "
         "anyway with whatever content is available (0 = wait forever). "
         "Prevents recordings whose AI summary never materialises from being "
         "withheld indefinitely.",
)
@click.option(
    "--ready-requires", "ready_requires", multiple=True,
    type=click.Choice(sorted(ALL_TEXT_TYPES), case_sensitive=False),
    help="With --only-ready, only these text types must be present for a "
         "recording to count as ready (default: every included text type). "
         "Other included types are still exported when available but never "
         "block the download, e.g. --ready-requires transcript syncs as soon "
         "as the transcript is ready and adds a summary later if one appears.",
)
@click.option(
    "--include", "include_types", multiple=True,
    type=click.Choice(CONTENT_TYPES, case_sensitive=False),
    help="Content to include. Repeat to select multiple "
         "(e.g. --include transcript --include recording). "
         "Defaults to all text types (transcript, summary, highlights).",
)
def sync(
    output_dir: str,
    token: str | None,
    mode: str,
    fmt: str,
    no_trash: bool,
    hydrate: bool,
    since: str | None,
    registry: bool,
    dry_run: bool,
    only_ready: bool,
    ready_timeout_days: int,
    ready_requires: tuple[str, ...],
    include_types: tuple[str, ...],
) -> None:
    """Synchronise a local folder with your Plaud recordings.

    \b
    Modes
    -----
    one-way   Download recordings that are not yet present locally.
              A file is considered present if its file_id appears in the
              registry (--registry) OR if a file with the expected name
              already exists in the output directory.
    two-way   Same as one-way, but also reports local files (tracked in
              the registry) whose recording has since been deleted from
              the remote.  No local files are deleted automatically.

    \b
    Registry
    --------
    When --registry is enabled a hidden JSON file (.plaud_registry.json)
    is kept inside the output directory.  It maps each downloaded file_id
    to the filename and download timestamp so that renamed or moved files
    are not downloaded again.
    """
    includes = set(include_types) if include_types else ALL_TEXT_TYPES
    formatted_includes = includes & FORMATTED_TYPES
    want_recording = "recording" in includes
    # Text types that must be present for --only-ready to release a recording.
    # Default: every requested text type (strict). A subset (e.g. transcript)
    # releases a recording as soon as those are ready; other included types are
    # still exported when available but never block the download.
    requested_text = formatted_includes or FORMATTED_TYPES
    ready_required = ({t.lower() for t in ready_requires} & requested_text) or requested_text
    tok = _require_token(token)
    dest = pathlib.Path(output_dir)

    if not dry_run:
        dest.mkdir(parents=True, exist_ok=True)

    since_ms: int | None = None
    if since:
        try:
            from dateutil.parser import parse as parse_date
            since_ms = int(parse_date(since).timestamp() * 1000)
        except Exception:
            err_console.print(f"[red]Invalid --since date:[/red] {since}")
            sys.exit(1)

    with _make_client(tok) as client:
        try:
            all_files = client.list_files()
        except plaud_api.PlaudApiError as exc:
            err_console.print(f"[bold red]{exc.category}:[/bold red] {exc}")
            sys.exit(1)

        if no_trash:
            all_files = [f for f in all_files if not f.get("is_trash")]

        if since_ms is not None:
            all_files = [f for f in all_files if (f.get("start_time") or 0) > since_ms]

        remote_ids: set[str] = {
            rec.get("file_id") or rec.get("id", "")
            for rec in all_files
        } - {""}

        ext_map = {"markdown": "md", "json": "json", "txt": "txt"}
        ext = ext_map[fmt]

        reg: dict[str, Any] = _load_registry(dest) if registry and dest.exists() else {}

        # ── two-way: detect local orphans ────────────────────────────────
        if mode == "two-way" and registry:
            orphans = [
                (fid, entry)
                for fid, entry in reg.items()
                if fid not in remote_ids
            ]
            if orphans:
                console.print(
                    f"[yellow][two-way][/yellow] "
                    f"{len(orphans)} local file(s) no longer exist on remote:"
                )
                for fid, entry in orphans:
                    console.print(
                        f"  [yellow]![/yellow] {entry.get('filename', fid)} "
                        f"[dim](file_id: {fid})[/dim]"
                    )
            else:
                console.print("[dim][two-way] No orphaned local files found.[/dim]")

        # ── determine which files to download ────────────────────────────
        to_download = []
        for rec in all_files:
            fid = rec.get("file_id") or rec.get("id")
            if not fid:
                continue
            if registry and fid in reg:
                entry = reg[fid]
                # Entries recorded as incomplete (a requested section was not
                # ready at download time) are retried so the file heals once
                # the missing content becomes available. Legacy entries
                # (no 'complete' key) are treated as complete.
                if not isinstance(entry, dict) or entry.get("complete", True):
                    continue  # already downloaded (regardless of current filename)
            # Fall back to name-based check when registry is disabled
            # We need the normalised name, so do a quick name estimation
            # from the list record (no detail fetch needed for the check).
            if not registry:
                start_ms = rec.get("start_time", 0) or 0
                title_raw = (
                    rec.get("file_name") or rec.get("filename") or
                    rec.get("title") or fid
                )
                safe = re.sub(r'[\\/:*?"<>|]', "_", title_raw)[:80]
                date_str = ""
                if start_ms:
                    try:
                        dt = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc)
                        date_str = dt.strftime("%Y-%m-%d_")
                    except Exception:
                        pass
                candidate = dest / f"{date_str}{safe}.{ext}"
                if candidate.exists():
                    continue
            to_download.append(rec)

        console.print(
            f"Syncing [bold]{len(to_download)}[/bold] / {len(all_files)} "
            f"recording(s) → {dest}/ "
            f"[dim](mode={mode}, format={fmt}{'  dry-run' if dry_run else ''})[/dim]"
        )

        if dry_run and to_download:
            console.print("[dim]Files that would be downloaded:[/dim]")

        ok = 0
        skipped = 0
        failed = 0
        now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ms = datetime.now(tz=timezone.utc).timestamp() * 1000

        # filename -> fid map to detect same-name collisions (same day + same
        # or truncation-equal title) that would silently overwrite each other.
        taken: dict[str, str] = {}
        for f_, e_ in reg.items():
            if isinstance(e_, dict) and e_.get("filename"):
                taken[e_["filename"]] = f_

        for rec in to_download:
            fid = rec.get("file_id") or rec.get("id")
            try:
                raw = (
                    client.get_file_detail_hydrated(fid)
                    if hydrate else client.get_file_detail(fid)
                )
                norm = normalizer.normalize(raw)

                present = {t for t in requested_text if norm.get(t)}
                aged_out = bool(
                    ready_timeout_days and norm["start_time_ms"]
                    and (now_ms - norm["start_time_ms"]) / 86_400_000 >= ready_timeout_days
                )
                if only_ready and not (present >= ready_required):
                    # A type needed to call the recording ready is still
                    # missing; release it early only once it has aged out (and
                    # there is something to write).
                    if not (aged_out and present):
                        missing = ", ".join(sorted(ready_required - present))
                        console.print(
                            f"  [yellow]–[/yellow] {fid}: skipped (not ready: {missing} missing)"
                        )
                        skipped += 1
                        continue
                    console.print(
                        f"  [yellow]![/yellow] {fid}: older than {ready_timeout_days}d — "
                        f"syncing without: {', '.join(sorted(ready_required - present))}"
                    )

                # Keep the filename stable across re-downloads of the same
                # recording (title may have changed on the Plaud side; a new
                # name would duplicate the note downstream).
                prior = reg.get(fid) if registry else None
                if isinstance(prior, dict) and prior.get("filename"):
                    filename = prior["filename"]
                else:
                    filename = _make_filename(norm, ext)
                    if registry and taken.get(filename, fid) != fid:
                        stem, dot, fext = filename.rpartition(".")
                        suffix = f" [{fid[:8]}]"
                        filename = f"{stem}{suffix}.{fext}" if dot else f"{filename}{suffix}"
                        console.print(
                            f"  [yellow]![/yellow] {fid}: filename collision — using {filename}"
                        )
                taken[filename] = fid

                if dry_run:
                    console.print(f"  [dim]→[/dim] {filename}")
                    ok += 1
                    continue

                if formatted_includes:
                    content = _render_content(norm, fmt, formatted_includes)
                    out_path = dest / filename
                    out_path.write_text(content, encoding="utf-8")
                    console.print(f"  [green]✓[/green] {filename}")

                if want_recording:
                    try:
                        audio_bytes, audio_ext = client.download_recording(raw)
                        audio_filename = _make_filename(norm, audio_ext)
                        audio_path = dest / audio_filename
                        audio_path.write_bytes(audio_bytes)
                        console.print(f"  [green]✓[/green] {audio_filename} [dim](recording)[/dim]")
                    except plaud_api.PlaudApiError as exc:
                        console.print(f"  [yellow]⚠[/yellow] {fid}: recording download failed: {exc}")

                if registry:
                    reg[fid] = {
                        "filename": filename,
                        "downloaded_at": now_iso,
                        "sections": sorted(present),
                        # Complete when everything wanted is present, or when the
                        # recording has aged out with its required types in hand
                        # (so a never-generated summary stops forcing endless
                        # re-downloads of a transcript-only recording).
                        "complete": bool(
                            present >= requested_text
                            or (aged_out and present >= ready_required)
                        ),
                    }
                    # Save after every file: a crash mid-run must not forget
                    # what was already written to disk (a forgotten entry
                    # re-downloads later — under a new name if re-titled).
                    _save_registry(dest, reg)

                ok += 1
            except plaud_api.PlaudApiError as exc:
                console.print(f"  [red]✗[/red] {fid}: {exc}")
                failed += 1

        if registry and not dry_run:
            _save_registry(dest, reg)

    summary_parts = [f"{ok} downloaded"]
    if skipped:
        summary_parts.append(f"[yellow]{skipped} skipped (AI content not ready)[/yellow]")
    if failed:
        summary_parts.append(f"[red]{failed} failed[/red]")
    if dry_run:
        summary_parts.append("[yellow]dry-run – nothing written[/yellow]")
    console.print(f"\n[bold]Done.[/bold] {', '.join(summary_parts)}")

    if failed and not dry_run:
        # Distinguish partial failure (exit 2) from hard failure (exit 1) so
        # wrappers can alert without aborting their upload phase.
        sys.exit(2)
