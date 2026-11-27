---
name: YARA rules
description: Write and review YARA rules for malware detection.
---

When asked for a YARA rule:

- Base strings on stable, sample-specific artifacts (unique strings, code sequences, configuration markers), not on packer stubs or common library code.
- Use `meta` with author, date (ISO 8601), description, reference hash(es) and a TLP level if given.
- Prefer hex patterns with wildcards/jumps over fragile literal offsets; add `nocase`/`wide` only when justified.
- Gate the condition on the file type (e.g. `uint16(0) == 0x5A4D`) and a reasonable `filesize` bound.
- State the expected false-positive risk and how to test the rule (`yara -s rule.yar sample`).
