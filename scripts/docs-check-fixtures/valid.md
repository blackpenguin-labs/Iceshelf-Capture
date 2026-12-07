# Valid links fixture

Every link here must pass scripts/check-docs.sh --self-test.

- [file](target.md), [heading](target.md#setup), [duplicate heading](target.md#setup-1)
- [code and punctuation](target.md#iceshelf-capture-apply-and-resume-s1b3),
  [symbols](target.md#journal--resume--notes)
- [same file](#valid-links-fixture), [reference style][ref],
  [parent path](../docs-check-fixtures/target.md), [HTML id](target.md#custom-anchor)
- [web links are not checked offline](https://example.invalid/), <mailto:nobody@example.invalid>

Links in code are examples, not links: `[inline](missing-inline.md)`

```markdown
[fenced](missing-fenced.md)
```

[ref]: target.md#setup
