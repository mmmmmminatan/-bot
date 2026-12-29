"""Lightweight context-aware dialogue memory for MNTN AI.

This is a bridge toward the independently trained model, not an LLM substitute.
It stores recent turns per user and varies replies based on conversational context.
"""
import json
import random
import re
from datetime import datetime, timezone

from database import connect

_TABLE_READY = False
_MAX_TURNS = 12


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
            cursor.execute(
                "SELECT turns FROM mntn_ai_dialogue_memory WHERE scope_id = %s",
                (str(scope_id),),
            )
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
                    turns = EXCLUDED.turns,
                    updated_at = EXCLUDED.updated_at
            """, (str(scope_id), payload, datetime.now(timezone.utc).isoformat()))


def _topic(text):
    text = _clean(text)
    text = re.sub(r"(って何|とは何|とは|の意味|教えて|説明して)[?？。！!]*$", "", text)
    text = re.sub(r"^(そうなんだ|なるほど|へえ|うん|はい|いや|でも|それで)[、, ]*", "", text)
    words = re.findall(r"[一-龯々ぁ-んァ-ヶーA-Za-z0-9]{2,}", text)
    ignored = {"それ", "これ", "あれ", "こと", "もの", "感じ", "ところ", "今日"}
    words = [word for word in words if word not in ignored]
    return words[-1] if words else (text[:28] if text else "")


def _is_question(text):
    return bool(re.search(r"[?？]|(かな|どう思う|なぜ|なんで|教えて|知ってる|できる)", text))


def generate_reply(message, username, history):
    text = _clean(message)
    previous_user = next(
        (turn.get("content", "") for turn in reversed(history)
         if turn.get("role") == "user"),
        "",
    )
    previous_topic = _topic(previous_user)
    current_topic = _topic(text)
    same_topic = bool(previous_topic and current_topic and
                      (previous_topic in current_topic or current_topic in previous_topic))
    greeting = bool(re.search(r"^(こんにちは|こんばんは|おはよう|やあ|hello|hi)[！!。 ]*$", text, re.I))
    thanks = bool(re.search(r"(ありがとう|ありがと|助かった|感謝)", text))
    farewell = bool(re.search(r"(おやすみ|またね|じゃあね|落ちるね)", text))

    if greeting:
        options = [
            f"こんにちは、{username}。今日は何の話をしようか？",
            f"やあ、{username}。最近気になってることある？",
            f"こんにちは！雑談でも相談でも聞くよ。",
        ]
    elif thanks:
        options = ["どういたしまして。ほかにも気になることがあったら続けて聞いてね。",
                   "役に立てたならよかった。次に知りたいことはある？",
                   "うん、いつでも聞いて。"]
    elif farewell:
        options = ["またね。話したくなったらいつでも来てね。",
                   "おやすみ。ゆっくり休んでね。",
                   "了解。また話そう。"]
    elif same_topic:
        options = [
            f"さっきの「{current_topic}」の話の続きだね。そこをもう少し掘り下げる？",
            f"「{current_topic}」について、前の話とつながってきたね。どの部分が一番気になってる？",
            f"なるほど、まだ「{current_topic}」が気になってるんだね。別の角度から考えてみようか。",
        ]
    elif _is_question(text):
        options = [
            f"質問は「{current_topic or text[:24]}」についてだね。前提や状況も分かると、もっと正確に答えられるよ。",
            f"そこは条件によって答えが変わりそう。どんな場面を想定してる？",
            f"いい質問だね。まず、何を一番知りたい？仕組み、それとも具体例？",
        ]
    elif len(history) >= 2 and previous_topic:
        options = [
            f"さっきは「{previous_topic}」の話だったけど、今回は「{current_topic or text[:20]}」に話題が移ったね。そこが気になったきっかけは？",
            f"なるほど。前の話とは少し違う方向だね。{current_topic or 'そのこと'}について、もう少し聞かせて。",
            f"その見方もあるね。特にどの部分を大事にしたい？",
        ]
    elif len(text) < 18:
        options = [
            f"「{text}」についてだね。どういうところが気になった？",
            f"うん、それでどうなったの？",
            f"もう少し背景を聞いてもいい？",
        ]
    else:
        options = [
            f"{text[:90]}…ということだね。特に大事なのはどの部分？",
            "なるほど。そう考えた理由も聞いてみたいな。",
            "その話、もう少し具体的に聞かせて。何かきっかけがあった？",
            "今の話を整理すると、そこがポイントになりそうだね。続きも聞かせて。",
        ]
    return random.choice(options)
