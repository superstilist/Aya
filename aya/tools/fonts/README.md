# Bundled font for `image_text`

`DejaVuSans.ttf` is a local fallback for the `image_text` tool. Pillow's bundled
default font is Aileron, which has no Cyrillic glyphs and renders Ukrainian,
Russian and other Cyrillic text as empty boxes. The tool first tries installed
DejaVu Sans / Noto Sans / Liberation Sans / Roboto fonts, then uses this copy.

Source: https://dejavu-fonts.github.io/ (package `fonts-dejavu-core`).
License: Bitstream Vera Fonts Copyright, see `LICENSE.txt` in this directory.
