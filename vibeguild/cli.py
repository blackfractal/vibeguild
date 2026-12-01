"""Human setup and agent-neutral JSON client. No model SDK or account required."""
from __future__ import annotations
import argparse
import json
import os
import shutil
import socket
import sys
import threading
import time
import uuid
import http.client
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .core import Project, Problem, atomic, uid
from .server import home, make_server
from .monitor import tripwire
from .templates import read_snapshot, save_snapshot, snapshot_path, validate_binding


def request(endpoint, route, body, credential=None, timeout=55, deadline=None):
    """POST JSON. Failures carry kind transport/server/client/malformed; deadline (time.monotonic) bounds total wall time."""
    remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    url = urlsplit(endpoint["url"])
    raw = json.dumps(body).encode()
    status, payload, expired, timer, sock = None, b"", threading.Event(), None, None
    try:
        if remaining <= 0:
            raise TimeoutError("request deadline reached")
        # The socket timeout bounds each blocking operation; the timer bounds the whole exchange, including
        # header and chunk-framing reads that a slow sender could otherwise stretch byte by byte.
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=remaining)
        try:
            conn.connect()
            sock = conn.sock
            def interrupt():
                expired.set()
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            timer = threading.Timer(max(0, (deadline - time.monotonic()) if deadline is not None else timeout), interrupt)
            timer.daemon = True
            timer.start()
            conn.request("POST", url.path.rstrip("/") + route, raw, {"Content-Type": "application/json", "Authorization": "Bearer " + (credential or endpoint["credential"])})
            response = conn.getresponse()
            try:
                status = response.status
                payload = response.read()
            finally:
                response.close()
            if expired.is_set():
                raise TimeoutError("request deadline reached")
        finally:
            if timer is not None:
                timer.cancel()
                timer.join()
            conn.close()
            if sock is not None:
                sock.close()
    except (OSError, http.client.HTTPException) as exc:
        if status is not None and 400 <= status < 500:
            raise Problem(f"HTTP {status}; the error body could not be read", status, "client")
        reason = "request deadline reached" if expired.is_set() else str(exc) or type(exc).__name__
        raise Problem("Coordinator unavailable. Start 'vibeguild serve'; do not repeatedly post presence questions. " + reason, 503, "transport")
    try:
        result = json.loads(payload)
    except ValueError:
        result = None
    if status >= 400:
        message = result.get("error", f"HTTP {status}") if isinstance(result, dict) else f"HTTP {status} without a JSON error body"
        raise Problem(message, status, "server" if status >= 500 else "client")
    if result is None:
        raise Problem("Malformed coordinator response (not JSON)", 502, "malformed")
    return result


def pending_arg(args):
    """--pending values replace the list, --clear-pending empties it, and neither keeps it (None)."""
    if args.clear_pending and args.pending:
        raise Problem("Choose --pending or --clear-pending, not both")
    return [] if args.clear_pending else args.pending


def require_capability(endpoint, name):
    """Fail before any mutating call when the running coordinator predates a feature (old routes ignore unknown fields)."""
    try:
        with urllib.request.urlopen(endpoint["url"] + "/api/health", timeout=5) as response:
            health = json.load(response)
    except (OSError, ValueError) as exc:
        raise Problem("Coordinator unavailable: " + str(exc), 503, "transport")
    if name not in (health.get("capabilities") or []):
        raise Problem(f"The running coordinator does not support '{name}'; it needs updating (restart it from the updated checkout).", 409)


