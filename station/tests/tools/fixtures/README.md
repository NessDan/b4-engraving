# Fixtures for `test_tools_ezcad_import.py`

**These files are synthetic. They do not come from a real machine.** Claude wrote them on
2026-11-15 from the formats described in `docs/research/05-ezcad-config-formats.md`, a report
that no second agent has checked. The values are the ones that report predicts for a B4 with the
110 mm lens (its "B4" column), not values anyone has read from our machine's USB stick.

| File | Stands in for |
|---|---|
| `markcfg7.synthetic.txt` | `110mm\plug\markcfg7` (EZCAD2's machine configuration) |
| `MarkParam.synthetic.lib` | `110mm\PARAM\MarkParam.lib` (EZCAD2's pen library) |

The names end in `.synthetic.*` on purpose: the repo's `.gitignore` excludes every file named
`markcfg7` and every `*.cor`, so that the machine's real files never end up in Git. The tests copy
these files into a temporary folder under the real names, and build the `.cor` file there byte
for byte (the integer layout, 33,840 bytes, as in `tests/lmc/test_lmc_corfile.py`).

Odd inputs (byte order mark, CRLF, GBK and Latin-1 bytes, UTF-16, repeated keys, garbage) are
made inside the tests from bytes, because Git normalizes line endings in text files here.

`PSW` holds an obviously fake value; the importer must never print it.
