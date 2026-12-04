"""Walk Jinja children with the local names visible at each reference."""

from collections.abc import Callable

from jinja2 import nodes


def bound_names(target: nodes.Node) -> set[str]:
    if isinstance(target, nodes.Name):
        return {target.name}
    return {name.name for name in target.find_all(nodes.Name)}


def visit_scoped_children(
    node: nodes.Node, local: set[str], visit: Callable[[nodes.Node, set[str]], None]
) -> None:
    if isinstance(node, nodes.For):
        visit(node.iter, local)
        inner = local | {"loop"} | bound_names(node.target)
        if node.test is not None:
            visit(node.test, inner)
        for child in node.body:
            visit(child, inner)
        otherwise = local.copy()
        for child in node.else_:
            visit(child, otherwise)
        return
    if isinstance(node, nodes.If):
        visit(node.test, local)
        # Assignments are guaranteed afterwards only when all paths bind them.
        paths = []
        for body in (
            node.body,
            *(branch.body for branch in node.elif_),
            node.else_,
        ):
            branch_scope = local.copy()
            for child in body:
                visit(child, branch_scope)
            paths.append(branch_scope)
        for branch in node.elif_:
            visit(branch.test, local)
        local.update(set.intersection(*paths))
        return
    if isinstance(node, nodes.With):
        inner = local.copy()
        for target, value in zip(node.targets, node.values):
            visit(value, local)
            inner.update(bound_names(target))
        for child in node.body:
            visit(child, inner)
        return
    if isinstance(node, nodes.AssignBlock):
        inner = local.copy()
        for child in node.body:
            visit(child, inner)
        if node.filter is not None:
            visit(node.filter, inner)
        local.update(bound_names(node.target))
        return
    if isinstance(node, nodes.Assign):
        visit(node.node, local)
        local.update(bound_names(node.target))
        return
    if isinstance(node, (nodes.Scope, nodes.FilterBlock, nodes.Block)):
        local = local.copy()
    for child in node.iter_child_nodes():
        visit(child, local)
