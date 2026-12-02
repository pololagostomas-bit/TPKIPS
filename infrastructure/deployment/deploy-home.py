"""Poll GitHub for owner-merged PRs and deploy the WMS when configured.

Run on the trusted server, not from an incoming branch or a PR workflow.
The fixed Compose configuration is supplied by the server administrator.
"""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote
from urllib.request import Request, urlopen


def github(repository, path, token=None):
    request = Request(
        f"https://api.github.com/repos/{repository}/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "triton-home-deployer"},
    )
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def approved_merge(pr, repository, branch, sha):
    return (
        pr.get("state") == "closed"
        and bool(pr.get("merged_at"))
        and pr.get("merge_commit_sha") == sha
        and pr.get("base", {}).get("ref") == branch
        and pr.get("base", {}).get("repo", {}).get("full_name") == repository
        and (pr.get("merged_by") or {}).get("login") == repository.split("/")[0]
    )


def branch_sha(api, branch):
    sha = api(f"commits/{quote(branch, safe='')}")["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("SHA no valido")
    return sha


def owner_merged_pr(api, repository, branch, sha):
    for associated in api(f"commits/{sha}/pulls?per_page=100"):
        number = associated["number"]
        if approved_merge(api(f"pulls/{number}"), repository, branch, sha):
            return number
    return None


def run(*args, env=None):
    return subprocess.run(args, check=True, text=True, env=env, timeout=900)


def save_state(path, state):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def review(args):
    token = args.github_token_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise ValueError("Archivo de token de GitHub vacio o no valido")
    api = partial(github, args.repository, token=token)
    candidate = branch_sha(api, args.base)
    state_path = args.state_dir / "review.json"
    revision = {"repository": args.repository, "branch": args.base, "sha": candidate}
    if state_path.exists():
        previous = json.loads(state_path.read_text(encoding="utf-8"))
        if all(previous.get(field) == value for field, value in revision.items()):
            return "unchanged"
    number = owner_merged_pr(api, args.repository, args.base, candidate)
    if number is None:
        return f"ignored: {args.repository}@{candidate} no es un PR fusionado por el propietario"
    save_state(state_path, dict(revision, pr=number))
    return f"reviewed: {args.repository}#{number} {candidate}"


def deploy(args):
    state_path = args.state_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    api = partial(github, args.repository)
    candidate = branch_sha(api, args.base)
    if candidate == state["sha"]:
        return "unchanged"
    if state.get("blocked_sha"):
        return "blocked: revisar el fallo anterior antes de cualquier despliegue"
    if owner_merged_pr(api, args.repository, args.base, candidate) is None:
        return "ignored: el commit no es un PR fusionado por el propietario"

    checkout = args.state_dir / "source"
    if not checkout.exists():
        run("git", "clone", "--no-checkout", "--single-branch", "--branch", args.base,
            f"https://github.com/{args.repository}.git", str(checkout))
    run("git", "-C", str(checkout), "fetch", "origin", args.base)
    run("git", "-C", str(checkout), "merge-base", "--is-ancestor", state["sha"], candidate)
    release = args.state_dir / "releases" / candidate
    if not release.exists():
        release.parent.mkdir(parents=True, exist_ok=True)
        run("git", "-C", str(checkout), "worktree", "add", "--detach", str(release), candidate)

    # Fixed, locally reviewed Compose prevents incoming branches from adding host mounts.
    compose = ["docker", "compose", "--env-file", str(args.env_file),
               "--project-directory", str(release / "infrastructure"),
               "-f", str(args.compose_file)]
    environment = dict(os.environ, WMS_IMAGE_TAG=candidate[:12])
    run(*compose, "config", "--quiet", env=environment)
    run(*compose, "build", "app", env=environment)
    run(*compose, "exec", "-T", "backup", "python", "-m", "backend.maintenance", "backup", env=environment)
    # Mark in-flight before touching services. A crash must not silently retry migrations.
    state["blocked_sha"] = candidate
    save_state(state_path, state)
    try:
        run(*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", "120", "app", "backup", env=environment)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        run(*compose, "stop", "app", "backup", env=environment)
        raise RuntimeError("Nueva version detenida. Revisar salud y restaurar copia si procede; no se borro ningun volumen.")
    save_state(state_path, {"sha": candidate, "image_tag": candidate[:12]})
    return f"deployed: {candidate}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base", default="main")
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--compose-file", type=Path)
    parser.add_argument("--initialize-sha", help="Record the already running version; never deploys")
    parser.add_argument("--review-only", action="store_true", help="Record owner-merged PRs without deploying")
    parser.add_argument("--github-token-file", type=Path, help="Read-only token for the repository under review")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
        parser.error("Repositorio no valido")
    if args.review_only:
        if not args.github_token_file or not args.github_token_file.is_file():
            parser.error("--review-only requiere un archivo --github-token-file")
        if args.initialize_sha or args.env_file or args.compose_file:
            parser.error("--review-only no acepta argumentos de despliegue")
        check = review
    else:
        if args.github_token_file:
            parser.error("--github-token-file requiere --review-only")
        if not args.env_file or not args.compose_file:
            parser.error("Falta --env-file o --compose-file")
        args.env_file = args.env_file.resolve()
        args.compose_file = args.compose_file.resolve()
        if not args.env_file.is_file() or not args.compose_file.is_file():
            parser.error("Falta configuracion local")
        check = deploy
    args.state_dir = args.state_dir.resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    import fcntl
    with (args.state_dir / "deploy.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.initialize_sha:
            if not re.fullmatch(r"[0-9a-f]{40}", args.initialize_sha):
                parser.error("SHA inicial no valido")
            with (args.state_dir / "state.json").open("x", encoding="utf-8") as output:
                json.dump({"sha": args.initialize_sha, "image_tag": "local"}, output)
            print("Estado inicial registrado; no se desplegaron cambios.")
            return
        while True:
            try:
                result = check(args)
                if result != "unchanged":
                    print(result, flush=True)
            except Exception as error:
                if not args.watch:
                    raise
                print(f"No se aplicaron cambios: {error}", flush=True)
            if not args.watch:
                break
            time.sleep(300)


if __name__ == "__main__":
    main()
