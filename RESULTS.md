# Results (Generated from `ledger/` and `deliveries/`)

- **Ledger entries:** 150
- **Total tracked model cost (USD):** $0.268759
- **Logged deliveries:** 798

## Routing Policy & Measured Effect
| Role | Routing Target | Why | Measured Effect |
| :--- | :--- | :--- | :--- |
| `discovery` / `extractor` | Lightweight model (`flash` / `mini` / `haiku`) | High-frequency Q&A and narrow JSON fact extraction need low latency & cost | Keeps per-delivery extraction cheap and deterministic math in Python |
| `builder` | Primary coding model (`sonnet` / `gpt-4.1` / `pro`) | Accurate synthesis of `domain_engine.py` from `mold.json` | Reduces repair iterations before Examiner Gate |
| `examiner` | Distinct model/family (`examiner != builder`) | Prevents shared blind spots between Builder and Gate | Independent rule coverage & `pass^k` / mutation gate |

## Cost and Time per Stage
| Stage | Runs | Prompt Tokens | Completion Tokens | Total Cost (USD) | Total Time (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `analyse` | 8 | 0 | 0 | $0.000000 | 50884 |
| `discover` | 23 | 14540 | 4399 | $0.006641 | 87541 |
| `evaluate` | 29 | 0 | 0 | $0.000000 | 754706 |
| `examine` | 36 | 146510 | 116671 | $0.097632 | 577006 |
| `implement` | 20 | 49126 | 27437 | $0.055151 | 742722 |
| `mold` | 10 | 41739 | 9516 | $0.026917 | 111634 |
| `plan` | 8 | 0 | 0 | $0.000000 | 68026 |
| `repair` | 16 | 87286 | 48918 | $0.082418 | 528460 |

## By Product
| Product ID | Stage Runs | Stage Cost (USD) | Stage Time (ms) | Deliveries (by status) |
| :--- | ---: | ---: | ---: | :--- |
| `check-change-1` | 4 | $0.000945 | 14655 | `{}` |
| `check-order-1` | 8 | $0.003005 | 28061 | `{}` |
| `larkspur-change-1` | 1 | $0.000186 | 3036 | `{}` |
| `larkspur-order-1` | 10 | $0.002506 | 41789 | `{}` |
| `prod-0b554751` | 25 | $0.042189 | 297279 | `{"deferred": 3}` |
| `prod-15715151` | 8 | $0.000000 | 233551 | `{"deferred": 3}` |
| `prod-a45d8a7d` | 1 | $0.000911 | 5313 | `{}` |
| `prod-ac8ab8e8` | 26 | $0.051186 | 482673 | `{"deferred": 3}` |
| `prod-e0dd378c` | 14 | $0.040066 | 391934 | `{"deferred": 165}` |
| `prod-e232b8b2` | 14 | $0.025520 | 340129 | `{"deferred": 289}` |
| `prod-eaf00f44` | 26 | $0.074742 | 747722 | `{"deferred": 169}` |
| `prod-f1cc38b0` | 13 | $0.027503 | 334837 | `{"deferred": 166}` |