def public_templates(template_id=None):
    endpoint = json.loads((home() / "endpoint-public.json").read_text("utf-8"))
    suffix = "?" + urlencode({"id": template_id}) if template_id is not None else ""
    try:
        with urllib.request.urlopen(endpoint["url"] + "/api/templates" + suffix, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        with exc:
            detail = json.load(exc)
        raise Problem(detail.get("error", str(exc)), exc.code) from exc
    except urllib.error.URLError as exc:
        raise Problem("Coordinator unavailable: " + str(exc.reason)) from exc


def template_operation(args, endpoint, pid, credential):
    if not credential:
        raise Problem("Template snapshot operations require --project, --agent and --session")
    info = request(endpoint, "/api/template-identity", {"project": pid}, credential)
    if info["agent_id"] != args.agent:
        raise Problem("Template identity does not match this session")
    if info["paused"]:
        raise Problem("Paused: defer template loading/saving; checkpoint and watch controls", 409)
    ref = validate_binding(info["template_ref"])
    if args.snapshot:
        body = read_snapshot(info["memory_folder"], ref)
        return {"template_ref": ref, "body": body, "snapshot": str(snapshot_path(info["memory_folder"]))}
    if not args.save or args.show != ref["id"]:
        raise Problem("--save requires --show with this identity's bound template id")
    content = public_templates(args.show)
    if content["id"] != ref["id"] or content["sha256"] != ref["sha256"]:
        raise Problem("Coordinator template version differs from this identity's binding")
    path = save_snapshot(info["memory_folder"], ref, content["body"])
    return {"template_ref": ref, "snapshot": path, "body": content["body"]}


def parser():
    p = argparse.ArgumentParser(prog="vibeguild", description="Local conversations for independent agents")
    p.add_argument("--home", help="Local endpoint/credential directory; defaults to ~/.vibeguild")
    sub = p.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Start the loopback app; open the printed URL")
    serve.add_argument("--port", type=int, default=4310)
    serve.add_argument("--project")
    serve.add_argument("--browser", action="store_true", help="Open the local UI in your default browser")
    init = sub.add_parser("init", help="Create an empty, paused coordination project")
    init.add_argument("path")
    init.add_argument("--name", required=True)
    init.add_argument("--goal", required=True)
    init.add_argument("--workspace", required=True)
    init.add_argument("--human", default="Human")
    init.add_argument("--context-file")
    init.add_argument("--reference", default="")
    install = sub.add_parser("install-skill", help="Copy the portable skill to a chosen skills directory")
    install.add_argument("--dest", required=True, help="Parent skills directory, e.g. .agents/skills or .claude/skills")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--project")
    sub.add_parser("ping", help="Check coordinator health without reading a credential")
    sub.add_parser("stop", help="Human owner: stop the coordinator for this --home (closes its projects)")
    recover = sub.add_parser("recover", help="Read the project/agent recovery file, even when the coordinator is offline")
    recover.add_argument("--project", required=True, help="Coordination folder or workspace containing .vibeguild")
    recover.add_argument("--agent", help="Your immutable agent UUID; omit to read the identity index")
    templates = sub.add_parser("templates", help="List built-ins or explicitly read one selected template")
    selection = templates.add_mutually_exclusive_group()
    selection.add_argument("--show", help="Canonical selected template id")
    selection.add_argument("--snapshot", action="store_true", help="Verify/read only this identity's saved copy")
    templates.add_argument("--save", action="store_true", help="Save matching --show content to own memory/template.md")
    templates.add_argument("--project")
    templates.add_argument("--agent")
    templates.add_argument("--session")
    for name in ("open", "join", "resume", "inbox", "watch", "tripwire", "fetch", "inspect", "call"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--project", required=True, help="Coordination folder or project UUID")
        if name not in ("open", "join", "resume"):
            cmd.add_argument("--agent", help="Agent UUID; required except human administrative calls")
            cmd.add_argument("--session", help="Session UUID returned by join/resume; fences old terminals")
        if name == "join":
            cmd.add_argument("--handle", required=True)
            cmd.add_argument("--role", default="contributor")
            cmd.add_argument("--provider", default="other")
            cmd.add_argument("--template", help="Explicit opt-in built-in template slug")
        if name == "resume":
            cmd.add_argument("--agent", required=True)
            cmd.add_argument("--takeover", action="store_true")
        if name == "inbox":
            cmd.add_argument("--bootstrap", action="store_true")
            cmd.add_argument("--max-bytes", type=int)
            cmd.add_argument("--ack", help="Acknowledge this consumed batch, then deliver the next, in one call")
            cmd.add_argument("--pending", action="append", help="Unfinished request ID (repeat); requires --ack; omitted keeps the list")
            cmd.add_argument("--clear-pending", action="store_true", help="Clear the unfinished-request list with --ack")
            cmd.add_argument("--redeliver", action="store_true", help="Serve the current unacknowledged batch again")
            cmd.add_argument("--request-id", help="Reuse this ID when retrying the same inbox call")
        if name == "watch":
            cmd.add_argument("--after", type=int, required=True)
            cmd.add_argument("--timeout", type=float, default=30)
        if name == "tripwire":
            cmd.add_argument("--after", type=int, required=True, help="Last drained inbox through sequence")
            cmd.add_argument("--max-seconds", type=float, default=300, help="Bound this wait (default 300)")
            cmd.add_argument("--deliver", action="store_true", help="On a change, return the next batch's content (not acknowledged)")
            cmd.add_argument("--ack", help="First acknowledge this consumed batch (anything already waiting returns at once)")
            cmd.add_argument("--pending", action="append", help="Unfinished request ID (repeat); requires --ack; omitted keeps the list")
            cmd.add_argument("--clear-pending", action="store_true", help="Clear the unfinished-request list with --ack")
        if name == "fetch":
            cmd.add_argument("--message", required=True)
            cmd.add_argument("--start", type=int, default=0)
            cmd.add_argument("--length", type=int, default=3000)
        if name == "inspect":
            cmd.add_argument("kind", choices=["agents", "rooms", "tasks", "votes", "decisions", "messages"])
            cmd.add_argument("--key")
            cmd.add_argument("--start", type=int, default=0)
            cmd.add_argument("--limit", type=int, default=10)
            cmd.add_argument("--query", default="")
        if name == "call":
            cmd.add_argument("action")
            cmd.add_argument("--json", default="{}", help="JSON object; --data-file avoids shell quoting")
            cmd.add_argument("--data-file")
            cmd.add_argument("--body-file", help="Read a message/checkpoint/decision body from this UTF-8 file")
            cmd.add_argument("--request-id", help="Reuse this ID when retrying a mutation")
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    if args.home:
        os.environ["VIBEGUILD_HOME"] = str(Path(args.home).resolve())
    try:
        if args.command == "serve":
            server = make_server(args.port)
            if args.project:
                server.app.open(args.project)
            print(f"Vibeguild is ready: http://127.0.0.1:{server.server_address[1]}\nKeep this process running. Ctrl+C stops the coordinator, not your agent terminals.", flush=True)
            if args.browser:
                import webbrowser
                webbrowser.open(f"http://127.0.0.1:{server.server_address[1]}")
            try:
                server.serve_forever(poll_interval=.5)
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
                server.app.close()
            print("Vibeguild coordinator stopped.", flush=True)
            return
        if args.command == "stop":
            try:
                endpoint = json.loads((home() / "endpoint.json").read_text("utf-8"))
            except (OSError, ValueError) as exc:
                raise Problem("No coordinator endpoint for this --home: " + str(exc))
            try:
                request(endpoint, "/api/shutdown", {}, timeout=10)
            except Problem as exc:
                if exc.kind != "transport":
                    raise
                print(json.dumps({"stopped": True, "was_running": False, "home": str(home())}, indent=2))
                return
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(endpoint["url"] + "/api/health", timeout=1):
                        pass
                except OSError:
                    print(json.dumps({"stopped": True, "was_running": True, "home": str(home())}, indent=2))
                    return
                time.sleep(.2)
            raise Problem("Shutdown was requested but the coordinator still answers after 10 seconds")
        if args.command == "ping":
            try:
                public_endpoint = json.loads((home() / "endpoint-public.json").read_text("utf-8"))
                with urllib.request.urlopen(public_endpoint["url"] + "/api/health", timeout=3) as response:
                    health = json.load(response)
            except (OSError, ValueError, KeyError, urllib.error.URLError) as exc:
                raise Problem("Coordinator unavailable. Start 'vibeguild serve' with this --home. " + str(exc))
            if health.get("ok") is not True or health.get("service") != "vibeguild":
                raise Problem("Unexpected response from coordinator health endpoint")
            result = {"connected": True, "endpoint": public_endpoint["url"], "service": health["service"], "version": health["version"]}
        elif args.command == "templates" and not (args.save or args.snapshot):
            result = public_templates(args.show)
        elif args.command == "init":
            context = Path(args.context_file).read_text("utf-8") if args.context_file else ""
            p = Project.create(args.path, args.name, args.goal, args.workspace, args.human, args.reference, context)
            result = {"project_id": p.id, "path": str(p.path), "config": str(p.path / "vibeguild.json"), "paused": True}
            p.close()
        elif args.command == "recover":
            root = Path(args.project).expanduser().resolve()
            if not (root / "vibeguild.json").is_file() and (root / ".vibeguild" / "vibeguild.json").is_file():
                root = root / ".vibeguild"
            config = json.loads((root / "vibeguild.json").read_text("utf-8"))
            folder = root
            if args.agent:
                uuid.UUID(args.agent)
                if not any(a["id"] == args.agent for a in config["agents"]):
                    raise Problem("This agent UUID is not in the project's roster")
                folder = root / "vibeguild_files" / "agents" / args.agent
            path = folder / "RECOVERY.generated.md"
            if not path.is_file():
                path = folder / "RECOVERY.md"
            if not path.is_file():
                raise Problem("Recovery file not generated yet. Open this project with the updated coordinator first.")
            print(path.read_text("utf-8"))
            return
        elif args.command == "install-skill":
            target = Path(args.dest).expanduser().resolve() / "vibeguild"
            if target.exists():
                raise Problem("Skill already exists at destination; inspect it before replacing")
            shutil.copytree(Path(__file__).parent / "skills" / "vibeguild", target)
            # The standalone launcher resolves the installed app without depending on host CWD.
            atomic(target / "scripts" / "app.json", {"python": sys.executable, "app_root": str(Path(__file__).parent.parent)})
            result = {"installed": str(target)}
        else:
            if args.command == "templates":
                if not (args.project and args.agent and args.session):
                    raise Problem("Template snapshot operations require --project, --agent and --session")
                if args.save and (args.snapshot or not args.show):
                    raise Problem("--save requires --show, and cannot be combined with --snapshot")
            try:
                endpoint = json.loads((home() / "endpoint.json").read_text("utf-8"))
            except (OSError, ValueError):
                raise Problem("Start 'python -m vibeguild serve' first (or use the same --home as the server)")
            project_arg = getattr(args, "project", None)
            if args.command == "doctor" and not project_arg:
                result = {"endpoint": endpoint["url"], "python": sys.executable, "version": "0.1.0", "credential_directory": str(home()), "note": "Use --project to verify the connection and project."}
            else:
                if not project_arg:
                    raise Problem("A project is required")
                agent_id = getattr(args, "agent", None)
                if Path(project_arg).is_dir():
                    if agent_id and args.command != "resume":
                        root = Path(project_arg).resolve()
                        if not (root / "vibeguild.json").is_file():
                            root = root / ".vibeguild"
                        try:
                            pid = str(uuid.UUID(json.loads((root / "vibeguild.json").read_text("utf-8-sig"))["project"]["id"]))
                        except (OSError, ValueError, KeyError, TypeError):
                            raise Problem("Cannot resolve project UUID from this folder. Use --project <project UUID> from join/bootstrap; agents cannot open projects through the human UI session.")
                    else:
                        pid = request(endpoint, "/api/open", {"path": str(Path(project_arg).resolve())})["project"]
                else:
                    pid = project_arg
                credential = None
                if agent_id and args.command != "resume":
                    if not getattr(args, "session", None):
                        raise Problem("Include --session with the session_id returned by join/resume")
                    try:
                        session = json.loads((home() / "sessions" / f"{pid}_{args.session}.json").read_text("utf-8"))
                    except (OSError, ValueError):
                        raise Problem("No local session credential. Resume this identity first.")
                    if session["agent_id"] != agent_id:
                        raise Problem("Session does not belong to this agent")
                    credential = session["credential"]
                base = {"project": pid}
                if args.command in ("open", "doctor"):
                    result = {"project_id": pid, "url": endpoint["url"], "connected": True}
                elif args.command in ("join", "resume"):
                    data = {"handle": args.handle, "role": args.role, "provider": args.provider, "template": args.template} if args.command == "join" else {"agent_id": args.agent, "takeover": args.takeover}
                    result = request(endpoint, "/api/command", {**base, "action": "register" if args.command == "join" else "resume", "args": data, "request_id": uid()})
                    atomic(home() / "sessions" / f'{pid}_{result["session_id"]}.json', {"project": pid, **result})
                    result.pop("credential", None)
                    result["project_id"] = pid
                    result["coordinator_home"] = str(home())
                    result["next"] = "inbox --bootstrap; read general_context and controls before work"
                elif args.command == "templates":
                    result = template_operation(args, endpoint, pid, credential)
                elif args.command == "inbox":
                    if not credential:
                        raise Problem("inbox requires --agent")
                    if args.ack or args.pending or args.clear_pending or args.redeliver or args.request_id:
                        require_capability(endpoint, "deliver")
                        result = request(endpoint, "/api/deliver", {**base, "bootstrap": args.bootstrap, "max_bytes": args.max_bytes, "ack": args.ack,
                                         "pending": pending_arg(args), "redeliver": args.redeliver, "request_id": args.request_id or uid()}, credential)
                    else:
                        result = request(endpoint, "/api/inbox", {**base, "bootstrap": args.bootstrap, "max_bytes": args.max_bytes}, credential)
                elif args.command == "watch":
                    if not credential:
                        raise Problem("watch requires --agent")
                    result = request(endpoint, "/api/watch", {**base, "after": args.after, "timeout": args.timeout}, credential)
                elif args.command == "tripwire":
                    if not credential:
                        raise Problem("tripwire requires --agent and --session")
                    if args.deliver or args.ack or args.pending or args.clear_pending:
                        require_capability(endpoint, "deliver")
                    result = tripwire(request, endpoint, pid, agent_id, args.session, credential, home(), args.after, args.max_seconds,
                                      deliver=args.deliver, ack=args.ack, pending=pending_arg(args))
                elif args.command == "fetch":
                    if not credential:
                        raise Problem("fetch requires --agent and --session")
                    result = request(endpoint, "/api/fetch", {**base, "message_id": args.message, "start": args.start, "length": args.length}, credential)
                elif args.command == "inspect":
                    if not credential:
                        raise Problem("inspect requires --agent and --session")
                    result = request(endpoint, "/api/inspect", {**base, "kind": args.kind, "key": args.key, "start": args.start, "limit": args.limit, "query": args.query}, credential)
                elif args.command == "call":
                    data = json.loads(Path(args.data_file).read_text("utf-8-sig") if args.data_file else args.json)
                    if args.body_file:
                        data["body"] = Path(args.body_file).read_text("utf-8")
                    result = request(endpoint, "/api/command", {**base, "action": args.action, "args": data, "request_id": args.request_id or uid()}, credential)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (Problem, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
