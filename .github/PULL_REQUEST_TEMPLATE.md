## What changed and why?

Related issue, scope, before/after behavior and rollback:

## Evidence

List commands, results, skipped checks and required hardware. Remove secrets, private paths and proprietary data.

- [ ] Regression test and `python -u -m unittest discover -s tests -p "test_*.py"`
- [ ] `python -u -m tests.evals.runner --split all`
- [ ] `ruff check --no-cache --target-version py310 --select F401,F811,F821,F841 opticbench/`
- [ ] `node --check web/app.js` and relevant UI checks
- [ ] `python scripts/build_release.py --no-catalog --verify-extract` on a clean checkout
- [ ] Documentation and changelog updated, or not applicable with reason

## Review invariants

- [ ] LLM proposes, numerical code searches, host certifies. Missing data is not zero.
- [ ] Frozen conditions, exposure history, evidence, diagnostic floors and comparison rules remain enforceable.
- [ ] No permission widening, blind replay of uncertain writes or bypass of Zemax ownership and baseline checks.
- [ ] No secrets, private fixtures, generated archives or unrelated changes.
