# Recorded market-data replay

Use recorded data to measure book reconstruction and check observed market activity. The synthetic simulator generates trading decisions and accounts for fills and P&L. The recorded-feed command uses observed market events and prices as inputs to a separate book reconstruction.

Replay requires Python 3.11 or newer and uses the standard library. Run the commands from the repository root. Each run accepts one exchange and instrument. Choose an existing output directory and keep vendor captures out of the source tree when their terms restrict redistribution.

## Offline quickstart

These three hand-authored recordings use provider-native formats. Each ends with a bid of 4 at 100.0001 and an ask of 5 at 101.0001.

```sh
python -m exchange_lab replay-feed kraken examples/recorded/kraken.ndjson
python -m exchange_lab replay-feed lobster examples/recorded/lobster-message.csv --orderbook examples/recorded/lobster-orderbook.csv
python -m exchange_lab replay-feed tardis examples/recorded/tardis.csv
```

All three should return `observed.final_book.state_sha256` equal to `92f756ec1f688e06656f363d90fadb5b20eecab342d871c2cdfc6b065483f852`. The hash covers both complete reconstructed sides, sorted best price first, with canonical fixed-point price and size strings. The JSON preview shows up to ten levels per side.

## Kraken spot Level 2

Replay a WebSocket v2 `book` recording with one native JSON message per line. Plain NDJSON and gzip-compressed NDJSON are supported. Keep the original decimal tokens because trailing zeros matter in Kraken's checksum. Set `--depth` to the subscription depth when the recording uses a depth other than 10.

```sh
python -m exchange_lab replay-feed kraken kraken.ndjson --output kraken-report.json
```

To collect your own recording, install the optional WebSocket client and run the separate, read-only command. The command connects to the public book endpoint, subscribes to one pair, and writes a completed capture atomically. Capture uses a time limit of 1 to 300 seconds and a 64 MiB output cap.

```sh
python -m pip install "websockets>=14.2"
python -m exchange_lab capture-kraken --symbol BTC/USD --depth 10 --seconds 30 --output kraken.ndjson
```

Replay checks the CRC32 over the top 10 levels on each side, including when the subscription depth is larger. It applies all changes in a message before checking the checksum. After a mismatch, it ignores updates until a later snapshot passes its checksum check. You can replay a recording with multiple snapshot boundaries to measure resynchronization. The collector makes one connection, so a later snapshot must be present in the recording for replay to measure recovery. The checksum covers top-of-book depth, and a mismatch establishes divergence without identifying which message was missing. [Book channel](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book) · [Checksum guide](https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2)

## LOBSTER Nasdaq samples

Download a LOBSTER sample and extract its matching `message` and `orderbook` CSV files. Use the actual filenames or rename the pair as in this example. Both inputs also support gzip.

```sh
python -m exchange_lab replay-feed lobster goog-message.csv --orderbook goog-orderbook.csv --limit 50000 --output lobster-report.json
```

The adapter aligns each event with its resulting visible book row. It keeps exact prices and share quantities, counts visible executions, and verifies the affected level when its prior and resulting size can both be determined from the reported depth. The first row has no prior snapshot. A level that could have fallen outside the published depth is counted as unverifiable. Hidden executions, cross trades, and halt records count by type and stay outside the visible-level check. The clock is nanoseconds since market-local midnight, so record the dataset date alongside the report. [Sample downloads](https://php.lobsterdata.com/info/DataSamples.php) · [Output structure](https://php.lobsterdata.com/info/DataStructure.php)

## Tardis historical Level 2

Use the `incremental_book_L2` CSV or CSV.gz file for a single exchange and symbol. The provider documents first-of-month download access without an API key. This command uses the provider's BitMEX XBTUSD example file.

```sh
python -m exchange_lab replay-feed tardis XBTUSD.csv.gz --limit 1000 --output tardis-report.json
```

Replay skips updates before the first snapshot. It applies consecutive rows with the same collector timestamp as one observation, replaces the book when a new snapshot starts, and removes a price level when its amount becomes zero. The report includes both collector and source timestamps from the processed input. These CSVs supply updates without an independent book checksum, so the reference field is null. Book counts and the final state hash describe the reconstructed data. [CSV schema](https://docs.tardis.dev/downloadable-csv-files/data-types) · [Download API and sample](https://docs.tardis.dev/downloadable-csv-files/api) · [Reconstruction rules](https://docs.tardis.dev/faq/order-books)

## Read and reproduce the evidence

- `--limit` caps book frames at 10,000 by default and accepts up to 250,000. `limit_reached` means the requested frame count was reached. Tardis can read one extra row to find the last group boundary. Each input has a 256 MiB decompressed read limit and a 1 MiB per-line limit.
- The versioned JSON report includes the processed counts, clocks, input line and byte counts, a SHA-256 of each consumed decompressed prefix, and the final book's state hash and top 10 levels per side. The final book is null after an unresolved Kraken mismatch. The `crossed_books` counter includes observations where the best bid equals or exceeds the best ask.
- Exit code 0 means replay completed without detected reference mismatches and can atomically replace `--output`. Exit code 1 prints a reference-mismatch report to stdout and preserves the previous output file. Exit code 2 indicates an input, setup, or command validation failure and also preserves that file.
- When publishing results, record the provider, instrument, date or UTC interval, source file or capture parameters, input fingerprints, replay revision, and frame limit. Verify the provider terms for raw data and derived figures. Re-run with the same inputs and settings before comparing hashes.

Use these numbers to describe the observed feed and its reconstruction. Use the [synthetic benchmark](benchmark.md) for simulated trading outcomes, controlled detection experiments, and local matching throughput.

## Historical sample checks

The GOOG level-1 sample for June 21, 2012 yielded 49,482 paired rows, 45,568 matching visible-size transitions, one unverifiable transition, and zero reference mismatches. The final book hash was `1fa2ceb1d24e68d38c9149596d2c208f440b55f0ad133a2d28de10b22747bcc3`. Use `--limit 50000` with the two extracted CSVs. [LOBSTER GOOG sample](https://php.lobsterdata.com/info/sample/LOBSTER_SampleFile_GOOG_2012-06-21_1.zip)

The first 1,000 observations of the April 1, 2020 BitMEX XBTUSD sample used 14,039 level rows and ended with 5,839 bids and 5,001 asks. Its final book hash was `74b6bdbbe2036542b0f393cadd07fc46125b16d119898ff9afd4152684a3e91a`. Both CSV and gzip replay can reproduce this prefix with `--limit 1000`. [Tardis historical sample](https://datasets.tardis.dev/v1/bitmex/incremental_book_L2/2020/04/01/XBTUSD.csv.gz)
