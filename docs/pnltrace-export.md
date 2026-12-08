# Synthetic PnLTrace export

From the Exchange Lab checkout root, create `.local/` and generate an example from the canonical matcher.

```sh
python -m exchange_lab.pnltrace_export --output .local/pnltrace.json
```

The export contains one passive buy intent, its two fills, and timestamped best-ask observations. It uses one cent per price tick, one share per lot, and 100 milliseconds per simulation tick on a fixed synthetic UTC epoch. The example applies one cent in fees per executed lot. The PnLTrace adapter consumes the existing position, fill, and quote fields. Its JSON reader ignores the additive `orderIntents` field, which preserves the original request alongside the fills for inspection.

With an adjacent PnLTrace checkout, use its existing adapter and a built kernel with support for the v2 TSV format.

```sh
python ../PnLTrace/examples/exchange_lab/adapter.py .local/pnltrace.json .local/pnltrace.tsv
../PnLTrace/build/pnltrace-kernel .local/pnltrace.tsv
```

For a Visual Studio build, use the relevant `build/Release/pnltrace-kernel.exe` path. The verified adapter and kernel run explained all five cents of synthetic recorded P&L with a zero-cent residual. The example takes no vendor inputs and writes its output locally.
