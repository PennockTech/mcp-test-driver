# 0026: `${ref}` in a tool line sends the value it names; nothing else in a tool line changes

Status: Accepted (2026-12-23)

## Context

Paging and chaining need a value from one result in the next call
(`cursor=` from the last page).  Tool lines already accept any text, so
a bare `$5` may be a price someone sends today; expansion must not
change what an existing line means.

## Decision

- Only the braced form expands, and only in the string values of a tool
  line's arguments, after they are parsed (key=value, relaxed `{}` or
  JSON).  Keys never expand.  Builtin `/` commands take bare references
  (decision 0024) and do not expand `${}`.
- Inside the braces is a reference from decision 0024; its leading `$`
  may be left out: `${.nextCursor}`, `${3.items[0]}`, `${x}`, `${-1}`.
- By value: an argument that is one `${ref}` and nothing else becomes
  that value, of its own type, so `item=${x.items[0]}` sends the object.
  Within longer text a string is spliced in as itself and anything else
  as compact JSON.
- `$${` is a literal `${`.
- A reference that fails stops the line before anything is sent, naming
  the argument; `:keys` and `$MCP` subtrees cannot be sent.
- References resolve when the line runs, so `${.x}` is the newest result
  at that moment.

## Consequences

- A tool line containing `${` that was meant literally now needs `$${`.
- A quoted `"${x.n}"` still sends a number; to send text, put other text
  around it or convert the value outside (a pipe).
- Tab completes inside an open `${`.
- Tests: `tests/test_expand.py`.
