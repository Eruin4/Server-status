#!/usr/bin/env python3
"""Offline, conservative Python AST and JavaScript token checks."""
import argparse
import ast
import fnmatch
import io
import json
import re
import sys
import tokenize
from pathlib import Path


DEFAULT_CONFIG = Path(__file__).with_name("antislop.json")


class Checker:
    def __init__(self, config):
        self.config = config
        self.findings = []

    def matches(self, pattern, text):
        return re.search(pattern, text, re.I) is not None

    def add(self, line, rule, kind=None):
        if line in self.ignored:
            return
        settings = self.config["rules"][rule]
        if settings["severity"] == "off":
            return
        finding = dict(file=self.path, line=line, rule=rule,
                       severity=settings["severity"],
                       message=kind if kind else settings["message"])
        if finding not in self.findings:
            self.findings.append(finding)

    def comments(self, comments):
        self.ignored = {line for line, text in comments
                        if self.config["ignore_marker"] in text}
        self.generated = any(self.matches(self.config["generated_pattern"], text) for _, text in comments)
        license_lines = set()
        block = []
        for line, text in comments + [(10**9, "")]:
            if block and line > block[-1][0] + 1:
                if any(self.matches(self.config["license_pattern"], t) for _, t in block):
                    license_lines.update(n for n, _ in block)
                block = []
            block.append((line, text))
        self.ignored.update(license_lines)
        if self.generated:
            return
        for line, text in comments:
            if line in self.ignored or self.matches(self.config["license_pattern"], text):
                continue
            for rule, settings in self.config["rules"].items():
                if ("pattern" in settings and self.matches(settings["pattern"], text.strip())
                        and not (rule == "obvious-comment" and self.matches(self.config["comment_constraint_pattern"], text))):
                    self.add(line, rule)

    def literal(self, line, value, name=""):
        if not isinstance(value, str):
            return
        for kind, pattern in self.config["secret_kinds"].items():
            if self.matches(pattern, value):
                self.add(line, "hardcoded-secret", kind)
                return
        if (self.matches(self.config["secret_name_pattern"], name)
                and len(value) >= self.config["secret_min_length"]):
            self.add(line, "hardcoded-secret", "credential-assignment")

    def python(self, source):
        comments = [(t.start[0], t.string.lstrip("# "))
                    for t in tokenize.generate_tokens(io.StringIO(source).readline)
                    if t.type == tokenize.COMMENT]
        self.comments(comments)
        if self.generated:
            return
        tree = ast.parse(source)
        cfg = self.config["python"]
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

        def name(node):
            return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""

        def is_doc(node):
            return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                self.literal(node.lineno, node.value)
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if isinstance(node.value, ast.Constant):
                    for target in targets:
                        self.literal(node.value.lineno, node.value.value, name(target))
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                        self.literal(value.lineno, value.value, str(key.value))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = node.body[1:] if is_doc(node.body[0]) else node.body
                abstract = any(name(d.func if isinstance(d, ast.Call) else d) in cfg["abstract_decorators"] for d in node.decorator_list)
                owner = parents.get(node)
                interface = isinstance(owner, ast.ClassDef) and any(name(b) in cfg["interface_bases"] for b in owner.bases)
                if not abstract and not interface and not body:
                    self.add(node.body[0].lineno, "stub-body")
                if not abstract and not interface and len(body) == 1:
                    item = body[0]
                    stub = type(item).__name__ in cfg["stub_nodes"]
                    stub |= isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and item.value.value is Ellipsis
                    stub |= isinstance(item, ast.Return) and (item.value is None or isinstance(item.value, ast.Constant) and item.value.value in cfg["stub_return_values"])
                    stub |= isinstance(item, ast.Return) and type(item.value).__name__ in cfg["stub_empty_collections"] and not (item.value.keys if isinstance(item.value, ast.Dict) else item.value.elts)
                    stub |= isinstance(item, ast.Raise) and name(item.exc.func if isinstance(item.exc, ast.Call) else item.exc) in cfg["stub_exceptions"]
                    if stub:
                        self.add(item.lineno, "stub-body")
                doc = ast.get_docstring(node)
                if doc and self.matches(self.config["not_implemented_pattern"], doc):
                    self.add(node.body[0].lineno, "stub-body")
            if isinstance(node, ast.ClassDef) and not any(name(b) in cfg["intentional_class_bases"] for b in node.bases):
                body = node.body[1:] if is_doc(node.body[0]) else node.body
                if not body or len(body) == 1 and isinstance(body[0], ast.Pass):
                    self.add(node.body[-1].lineno, "stub-body")
            if is_doc(node):
                self.comments_docstring(node)
            if isinstance(node, ast.ExceptHandler):
                if all(n.lineno in self.ignored for n in node.body):
                    continue
                if all(isinstance(n, ast.Pass) or isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and n.value.value is Ellipsis for n in node.body):
                    self.add(node.lineno, "empty-handler")
                else:
                    signalled = any(isinstance(n, ast.Raise) or isinstance(n, ast.Call) and (
                        name(n.func) in cfg["handler_signals"] or isinstance(n.func, ast.Attribute) and name(n.func.value) in cfg["handler_signals"]
                    ) for item in node.body for n in ast.walk(item))
                    if not signalled:
                        self.add(node.lineno, "silent-fallback")
            error_call = node.exc if isinstance(node, ast.Raise) else node if isinstance(node, ast.Call) and name(node.func) in ("error", "critical") else None
            if isinstance(error_call, ast.Call) and len(error_call.args) == 1:
                arg = error_call.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and self.matches(self.config["generic_error_pattern"], arg.value):
                    self.add(arg.lineno, "generic-error")
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if isinstance(block, list):
                    for index, statement in enumerate(block[:-1]):
                        if type(statement).__name__ in cfg["terminators"]:
                            self.add(block[index + 1].lineno, "dead-code")
            if isinstance(node, (ast.If, ast.While)) and isinstance(node.test, ast.Constant) and not node.test.value and node.body:
                self.add(node.body[0].lineno, "dead-code")

    def comments_docstring(self, node):
        text = node.value.value
        if self.matches(self.config["license_pattern"], text):
            return
        for offset, line in enumerate(text.splitlines()):
            for rule, settings in self.config["rules"].items():
                if ("pattern" in settings and rule != "commented-code" and self.matches(settings["pattern"], line.strip())
                        and not (rule == "obvious-comment" and self.matches(self.config["comment_constraint_pattern"], line))):
                    self.add(node.lineno + offset, rule)

    def javascript(self, source):
        cfg = self.config["javascript"]
        matches = list(re.finditer(cfg["token_pattern"], source))
        comments = []
        tokens = []
        for m in matches:
            line = source.count("\n", 0, m.start()) + 1
            if m.lastgroup == "comment":
                raw = m.group()
                text = raw[2:-2] if raw.startswith("/*") else raw[2:]
                comments.extend((line + i, s.lstrip(" *")) for i, s in enumerate(text.splitlines()))
            else:
                tokens.append((m.group(), line, m.start(), m.end(), m.lastgroup))
        self.comments(comments)
        if self.generated:
            return
        values = [t[0] for t in tokens]
        pairs = {}
        stack = []
        for i, token in enumerate(tokens):
            v, line, start, end, kind = token
            if v in ("(", "{", "["):
                stack.append(i)
            elif v in (")", "}", "]") and stack:
                opening = stack.pop()
                pairs[opening] = i
                pairs[i] = opening
            if kind == "string":
                literal = v[1:-1]
                target = values[i-2].strip("\"'") if i >= 2 and values[i-1] in ("=", ":") else ""
                self.literal(line, literal, "" if v.startswith("`") and "${" in v else target)
                if i >= 2 and values[i-1] == "(" and (values[i-2].endswith("Error") or values[i-2] in ("error", "reject")) and values[i+1:i+2] == [")"] and self.matches(self.config["generic_error_pattern"], literal):
                    self.add(line, "generic-error")
        for i, token in enumerate(tokens):
            v, line, start, end, kind = token
            if v == "catch":
                opening = i + 1
                if opening < len(tokens) and values[opening] == "(":
                    opening = pairs.get(opening, opening) + 1
                if opening < len(tokens) and values[opening] == "{" and opening in pairs:
                    closing = pairs[opening]
                    body = " ".join(values[opening+1:closing])
                    body_tokens = values[opening+1:closing]
                    if not body_tokens:
                        self.add(line, "empty-handler")
                    elif self.matches(cfg["fallback_pattern"], body.strip()) and not any(t in cfg["handler_signals"] for t in body_tokens):
                        self.add(line, "silent-fallback")
            if v == "catch" and i and values[i-1] == ".":
                closing = pairs.get(i+1)
                if closing:
                    args = values[i+2:closing]
                    if "=>" in args or "function" in args:
                        if "=>" in args:
                            begin = args.index("=>") + i + 3
                        else:
                            begin = next((j for j in range(i+2, closing) if values[j] == "{"), closing)
                        finish = closing
                        if begin < closing and values[begin] == "{":
                            finish = pairs.get(begin, closing)
                            begin += 1
                        body = " ".join(values[begin:finish])
                        if not body:
                            self.add(line, "empty-handler")
                        elif self.matches(cfg["fallback_pattern"], body):
                            self.add(line, "silent-fallback")
            if v == "{":
                closing = pairs.get(i)
                if closing is None:
                    continue
                prev = values[i-1] if i else ""
                is_function = prev == "=>"
                if prev == ")":
                    opening = pairs.get(i-1, i-1)
                    prefix = values[max(0, opening-2):opening]
                    is_function = "function" in prefix or (opening >= 1 and values[opening-1] not in ("if", "for", "while", "switch", "catch", "with") and bool(prefix))
                if is_function:
                    body = " ".join(values[i+1:closing])
                    if any(self.matches(p, body) for p in cfg["stub_body_patterns"]):
                        self.add(line, "stub-body")
            if v in ("if", "while") and values[i+1:i+4] in (["(","false",")"], ["(","0",")"]):
                self.add(line, "dead-code")
            if v in cfg["terminators"]:
                j = i + 1
                while j < len(tokens) and values[j] not in (";", "}"):
                    if values[j] in ("(", "[", "{") and j in pairs:
                        j = pairs[j]
                    j += 1
                if j + 1 < len(tokens) and values[j] == ";" and values[j+1] not in ("}", "case", "default"):
                    # A terminator inside an unbraced conditional does not end its enclosing block.
                    boundary = i-1
                    while boundary >= 0 and values[boundary] not in ("{", "}", ";"):
                        boundary -= 1
                    if i == boundary + 1:
                        self.add(tokens[j+1][1], "dead-code")

    def scan(self, path, display=None):
        self.path = display or path.as_posix()
        source = path.read_text(encoding="utf-8")
        self.ignored = set()
        if path.suffix == ".py":
            self.python(source)
        elif path.suffix == ".html":
            # Preserve original line numbers without parsing CSS or HTML as JavaScript.
            for match in re.finditer(self.config["javascript"]["script_pattern"], source):
                self.javascript("\n" * source.count("\n", 0, match.start(1)) + match.group(1))
        else:
            self.javascript(source)


