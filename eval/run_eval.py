import json
from pathlib import Path
from collections import Counter


BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data" / "sample_conversations.jsonl"

EXPECTED_LANGUAGES = {"en", "hi", "hinglish", "ta"}

EXPECTED_ACTIONS = {
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "no_reply",
    "close_politely",
    "redirect",
    "no_promise",
    "opt_out"
}


def load_conversations():
    conversations = []

    with DATA_FILE.open("r", encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue

            try:
                conversations.append(json.loads(line))
            except json.JSONDecodeError:
                raise ValueError(
                    f"Invalid JSON on line {line_number}"
                )

    return conversations


def check_conversations():
    records = load_conversations()

    language_count = Counter()
    action_count = Counter()

    seen_ids = set()
    errors = []

    total_messages = 0
    empty_conversations = 0

    for index, record in enumerate(records, start=1):

        conversation_id = record.get("conversation_id")
        language = record.get("language")
        turns = record.get("customer_turns")
        gold = record.get("gold")

        if not conversation_id:
            errors.append(f"Record {index}: Missing ID")
            continue

        if conversation_id in seen_ids:
            errors.append(f"Record {index}: Duplicate ID")

        seen_ids.add(conversation_id)

        if language not in EXPECTED_LANGUAGES:
            errors.append(f"Record {index}: Unknown language")
        else:
            language_count[language] += 1

        if not isinstance(turns, list):
            errors.append(f"Record {index}: Invalid customer turns")
            continue

        if not turns:
            empty_conversations += 1

        if not all(isinstance(turn, str) for turn in turns):
            errors.append(f"Record {index}: Invalid message format")

        total_messages += len(turns)

        if not isinstance(gold, dict):
            errors.append(f"Record {index}: Missing expected outcome")
            continue

        action = gold.get("action")

        if action not in EXPECTED_ACTIONS:
            errors.append(f"Record {index}: Unknown expected action")
        else:
            action_count[action] += 1

    print("\n========== DELLIVERY EVALUATION DATA ==========\n")

    print("Total conversations:", len(records))
    print("Total customer messages:", total_messages)
    print("Unique conversation IDs:", len(seen_ids))
    print("No-reply conversations:", empty_conversations)

    print("\nLanguage distribution:")

    for language, count in sorted(language_count.items()):
        print(f"{language}: {count}")

    print("\nExpected outcomes:")

    for action, count in sorted(action_count.items()):
        print(f"{action}: {count}")

    print("\nValidation errors:", len(errors))

    if errors:
        for error in errors[:20]:
            print(error)

        print("\nDataset validation FAILED")
        return False

    if len(records) != 300:
        print("\nExpected 300 records. Check dataset.")
        return False

    if set(action_count) != EXPECTED_ACTIONS:
        print("\nSome expected actions are missing.")
        return False

    print("\nDataset validation PASSED!")
    return True


if __name__ == "__main__":
    check_conversations()