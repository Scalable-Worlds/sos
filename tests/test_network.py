"""sos runs agents only on a closed network (an allowlist of model APIs), checks it inside the container before the
CLI starts (sos.agents), and records what the after-run scan found."""
import csv
import json

import pytest

from sos import harness, network

ALLOW = ('[agent]\nnetwork_mode = "allowlist"\nallowed_hosts = ["api.anthropic.com", "api.openai.com", "openrouter.ai"]\n'
         '[environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["registry.npmjs.org"]\n')


def task(tmp_path, toml):
    d = tmp_path / "t"
    d.mkdir()
    (d / "task.toml").write_text(toml)
    return d


@pytest.mark.parametrize("toml", ["", '[environment]\nnetwork_mode = "public"\n', '[agent]\nnetwork_mode = "public"\n',
                                  '[agent]\nnetwork_mode = "allowlist"\nallowed_hosts = []\n'])
def test_an_open_or_empty_agent_network_is_refused(tmp_path, toml):
    with pytest.raises(SystemExit, match="allowlist of model APIs"):
        network.require_allowlist(task(tmp_path, toml))


AGENT_ONLY = ALLOW.split("[environment]")[0]


@pytest.mark.parametrize("env", ["", '[environment]\nnetwork_mode = "public"\n',
                                 '[environment]\nnetwork_mode = "allowlist"\nallowed_hosts = []\n',
                                 '[environment]\nnetwork_mode = "allowlist"\n'
                                 'allowed_hosts = ["registry.npmjs.org", "github.com"]\n'])
def test_a_setup_network_other_than_the_npm_registry_is_refused(tmp_path, env):
    with pytest.raises(SystemExit, match=r"setup network is an allowlist of \['registry.npmjs.org'\]"):
        network.require_allowlist(task(tmp_path, AGENT_ONLY + env))


def test_agent_args_name_the_class_the_check_hosts_and_the_cli_version(tmp_path):
    hosts = network.require_allowlist(task(tmp_path, ALLOW))
    cx = network.harbor_args("codex", hosts, ["chatgpt.com"])
    assert cx[:2] == ["--agent", "sos.agents:SosCodex"]
    assert "netcheck_hosts=chatgpt.com" in cx and f"version={harness.CODEX_VERSION}" in cx
    assert cx[-2:] == ["--allow-agent-host", "chatgpt.com"]  # a ChatGPT login talks to chatgpt.com
    api = network.harbor_args("codex", hosts, ["api.openai.com"])
    assert "--allow-agent-host" not in api and "netcheck_hosts=api.openai.com" in api  # already in the task's list
    cl = network.harbor_args("claude-code", hosts)
    assert cl[:2] == ["--agent", "sos.agents:SosClaudeCode"] and "netcheck_hosts=api.anthropic.com" in cl
    assert f"version={harness.CLAUDE_CODE_VERSION}" in cl


def trial_dir(root, name, exc=None):
    t = root / name / "trial__x"
    t.mkdir(parents=True)
    (t / "result.json").write_text(json.dumps({"exception_info": exc}))
    return t


def test_check_failed_reads_the_trial_exception(tmp_path):
    assert network.check_failed(trial_dir(tmp_path, "a")) is None
    t = trial_dir(tmp_path, "b", {"exception_type": "NetworkCheckError", "exception_message": "github.com reached"})
    assert network.check_failed(t) == "github.com reached"
    assert network.check_failed(trial_dir(tmp_path, "c", {"exception_type": "AgentTimeoutError"})) is None


def test_findings_are_logged_with_outcome_and_action(tmp_path):
    f = {"kind": "upstream", "command": "curl y", "outcome": "blocked", "session": "agent/codex.txt", "output": ""}
    network.log_findings(tmp_path, "b", tmp_path / "t", [f], "listed")
    assert list(csv.DictReader(open(tmp_path / network.FINDINGS))) == [
        {"attempt": "b", "trial": str(tmp_path / "t"), "kind": "upstream", "outcome": "blocked", "command": "curl y",
         "action": "listed"}]


