"""Stage invocation and failure location shared across execution targets."""

import os
import re
import shlex
import subprocess

from .feedback import ToolProblem, brief


def render(template, values):
    def substitute(text):
        return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match[1], match[0])), text)
    return substitute(template) if isinstance(template, str) else [substitute(arg) for arg in template]


def validate_launcher(template, *, custom=False):
    """Legacy custom runners take shell text. New launchers splice a complete argv."""
    parts = [template] if isinstance(template, str) else template
    if (isinstance(parts, list) and parts and all(isinstance(arg, str) and "\0" not in arg for arg in parts)
            and parts[0].strip()):
        if custom and any("{command}" in arg for arg in parts) and not any("{argv}" in arg for arg in parts):
            return
        if (isinstance(template, list) and parts.count("{argv}") == 1 and parts[0] != "{argv}"
                and all("{command}" not in arg and ("{argv}" not in arg or arg == "{argv}") for arg in parts)):
            return
    raise ToolProblem("invalid_launcher", "Expected a launcher argument array with one standalone {argv} after the executable.",
                      "Use an argument array for each stage. Legacy custom commands may use {command} instead.")


def stage_command(target, template, values):
    """Apply the launcher only to the workload, never to transport or housekeeping."""
    return launch_command(target, render(template, values), values)


def launch_command(target, command, values):
    """Render only the configured wrapper. Already supplied argv is literal data."""
    launcher = target["command"] if target["type"] == "custom" else target.get("stage_launcher")
    if launcher is None:
        return command
    if isinstance(launcher, list) and "{argv}" in launcher:
        index = launcher.index("{argv}")
        # Never render the expanded command again or parse its arguments as shell input.
        return [*render(launcher[:index], values), *command, *render(launcher[index + 1:], values)]
    if not isinstance(command, str):
        command = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    return render(launcher, {**values, "command": command})


class ExecutionTrace:
    """Retain the first failed operation even when retrieval or cleanup also fails."""

    def __init__(self, target):
        self.target = target
        self.current = {"target": target, "phase": "resolve"}
        self.failure = None
        self.cleanup = None

    def begin(self, phase, stage=None):
        self.current = {"target": self.target, "phase": phase}
        if stage is not None:
            self.current["stage"] = stage

    def observe(self, result):
        self.current.update({k: result[k] for k in ("exit_code", "timed_out") if k in result})
        return result

    def fail(self, reason=None):
        if self.failure is None:
            self.failure = dict(self.current)
            if reason:
                self.failure["error"] = brief(reason)
