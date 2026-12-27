import json
import random
import string
import unittest

from backend.pii import (
    LANGUAGE_HINTS,
    TOPIC_HINTS,
    OptOutSignal,
    PrivacyGateError,
    build_safe_model_hints,
    detect_opt_out_signal,
)


class OptOutTests(unittest.TestCase):
    def test_clear_english_and_multilingual_opt_outs(self):
        cases = [
            "STOP",
            "ＳＴＯＰ",
            "Stop sending messages",
            "Please stop messaging me",
            "Please do not send me messages again",
            "Don't text me",
            "No more messages please",
            "No further calls",
            "Please stop contacting me",
            "Do not contact me again",
            "Please do not call me",
            "No more WhatsApp",
            "call mat karo",
            "कॉल मत करो",
            "என்னை தொடர்பு கொள்ள வேண்டாம்",
            "Unsubscribe",
            "Opt out",
            "message mat bhejo",
            "ab message mat bhejna",
            "मुझे मैसेज मत भेजो",
            "संदेश मत भेजना",
            "செய்தி அனுப்பாதே",
            "இனி செய்தி அனுப்ப வேண்டாம்",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIs(detect_opt_out_signal(text), OptOutSignal.CLEAR)
                with self.assertRaises(PrivacyGateError):
                    build_safe_model_hints(text)

    def test_ambiguous_stop_pauses_for_local_clarification(self):
        cases = [
            "please stop",
            "stop now",
            "Stop, the bus is late",
            "stop the delivery",
            "I said stop",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIs(detect_opt_out_signal(text), OptOutSignal.POSSIBLE)
                with self.assertRaises(PrivacyGateError):
                    build_safe_model_hints(text)

    def test_non_opt_out_phrases(self):
        cases = [
            "I am waiting at the bus stop",
            "Please don't stop my delivery",
            "Please do not stop the shipment",
            "Don't stop sending my updates; I need them",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertIs(detect_opt_out_signal(text), OptOutSignal.NONE)

    def test_stop_plus_other_text_is_not_assumed_clear(self):
        self.assertIs(detect_opt_out_signal("STOP, you idiot"), OptOutSignal.POSSIBLE)
        self.assertIs(detect_opt_out_signal("STOP 9876543210"), OptOutSignal.POSSIBLE)


class ContextTests(unittest.TestCase):
    def test_topics(self):
        cases = {
            "ghar pe nahi tha, kal delivery karna": {"customer_unreachable", "scheduling"},
            "mera parcel nahi mila": {"delivery_status"},
            "customer unreachable": {"customer_unreachable"},
            "I did not order this": {"not_ordered"},
            "I want to talk to a human agent": {"human_support"},
            "My address is Green Park": {"wrong_address"},
            "I can pay prepaid": {"prepaid", "payment"},
            "I refused delivery": {"refusal"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                result = build_safe_model_hints(text)
                self.assertTrue(expected.issubset(result["topic_hints"]))
                self.assertTrue(result["requires_local_confirmation"])

    def test_pii_does_not_copy(self):
        cases = [
            ("address Green Park +91 98765 43210 DLV-123456", ["Green Park", "98765", "43210", "DLV-123456"]),
            ("पता गांधी नगर ९८७६५४३२१०", ["गांधी नगर", "९८७६५४३२१०"]),
            ("முகவரி அண்ணா நகர்", ["அண்ணா நகர்"]),
            ("address Flat 302, Change Road, Sector 21", ["Flat 302", "Change Road", "Sector 21"]),
        ]
        for text, secrets in cases:
            with self.subTest(text=text):
                result = build_safe_model_hints(text)
                serialized = json.dumps(result, ensure_ascii=False)
                for secret in secrets:
                    self.assertNotIn(secret, serialized)
                self.assertIn(result["language_hint"], LANGUAGE_HINTS)
                self.assertTrue(set(result["topic_hints"]).issubset(TOPIC_HINTS))

    def test_language_hints(self):
        cases = [
            ("hello", "en"),
            ("mera parcel nahi mila", "hinglish"),
            ("मेरा पता", "hi"),
            ("என் முகவரி", "ta"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(build_safe_model_hints(text)["language_hint"], expected)

    def test_bad_and_unrecognized_input_fails_without_echo(self):
        with self.assertRaises(TypeError):
            build_safe_model_hints(None)
        secret = "UNIQUESECRETXYZ"
        with self.assertRaises(PrivacyGateError) as caught:
            build_safe_model_hints(secret)
        self.assertNotIn(secret, str(caught.exception))
        with self.assertRaises(PrivacyGateError):
            build_safe_model_hints("x" * 8001)

    def test_no_action_or_consent_is_asserted(self):
        hints = build_safe_model_hints("I did not order this")
        self.assertEqual(
            set(hints),
            {"schema_version", "language_hint", "topic_hints", "requires_local_confirmation"},
        )
        self.assertIs(hints["requires_local_confirmation"], True)

    def test_random_canaries_are_not_copied(self):
        rng = random.Random(0)
        for _ in range(100):
            canary = "XQ" + "".join(rng.choices(string.ascii_uppercase + string.digits, k=24))
            result = build_safe_model_hints("hello " + canary)
            self.assertNotIn(canary, json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
