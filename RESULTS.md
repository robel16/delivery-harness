# Results (Generated from `ledger/` and `deliveries/`)

- **Ledger entries:** 196
- **Total tracked model cost (USD):** $0.406185
- **Logged deliveries:** 1420

## Routing Policy & Measured Effect
| Role | Routing Target | Why | Measured Effect |
| :--- | :--- | :--- | :--- |
| `discovery` / `extractor` | Lightweight model (`flash` / `mini` / `haiku`) | High-frequency Q&A and narrow JSON fact extraction need low latency & cost | Keeps per-delivery extraction cheap and deterministic math in Python |
| `builder` | Primary coding model (`sonnet` / `gpt-4.1` / `pro`) | Accurate synthesis of `domain_engine.py` from `mold.json` | Reduces repair iterations before Examiner Gate |
| `examiner` | Distinct model/family (`examiner != builder`) | Prevents shared blind spots between Builder and Gate | Independent rule coverage & `pass^k` / mutation gate |

## Cost and Time per Stage
| Stage | Runs | Prompt Tokens | Completion Tokens | Total Cost (USD) | Total Time (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `analyse` | 10 | 0 | 0 | $0.000000 | 62818 |
| `discover` | 29 | 19368 | 5396 | $0.007964 | 105963 |
| `evaluate` | 41 | 0 | 0 | $0.000000 | 912562 |
| `examine` | 40 | 165147 | 128874 | $0.106369 | 657470 |
| `implement` | 28 | 72413 | 46403 | $0.094811 | 1164043 |
| `mold` | 14 | 57428 | 16585 | $0.044503 | 185913 |
| `plan` | 10 | 0 | 0 | $0.000000 | 84112 |
| `repair` | 24 | 133860 | 89643 | $0.152537 | 969275 |

## By Product
| Product ID | Stage Runs | Stage Cost (USD) | Stage Time (ms) | Deliveries (by status) |
| :--- | ---: | ---: | ---: | :--- |
| `check-change-1` | 4 | $0.000945 | 14655 | `{}` |
| `check-order-1` | 8 | $0.003005 | 28061 | `{}` |
| `larkspur-change-1` | 3 | $0.000575 | 9116 | `{}` |
| `larkspur-order-1` | 14 | $0.003439 | 54131 | `{}` |
| `prod-0b554751` | 25 | $0.042189 | 297279 | `{"deferred": 3}` |
| `prod-15715151` | 8 | $0.000000 | 233551 | `{"deferred": 3}` |
| `prod-25939f56` | 20 | $0.069421 | 660992 | `{"deferred": 311}` |
| `prod-a45d8a7d` | 1 | $0.000911 | 5313 | `{}` |
| `prod-ac8ab8e8` | 26 | $0.051186 | 482673 | `{"deferred": 3}` |
| `prod-e0dd378c` | 14 | $0.040066 | 391934 | `{"deferred": 165}` |
| `prod-e232b8b2` | 14 | $0.025520 | 340129 | `{"deferred": 289}` |
| `prod-eaf00f44` | 26 | $0.074742 | 747722 | `{"deferred": 169}` |
| `prod-f000f112` | 20 | $0.066682 | 541763 | `{"deferred": 311}` |
| `prod-f1cc38b0` | 13 | $0.027503 | 334837 | `{"deferred": 166}` |
