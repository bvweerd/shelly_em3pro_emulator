---
name: run-tests
description: Run the full test suite and provide a summary
---

# Run tests

1. Run `pytest --cov=src --cov-report=term-missing`.
2. Report how many passed, failed and were skipped, and the coverage.
3. For each failure give the error, the relevant traceback lines and a proposed
   fix. Do not weaken a test to make it pass.
