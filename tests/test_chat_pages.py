"""Runs the chat pages' own JavaScript, as served, in Node (see chat_page_harness.js)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
HARNESS = Path(__file__).parent / "chat_page_harness.js"
THANKS = "תודה, קיבלנו את ההערה שלך!"
LIMIT = "הגענו למכסת ההערות והתגובות היומית. אפשר לנסות שוב מחר."
ERROR = "שגיאה בשליחת ההערה."
CONTROLS = "👍👎💬 יש לך הערה?"

pytestmark = [
    pytest.mark.skipif(NODE is None, reason="needs Node.js"),
    pytest.mark.parametrize("path", ["/chatbot/nahariya", "/demo"]),
]


def _run(client, path, action, outcome):
    [script] = re.findall(r"<script>(.*?)</script>", client.get(path).text, re.DOTALL)
    result = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps({"script": script, "action": action, "outcome": outcome}),
        capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "outcome, shown",
    [(200, THANKS), (429, LIMIT), (503, ERROR), (500, ERROR), (404, ERROR), ("network-failure", ERROR)],
)
def test_written_note(client, path, outcome, shown):
    result = _run(client, path, "note", outcome)
    assert result["notes"] == [{"conversation_id": 7, "message": "my note"}]
    assert result["box"] == shown
    assert (THANKS in result["page"]) == (outcome == 200)
    assert result["maxLength"] == 1000


@pytest.mark.parametrize("sentiment", ["like", "dislike"])
def test_reaction_over_the_limit(client, path, sentiment):
    result = _run(client, path, sentiment, 429)
    assert result["notes"] == [{"conversation_id": 7, "sentiment": sentiment}]
    assert result["controls"] == LIMIT
    assert result["buttons"] == 0


@pytest.mark.parametrize("outcome", [200, 503, 500, 404, "network-failure"])
def test_other_reaction_failures_are_silent(client, path, outcome):
    result = _run(client, path, "like", outcome)
    assert result["notes"] == [{"conversation_id": 7, "sentiment": "like"}]
    assert result["controls"] == CONTROLS
    assert result["buttons"] == 3
    assert result["box"] is None
    assert ERROR not in result["page"] and LIMIT not in result["page"]
