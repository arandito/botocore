# CloudWatch over JSON vs CBOR (botocore's real model)

A supplementary check from the boto3 Part 2 serde investigation, separate from the standardized
serde cases. botocore 1.43.108 resolves CloudWatch to awsJson1_0 even though the model also lists
`smithy-rpc-v2-cbor`, because `json` ranks first in `PRIORITY_ORDERED_SUPPORTED_PROTOCOLS`.
`cloudwatch_protocols.py` forces each protocol onto the same `cloudwatch` model and times both.

- **Requests:** the standardized awsQuery `PutMetricDataRequest_M` and `GetMetricDataRequest_M`
  params. Only `serialize_to_request` is timed, with validation off.
- **Response:** the `GetMetricDataResponse_M` expected result, pre-encoded as JSON (epoch seconds)
  and CBOR (tag 1) in `cloudwatch_fixtures.json`. The full parse is timed.
- Each case prints an output fingerprint. JSON and CBOR responses fingerprint the same.

## Running

`benchmark_serde.py` and `benchmark_utils.py` (from the standardized benchmark scripts) are
imported from `BENCH_DIR`, which defaults to `scripts/performance`.

```
TZ=UTC python scripts/performance/cloudwatch/cloudwatch_protocols.py --output out.json
```

Run with `TZ=UTC`. botocore parses timestamps into local time, so on a machine outside UTC the
response is slower (81 → 187 µs for JSON in one local run) and the fingerprints won't match the
ones in `results/`. The script also refuses to run if `AWS_REGION` or `AWS_SDK_UA_APP_ID` is set.

`--make-fixtures` regenerates the fixtures and needs `cbor2`.

## Results

m7i.xlarge, Python 3.14.8, botocore 1.43.108 (`6197e54b7`) with each POC applied. Medians of 5
rounds, n=5,000, µs. Raw output is in `results/`.

| Variant | JSON Put / Get / Response | CBOR Put / Get / Response |
| --- | --- | --- |
| baseline | 76.9 / 66.4 / 123.6 | 112.6 / 112.8 / 214.1 |
| json-walk (this branch) | 70.0 / 58.3 / 103.3 | 112.1 / 114.8 / 207.9 |
| cbor-fast | 76.3 / 66.2 / 121.6 | 65.2 / 55.9 / 150.2 |
| cbor-crt-v2 | 76.0 / 66.7 / 125.6 | 72.6 / 39.1 / 119.2 |
| timestamps-v2 | 75.3 / 67.1 / 75.3 | 111.6 / 112.7 / 161.9 |
| combined-v2 (json-walk + cbor-fast + timestamps-v2) | 70.4 / 58.8 / 58.3 | 65.6 / 55.5 / 96.5 |
| combined-crt-v2 (combined-v2 with the CRT codec) | 70.3 / 59.2 / 58.0 | 71.7 / 39.0 / 62.3 |

- On every call, CBOR today is 46–73% slower than JSON.
- With cbor-fast, the CBOR requests beat today's JSON, but the response is still slower: 150 µs
  against 124 µs, or 1.45x the 103 µs that JSON takes with json-walk. Decoding the response's 173
  data items takes about 55 µs in pure Python, while `json.loads` takes 7 µs.
- With every pure-Python change applied (combined-v2), the requests are about even and the
  response is still 1.65x slower. Only the CRT codec brings the response to parity.
- CRT variants encode integral floats as integers (`75.0` → `75`). The protocol allows this, and
  the fingerprints compare decoded values.

Only json-walk is on this branch. The other variants are separate local POC branches.
