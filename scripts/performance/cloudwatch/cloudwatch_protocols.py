"""CloudWatch over JSON vs CBOR, using botocore's real cloudwatch model.

botocore 1.43.108 resolves CloudWatch to awsJson1_0 even though the model
also lists smithy-rpc-v2-cbor, because PRIORITY_ORDERED_SUPPORTED_PROTOCOLS
puts 'json' first. This script forces each protocol on the same model and
times what a protocol switch would cost or save. It is a supplementary
check, not one of the standardized serde cases.

Payloads come from the standardized awsQuery CloudWatch-shaped cases
(PutMetricDataRequest_M, GetMetricDataRequest_M, GetMetricDataResponse_M):
the request params fit the real model as-is, and the response bodies are
pre-encoded in cloudwatch_fixtures.json (see --make-fixtures).

benchmark_serde.py and benchmark_utils.py are imported from BENCH_DIR,
which defaults to the parent directory (scripts/performance).

  python cloudwatch_protocols.py --output out.json      # time + fingerprint
  python cloudwatch_protocols.py --make-fixtures        # needs cbor2
"""

import argparse
import base64
import copy
import hashlib
import io
import json
import os
import pprint
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH_DIR = os.environ.get(
    'BENCH_DIR', os.path.join(HERE, '..')
)
sys.path.insert(0, os.path.abspath(BENCH_DIR))

import benchmark_serde as bs  # noqa: E402
import benchmark_utils as bu  # noqa: E402
from urllib3.response import HTTPResponse  # noqa: E402

import botocore  # noqa: E402
import botocore.session  # noqa: E402
from botocore.awsrequest import AWSResponse  # noqa: E402
from botocore.endpoint import convert_to_response_dict  # noqa: E402
from botocore.model import ServiceModel  # noqa: E402
from botocore.parsers import ResponseParserFactory  # noqa: E402
from botocore.serialize import create_serializer  # noqa: E402

FIXTURES = os.path.join(HERE, 'cloudwatch_fixtures.json')
PROTOCOLS = {'json': 'json', 'cbor': 'smithy-rpc-v2-cbor'}


def service_model(protocol):
    loader = botocore.session.get_session().get_component('data_loader')
    model = copy.deepcopy(loader.load_service_model('cloudwatch', 'service-2'))
    model['metadata']['protocols'] = [protocol]
    model['metadata']['protocol'] = protocol
    return ServiceModel(model, service_name='cloudwatch')


def request_params(case_id, op_model):
    cases = {c['id']: c for c, _ in bs.load_cases('input')}
    return bs.native(op_model.input_shape, dict(cases[case_id]['params']))


def expected_result():
    cases = {c['id']: c for c, _ in bs.load_cases('output')}
    return cases['awsQuery_GetMetricDataResponse_M']['result']


def make_fixtures():
    import cbor2

    result = expected_result()
    out_shape = service_model('json').operation_model('GetMetricData').output_shape

    def tag_timestamps(value, shape):
        t = shape.type_name
        if t == 'structure':
            return {k: tag_timestamps(v, shape.members[k]) for k, v in value.items()}
        if t == 'list':
            return [tag_timestamps(v, shape.member) for v in value]
        if t == 'timestamp':
            return cbor2.CBORTag(1, value)
        return value

    fixtures = {
        'json_body': json.dumps(result),
        'cbor_body_b64': base64.b64encode(
            cbor2.dumps(tag_timestamps(result, out_shape))
        ).decode(),
    }
    with open(FIXTURES, 'w') as f:
        json.dump(fixtures, f, indent=2)
    print(f'wrote {FIXTURES}')


def serializer_fn(proto_key, op_name, case_id):
    sm = service_model(PROTOCOLS[proto_key])
    op = sm.operation_model(op_name)
    ser = create_serializer(sm.resolved_protocol, include_validation=False)
    params = request_params(case_id, op)

    def fn():
        return ser.serialize_to_request(params, op)

    return fn


def deserializer_fn(proto_key):
    with open(FIXTURES) as f:
        fixtures = json.load(f)
    sm = service_model(PROTOCOLS[proto_key])
    op = sm.operation_model('GetMetricData')
    if proto_key == 'json':
        body = fixtures['json_body'].encode()
        headers = {'Content-Type': 'application/x-amz-json-1.0'}
    else:
        body = base64.b64decode(fixtures['cbor_body_b64'])
        headers = {'smithy-protocol': 'rpc-v2-cbor'}
    resp = AWSResponse(
        bs.ENDPOINT_URL, 200, headers,
        HTTPResponse(body=io.BytesIO(body), preload_content=False),
    )
    resp.content
    factory = ResponseParserFactory()

    def fn():
        parser = factory.create_parser(sm.resolved_protocol)
        return parser.parse(convert_to_response_dict(resp, op), op.output_shape)

    return fn


def fingerprint(obj):
    def norm(o):
        if isinstance(o, dict):
            return {k: norm(v) for k, v in sorted(o.items()) if k != 'ResponseMetadata'}
        if isinstance(o, list):
            return [norm(v) for v in o]
        return o

    return hashlib.sha256(pprint.pformat(norm(obj), width=200).encode()).hexdigest()[:16]


def body_fingerprint(proto_key, body):
    # Compare decoded values, so equivalent encodings (for example a float
    # sent as an integer, which the protocol allows) fingerprint the same.
    if proto_key == 'json':
        decoded = json.loads(body)
    else:
        from botocore.parsers import RpcV2CBORParser

        p = RpcV2CBORParser()
        decoded = p.parse_data_item(p.get_peekable_stream_from_bytes(body))
    return fingerprint(decoded)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--make-fixtures', action='store_true')
    ap.add_argument('--warmup', type=int, default=1000)
    ap.add_argument('--iterations', type=int, default=5000)
    ap.add_argument('--rounds', type=int, default=5)
    ap.add_argument('--output')
    args = ap.parse_args()
    if args.make_fixtures:
        make_fixtures()
        return
    bu.check_no_aws_env()
    bu.quiet_logging()
    cases = []
    for proto in PROTOCOLS:
        cases.append((f'{proto}_PutMetricData_M', serializer_fn(proto, 'PutMetricData', 'awsQuery_PutMetricDataRequest_M'), proto, 'ser'))
        cases.append((f'{proto}_GetMetricData_M', serializer_fn(proto, 'GetMetricData', 'awsQuery_GetMetricDataRequest_M'), proto, 'ser'))
        cases.append((f'{proto}_GetMetricDataResponse_M', deserializer_fn(proto), proto, 'deser'))
    result = {'botocore': botocore.__file__, 'cases': {}}
    means = {name: [] for name, *_ in cases}
    for _ in range(args.rounds):
        for name, fn, _, _ in cases:
            s = bu.timed_loop(fn, args.warmup // args.rounds, args.iterations // args.rounds)
            means[name].append(statistics.mean(s))
    for name, fn, proto, kind in cases:
        out = fn()
        fp = body_fingerprint(proto, out['body']) if kind == 'ser' else fingerprint(out)
        result['cases'][name] = {
            'mean_ns_median_of_rounds': int(statistics.median(means[name])),
            'round_means_ns': [int(x) for x in means[name]],
            'output_fingerprint': fp,
        }
        print(f"{name:32s} {statistics.median(means[name]) / 1000:8.1f} us  fp {fp}", file=sys.stderr)
    if args.output:
        bu.write_json(args.output, result)


if __name__ == '__main__':
    main()
