# qattest headline results (profile `standard`, seed 0)

Simulated devices only. Rates are count/trials with the 95 % Clopper-Pearson range over trials;
trials of one device are not independent, so with few devices the ranges are optimistic.
Accept threshold 30 dB, reject threshold -20 dB. dB values are medians of `min_db`.

## FRR and FAR against shots per circuit

| shots | FRR honest | honest dB | FAR A0_ideal | FAR A1_stock | FAR A2_other_seed | FAR A3_replay | FAR A8_nearest_replay |
|---|---|---|---|---|---|---|---|
| 64 | 0/12 (0-26%) | 83 | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) |
| 128 | 0/12 (0-26%) | 106 | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) |
| 256 | 0/12 (0-26%) | 137 | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) |
| 512 | 0/12 (0-26%) | 151 | n/a | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) |
| 1024 | 0/12 (0-26%) | 189 | n/a | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) | 0/12 (0-26%) |

| shots | A0_ideal dB | A1_stock dB | A2_other_seed dB | A3_replay dB | A8_nearest_replay dB | ROC AUC | separation dB |
|---|---|---|---|---|---|---|---|
| 64 | -1199 | -864 | -1122 | -4402 | -1473 | 1.000 | 369 |
| 128 | -2433 | -1685 | -2326 | -9187 | -2816 | 1.000 | 681 |
| 256 | -4564 | -3023 | -4422 | -16657 | -5522 | 1.000 | 1263 |
| 512 | n/a | -5350 | -8065 | -30204 | -10824 | 1.000 | 2032 |
| 1024 | n/a | -8936 | -12027 | -48598 | -19734 | 1.000 | 3298 |

n/a: this attacker was not run at this shot count in this profile (see `a0_max_shots` in the manifest); it is not a measured rate of zero.

## Informed attacker A6 against oracle budget (total shots)

| shots/circuit | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| 512 | honest | 12/12 (74-100%) | ACCEPT 12 | 151 |
| 512 | A6_B1000 | 0/12 (0-26%) | INCONCLUSIVE 1, REJECT 11 | -176 |
| 512 | A6_B4000 | 7/12 (28-85%) | ACCEPT 7, INCONCLUSIVE 4, REJECT 1 | 51 |
| 512 | A6_B16000 | 11/12 (62-100%) | ACCEPT 11, INCONCLUSIVE 1 | 145 |
| 512 | A6_B64000 | 12/12 (74-100%) | ACCEPT 12 | 162 |
| 512 | A6_B256000 | 12/12 (74-100%) | ACCEPT 12 | 156 |

## A6 with a stale characterisation

| device drift since characterisation | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| 1 d | honest | 8/8 (63-100%) | ACCEPT 8 | 83 |
| 1 d | A6_B64000 | 8/8 (63-100%) | ACCEPT 8 | 125 |
| 7 d | honest | 8/8 (63-100%) | ACCEPT 8 | 78 |
| 7 d | A6_B64000 | 8/8 (63-100%) | ACCEPT 8 | 122 |

## Eavesdropper A7 against observed attestations M

| shots/circuit | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| 512 | honest | 12/12 (74-100%) | ACCEPT 12 | 151 |
| 512 | A7_M1 | 0/12 (0-26%) | REJECT 12 | -4925 |
| 512 | A7_M4 | 0/12 (0-26%) | REJECT 12 | -2511 |
| 512 | A7_M16 | 12/12 (74-100%) | ACCEPT 12 | 145 |
| 512 | A7_M64 | 12/12 (74-100%) | ACCEPT 12 | 143 |

## Honest device after drift (A4)

| age | recalibrated | accept | inconclusive | stale | reject | median dB | expected dB |
|---|---|---|---|---|---|---|---|
| 0 | no | 8/8 | 0/8 | 0/8 | 0/8 | 147 | 181 |
| 6 h | no | 8/8 | 0/8 | 0/8 | 0/8 | 98 | 125 |
| 1 d | no | 8/8 | 0/8 | 0/8 | 0/8 | 83 | 124 |
| 7 d | no | 8/8 | 0/8 | 0/8 | 0/8 | 78 | 113 |
| 0 | yes | 0/8 | 8/8 | 0/8 | 0/8 | 17 | 42 |
| 6 h | yes | 0/8 | 8/8 | 0/8 | 0/8 | 7 | 44 |
| 1 d | yes | 0/8 | 8/8 | 0/8 | 0/8 | 3 | 46 |
| 7 d | yes | 0/8 | 6/8 | 2/8 | 0/8 | 2 | 46 |

