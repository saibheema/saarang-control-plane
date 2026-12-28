"""Shared static checks for assertions in generated Python test methods."""
import ast


def has_assertion(method):
    """Find a real assertion in an executable path, excluding nested definitions."""
    stack = list(reversed(method.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Return, ast.Raise)):
            return False
        if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
            stack.extend(reversed(node.body if node.test.value else node.orelse))
            continue
        if isinstance(node, ast.Assert):
            if not isinstance(node.test, ast.Constant):
                return True
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if (isinstance(call.func, ast.Attribute) and call.func.attr.startswith("assert")
                    and isinstance(call.func.value, ast.Name) and call.func.value.id == "self"):
                if call.args and not all(isinstance(arg, ast.Constant) for arg in call.args):
                    if len(call.args) < 2 or ast.dump(call.args[0]) != ast.dump(call.args[1]):
                        return True
        if isinstance(node, ast.Try):
            # Follow the ordinary path through the try suite. A handler alone
            # may never run, and cleanup is not evidence of the tested result.
            stack.extend(reversed(node.body))
        elif isinstance(node, ast.With):
            if any(isinstance(item.context_expr, ast.Call)
                   and isinstance(item.context_expr.func, ast.Attribute)
                   and item.context_expr.func.attr in ("assertRaises", "assertRaisesRegex", "assertWarns")
                   for item in node.items):
                return True
            stack.extend(reversed(node.body))
        elif isinstance(node, (ast.For, ast.While)) and not (
                isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and not node.test.value):
            stack.extend(reversed(node.body))
    return False
