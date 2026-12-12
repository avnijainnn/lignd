# Lignd web app (paper-collage edition)

`index.html` is the whole product in one file: the landing page and the working demo
(incidents, recovery, walkthrough, try a call, client report, business rules, audit trail,
regression tests, one-off exceptions). Open it in any current browser; no server needed.

The verification logic is unchanged from `demo/lignd-demo.html` (a JS port of the Python
server in `app/`). Only the presentation changed:

- `src/home.js`: the new home view (cut-out headline, type-a-promise desk, lawn of live
  incident slips, steps, scope stickers) and its interactions.
- `src/home.css`: styles for the home view (all classes prefixed `h-`).
- `src/reskin.css`: the paper-and-ink theme applied across every app screen.

These three files are already inlined in `index.html`; they are kept here for editing.

## Tests

    node tests/workflows.test.js 1360 900
    node tests/workflows.test.js 390 844

Run these commands from `web/` with Playwright and Chromium installed. Each run checks the website and demo
offer, then exercises the workflows through real clicks. A failed assertion produces a nonzero exit code.