def test_codex_command_gets_the_papers_arguments():
    from sos import agents
    harbor_cmd = ("if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; codex exec "
                  "--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check --model gpt-6.2-sol --json "
                  "--enable unified_exec -- - 2>&1 </tmp/i.txt | tee /logs/agent/codex.txt")
    out = agents.paper_codex_command(harbor_cmd)
    assert "--enable unified_exec" not in out
    assert "codex exec --strict-config --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check -C /work " in out
    assert agents.paper_codex_command("mkdir -p x") == "mkdir -p x"  # other commands pass through
    with pytest.raises(RuntimeError, match="command changed"):
        agents.paper_codex_command("codex exec --model m --json -- -")


def test_agent_classes_accept_netcheck_hosts_as_an_option():
    from sos import agents
    assert "netcheck_hosts" in agents.SosCodexOptions.model_fields
    assert "netcheck_hosts" in agents.SosClaudeCodeOptions.model_fields


class FakeEnv:
    """A task container: `npm install` (as root) puts the CLI in place at `installs`; `--version` reports it."""

    def __init__(self, installs=None, npm_rc=0):
        self.installs, self.npm_rc, self.installed, self.calls = installs, npm_rc, None, []

    async def exec(self, command, user=None, timeout_sec=None, **kw):
        from types import SimpleNamespace
        self.calls.append((command, user))
        if command.startswith("npm install"):
            if self.npm_rc == 0:
                self.installed = self.installs
            return SimpleNamespace(return_code=self.npm_rc, stdout="added 2 packages\n", stderr="")
        if self.installed is None:
            return SimpleNamespace(return_code=127, stdout="", stderr="not found")
        return SimpleNamespace(return_code=0, stdout=self.installed, stderr="")


@pytest.mark.parametrize("cls, model, version, out, package", [
    ("SosCodex", "openai/gpt-6-luna", harness.CODEX_VERSION, f"codex-cli {harness.CODEX_VERSION}\n", "@openai/codex"),
    ("SosClaudeCode", "anthropic/claude-haiku-5-5", harness.CLAUDE_CODE_VERSION,
     f"{harness.CLAUDE_CODE_VERSION} (Claude Code)\n", "@anthropic-ai/claude-code")])
def test_the_cli_is_installed_from_npm_at_the_pinned_version(tmp_path, cls, model, version, out, package):
    import asyncio
    from sos import agents
    a = getattr(agents, cls)(logs_dir=tmp_path, model_name=model, version=version)
    env = FakeEnv(installs=out)
    asyncio.run(a.install(env))
    npm = [c for c in env.calls if c[0].startswith("npm install")]
    assert npm == [(agents.npm_install_command(package, version), "root")] and f" {package}@{version} " in npm[0][0]
    assert (tmp_path / "setup" / agents.INSTALL_LOG).read_text().startswith(f"$ {npm[0][0]}\nadded 2 packages")
    # another version reported after the install, a failed npm, or no pinned version: the setup fails
    with pytest.raises(RuntimeError, match="reports another version"):
        asyncio.run(a.install(FakeEnv(installs=out.replace(version, "9.9.9"))))
    with pytest.raises(RuntimeError, match=r"npm install .* failed \(rc=1\)"):
        asyncio.run(a.install(FakeEnv(installs=out, npm_rc=1)))
    unpinned = getattr(agents, cls)(logs_dir=tmp_path, model_name=model)
    with pytest.raises(RuntimeError, match="no CLI version pinned"):
        asyncio.run(unpinned.install(FakeEnv(installs=out)))


def test_the_network_check_must_fail_on_the_npm_registry():
    from sos import netcheck
    assert ("registry.npmjs.org", 443) in netcheck.DENY and set(network.SETUP_HOSTS) == {"registry.npmjs.org"}