def scan_path(path, config):
    checker = Checker(config)
    path = Path(path)

    def walk(directory):
        for child in sorted(directory.iterdir()):
            if child.is_symlink() or child.name in config["exclude_dirs"]:
                continue
            if any(fnmatch.fnmatch(child.relative_to(path).as_posix(), p) or fnmatch.fnmatch(child.name, p) for p in config["exclude_globs"]):
                continue
            if child.is_dir():
                yield from walk(child)
            elif child.suffix in config["extensions"]:
                yield child

    if (any(part in config["exclude_dirs"] for part in path.parts)
            or path.is_symlink() or any(p.is_symlink() for p in path.parents)):
        return []
    if not path.exists():
        raise FileNotFoundError()
    files = walk(path) if path.is_dir() else [path]
    for file in files:
        if file.suffix in config["extensions"]:
            checker.scan(file)
    return sorted(checker.findings, key=lambda f: (f["file"], f["line"], f["rule"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--json", action="store_true", help="emit JSON findings")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text())
        findings = scan_path(args.path, config)
    except (OSError, SyntaxError, ValueError, KeyError, TypeError, re.error, tokenize.TokenError) as error:
        # Parse errors may contain source text; never echo exception contents.
        print("antislop: unable to scan input or load configuration (" + type(error).__name__ + ")", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        for f in findings:
            print(f"{f['file']}:{f['line']}:{f['rule']}:{f['message']}")
    return int(any(f["severity"] == "error" for f in findings))


if __name__ == "__main__":
    sys.exit(main())
