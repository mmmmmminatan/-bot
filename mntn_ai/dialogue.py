"""Context-aware conversational fallback for MNTN AI.

Uses recent turns to avoid echoing the user's words or repeating the same
clarification. This remains a lightweight rule-based bridge, not neural generation.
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
    return re.sub(r"\s+", " ", str(text or "")).strip()[:1500]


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


def _last_turn(history, role):
    return next((t.get("content", "") for t in reversed(history)
                 if t.get("role") == role), "")


def _is_only_punctuation(text):
    return not re.search(r"[一-龯々ぁ-んァ-ヶーA-Za-z0-9]", text)


def generate_reply(message, username, history):
    text = _clean(message)
    if not text:
        return "メッセージが空みたい。何か話してみて。"

    last_bot = _last_turn(history, "assistant")
    previous_user = _last_turn(history, "user")
    current_topic = _topic(text)

    # Possible immediate drowning must never be treated as casual banter.
    if re.search(r"(溺れてる|溺れている|池に沈んでる|水に沈んでる|助けて).*(今|助けて)?", text):
        return "本当に水の中で溺れているなら、今すぐ119に電話して、近くの人に大声で助けを求めて。浮く物につかまって安全な場所へ。もし比喩なら、そう教えてね。"

    if _is_only_punctuation(text):
        return "どの部分が分からなかった？言い換えて説明するよ。"

    if re.fullmatch(r"(こんにちは|こんばんは|おはよう|やあ|hello|hi)[！!。 ]*", text, re.I):
        return random.choice(["やあ！今日は何してた？", "こんにちは。何か面白いことあった？",
                              "お、来たね。雑談しよう。"])
    if re.search(r"(ありがとう|ありがと|助かった|感謝)", text):
        return random.choice(["どういたしまして！", "役に立ったならよかった。", "いつでも聞いてね。"])
    if re.search(r"(おやすみ|またね|じゃあね|落ちるね)", text):
        return random.choice(["またね！", "おやすみ、ゆっくり休んでね。"])

    # Never repeat the same broad clarification in a loop.
    if "どんな状況の話" in last_bot or "具体的に聞きたい" in last_bot:
        if len(text) <= 30:
            if current_topic in {"ばなな", "バナナ"}:
                return "バナナの話に変わった？食べ物のバナナのことかな。"
            return "なるほど、少し分かってきた。今の一言は、さっきの話の答え？それとも別の話題？"
        return "なるほど。さっきより内容が分かったよ。続けて話してみて。"

    # If the user answers a concrete question, acknowledge the answer without
    # quoting it back and asking the same question again.
    if last_bot.endswith(("？", "?")) and len(text) <= 45:
        if current_topic in {"ばなな", "バナナ"}:
            return "バナナのこと？食べ物の話をしてるのかな、それとも何かの例え？"
        return random.choice([
            "そういうことか。もう少し前後の話も聞かせて。",
            "なるほど、答えてくれてありがとう。そこからどうなったの？",
            "分かった。今の話について、もう一つだけ聞いてもいい？",
        ])

    if len(text) <= 2:
        return "もう少し言葉を足してくれる？一言だけだと意味を取り違えそう。"

    if re.fullmatch(r"(ばなな|バナナ)", text, re.I):
        return random.choice(["バナナ食べたいって話？", "急にバナナ！食べ物の話かな？",
                              "バナナについて何か知りたい？"])

    if len(text) <= 24:
        return f"それはどういう意味で言った？別の話題なら、そのまま続けて大丈夫だよ。"

    if re.search(r"(どう思う|意見|考え)", text):
        return "そのことについて意見を聞きたいんだね。何を一番重視して考えればいい？"

    return random.choice([
        "なるほど。その話の続きも聞きたいな。",
        "そうなんだ。そこに至った経緯も気になる。",
        "今の話で、特に大事なのはどの部分だと思う？",
    ])
