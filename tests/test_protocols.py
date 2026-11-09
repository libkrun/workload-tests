# SPDX-License-Identifier: Apache-2.0
import io
import struct
import unittest

from workload_tests.protocols import dns_answers, redis_reply, redis_request


class ProtocolTests(unittest.TestCase):
    def test_redis_pipeline_preserves_binary_bulk_boundaries(self):
        stream = io.BytesIO(b"+OK\r\n$5\r\na\x00\r\nb\r\n:1\r\n$-1\r\n")
        self.assertEqual(redis_reply(stream), b"OK")
        self.assertEqual(redis_reply(stream), b"a\x00\r\nb")
        self.assertEqual(redis_reply(stream), 1)
        self.assertIsNone(redis_reply(stream))

    def test_redis_request_lengths_are_bytes(self):
        self.assertEqual(redis_request("SET", b"x", b"\xff\x00"),
                         b"*3\r\n$3\r\nSET\r\n$1\r\nx\r\n$2\r\n\xff\x00\r\n")

    def test_redis_truncated_or_invalid_replies_cannot_pass(self):
        for reply in (b"", b"+OK\n", b"$-2\r\n", b"$2\r\na", b"$2\r\nabxx", b"-ERR\r\n"):
            with self.subTest(reply=reply):
                with self.assertRaises((ValueError, EOFError)):
                    redis_reply(io.BytesIO(reply))

    @staticmethod
    def answer(identifier=71, flags=0x8180, payload=b"\xc0\x00\x02\x2a"):
        question = b"\x01x\x04test\0" + struct.pack("!HH", 1, 1)
        record = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 0, 4) + payload
        return struct.pack("!6H", identifier, flags, 1, 1, 0, 0) + question + record

    def test_compressed_dns_a_record(self):
        self.assertEqual(dns_answers(self.answer(), 71), (False, {"192.0.2.42"}))

    def test_dns_wrong_identity_or_error_cannot_pass(self):
        for reply in (self.answer(identifier=72), self.answer(flags=0x0180),
                      self.answer(flags=0x8183), self.answer()[:-1]):
            with self.subTest(reply=reply):
                with self.assertRaises(ValueError):
                    dns_answers(reply, 71)

    def test_dns_truncation_is_explicit(self):
        truncated, addresses = dns_answers(self.answer(flags=0x8380), 71)
        self.assertTrue(truncated)
        self.assertEqual(addresses, set())


if __name__ == "__main__":
    unittest.main()
