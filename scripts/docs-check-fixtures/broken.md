# Broken links fixture

Each link below must fail scripts/check-docs.sh --self-test (5 errors).

- [missing file](missing.md)
- [missing heading](target.md#no-such-heading)
- [duplicate suffix out of range](target.md#setup-2)
- [missing reference target][bad]
- [missing same-file heading](#nothing-here)

[bad]: target.md#missing-reference
