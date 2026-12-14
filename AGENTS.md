## Workspace Guideline

- DO NOT USE `/tmp` for temporary storage, because your have limited RAM. Use `./tmp` instead.
- Preserve intermediate analysis files for follow-up work in `./analysis`.
- Use `./tmp` for disposable files such as download caches and scratch work. Clean these temporary files when they are no longer needed.
- Contain all your work in designated session workspace.
- See `COMMITS.md` for git commit message guidelines.

## General Guideline

- Search online for documents before taking action or if you are uncertain about something.
- Do not preserve backward compatibility. Remove obsolete paths instead of adding compatibility layers, fallbacks, or migrations.
- Prefer simple implementation that meets the requirements. Avoid speculative abstractions, configuration, and indirection.
- Keep components modular and concerns clearly separated.
- Prefer established, well-maintained libraries when they reduce overall complexity or improve reliability. Do not reimplement common functionality without a clear reason.
- Lean on the dependencies already in the project before writing your own implementation or adding packages. Do not assume a library lacks a capability without checking its documentation and types.
- Make architectural decisions for the long term. Do not accept a stopgap that only works for now and is meant to be replaced later.
- If you are DeepSeek, try creating teammate instead of subagents.
- If you are GPT, create sub-agents with gpt-6.2-sol (high) if not specified.

## Writing Style

在回答中，禁止使用“不能/不等于/不把/不是/不能看作”等类似内容进行边界限定，除非我明确关心此处的边界。

## Testing

- Inspect existing coverage first. Prefer updating an existing test over adding another test for the same behavior.
- Add tests only for meaningful coverage gaps. Keep the smallest set that provides confidence; test count and coverage percentage are not goals.
- Test module contracts rather than implementation details. Avoid tests that mirror the code, assert private call sequences, or repeat the same guarantee at multiple layers without a distinct risk.
- Run focused tests first. Run broader checks when required by the task or justified by integration risk; repeat them only after relevant changes or new evidence. Report what was run and any remaining validation gaps.
- Don't write tests that make assumption or mock behavior of external services. Test relevant code in real environment.
