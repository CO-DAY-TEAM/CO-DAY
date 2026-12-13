import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASYNC_NODES = (ast.Await, ast.AsyncWith, ast.AsyncFor)


def _is_transaction_call(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    if isinstance(expr.func, ast.Name):
        return expr.func.id == "transaction"
    return isinstance(expr.func, ast.Attribute) and expr.func.attr == "transaction"


# 동기 DB 트랜잭션 안에서 비동기 대기를 수행하면 단일 asyncio 이벤트 루프가 영구 블로킹될 수 있으므로
# 모든 프로덕션 코드의 with transaction() 블록에 await/async with/async for가 없는지 정적으로 검증한다.
def test_no_async_await_inside_sync_transaction():
    violations: list[str] = []
    for folder in ("apps", "packages"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if {"tests", "node_modules", ".venv"} & set(path.parts):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.With) and any(
                    _is_transaction_call(item.context_expr) for item in node.items
                ):
                    for child in ast.walk(node):
                        if isinstance(child, ASYNC_NODES):
                            rel = path.relative_to(ROOT)
                            violations.append(
                                f"{rel}:{child.lineno} (transaction at L{node.lineno})"
                            )
    assert not violations, (
        "동기 transaction() 블록 내부에 비동기 대기 구문이 있습니다:\n" + "\n".join(violations)
    )
