"""Exercise one public GitHub commit through native Pi in a disposable agent."""

import argparse
import getpass
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from smoke_pi_git_package import commands, health, setup_report
from smoke_pi_models import RpcSession, assistant_text, run_litellm_in_agent, validate_litellm_inputs
from smoke_pi_package import check_tui, rollback_theme, run_pi, snapshot


GITHUB_URL = "https://github.com/fnayou/pify.git"
SOURCE_PREFIX = "git:github.com/fnayou/pify@"


def git(args: list[str], cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, env=env, text=True,
                            capture_output=True, timeout=120)
    if result.returncode != 0:
        raise AssertionError(f"GitHub source check failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


def run_native_hosted_in_agent(workspace: Path, env: dict[str, str], provider: str, model: str,
                               timeout: int = 90) -> None:
    rpc = RpcSession(workspace, env, offline=False, timeout=timeout)
    try:
        rpc.send({"id": "hosted-model", "type": "set_model", "provider": provider, "modelId": model})
        expected = f"PIFY_CLOUD_READY_{secrets.token_hex(8)}"
        events = rpc.send({"id": "hosted-prompt", "type": "prompt",
                           "message": f"Reply with exactly {expected}."}, settled=True)
        if expected not in assistant_text(events):
            raise AssertionError("Hosted model did not return the one-use validation phrase")
        health_events = rpc.send({"id": "health", "type": "prompt", "message": "/pify-health"}, notification=True)
        notices = [item for item in health_events if item.get("type") == "extension_ui_request" and item.get("method") == "notify"]
        if len(notices) != 1:
            raise AssertionError("Pify health was unavailable after the model response")
        health = json.loads(notices[0]["message"])
        if health["install"]["status"] != "installed" or health["compatibility"]["status"] != "verified":
            raise AssertionError("Pify health did not recognize the isolated package")
    finally:
        rpc.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="full lowercase commit already reachable from public GitHub")
    live = parser.add_mutually_exclusive_group()
    live.add_argument("--live-litellm", action="store_true",
                      help="prompt privately and test a hosted chat model in the installed Git package")
    live.add_argument("--live-local", action="store_true",
                      help="prompt privately and test a loopback local model in the installed Git package")
    live.add_argument("--live-native-hosted", nargs=2, metavar=("PROVIDER", "MODEL_ID"),
                      help="test one hosted Pi model using a credential from the environment")
    parser.add_argument("--live-model-timeout", type=int, default=90, metavar="SECONDS",
                        help="RPC timeout for optional live-model checks (default: 90)")
    args = parser.parse_args()
    if not 1 <= args.live_model_timeout <= 600:
        parser.error("live-model timeout must be between 1 and 600 seconds")
    if not re.fullmatch(r"[a-f0-9]{40}", args.commit):
        parser.error("commit must be a full lowercase Git hash")
    try:
        version_check = subprocess.run(["pi", "--version"], text=True, capture_output=True,
                                       timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        parser.error(f"Could not query Pi version: {type(error).__name__}")
    pi_version = version_check.stdout.strip()
    if version_check.returncode != 0 or pi_version != "1.6.0":
        parser.error(f"Official Pi 1.6.0 is required on PATH; found {pi_version or 'unknown'}")
    if args.live_native_hosted:
        provider, model = args.live_native_hosted
        if not re.fullmatch(r"[a-z0-9-]{1,64}", provider) or \
           not re.fullmatch(r"[A-Za-z0-9._/-]{1,150}", model):
            parser.error("Enter one exact hosted provider and model ID")
    live_model = None
    if args.live_litellm or args.live_local:
        if not sys.stdin.isatty():
            parser.error("live model validation requires an interactive terminal")
        base_url = getpass.getpass(("LiteLLM" if args.live_litellm else "Local") +
                                   " OpenAI base URL (hidden, ending /v1): ").strip()
        model = getpass.getpass(("Hosted chat model alias" if args.live_litellm else "Local chat model ID") +
                                " (hidden): ").strip()
        key = getpass.getpass("LiteLLM virtual key (hidden): ") if args.live_litellm else "not-needed"
        try:
            validate_litellm_inputs(base_url, model, key)
        except ValueError as error:
            parser.error(str(error))
        if args.live_local:
            hostname = urlsplit(base_url).hostname
            try:
                loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = hostname == "localhost"
            if not loopback:
                parser.error("Local model URL must use loopback")
        live_model = (base_url, model, key)

    with tempfile.TemporaryDirectory(prefix="pify-live-github-smoke-") as directory:
        root = Path(directory).resolve()
        if root.stat().st_mode & 0o077:
            raise AssertionError("Disposable Pi agent parent is accessible to other users")
        agent = root / "agent"
        workspace = root / "workspace"
        other_package = root / "other-package"
        reviewed = root / "reviewed"
        for path in (agent, workspace, other_package):
            path.mkdir()
        note = workspace / "user-note.md"
        note.write_text("Unrelated project note\n")
        (other_package / "package.json").write_text(json.dumps({
            "name": "existing-user-package", "version": "1.0.0", "private": True,
            "pi": {"extensions": [], "skills": [], "prompts": [], "themes": []},
        }))
        user_skill = agent / "skills" / "pify-debug" / "SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_skill.write_text("---\nname: pify-debug\ndescription: Existing user skill\n---\n")
        (agent / "auth.json").write_text("{}\n")
        (agent / "models.json").write_text('{"providers":{}}\n')
        npm_user_config = root / "npm-user-config"
        npm_global_config = root / "npm-global-config"
        npm_user_config.write_text("")
        npm_global_config.write_text("")

        env = os.environ.copy()
        for key in tuple(env):
            if key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
                env.pop(key)
        env.pop("GIT_CONFIG_PARAMETERS", None)
        env.pop("GIT_CONFIG", None)
        env.update({
            "PI_CODING_AGENT_DIR": str(agent),
            "PI_CODING_AGENT_SESSION_DIR": str(root / "sessions"),
            "PI_TELEMETRY": "0",
            "GIT_CONFIG_COUNT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "NPM_CONFIG_AUDIT": "false",
            "NPM_CONFIG_FUND": "false",
            # Pi must fetch Pify's pinned runtime dependencies into this isolated cache.
            "NPM_CONFIG_OFFLINE": "false",
            "NPM_CONFIG_USERCONFIG": str(npm_user_config),
            "NPM_CONFIG_GLOBALCONFIG": str(npm_global_config),
            "NPM_CONFIG_CACHE": str(root / "npm-cache"),
        })
        env.pop("PI_PACKAGE_DIR", None)
        env.pop("PI_OFFLINE", None)
        if run_pi(["--version"], workspace, env).strip() != pi_version:
            raise AssertionError("Official Pi 1.6.0 is required")

        git(["clone", "--no-checkout", GITHUB_URL, str(reviewed)], root, env)
        git(["checkout", "--detach", args.commit], reviewed, env)
        if git(["rev-parse", "HEAD"], reviewed, env) != args.commit or \
           git(["remote", "get-url", "origin"], reviewed, env) != GITHUB_URL:
            raise AssertionError("Reviewed checkout does not match the GitHub source and requested commit")

        run_pi(["install", str(other_package)], workspace, env)
        settings_file = agent / "settings.json"
        settings = json.loads(settings_file.read_text())
        settings["theme"] = "system"
        settings_file.write_text(json.dumps(settings))
        original_packages = settings["packages"]
        user_state = (user_skill.read_bytes(), (agent / "auth.json").read_bytes(),
                      (agent / "models.json").read_bytes(), note.read_bytes(),
                      (other_package / "package.json").read_bytes())

        run_pi(["--offline", "--no-mcp", "--no-session", "--mode", "rpc"], workspace, env,
               '{"id":"warm","type":"get_state"}\n')
        before_preview = (snapshot(agent), snapshot(workspace))
        preview = setup_report(workspace, env, f"preview-git {args.commit}",
                               ["-e", str(reviewed), "--pify-preflight"])
        if preview.get("status") != "preview" or preview["source"]["commit"] != args.commit or \
           preview["piRegistration"]["action"] != "add_pinned_git_declaration":
            raise AssertionError(f"Unexpected GitHub source preview: {preview}")
        if (snapshot(agent), snapshot(workspace)) != before_preview:
            raise AssertionError("GitHub source preview changed the fixture")

        source = SOURCE_PREFIX + args.commit
        run_pi(["install", source], workspace, env)
        checkout = agent / "git" / "github.com" / "fnayou" / "pify"
        if json.loads(settings_file.read_text())["packages"] != [*original_packages, source] or \
           (checkout / ".git" / "HEAD").read_text().strip() != args.commit:
            raise AssertionError("Native Pi install did not declare and check out the exact GitHub pin")
        loaded = commands(workspace, env)
        if loaded.get("pify-health", {}).get("source") != "extension" or \
           loaded.get("skill:pify-test-first", {}).get("sourceInfo", {}).get("origin") != "package" or \
           Path(loaded["skill:pify-debug"]["sourceInfo"]["path"]) != user_skill:
            raise AssertionError("Installed package resources or user skill precedence are wrong")
        review_code = preview["source"]["reviewCode"]
        if setup_report(workspace, env, f"verify-git {args.commit} {review_code}")["status"] != "verified" or \
           health(workspace, env)["install"]["status"] != "installed":
            raise AssertionError("GitHub pin failed ordinary-session verification or health")
        if live_model or args.live_native_hosted:
            try:
                if args.live_native_hosted:
                    run_native_hosted_in_agent(workspace, env, *args.live_native_hosted,
                                               timeout=args.live_model_timeout)
                else:
                    run_litellm_in_agent(agent, workspace, env, *live_model,
                                         timeout=args.live_model_timeout)
            except Exception as error:
                raise AssertionError(f"Integrated model validation failed ({type(error).__name__}); details redacted") from None
            if (agent / "models.json").read_bytes() != user_state[2] or \
               setup_report(workspace, env, f"verify-git {args.commit} {review_code}")["status"] != "verified":
                raise AssertionError("Model validation did not restore the prior model file or reviewed Git package")
        check_tui(workspace, env)
        after_session = json.loads(settings_file.read_text())
        if after_session.get("theme") != "system":
            raise AssertionError("Existing user theme changed during ordinary Pi startup")

        run_pi(["remove", source], workspace, env)
        expected_settings = {**after_session, "packages": original_packages}
        if checkout.exists() or json.loads(settings_file.read_text()) != expected_settings or \
           "pify-health" in commands(workspace, env):
            raise AssertionError("Pi removal left Pify installed or changed unrelated settings")
        if (user_skill.read_bytes(), (agent / "auth.json").read_bytes(),
            (agent / "models.json").read_bytes(), note.read_bytes(),
            (other_package / "package.json").read_bytes()) != user_state:
            raise AssertionError("GitHub package lifecycle changed unrelated user files")

        fresh_agent = root / "fresh-agent"
        fresh_workspace = root / "fresh-workspace"
        fresh_agent.mkdir()
        fresh_workspace.mkdir()
        fresh_note = fresh_workspace / "user-note.md"
        fresh_note.write_text("Fresh project note\n")
        fresh_env = {**env, "PI_CODING_AGENT_DIR": str(fresh_agent),
                     "PI_CODING_AGENT_SESSION_DIR": str(root / "fresh-sessions")}
        run_pi(["--offline", "--no-mcp", "--no-session", "--mode", "rpc"], fresh_workspace, fresh_env,
               '{"id":"warm","type":"get_state"}\n')
        before_fresh_preview = (snapshot(fresh_agent), snapshot(fresh_workspace))
        fresh_preview = setup_report(fresh_workspace, fresh_env, f"preview-git {args.commit}",
                                     ["-e", str(reviewed), "--pify-preflight"])
        if fresh_preview.get("status") != "preview" or \
           fresh_preview["piRegistration"]["action"] != "add_pinned_git_declaration" or \
           fresh_preview["firstInteractiveTheme"]["action"] != "select_pify" or \
           fresh_preview["source"]["reviewCode"] != review_code:
            raise AssertionError("Fresh GitHub preflight did not show the reviewed source and theme plan")
        if (snapshot(fresh_agent), snapshot(fresh_workspace)) != before_fresh_preview:
            raise AssertionError("Fresh GitHub source preview changed the fixture")
        if (fresh_agent / "models.json").exists() or (fresh_agent / "extensions" / "rtk.ts").exists() or \
           (fresh_workspace / ".pi").exists():
            raise AssertionError("Fresh fixture unexpectedly has optional integrations")

        run_pi(["install", source], fresh_workspace, fresh_env)
        fresh_checkout = fresh_agent / "git" / "github.com" / "fnayou" / "pify"
        fresh_settings_file = fresh_agent / "settings.json"
        if json.loads(fresh_settings_file.read_text())["packages"] != [source] or \
           (fresh_checkout / ".git" / "HEAD").read_text().strip() != args.commit or \
           commands(fresh_workspace, fresh_env).get("skill:pify-debug", {}).get("sourceInfo", {}).get("origin") != "package":
            raise AssertionError("Fresh native Pi install did not load the reviewed GitHub pin")
        if setup_report(fresh_workspace, fresh_env, f"verify-git {args.commit} {review_code}")["status"] != "verified" or \
           health(fresh_workspace, fresh_env)["install"]["status"] != "installed":
            raise AssertionError("Fresh GitHub pin failed ordinary-session verification or health")
        check_tui(fresh_workspace, fresh_env, expected_theme="pify")
        rollback_theme(fresh_workspace, fresh_env)
        if json.loads(fresh_settings_file.read_text()).get("theme") != "system":
            raise AssertionError("Fresh theme rollback did not restore system")
        check_tui(fresh_workspace, fresh_env)
        if json.loads(fresh_settings_file.read_text()).get("theme") != "system":
            raise AssertionError("Later fresh session reselected Pify after rollback")
        run_pi(["remove", source], fresh_workspace, fresh_env)
        if fresh_checkout.exists() or json.loads(fresh_settings_file.read_text())["packages"] != [] or \
           "pify-health" in commands(fresh_workspace, fresh_env) or fresh_note.read_text() != "Fresh project note\n":
            raise AssertionError("Fresh GitHub removal left Pify installed or changed the project note")
    if live_model or args.live_native_hosted:
        print(json.dumps({"status": "passed", "gateway": "hosted" if args.live_native_hosted else
                          ("litellm" if args.live_litellm else "local"),
                          "protocol": "pi-native" if args.live_native_hosted else "openai-completions",
                          "gitCommit": args.commit, "piVersion": pi_version, "platform": os.uname().sysname,
                          "journey": "fresh-and-existing-git"}, sort_keys=True))
    else:
        print(f"Pify fresh and existing GitHub pin smoke passed: {args.commit} Pi {pi_version} {os.uname().sysname}")


if __name__ == "__main__":
    main()
