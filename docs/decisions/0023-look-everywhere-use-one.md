# 0023: Every way to find a card is looked at and reported; precedence only picks the one used

Status: Accepted (2026-12-23)

## Context

MCP's Server Card extension looks for an AI Catalog in one place,
`/.well-known/ai-catalog.json`, and for card entries directly in it.  The
[ai-catalog specification](https://github.com/Agent-Card/ai-catalog/blob/main/specification/ai-catalog.md)
(v0.9, a release candidate that MCP has not adopted) adds an HTTP `Link`
header and an HTML `<link>` element with `rel="ai-catalog"`, and catalogs
nested in catalogs.  It puts the links first and the well-known URL last.

A client may stop at the first card.  This is a diagnostic tool, for
seeing how a server looks from outside, so stopping would hide what
other clients find.

## Decision

- **Look at everything**, both at start-up (0022) and in `/server-card`
  and `--server-card`: MCP's locations, catalogs nested in the well-known
  one, and the `Link` header and the `<link>` elements in the head of the
  URL's own page and of the origin's front page.
- **Use one**, from the earliest route in this order that names an
  endpoint:
  1. MCP's locations: `<url>/server-card`, and the cards directly in the
     well-known catalog;
  2. catalogs nested in the well-known one;
  3. the `Link` header;
  4. the HTML `<link>` elements.

  Several servers in that route are listed, never guessed.  A later
  route that names something else is reported and changes nothing.
- **`--prefer-ai-catalog`** orders them as the draft does: 3, 4, 1, 2.
  It changes neither what is looked at nor what is labelled draft.
- **Say what is draft.**  Output and docs call the routes MCP lacks
  "draft ai-catalog".  A finding about anything reached by one is a note,
  never a warning or error: MCP does not hold a server to it.
- The limits of 0022 and 0008 hold: same origin only, no redirects, no
  credentials.  No URL is read twice.  For each start (the well-known
  catalog, the pages) at most 10 draft catalogs are read, nested at most
  4 deep, the specification's advice; at most 10 cards are fetched from
  catalogs on MCP's route and 10 on draft ones.  What a limit or rule
  leaves out is named.
- A draft catalog needs a valid `specVersion` of major version 0 or 1; a
  linked one also needs a JSON media type.

## Consequences

- MCP's answer wins unless the user asks for the draft's order.  **The
  default may change** if MCP adopts ai-catalog;
  `--no-prefer-ai-catalog` then keeps today's.
- A URL with no path always costs a GET of its page, and `--server-card`
  one or two.  A body is read only if it is HTML, since an MCP endpoint
  may answer with an endless event stream.
- Links in a page's body are ignored: other people may write there.
- If MCP adopts a route, it loses the draft label.
- Tested by `tests/test_cards.py::TestDraftRoutes` and
  `tests/test_links.py`.
