-- SPDX-License-Identifier: Apache-2.0
threads = {}
function setup(thread)
  table.insert(threads, thread)
end
function init(args)
  expected_size = tonumber(args[1])
  expected_prefix = args[2]
  bad_responses = 0
end
function response(status, headers, body)
  if status ~= 200 or #body ~= expected_size or
     string.sub(body, 1, #expected_prefix) ~= expected_prefix then
    bad_responses = bad_responses + 1
  end
end
function done(summary, latency, requests)
  local bad = 0
  for _, thread in ipairs(threads) do
    bad = bad + thread:get("bad_responses")
  end
  local e = summary.errors
  io.write(string.format(
    'KRUN_BENCH {"requests":%d,"duration_us":%d,"bytes":%d,"bad_responses":%d,"errors":%d,"p50_us":%.3f,"p95_us":%.3f,"p99_us":%.3f}\n',
    summary.requests, summary.duration, summary.bytes, bad,
    e.connect + e.read + e.write + e.status + e.timeout,
    latency:percentile(50), latency:percentile(95), latency:percentile(99)))
end
