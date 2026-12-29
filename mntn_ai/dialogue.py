"""Context-aware conversational fallback for MNTN AI.

This is intentionally conservative: it uses recent turns and asks for clarification
instead of pretending to understand fragments. It is not neural text generation.
"""
import json
import random
import re
from datetime import datetime, timezone

from database import connect

_TABLE_READY = False
_MAX_TURNS = 16


def _ensure_table():
    global _TABLE_READY
    if _TABLE_READY:
        return
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_dialogue_memory (
                    scope_id TEXT PRIMARY KEY,
                    turns TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
    _TABLE_READY = True


def _clean(text):
    return re.sub(r"\\s+", " ", str(text or "")).strip()[:1500]


def load_history(scope_id):
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT turns FROM mntn_ai_dialogue_memory WHERE scope_id = %s",
                           (str(scope_id),))
            row = cursor.fetchone()
    if not row:
        return []
    try:
        turns = json.loads(row[0])
        return turns[-_MAX_TURNS:] if isinstance(turns, list) else []
    except (TypeError, ValueError):
        return []


def save_history(scope_id, turns):
    _ensure_table()
    payload = json.dumps(turns[-_MAX_TURNS:], ensure_ascii=False)
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_dialogue_memory (scope_id, turns, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (scope_id) DO UPDATE SET
                    turns = EXCLUDED.turns, updated_at = EXCLUDED.updated_at
            """, (str(scope_id), payload, datetime.now(timezone.utc).isoformat()))


def _topic(text):
    text = _clean(text)
    text = re.sub(r"(って何|とは何|とは|の意味|教えて|説明して)[?？。！!]*$", "", text)
    words = re.findall(r"[一-龯々ぁ-んァ-ヶーA-Za-z0-9]{2,}", text)
    ignored = {"それ", "これ", "あれ", "こと", "もの", "感じ", "ところ", "今日"}
    words = [word for word in words if word not in ignored]
    return words[-1] if words else ""


def _is_only_punctuation(text):
    return not re.search(r"[一-龯々ぁ-んァ-ヶーA-Za-z0-9]", text)


def _last_assistant(history):
    return next((t.get("content", "") for t in reversed(history)
                 if t.get("role") == "assistant"), "")


def generate_reply(message, username, history):
    text = _clean(message)
    if not text:
        return "メッセージが空みたい。何か話してみて。"

    previous_user = next((t.get("content", "") for t in reversed(history)
                          if t.get("role") == "user"), "")
    previous_topic = _topic(previous_user)
    current_topic = _topic(text)
    last_bot = _last_assistant(history)
    greeting = bool(re.fullmatch(r"(こんにちは|こんばんは|おはよう|やあ|hello|hi)[！!。 ]*", text, re.I))
    thanks = bool(re.search(r"(ありがとう|ありがと|助かった|感謝)", text))
    farewell = bool(re.search(r"(おやすみ|またね|じゃあね|落ちるね)", text))

    if _is_only_punctuation(text):
        return "「？」だけだと、どこが分からなかったのか判断できないよ。直前の返事のどの部分が気になった？"
    if greeting:
        return random.choice([
            f"やあ、{username}。今日は何してた？",
            "こんにちは。何か面白いことあった？",
            "お、来たね。雑談でも質問でもどうぞ。",
        ])
    if thanks:
        return random.choice(["どういたしまして！", "役に立ったならよかった。", "いつでも聞いてね。"])
    if farewell:
        return random.choice(["またね！", "おやすみ、ゆっくり休んでね。", "じゃあ、また話そう。"])

    # A short reply after a question should be treated as the user's answer,
    # not as a new topic that deserves a generic canned response.
    if len(text) <= 35 and last_bot.endswith(("？", "?")):
        return f"「{text}」のことだね。もう少し具体的に聞きたいんだけど、それはどんな状況の話？"

    if len(text) <= 2:
        return "もう少し言葉を足してくれる？一言だけだと意味を取り違えそう。"

    if previous_topic and current_topic and (
        previous_topic in current_topic or current_topic in previous_topic
    ):
        return f"「{current_topic}」の話だね。前に出た内容と合わせると、どの点を知りたい？"

    # Avoid false agreement and fabricated understanding on unrelated fragments.
    if len(text) <= 24:
        return f"「{text}」って、どういう意味や状況で言った？意図を確認してから返したい。"

    if re.search(r"(どう思う|意見|考え)", text):
        return f"{text} についてだね。今の情報だけだと決めつけたくないから、何を一番重視して考えればいい？"

    return f"{text} という話だね。僕の理解が合っているか確認したいんだけど、特に伝えたいポイントはどこ？"
