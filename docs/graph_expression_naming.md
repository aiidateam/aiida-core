# Graph expression naming

Use **supported Python syntax in graph bodies** for the user-facing feature, rather than *inline Python*.
AiiDA lowers a subset of Python syntax to graph operations; it does not execute a graph body as unrestricted Python.

## Source expressions and lowered values

| Role | Type |
| --- | --- |
| Any resolved source expression, before wiring and scheduling | `source_ir.Expr` |
| Source node with Python semantics, such as `+`, a comprehension, or a conditional expression | `source_ir.PythonExpr` |
| Source node with AiiDA semantics, such as a task call or a read from a graph wire | `source_ir.GraphExpr` |
| Lowered tree that computes a value without launching a task | `expressions.ValueExpr` |
| Graph step that evaluates a `ValueExpr` | `ir.ExprStep` |

`PythonExpr` and `GraphExpr` describe the **outer node**, not the whole subtree.
Their child expressions can be `Expr` values from either family, subject to the rules of the enclosing node.
For example, in `read_value() + 1`, the addition belongs to `PythonExpr` and its left operand is a `ProcessCallExpr` belonging to `GraphExpr`.
A call can also receive a Python expression as an argument, as in `consume(value=offset + 1)`.
Mixed trees do not need a third expression family.
A graph-specific form such as `partial`, `catch`, or `alias` belongs in `GraphExpr` if it needs its own source expression node.

The expression trees below show union membership, not inheritance.

```text
source_ir.Expr
├── PythonExpr
│   ├── Literal, LocalBinding
│   ├── PythonOperation, PythonUnaryOperation
│   ├── PythonComparison, PythonComparisonChain
│   ├── PythonNot, PythonBoolean, PythonConditional
│   ├── BoundApplication, BoundComprehension
│   └── FormatValue[Expr], MemberCall[Expr], MemberAccess[Expr]
└── GraphExpr
    └── BindingReference, FieldSelection, ProcessCallExpr

expressions.ValueExpr
├── Literal, Reference
├── BinaryOperation, UnaryOperation
├── Comparison, ComparisonChain
├── NotOperation, BooleanOperation, Conditional
├── Comprehension[ValueExpr], Application[ValueExpr]
└── FormatValue[ValueExpr], MemberCall[ValueExpr], MemberAccess[ValueExpr]

ir.GraphStep
└── ExprStep
    └── expression: ValueExpr
```

Lowering schedules `read_value()` as a process call and puts the addition in an `ExprStep`, where the left operand is a reference to the task result.
`Comprehension[Expr]` and `Comprehension[ValueExpr]` use the same generic node shape; its type parameter describes the operands, not the expression family.
Serialized graph IR tags are unchanged.

## Conditional expression versus branch control

`PythonConditional` represents the source expression in `consume(value=1 if flag else 0)`.
It lowers to a `Conditional` within a value expression tree, and only the selected arm is evaluated.
Task calls are not allowed in either arm of a conditional expression.

`BranchControl` is a `GraphStep`: it represents an `if` statement and can schedule tasks in the selected branch.
