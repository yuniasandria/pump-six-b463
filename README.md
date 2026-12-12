# Pump Six — Graduation-Lane Harvester

[![bounty](https://img.shields.io/badge/make.fun-bounty-blue)](https://make.fun/bounties/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://img.shields.io/badge/target-top%2010%20paid-green)](https://make.fun/bounties/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://img.shields.io/badge/reward-%242%20pot-orange)](https://make.fun/bounties/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Entry for [Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid](https://make.fun/bounties/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
on make.fun (harness `pumpfun-replay/v2`, NDJSON stdin/stdout).

## Strategy

Prior dev evidence showed momentum, dip-buying and sniping all lose on
this replay, while the graduation lane — coins already deep into their
bonding curve — is the only positive lane. This agent:

- Enters coins at 55–68% bonding-curve progress, deepest first, sized
  under the 1%-of-real-reserve order cap and scaled by lane depth.
- Skips coins under heavy net selling (chop filter).
- Pyramids once when progress advances another 5 points with positive
  flow.
- Harvests 75% at 72% progress; the runner rides with a 14% trailing
  stop and is fully out by 88% progress or on completion.
- Hard stops: −18% price, progress falling 8 points below entry, or
  6,000 slots without progress.
- Equity profit lock: once peak net ≥ +2 SOL, a fall below 70% of peak
  closes everything and stops trading. New entries also stop beyond
  −3 SOL net (drawdown guard, far inside the 50% max-DD guardrail).
- Guardrail: if fewer than 20 distinct mints traded late in the replay,
  the entry lane widens to 45–80% so the ≥20-mint roundtrip rule holds.

## Run

```sh
python3 main.py   # reads NDJSON batches on stdin, writes orders on stdout
```

Pure Python 3 standard library, deterministic, no network, no shell.

## License

MIT — see [LICENSE](LICENSE).
