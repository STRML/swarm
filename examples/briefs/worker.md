# Brief: Track 1 - `lexer` (Zero-Copy Tokenizer)

## Goal
Implement a zero-copy tokenizer in `src/lexer.py` with byte-offset spans and full UTF-8 test coverage.

## Workspace & branch
- Workspace: `/path/to/repo-worktrees/lexer`
- Branch: `thebees/lexer` (branched off `main`)
- Files you own: `src/lexer.py`, `tests/test_lexer.py` (do not edit files outside this scope)

## Requirements
1. Keep public token types in `src/tokens.py` unchanged.
2. `Token.span` uses byte offsets `(start, end)` relative to the UTF-8 buffer.
3. Handle BOM, unclosed string literals, and multi-byte CJK/emoji identifiers cleanly without panicking.

## Verification
Run:
```bash
pytest tests/test_lexer.py -v
```

## Done criteria
- All new and existing tests pass.
- Commit cleanly on `thebees/lexer` (do not push or merge).
- Post `--kind done` to `@coordinator` with your branch, full commit SHA, and test output (pass `--doing "ready for verification"` on `thebees send` to update status in the same call instead of a separate `thebees state` turn).
- Stay ready for any `CHANGES_NEEDED` fix round from the verification panel; when no action is requested, stay silent (`NO_REPLY`).
