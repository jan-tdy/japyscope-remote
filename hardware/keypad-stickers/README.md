# Keypad key legends (SparkFun COM-14662)

`keypad-stickers-{dark,light}.stencilcraft` are native StencilCraft projects (format v2) on an A4 page: the legends are filled shapes in a Print-then-cut operation, the printed background extends `--bleed` mm past the contour, one unpainted rounded-rectangle contour per key is in a Cut operation, and everything stays inside the Print & Cut registration marks (`--mark-safe`, `--page-w`, `--page-h`). The SVG sheets below carry the same artwork for other tools.

1:1 print-and-cut SVGs for the stock 3x4 keypad (`keypad-stickers-dark.svg`, `keypad-stickers-light.svg`). Each sheet holds 12 sets of all 12 keys laid out at the key pitch, a 10 mm scale bar, a `print` layer (artwork with 0.25 mm bleed) and a `cut` layer (magenta hairline at the key size). Text is outlined, so no fonts are needed, and only `svg`/`g`/`rect`/`path` elements are used so strict importers (e.g. StencilCraft) accept the files.

Defaults follow the measured 8 x 6 mm key caps with 5 mm gaps (13 x 11 mm pitch). Check the scale bar after printing, measure your keypad, and regenerate if it differs:

    python3 make_stickers.py --key-w 8 --key-h 6 --pitch-x 13 --pitch-y 11

Each key carries its function in red (MENU, JOG with a direction, REFRESH, OK, BACK, CANCEL, SPACE, DELETE), the digit, and the SmartSearch T9 letters (`docs/CODES.md`). Hollow triangles move up/down in menus (7 also changes jog speed), `0` types a space on a quick repeat, FN2 cancels in SmartSearch.
