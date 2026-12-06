#!/usr/bin/env python3
"""code_outline.py — оглавление .py-файла и поиск вызовов по AST (только stdlib).

Запуск: py -3 -X utf8 code_outline.py <file.py> [--find <substr>] [--callers <name>]
  (по умолчанию)   L<start>-L<end>  <kind> <qualname>(<args>) — оглавление class/def
  --find <substr>  оглавление, отфильтрованное по подстроке без учёта регистра
  --callers <nm>   L<line>  <scope>  <сниппет> — строки, где по AST встречается вызов
                   или упоминание имени/атрибута <nm> (ast.Call / ast.Name / ast.Attribute)
"""
import argparse
import ast
import sys
from pathlib import Path

SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def format_args(a: ast.arguments) -> str:
    """ast.arguments -> строка списка аргументов с дефолтами."""
    pos = list(a.posonlyargs) + list(a.args)
    defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    parts = [x.arg if d is None else f"{x.arg}={ast.unparse(d)}" for x, d in zip(pos, defaults)]
    if a.posonlyargs:
        parts.insert(len(a.posonlyargs), "/")
    if a.vararg:
        parts.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        parts.append("*")
    parts += [x.arg if d is None else f"{x.arg}={ast.unparse(d)}"
              for x, d in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    return ", ".join(parts)


def outline(tree: ast.AST) -> list:
    """Список (lineno, end_lineno, kind, qualname, args) для class/def/async def."""
    items = []

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, SCOPE_NODES):
                qual = f"{prefix}.{ch.name}" if prefix else ch.name
                if isinstance(ch, ast.ClassDef):
                    items.append((ch.lineno, ch.end_lineno, "class", qual,
                                  ", ".join(ast.unparse(b) for b in ch.bases)))
                else:
                    kind = "async def" if isinstance(ch, ast.AsyncFunctionDef) else "def"
                    items.append((ch.lineno, ch.end_lineno, kind, qual, format_args(ch.args)))
                walk(ch, qual)
            else:
                walk(ch, prefix)  # def внутри if/try на верхнем уровне

    walk(tree, "")
    return sorted(items)


def callers(tree: ast.AST, name: str, lines: list) -> list:
    """Строки 'L<line>  <scope>  <сниппет>' с вызовом/упоминанием name."""
    hits = {}  # (lineno, col_offset) -> scope

    def visit(node, scope):
        for ch in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(ch, SCOPE_NODES):
                child_scope = ch.name if scope == "<module>" else f"{scope}.{ch.name}"
            f = ch.func if isinstance(ch, ast.Call) else ch
            if (isinstance(f, ast.Name) and f.id == name) or \
               (isinstance(f, ast.Attribute) and f.attr == name):
                hits.setdefault((ch.lineno, ch.col_offset), scope)
            visit(ch, child_scope)

    visit(tree, "<module>")
    return [f"L{ln}  {scope}  {lines[ln - 1].strip()[:120]}"
            for (ln, _c), scope in sorted(hits.items()) if 0 < ln <= len(lines)]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Оглавление .py-файла и поиск вызовов по AST.")
    p.add_argument("file", help="путь к .py-файлу")
    p.add_argument("--find", metavar="SUBSTR", help="фильтр оглавления (без учёта регистра)")
    p.add_argument("--callers", metavar="NAME", help="строки с вызовом/упоминанием NAME")
    args = p.parse_args(argv)

    path = Path(args.file)
    if not path.is_file():
        print(f"error: файл не найден: {path}", file=sys.stderr)
        return 1
    if path.suffix.lower() != ".py":
        print(f"error: не .py-файл: {path}", file=sys.stderr)
        return 1
    try:
        text = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(text, filename=str(path))
    except (OSError, UnicodeDecodeError) as e:
        print(f"error: не удалось прочитать {path}: {e}", file=sys.stderr)
        return 1
    except SyntaxError as e:
        print(f"error: синтаксическая ошибка в {path}: {e}", file=sys.stderr)
        return 1

    if args.callers:
        rows = callers(tree, args.callers, text.splitlines())
    else:
        rows = []
        for start, end, kind, qual, a in outline(tree):
            sig = f"{qual}({a})" if (a or kind != "class") else qual
            rows.append(f"L{start}-L{end}  {kind} {sig}")
        if args.find:
            rows = [r for r in rows if args.find.lower() in r.lower()]
    for row in rows:
        print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