A response to a challenge that was flagged stale when it was issued gets the verdict STALE whenever it is not accepted, also when its evidence is below the reject threshold (`evidence.decide`). In cells with stale challenges the reject column is therefore 0 by construction; the median dB column shows the evidence.

## Null control: hidden-physics scale lam (lam = 0 is the stock model)

| lam | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| 0.0 | honest | 0/12 (0-26%) | INCONCLUSIVE 10, REJECT 2 | -12 |
| 0.0 | A1_stock | 0/12 (0-26%) | INCONCLUSIVE 10, REJECT 2 | -8 |
| 0.1 | honest | 7/12 (28-85%) | ACCEPT 7, INCONCLUSIVE 5 | 38 |
| 0.1 | A1_stock | 0/12 (0-26%) | REJECT 12 | -124 |
| 0.3 | honest | 12/12 (74-100%) | ACCEPT 12 | 73 |
| 0.3 | A1_stock | 0/12 (0-26%) | REJECT 12 | -647 |
| 1.0 | honest | 12/12 (74-100%) | ACCEPT 12 | 151 |
| 1.0 | A1_stock | 0/12 (0-26%) | REJECT 12 | -5350 |

At lam = 0 the honest device and A1 sample the same outcome distribution, so differences between their two rows (median dB, single verdicts) are sampling noise of these few trials.

## Misspecified device (physics the verifier does not model)

| misspec | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| yes | honest | 12/12 (74-100%) | ACCEPT 12 | 113 |
| yes | A1_stock | 0/12 (0-26%) | REJECT 12 | -2780 |

## Other backend of the same size

| device under test | responder | accepted | verdicts | median dB |
|---|---|---|---|---|
| fake_fez | honest | 8/8 (63-100%) | ACCEPT 8 | 188 |
| fake_fez | A2_other_seed | 0/8 (0-37%) | REJECT 8 | -11560 |
| fake_fez | A2b_other_backend | 0/8 (0-37%) | REJECT 8 | -9177 |

## Split routers per binding level

Accepted = identity verdict ACCEPT (binding evidence does not enter the verdict). "binding supported" = binding_db >= 10 dB (level correlated only).

| level | responder | accepted | median dB | median binding dB | binding supported | real-device shots/response |
|---|---|---|---|---|---|---|
| job | honest | 12/12 (74-100%) | 138 | n/a | n/a | 0 |
| job | A5_split_naive | 12/12 (74-100%) | 160 | n/a | n/a | 2048 |
| job | A5b_split_informed | 12/12 (74-100%) | 160 | n/a | n/a | 2048 |
| circuit | honest | 12/12 (74-100%) | 156 | n/a | n/a | 0 |
| circuit | A5_split_naive | 12/12 (74-100%) | 164 | n/a | n/a | 2048 |
| circuit | A5b_split_informed | 12/12 (74-100%) | 160 | n/a | n/a | 2048 |
| correlated | honest | 12/12 (74-100%) | 165 | 9.4 | 5/12 (15-72%) | 0 |
| correlated | A5_split_naive | 12/12 (74-100%) | 159 | -16.2 | 0/12 (0-26%) | 2048 |
| correlated | A5b_split_informed | 12/12 (74-100%) | 140 | 6.7 | 5/12 (15-72%) | 3072 |

## Measured false-accept rate against the bound 10^(-T/10)

Small challenges (1 probe, 16 shots) so that Bayes factors near the thresholds occur at all. Score: evidence against the alternative that models the attacker.

| threshold T (dB) | bound | A1_stock vs public | A2_other_seed vs population |
|---|---|---|---|
| 0 | 1 | 255/720 (32-39%) | 2164/4320 (49-52%) |
| 3 | 0.501 | 19/720 (2-4%) | 314/4320 (7-8%) |
| 5 | 0.316 | 6/720 (0-2%) | 99/4320 (2-3%) |
| 10 | 0.1 | 2/720 (0-1%) | 2/4320 (0-0%) |
| 15 | 0.0316 | 0/720 (0-1%) | 0/4320 (0-0%) |
| 20 | 0.01 | 0/720 (0-1%) | 0/4320 (0-0%) |
| 30 | 0.001 | 0/720 (0-1%) | 0/4320 (0-0%) |

Wall time 1063 s.
