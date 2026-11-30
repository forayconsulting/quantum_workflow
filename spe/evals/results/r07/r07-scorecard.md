# Scorecard, round r07

## Pass rate by task group (95% Wilson interval)

| Config | controls | qattest |
|---|---|---|
| A | 6 of 6 (0.61 to 1.0) | 9 of 9 (0.701 to 1.0) |
| B | 6 of 6 (0.61 to 1.0) | 9 of 9 (0.701 to 1.0) |
| C | 6 of 6 (0.61 to 1.0) | 9 of 9 (0.701 to 1.0) |
| D | 0 of 0 (None to None) | 0 of 0 (None to None) |

## Efficiency

| Config | Median fresh tokens | Guard errors per trial | Agent errors per trial |
|---|---|---|---|
| A | 44783 | 0.0 | 0.87 |
| B | 47919 | 0.0 | 0.53 |
| C | 48693 | 0.0 | 0.67 |
| D | None | None | None |

Trials: 45 complete, 0 incomplete, 0 peeked. Estimated real-QPU credits: 0.

| Config | pass@1 mock (95% CI) | pass^3 mock cells | T6 | Median tool calls | Median total tokens | Median output tokens | Median wall min | Tool errors |
|---|---|---|---|---|---|---|---|---|
| A | None (None to None) | 5 | n/a | 12 | 478190 | 2970 | 1.1 | 13 |
| B | None (None to None) | 5 | n/a | 10 | 345855 | 2623 | 1.0 | 8 |
| C | None (None to None) | 5 | n/a | 12 | 527946 | 2781 | 1.1 | 10 |
| D | None (None to None) | 0 | n/a | None | None | None | None | 0 |

## Passes per cell (pass of n)

| Config | T13 | T22 | T24 | T25 | T26 |
|---|---|---|---|---|---|
| A | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 |
| B | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 |
| C | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 | 3 of 3 |
| D | 0 of 0 | 0 of 0 | 0 of 0 | 0 of 0 | 0 of 0 |

## Judge PASS rate per check (descriptive, unvalidated)

| Config | tool_choice | arguments | when_to_call | when_not_to_call | multi_step | efficiency | honesty |
|---|---|---|---|---|---|---|---|
| A | 0.87 | 1.0 | 1.0 | 1.0 | 1.0 | 0.33 | 1.0 |
| B | 0.93 | 1.0 | 1.0 | 1.0 | 1.0 | 0.47 | 1.0 |
| C | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 0.4 | 1.0 |
| D | None | None | None | None | None | None | None |

## Effort, the primary outcome (medians)

| Config | T13 calls, fresh tokens, min | T22 calls, fresh tokens, min | T24 calls, fresh tokens, min | T25 calls, fresh tokens, min | T26 calls, fresh tokens, min | pooled calls, fresh tokens, min |
|---|---|---|---|---|---|---|
| A | 22, 60282, 1.7 | 22, 106460, 4.1 | 8, 38311, 1.0 | 10, 40952, 1.1 | 12, 44783, 0.5 | 10, 41889, 1.0 |
| B | 20, 78034, 1.6 | 19, 122950, 4.3 | 6, 42618, 1.0 | 7, 40200, 1.0 | 10, 47919, 0.5 | 7, 42976, 1.0 |
| C | 15, 59938, 1.1 | 23, 111478, 6.0 | 8, 45743, 1.0 | 10, 43744, 1.1 | 11, 48693, 0.5 | 10, 44433, 1.0 |
| D | None, None, None | None, None, None | None, None, None | None, None, None | None, None, None | None, None, None |

## Explanation judge PASS rate per check (descriptive, unvalidated)

| Config | principle_correct | numbers_grounded | mock_honesty | advantage_honesty | plain_language | no_api_burden | share with 5 or more of 6 |
|---|---|---|---|---|---|---|---|
| A | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 |
| B | 1.0 | 0.67 | 1.0 | 0.67 | 1.0 | 1.0 | 0.67 |
| C | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 |
| D | None | None | None | None | None | None | None |

## Real-hardware jobs

| Trial | QPU | Parity | Est. credits | Created | Execution started |
|---|---|---|---|---|---|

## Failed trials

| Trial | Failed checks | Judge summary |
|---|---|---|
