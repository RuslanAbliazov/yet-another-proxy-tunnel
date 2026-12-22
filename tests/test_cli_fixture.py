"""Test the offline response path without a CLI download or any sockets."""
import io
import json
import unittest

import cli_smoke


class ModelFixtureTests(unittest.TestCase):
    def test_chat_stream_ends_with_done_and_contains_fresh_marker(self):
        frames = list(cli_smoke.chat_stream("unique-marker"))
        self.assertEqual(frames[-1], b"data: [DONE]\n\n")
        choices = [json.loads(frame[6:])["choices"][0] for frame in frames[:-1]]
        self.assertEqual(choices[-1]["finish_reason"], "stop")
        self.assertEqual("".join(c["delta"].get("content", "") for c in choices), "unique-marker")

    def simulate(self, text):
        data = json.dumps({"stream": True, "input": [{"text": text}]}).encode()
        request = f"POST /v1/responses HTTP/1.1\r\nContent-Length: {len(data)}\r\n\r\n".encode()
        sent, events = [], []

        class Client:
            def makefile(self, mode):
                return io.BytesIO(request + data)

            def sendall(self, payload):
                sent.append(payload)

        cli_smoke.serve_model(Client(), events)
        self.assertEqual(events[0][0], "model-response")
        self.assertIn(b"text/event-stream", sent[0])
        stream = [json.loads(chunk.splitlines()[1][6:]) for chunk in sent[1:]]
        self.assertEqual(stream[-1]["type"], "response.completed")
        reply = stream[-1]["response"]["output"][0]["content"][0]["text"]
        self.assertEqual(reply, events[0][1])
        self.assertEqual(reply, "".join(e["delta"] for e in stream if e["type"] == "response.output_text.delta"))
        return reply

    def test_each_request_gets_a_distinct_stream(self):
        self.assertNotEqual(self.simulate(cli_smoke.PROMPT), self.simulate(cli_smoke.PROMPT))

    def test_without_prompt_no_marker_is_returned(self):
        with self.assertRaises(ValueError):
            self.simulate("wrong")
