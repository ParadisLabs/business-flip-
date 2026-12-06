# Business Flip finance ledger

`finance.FinanceLedger` is an append-only, idempotent bookkeeping component.
It records owner-entered deal expenses and sale/refund proceeds. It does not
change a deal's TAKE/REJECT decision and has no marketplace, payment or seller
contact side effects.

Amounts are stored as decimal strings and summarized only when all events use
one currency. Mixed currencies are explicitly unavailable until a verified
conversion rate is supplied by a separate accounting workflow.

Supported event types: acquisition, sale, fee, shipping, repair, refund,
other_cost. A deal's realized profit is sale/refund income less acquisition
and other costs. Do not treat asking prices or unsold listings as income.

Run tests:

```bash
python -m unittest tests.test_finance -v
```
