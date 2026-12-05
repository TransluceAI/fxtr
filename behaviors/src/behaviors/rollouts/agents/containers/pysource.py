"""Preparing Python source for injection into arbitrary containers.

Both tunnel directions run a small stdlib-only Python script *inside* a container (the listener,
the dialer). Their sources are kept comment-rich and typed for maintainers, then stripped on the
way in — see `strip_python_source`.
"""

import ast


def strip_python_source(source: str) -> str:
    """Strip comments, docstrings, and type annotations from Python source before injection.

    Two goals: shrink the injected script's eval-awareness footprint (none of the narrating
    comments or docstrings reach the container) and widen interpreter compatibility (dropping
    annotations avoids evaluating modern annotation syntax on old container Pythons, so the
    shipped script runs on any Python 3). Parsing to an AST already drops comments; docstrings and
    annotations have to be removed explicitly.
    """

    class _Scrubber(ast.NodeTransformer):
        @staticmethod
        def _drop_docstring(
            node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
        ) -> None:
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body.pop(0)
            if not body:
                body.append(ast.Pass())

        def visit_Module(self, node: ast.Module) -> ast.Module:
            self.generic_visit(node)
            self._drop_docstring(node)
            return node

        def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
            self.generic_visit(node)
            self._drop_docstring(node)
            return node

        def _visit_function(
            self, node: ast.FunctionDef | ast.AsyncFunctionDef
        ) -> ast.FunctionDef | ast.AsyncFunctionDef:
            self.generic_visit(node)
            self._drop_docstring(node)
            node.returns = None
            args = node.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                arg.annotation = None
            if args.vararg is not None:
                args.vararg.annotation = None
            if args.kwarg is not None:
                args.kwarg.annotation = None
            return node

        def visit_FunctionDef(
            self, node: ast.FunctionDef
        ) -> ast.FunctionDef | ast.AsyncFunctionDef:
            return self._visit_function(node)

        def visit_AsyncFunctionDef(
            self, node: ast.AsyncFunctionDef
        ) -> ast.FunctionDef | ast.AsyncFunctionDef:
            return self._visit_function(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AnnAssign | ast.Assign | None:
            self.generic_visit(node)
            if node.value is None:
                return None  # a bare `x: T` declaration carries no runtime behavior
            return ast.Assign(targets=[node.target], value=node.value)

    tree = _Scrubber().visit(ast.parse(source))
    ast.fix_missing_locations(tree)
    return ast.unparse(tree)
