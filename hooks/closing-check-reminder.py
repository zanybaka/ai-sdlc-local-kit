#!/usr/bin/env python3
"""PostToolUse-хук: напоминает про проверку закрытия после пуша в основную ветку и релиза.

ЧТО ЛОВИТ:
  - `git push`, у которого хотя бы один refspec ведёт в `main` или `master` (`main`,
    `HEAD:main`, `topic:main`, `+x:refs/heads/main`);
  - `git push` без refspec, когда текущая ветка в рабочей копии называется `main` или `master`;
  - `gh release create`.
Не трогает: пуш в другие ветки и теги, `git push --delete`, отклонённый или упавший пуш (в
ответе `! [rejected]`, `failed to push`, `error:`), любую другую команду. Текст в кавычках и
heredoc считается данными: сообщение коммита, где написано `git push origin main`, не
срабатывает.

ЧТО ДЕЛАЕТ. Печатает `hookSpecificOutput.additionalContext` с напоминанием и выходит с кодом 0.
Блокировать нечего: пуш уже случился. Напоминание приходит после каждого такого пуша. Если
проверка после него уже пройдена, повторять её не нужно, и в тексте это сказано.

Падать хук не имеет права: он идёт после каждой команды Bash каждой сессии, поэтому любая
ошибка (мусорный ввод, нет git, не разобралась строка) молча даёт пустой вывод и код 0.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys

DEFAULT_BRANCHES = {"main", "master"}
SEPARATORS = {";", "&&", "||", "|", "&"}
ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w-]*)\1")
FAILED_PUSH = ("! [rejected]", "failed to push", "error:", "fatal:")

REMINDER = (
    "{what} Прежде чем писать «готово» или «релиз выпущен», пройди проверку закрытия: скилл "
    "sdlc-closing-check (~/.claude/skills/sdlc-closing-check/SKILL.md). Шаг 1: если у работы "
    "нет задачи в бэклоге, заведи её сейчас через sdlc-backlog-retroactive, не дожидаясь "
    "/close-chat. Дальше пункты 1, 2, 4 и 5 скилла close-chat и раздел «Закрытие сессии» "
    "AGENTS.override.md каждого затронутого репозитория: CHANGELOG, документы области, "
    "шаг владельцу, который агенту недоступен (например проверка обновления на живой машине). "
    "Если после этого пуша проверка уже пройдена, повторять её не нужно."
)


def strip_heredocs(command: str) -> list[str]:
    """Lines of `command` without heredoc bodies (their text is data, not commands)."""
    kept: list[str] = []
    terminator: str | None = None
    for line in command.splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        kept.append(line)
        match = HEREDOC.search(line)
        if match:
            terminator = match.group(2)
    return kept


def drop_redirections(tokens: list[str]) -> list[str]:
    """Tokens without redirections: `2>&1`, `> file`, `< file` are not arguments."""
    kept: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if re.fullmatch(r"[<>]+&?|&>+", token):
            if kept and kept[-1].isdigit():
                kept.pop()
            skip_next = True
            continue
        kept.append(token)
    return kept


def statements(command: str):
    """Yield the token lists of every shell statement; unparsable lines are skipped."""
    for line in strip_heredocs(command):
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        current: list[str] = []
        for token in drop_redirections(tokens):
            if token in SEPARATORS:
                if current:
                    yield current
                current = []
            else:
                current.append(token)
        if current:
            yield current


def git_push_args(tokens: list[str]) -> tuple[list[str], list[str], str | None] | None:
    """For `git [-C d] [-c k=v] push ...` return (flags, positionals, -C dir), else None."""
    index = 0
    while index < len(tokens) and ASSIGNMENT.match(tokens[index]):
        index += 1
    if index >= len(tokens) or tokens[index] != "git":
        return None
    index += 1
    workdir: str | None = None
    while index < len(tokens) and tokens[index] != "push":
        token = tokens[index]
        if token == "-C" and index + 1 < len(tokens):
            workdir = tokens[index + 1]
            index += 2
        elif token == "-c" and index + 1 < len(tokens):
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            return None  # another git subcommand
    if index >= len(tokens):
        return None
    flags: list[str] = []
    positionals: list[str] = []
    for token in tokens[index + 1 :]:
        (flags if token.startswith("-") else positionals).append(token)
    return flags, positionals, workdir


def is_gh_release_create(tokens: list[str]) -> bool:
    index = 0
    while index < len(tokens) and ASSIGNMENT.match(tokens[index]):
        index += 1
    words = [t for t in tokens[index:] if not t.startswith("-")]
    return words[:3] == ["gh", "release", "create"]


def refspec_target(refspec: str) -> str:
    destination = refspec.lstrip("+").split(":")[-1]
    return destination.removeprefix("refs/heads/")


def current_branch(cwd: str | None, workdir: str | None) -> str | None:
    command = ["git"]
    if workdir:
        command += ["-C", workdir]
    command += ["symbolic-ref", "--short", "HEAD"]  # also works on a branch with no commits
    try:
        result = subprocess.run(
            command, cwd=cwd or None, capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


def pushes_to_default_branch(tokens: list[str], cwd: str | None) -> bool:
    parsed = git_push_args(tokens)
    if parsed is None:
        return False
    flags, positionals, workdir = parsed
    if any(flag in {"--delete", "-d"} for flag in flags):
        return False
    refspecs = positionals[1:]  # the first positional is the remote
    if refspecs:
        return any(refspec_target(spec) in DEFAULT_BRANCHES for spec in refspecs)
    return current_branch(cwd, workdir) in DEFAULT_BRANCHES


def response_text(payload: dict) -> str:
    response = payload.get("tool_response")
    if isinstance(response, dict):
        return " ".join(str(response.get(key, "")) for key in ("stdout", "stderr", "output"))
    return json.dumps(response) if isinstance(response, list) else str(response or "")


def what_happened(payload: dict) -> str | None:
    command = (payload.get("tool_input") or {}).get("command")
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    text = response_text(payload)
    for tokens in statements(command):
        if is_gh_release_create(tokens):
            return "Релиз на GitHub создан командой gh release create."
        if pushes_to_default_branch(tokens, cwd):
            if any(marker in text for marker in FAILED_PUSH):
                return None
            return "Пуш в основную ветку выполнен."
    return None


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        what = what_happened(payload) if isinstance(payload, dict) else None
        if what:
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PostToolUse",
                            "additionalContext": REMINDER.format(what=what),
                        }
                    },
                    ensure_ascii=False,
                )
            )
    except Exception:  # noqa: BLE001 - a hook after every shell call must never fail
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
