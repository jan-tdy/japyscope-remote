# Keypad key legends (SparkFun COM-14662)

1:1 print-and-cut SVGs for the stock 3x4 keypad (`keypad-stickers-dark.svg`, `keypad-stickers-light.svg`). Each sheet holds 12 sets of all 12 keys laid out at the key pitch, a 10 mm scale bar, a `print` layer (artwork with 0.25 mm bleed) and a `cut` layer (magenta hairline at the key size). Text is outlined, so no fonts are needed.

Defaults follow the measured 8 x 6 mm key caps with 5 mm gaps (13 x 11 mm pitch). Check the scale bar after printing, measure your keypad, and regenerate if it differs:

    python3 make_stickers.py --key-w 8 --key-h 6 --pitch-x 13 --pitch-y 11

Legend meaning (`docs/CODES.md`): filled triangles jog the mount, hollow triangles move up/down in menus (7 also changes jog speed), `3` forces a full refresh, `5` is OK, `9` is back, the small letters are the SmartSearch T9 cycle, `0` also types a space on a quick repeat, FN2 cancels in SmartSearch.
