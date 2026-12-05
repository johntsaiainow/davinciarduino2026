# FatFs

ChaN FatFs R0.16, patch 2, from the Zephyr FatFs mirror. The upstream license appears at the top of `src/ff.c`.

- `ff.c` upstream blob `739077c068e298eb96e40b40de53b1710c988cc1`
- `ff.h` upstream blob `ef678fb7a685d6bf0da807f0edbdec8b45b47250`
- `diskio.h` upstream blob `c3cda9661e5f9f1b5d3080dd3cb4692896ee8549`
- `ffconf.h` upstream blob `05c0b72321618448061ae2d9727187b8d878eed3`

Line endings use LF. The configuration enables volume-label reads, selects code page 437, uses fixed FAT metadata timestamps, and aligns the FatFs sector buffer to four bytes. Event timestamps belong in the file contents.
