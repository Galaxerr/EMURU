import argparse
import io
import re
import subprocess
import tokenize
from collections import Counter
from pathlib import Path

import yaml

IGNORES = {".gitignore", ".dockerignore", ".graphifyignore"}
SHELL_TOKEN = re.compile(
    r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|\${[^}\n]*}|(?<![^\s;|&()])\#[^\n]*"""
)
HEREDOC = re.compile(
    r"""(?<!<)<<(?P<strip>-?)[ \t]*['"]?(?P<end>[A-Za-z_][A-Za-z0-9_]*)['"]?"""
)
PYTHON_COMMAND = re.compile(r"(?:^|\s)python(?:3(?:\.\d+)?)?\s")
CONFIG_TOKEN = re.compile(
    r"""(?s:\"\"\"(?:\\.|.)*?\"\"\"|'''(?:.)*?''')|'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\#[^\n]*"""
)


def python_comments(source):
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


def shell_comments(source):
    tokens = list(SHELL_TOKEN.finditer(source))
    for match in HEREDOC.finditer(source):
        if any(token.start() <= match.start() < token.end() for token in tokens):
            continue
        line_start = source.rfind("\n", 0, match.start()) + 1
        body_start = source.find("\n", match.end()) + 1
        tabs = r"\t*" if match["strip"] else ""
        end = re.search(
            rf"^{tabs}{match['end']}(?=$|\n)", source[body_start:], re.MULTILINE
        )
        if not body_start or end is None:
            continue
        before = source[:body_start]
        body_end = body_start + end.start()
        yield from shell_comments(before[: match.start()] + "\n")
        tail = source[match.end() : body_start]
        yield from (
            (before.count("\n"), item.group())
            for item in SHELL_TOKEN.finditer(tail)
            if item.group().startswith("#")
        )
        if PYTHON_COMMAND.search(source[line_start : match.start()]):
            for line, comment in python_comments(source[body_start:body_end]):
                yield before.count("\n") + line, comment
        offset = source[: body_start + end.end()].count("\n")
        for line, comment in shell_comments(source[body_start + end.end() :]):
            yield offset + line, comment
        return
    for match in tokens:
        if match.group().startswith("#"):
            yield source.count("\n", 0, match.start()) + 1, match.group()


def yaml_comments(source, actions):
    end = 0
    for token in yaml.scan(source):
        for match in re.finditer(r"#[^\n]*", source[end : token.start_mark.index]):
            yield source.count("\n", 0, end + match.start()) + 1, match.group()
        end = max(end, token.end_mark.index)
    if actions:
        yield from action_comments(yaml.compose(source), source)


def action_comments(node, source):
    if isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from action_comments(item, source)
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if key.value == "run" and isinstance(value, yaml.ScalarNode):
                if value.style in {"|", ">"}:
                    start = value.start_mark.index
                    body = source[source.index("\n", start) + 1 : value.end_mark.index]
                    from_line = value.start_mark.line + 1
                    nonempty = [line for line in body.splitlines() if line.strip()]
                    indent = min(
                        (len(line) - len(line.lstrip()) for line in nonempty), default=0
                    )
                    script = "\n".join(line[indent:] for line in body.splitlines())
                else:
                    from_line = value.start_mark.line
                    script = value.value
                for line, comment in shell_comments(script):
                    yield from_line + line, comment
            else:
                yield from action_comments(value, source)


def covered(path):
    return path.name in IGNORES | {
        "Dockerfile",
        ".actrc",
        "uv.lock",
    } or path.suffix in {
        ".py",
        ".sh",
        ".yaml",
        ".yml",
        ".toml",
        ".example",
    }


def comments(path, source):
    match path.suffix:
        case ".py":
            found = python_comments(source)
        case ".sh":
            found = shell_comments(source)
        case ".yaml" | ".yml":
            found = yaml_comments(source, path.parts[0] == ".github")
        case _ if path.name in IGNORES | {"Dockerfile", ".actrc"}:
            found = (
                (line, text.lstrip())
                for line, text in enumerate(source.splitlines(), 1)
                if text.lstrip().startswith("#")
            )
        case _:
            found = (
                (source.count("\n", 0, match.start()) + 1, match.group())
                for match in CONFIG_TOKEN.finditer(source)
                if match.group().startswith("#")
            )
    for line, comment in found:
        if path.suffix in {".py", ".sh"} and line == 1 and source.startswith("#!"):
            continue
        if (
            path.name == "Dockerfile"
            and line == 1
            and re.match(r"#\s*(?:syntax|escape|check)\s*=", comment, re.IGNORECASE)
        ):
            continue
        directive, separator, explanation = comment.partition(" -- ")
        if separator and re.fullmatch(r"# noqa(?:: [A-Z0-9, ]+)?", directive):
            yield line, directive
            yield line, "# " + explanation.rstrip()
        else:
            yield line, comment.rstrip()


def git(*args):
    return subprocess.check_output(["git", *args], text=True)


def files(*args):
    return {Path(name) for name in git(*args).split("\0") if name}


def main():
    parser = argparse.ArgumentParser(
        description="Reject additions to EMURU's comment inventory."
    )
    parser.add_argument("--base", default="HEAD")
    parser.add_argument(
        "--list", action="store_true", help="List current comments with locations."
    )
    args = parser.parse_args()
    paths = files("ls-files", "-z", "--others", "--exclude-standard")
    if args.list:
        paths |= files("ls-files", "-z", "--cached")
    else:
        paths |= files("diff", "--name-only", "-z", "--no-renames", args.base, "--")
        existing = files("ls-tree", "-r", "--name-only", "-z", args.base)
    violations = 0
    for path in sorted(paths):
        if not covered(path) or not path.is_file() or path.is_symlink():
            continue
        previous = Counter()
        if not args.list and path in existing:
            previous.update(
                comment
                for _, comment in comments(path, git("show", f"{args.base}:{path}"))
            )
        for line, comment in sorted(comments(path, path.read_text())):
            if previous[comment]:
                previous[comment] -= 1
            else:
                print(f"{path}:{line}: {comment}")
                violations += 1
    return int(bool(violations) and not args.list)


if __name__ == "__main__":
    raise SystemExit(main())
